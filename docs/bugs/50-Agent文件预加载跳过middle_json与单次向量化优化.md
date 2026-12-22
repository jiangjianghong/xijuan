# 50 · Agent 文件预加载跳过 middle_json 与单次向量化优化（对应评估编号 #46）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `50 / 57`（第 7 波：Agent 与会话子系统多进程高并发治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#46` |
| 严重级别 | `P0` |
| 来源 | `延续 + 重大新发现` |
| 最终采纳方案 | 方案 A：`load_extraction_snapshot(..., include_middle_json=False)` 跳过无用 `middle_json` 读取与解析 + 复用轻量 `File` 元数据与批量 `IN` 查询 + 缓存 `sections` + `search_vector_db` 只调 1 次 `get_embeddings` 且不缓存全量矩阵 |
| 前置依赖 | `29-取消单文件内存暴力向量检索统一走Milvus过滤ANN.md`、`30-Milvus全链路迁移AsyncMilvusClient与移除强制flush.md`、`39-抽取与分析计算前释放只读事务及快照按需加载.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `xijuan_agent/router.py:347-361`：先查 20 条完整 `File` ORM（含大 JSON `config_snapshot`）。
- `xijuan_agent/agent.py:503-545`：串行循环再逐个查 20 次 `File` 整行 + 20 次 `load_extraction_snapshot`（共 ~80 条串行 SQL）；`:541` 仅为算 `section_count` 对 20 文件同步 `parse_sections` 后直接丢弃。
- `service/extraction_snapshot.py:101-125`：拉取并**在持 DB 连接期间于主循环同步解析 `middle_json`**（全仓确认 `xijuan_agent/*.py` 对 `page_projection` **零引用**！）。
- `xijuan_agent/tools.py:569-582, 687-701`：把 20 文件的 `FileVectorIndex` 全缓存在本轮上下文（最高 ~6.5 GB）；且在 `for item in files:` 内调 `search_vector_db`，**同一 `query_text` 触发 20 次 `get_embeddings()`**。

## 二、根因、触发条件与实证影响

1. **80 条串行 SQL 与拉连接池**：每条引用 20 文件的 Agent 消息都要串行查 80 次库且全程占 1 条 DB 连接；60 并发即打满 `50+10` 连接池。
2. **完全无用的 `middle_json` 传输与主循环冻结**：20 份大 PDF 的 `LONGTEXT middle_json` 可达数百 MB–GB 级，被拉进内存并同步 `json.loads` + 遍历全页树，随后无人使用直接丢弃。
3. **重复算力与向量爆炸**：`parse_sections` 重复计算；向量查询重复调 20 次 Embedding API 并驻留巨型浮点矩阵（矩阵驻留问题由 `29` 根除，本任务彻底清理 Agent 侧残留缓存与重复 embedding）。
4. **实证依据**：静态逐行核实与全仓 grep 确认（`page_projection` 在 `xijuan_agent/` 零引用）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 Agent 全部工具（`read_section`、`search_page`、`search_vector_db`、`read_table` 等）输出契约 100% 不变。
- 预加载阶段只读必要列、批量 `IN` 查询、读完立刻释放 DB 连接。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。
- 可选在 `xijuan_agent` 增加轻量进程内只读 LRU 缓存（按 `(file_id, visible_run_id)` 缓存解析好的 `sections` 索引，受总字节上限如 `256 MiB` 控制）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`xijuan_agent/router.py:347-361` & `xijuan_agent/agent.py:503-545`**
   - `router.py` 查 `File` 改用显式 5 列投影（`file_id, file_name, progress, type_id, input_params`，**排除 `config_snapshot`**），并直接把该结果字典传给 `agent.py`，消除重复查询 20 次 `File` 整行！
   - `load_agent_file_contexts()` 改用批量 `WHERE file_id IN (...)` 查询 `FileContent(file_id, file_content, page_mapping)`、`FileTable`、`FileChunk`（**严禁查询 `middle_json`！**），将最多 80 条串行 SQL 压减为 **4–5 条批量 SQL**；读完立刻 `await session.rollback()` 归还连接。
   - `split_md_by_pages` 与 `parse_sections` 移出 DB 会话并在 `asyncio.to_thread` 中按需计算，计算出的 `sections` 缓存挂在 `AgentFileContext` 上供 `list_sections`/`read_section` 直接复用（不再丢弃重算）。

2. **`service/extraction_snapshot.py:101-125`**
   - 为 `load_extraction_snapshot()` 增加参数 `include_middle_json: bool = True`（供其他调用方按需传 `False` 跳过 `middle_json` 列与 `build_page_projection`）。

3. **`xijuan_agent/tools.py:569-582, 687-701`**
   - 彻底移除 `AgentFileContext` 中常驻缓存 20 份 `FileVectorIndex` 的代码（联动 `29`/`30`；小文件精确路径仅保留在 `29` 的单文件抽取短生命周期中，不在 Agent 多文件上下文常驻），统一走 `30` 异步封装的 Milvus 过滤检索；
   - **`search_vector_db` 去重 Embedding**：在 `for item in files:` 循环**之前**只调用 **1 次** `query_vec = (await get_embeddings([query_text]))[0]`，然后复用同一向量并发/顺序查 Milvus ANN（按多文件 `file_id IN [...]` 一次性查询更优，20 次 RPC 直接降为 **1 次**！）。

### 3.4 兼容性与防踩坑注意事项
- 确认 `search_page` 工具只依赖 `page_contents`（由 `file_content` + `page_mapping` 切分，不依赖 `middle_json` / `page_projection`）。
- 一次 `IN` 查询 20 个大文件正文时注意单次响应体积，若 20 个文件都极大，可进一步改为**按需懒加载**（预加载阶段只读文件元信息与目录，工具真正读取某文件时再加载其正文/表格/分块！）。

## 四、测试计划与验收标准

1. **SQL 审计验证**：引用 20 个文件发起 Agent 提问，断言：
   - 查询 SQL 中**不包含** `middle_json` 与 `config_snapshot`；
   - 预加载阶段 SQL 条数从 ~80 条降至 **`<= 6` 条**。
2. **Embedding 去重验证**：对引用 20 个文件的会话调用 `search_vector_db`，断言 `get_embeddings` 调用次数严格为 **`1`**（而非 20）。
3. **无重复 `parse_sections` 验证**：提问 + 调 `list_sections` + 调 `read_section`，断言同文件 `parse_sections` 仅执行 **`1` 次**。
4. **量化验收红线**：零无用 `middle_json` 加载解析、零 Agent 向量矩阵常驻、预加载连接占用时长显著缩短。
