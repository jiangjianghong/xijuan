# 53 · Agent 上下文压缩缓存线程化与附件缓存恢复（对应评估编号 #50）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `53 / 57`（第 7 波：Agent 与会话子系统多进程高并发治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#50` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：消息级 `_agent_tokens` 缓存 + 仅无 `usage` 时估算 + `_truncate_markdown_to_tokens` 改二分/累加 + `sha256` 剥离图片 base64 + 重度计算与伪 async 检索线程化 + 工具数量/超时上限 + `skills.py` `mtime` 缓存 + `AuthMiddleware` `cache-control` 改 `setdefault` |
| 前置依赖 | `26-PyMuPDF隔离进程池化与句柄关闭兜底.md`、`32-检索参数防Milvus注入与BM25缓存及分词惰性优化.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `xijuan_agent/context.py:36-61, 138-144, 197-208, 594, 639, 883-906, 978-1000`：
  - `estimate_tokens` 无消息级缓存；`mask_old_observations` 与 `_select_force_cutoff` 呈 $O(G \times N)$；
  - `_truncate_markdown_to_tokens` 每追加一行重算整段 token，呈 $O(L^2)$；
  - `plan_compaction` 重复 4 次序列化、`sha256` 未剥离图片 base64、`deepcopy` 整份前缀。
- `xijuan_agent/agent.py:159-173, 227-253, 341-351, 683-685, 750`：`:683, :685` 连续重复算 2 次 token；已有模型返回的真实 `usage` 时仍无条件重跑估算；缺单轮 tool call 数量上限与单工具执行超时。
- `xijuan_agent/tools.py:320-359, 379-436, 651-656, 741-751`：`search_context` / `search_rule` / `search_chunk_db` 均为零 `await` 的伪 `async` 函数（20 文件 ≈ 1.5s 冻结主事件循环）；`compact_html_table` 在主循环跑 `HTMLParser` + 3 遍正则；`_json_result` 二分截断反复 `json.dumps` + `count_tokens`。
- `xijuan_agent/skills.py:83, 103-162`：每次调用同步读盘解析技能文件无缓存。
- `xijuan_agent/router.py:219, 251, 278` 与 `utils/auth_middleware.py:202`：`GET /agent/files` 使用前导 `%` `ilike` 触发全表扫描；附件下载接口已设 `Cache-Control: private, max-age=3600`，但被 `AuthMiddleware:202` 无条件覆盖/追加 `cache-control: no-store` 抵消，每次切换会话重复从 MySQL 拉取 `MEDIUMBLOB`。

> 正向核实记录（无需改造）：`xijuan_agent/calculator.py` 基于 AST + `Decimal` 实现安全（无 `9**9**9` 指数爆炸，仅 `log(10, 1+1e-20)` 未包装 `ZeroDivisionError` 等 P3 细节可顺手兜底）；VL 数据卸载为纯内存占位符替换，无写盘泄漏风险；技能激活已改尾部内联注入消除旧竞态。

## 二、根因、触发条件与实证影响

1. **主事件循环 CPU 阻塞放大**：高并发长对话场景下，无缓存 `tiktoken`、$O(L^2)$ 截断、4 次序列化、`HTMLParser`、以及 20 文件伪 `async` 同步检索共同占用唯一事件循环线程，拖垮全站 `/health`、SSE 心跳及其他请求延迟。
2. **工具调用失控风险**：若模型单轮返回数十个 tool call 或某工具卡死，缺数量上限与超时保护会迅速耗尽线程/DB/外部 API 资源。
3. **附件缓存失效引发反复拖库**：浏览器每次切换含有图片/文档附件的会话都重新回源 MySQL 读取 `MEDIUMBLOB`，徒增数据库带宽与内存压力。
4. **实证依据**：静态逐行核实以上 5 处代码及中间件响应头处理逻辑。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 不改变上下文压缩语义、工具输出 JSON 结构与附件访问鉴权边界（私有缓存仅 `private, max-age=3600`，严禁 `public`）。
- 纯 CPU 密集型计算（`tiktoken`、HTML 解析、JSON 截断、文本规则检索）全部远离事件循环或通过缓存/算法降复杂度。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- 新增模块级常量（后续按需可上移至配置）：
  - `MAX_TOOL_CALLS_PER_ROUND = 10`；
  - `SINGLE_TOOL_TIMEOUT_SEC = 30.0`。

### 3.3 分文件改造清单与核心实现逻辑

1. **`xijuan_agent/context.py`**
   - 为消息对象/字典增加惰性缓存字段 `_agent_tokens`（或基于 `(role, content_digest)` 的小型 LRU），并确保不参与序列化发送给上游 LLM；
   - `mask_old_observations` 与 `_select_force_cutoff` 改用前缀和/一次线性遍历，复杂度由 $O(G \times N)$ 降为 $O(N)$；
   - `_truncate_markdown_to_tokens` 改为**二分查找行边界**（或按行累加单行 token 计数），将 $O(L^2)$ 降为 $O(L \log L)$ 或 $O(L)$；
   - `plan_compaction`：复用单次序列化结果；计算 `sha256` 前先把 `image_url` 的 `data:image/...;base64,...` 替换为长度/首尾摘要，避免对数 MB 图片做哈希与无谓 `deepcopy`；重度压缩路径放入 `await asyncio.to_thread(...)`。

2. **`xijuan_agent/agent.py:159-173, 227-253, 341-351, 683-685, 750`**
   - 合并 `:683` 与 `:685` 的重复估算；若本轮已有 LLM 返回的真实 `usage.prompt_tokens`，仅对新增未计费尾部消息做增量估算，不再全量重算；
   - 执行模型返回的 `tool_calls` 时：
     - 超过 `MAX_TOOL_CALLS_PER_ROUND`（10）的多余调用不执行，直接回填结构化提示 `"单轮工具调用超过上限 10，请分批调用"`；
     - 每个工具执行包 `await asyncio.wait_for(..., timeout=SINGLE_TOOL_TIMEOUT_SEC)`，超时后返回明确错误 JSON 给模型自愈，不拖死整轮流。

3. **`xijuan_agent/tools.py:320-359, 379-436, 651-656, 741-751`**
   - 将零 `await` 的 `search_context`、`search_rule`、`search_chunk_db` 内部重度扫描逻辑拆为纯同步函数，由 async 包装层通过 `await asyncio.to_thread(...)` 调用（同时避免跨文件重复读）；
   - `compact_html_table` 的 `HTMLParser` + 正则清理移入 `asyncio.to_thread(...)`（小表如 `< 8KB` 可原地执行）；
   - `_json_result` 截断前先用字节长度粗裁，再配合 `asyncio.to_thread` 做有限次二分（避免反复全量 `json.dumps` + `count_tokens`）。

4. **`xijuan_agent/skills.py:83, 103-162`**
   - 增加按文件路径 + `stat.st_mtime_ns` + `st_size` 索引的内存缓存（变更即自动失效重载），避免每次请求同步打开并解析技能 Markdown。

5. **`utils/auth_middleware.py:202`**
   - 修改响应头注入逻辑：**仅当响应头中尚未存在 `cache-control` 时**，才设置 `cache-control: no-store`（类似 `setdefault` 语义）。
   - 核查所有返回敏感 JSON 的接口确保仍默认带 `no-store`，同时放行附件接口显式设置的 `Cache-Control: private, max-age=3600`。

6. **`xijuan_agent/router.py:219, 251, 278`（附带轻量优化）**
   - `GET /agent/files` 对模糊搜索增加最小关键词长度与 `LIMIT` 上限，尽可能先按 `type_id` / `progress` 过滤缩小扫描集（避免无条件前导 `%` 全表扫）。

### 3.4 兼容性与防踩坑注意事项
- 剥离 `_agent_tokens`：向 LLM API 发送 `messages`、落库 `model_state` 或计算摘要前，务必确保 `_agent_tokens` 不被当作非法字段透传（推荐使用独立的弱映射或内部旁路缓存字典 `message_token_cache`，零污染消息字典）。
- `AuthMiddleware` 改为 `setdefault` 前需排查是否存在**应该禁止缓存**却误设了其他 `cache-control` 的接口；附件路由自身必须维持 `private` 而非 `public`，防止共享代理缓存跨用户泄露。
- `to_thread` 执行的工具函数不得直接操作非线程安全的 `AsyncSession` 或事件循环绑定对象。
- 若顺手处理 `calculator.py`，仅为 `log(10, 1+1e-20)` 补 `ZeroDivisionError` 转受控报错。

## 四、测试计划与验收标准

1. **附件缓存验证**：打开含图片附件的 Agent 会话，确认 `GET /agent/conversations/{id}/attachments/{att_id}` 响应头仅含 `Cache-Control: private, max-age=3600`（不含 `no-store`）；切换会话再切回时浏览器命中磁盘/内存缓存，不重复向后端拉取 `MEDIUMBLOB`。
2. **主循环延迟压测**：在模拟长上下文（50+ 消息、含大段 Markdown 与 base64 图片）触发 `plan_compaction` 及 20 文件 `search_context` 期间，并发高频探测 `/health`，断言 P95 响应延迟 **`< 20ms`**。
3. **算法复杂度与缓存命中验证**：
   - 构造 5,000 行 Markdown 调用 `_truncate_markdown_to_tokens`，断言耗时降至毫秒级且 token 数不超限；
   - 连续两次读取未修改的技能文件，断言仅发生 1 次磁盘解析；修改文件 `mtime` 后自动重载。
4. **工具限额与超时验证**：mock 模型单轮返回 15 个 tool call，断言仅执行前 10 个且后 5 个收到超限提示；mock 慢工具 sleep 35s，断言 30s 准时超时返回错误 JSON。
5. **量化验收红线**：附件响应无 `no-store` 覆盖；压缩与检索期间 `/health < 20ms`；单轮工具调用 `<= 10` 且单工具 `<= 30s`。
