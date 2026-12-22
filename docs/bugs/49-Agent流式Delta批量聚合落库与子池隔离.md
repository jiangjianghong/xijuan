# 49 · Agent 流式 Delta 批量聚合落库与子池隔离（对应评估编号 #45）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `49 / 57`（第 7 波：Agent 与会话子系统多进程高并发治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#45` |
| 严重级别 | `P0` |
| 来源 | `延续 + 重大放大` |
| 最终采纳方案 | 方案 A：`thinking`/`token`/`tool_call_delta` 内存聚合批量落库（300ms / 2 KB / 关键事件前 flush）+ 去每次 `FOR UPDATE` 与 `UPDATE updated_at` + 内部直传 `dict` 消 3 次 JSON 编解码 + 拆 `global_agent` 子池与整流总超时 |
| 前置依赖 | `03`、`08`、`48` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `xijuan_agent/agent.py:277-335, 712`：`_stream_turn()` 持有 `global_llm` 期间逐个 `yield` `thinking`（`:311`）、`token`（`:316`）、`tool_call_delta`（`:328`），先 `_sse()` 序列化为字符串。
- `xijuan_agent/router.py:494, 515-563`：逐条 `_parse_sse_event()` 反序列化 → `await append_event()` → 再次 `_sse()` 序列化 → `await send()`。
- `service/agent_conversation_service.py:207-235`：每次 `append_event()` 独立开 session、`pool_pre_ping`、`SELECT ... FOR UPDATE`、`INSERT`、`UPDATE updated_at`、`COMMIT`。
- `configs/config.yaml`：`agent.extra_params.enable_thinking: true`、`global_llm: 16`。

## 二、根因、触发条件与实证影响

1. **每轮 3,200 次独立 `FOR UPDATE` 事务**：开启思考链后，单轮典型产出 2,000 thinking + 1,000 token + 200 tool_call_delta = **3,200 次事务（12,800 SQL + 3,200 ping + 3,200 redo flush）**，并经 3 次无意义 JSON 编解码；16 并发 × 40 delta/s = **640 事务/秒**。
2. **慢库/慢客户端拖死 `global_llm`**：全部 DB 写库与 `send()` 都嵌套在 `global_llm` 令牌和 `httpx` 流之内，DB 抖动或客户端弱网会长期占满全局 LLM 池饿死文件抽取与分析。
3. **单会话最多同时占 3 个 `global_llm` 槽**：主 `_stream_turn` + `title_task` + L3 后台摘要 `window.task`（`context.py:1209`），6–16 个会话即可打满 `global_llm=16`。
4. **无整流总超时**：`httpx.Timeout(180, connect=20)` 仅约束单次读间隔，滴流可永久占槽。
5. **实证依据**：静态源码核实与量化测算。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持前端 SSE 流式打字机体验不变（**实时逐 delta 立即转发给客户端 `send()`**，只对**数据库持久化**做 300ms / 2 KB 聚合！）。
- 保持 `agent_conversation_event` 历史回放语义完全一致（前端回放器把合并后的 delta 当作一整段连续文本渲染）。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `ConcurrencyConfig` 新增可选热配置字段：
  - `global_agent: int = Field(8, ge=1)`（Agent 主流独立上限，防止挤占管线 `global_llm`）
  - `global_agent_helper: int = Field(4, ge=1)`（标题、追问、L3 摘要独立子池）
- `utils/config.py` `AgentConfig` 新增可选字段：
  - `stream_total_timeout_seconds: int = Field(300, ge=30, le=1800)`
  - `event_flush_interval_ms: int = Field(300, ge=50, le=2000)`
  - `event_flush_max_chars: int = Field(2048, ge=256, le=16384)`

### 3.3 分文件改造清单与核心实现逻辑

1. **`xijuan_agent/agent.py`**
   - 内部生成器改为直接 `yield` Python `dict`（如 `{"event": "token", "data": {...}}`），不再先 `json.dumps` 成 SSE 字符串（保留对外 `stream_agent` 包装成 SSE 供旧调用兼容）。
   - `_stream_turn()` 外层增加 `async with asyncio.timeout(cfg.stream_total_timeout_seconds):`。
   - 主流先获取 `global_agent` 子池再获取 `global_llm`；L3 后台摘要先获取 `global_agent_helper` 再获取 `global_llm`（保持严格单向偏序，零死锁！）。

2. **`xijuan_agent/router.py`（Delta 聚合缓冲器 `DeltaEventBuffer`）**
   - 实时流式路径：每收到一条 `thinking`/`token`/`tool_call_delta`，**立刻**序列化 SSE 发送给前端（不延迟用户体验）；同时追加到 `DeltaEventBuffer`（按事件类型连续拼接）。
   - 触发批量落库 flush 的 4 个时机：
     1. 距上次 flush 超过 `event_flush_interval_ms`（300ms）；
     2. 缓冲字符数达到 `event_flush_max_chars`（2 KB）；
     3. 收到任何**非 delta 关键业务事件**（如 `tool_call`/`tool_result`/`error`/`done`）之前；
     4. 轮次结束或异常/取消收尾时（`shield` 刷盘）。
   - 慢客户端背压解耦：通过有界 `asyncio.Queue(maxsize=256)` 与独立发送任务分离 LLM 读取与客户端 `send()`（客户端连续发送超时则主动断连，释放 `global_llm`）。

3. **`service/agent_conversation_service.py:207-235`**
   - `append_event()`（及新增 `append_events_batch()`）**去掉每次的 `SELECT ... FOR UPDATE` 与 `UPDATE updated_at`**：依赖已有外键 `fk_agent_event_conversation` 校验会话存在（捕获 `IntegrityError` 1452），`updated_at` 仅在 `begin_turn`、轮末与终态更新一次！
   - `title_task` 与 `suggestions` 同样接入 `global_agent_helper` 子池。

### 3.4 兼容性与防踩坑注意事项
- 确认 `ui/js/agent.js` 回放 `agent_conversation_event` 时对一条 `token` 事件含 200 字的字符串能无缝渲染（本来就是 `+= payload.delta`，天然兼容！）。
- `tool_call_delta` 若带不同 `tool_call_index`，聚合键需包含 `(event_type, index)` 避免把两个不同工具调用的参数拼混。

## 四、测试计划与验收标准

1. **事务数量压降测试（本地 `127.0.0.1` MySQL）**：
   - 模拟单轮输出 2,000 thinking + 1,000 token（约 3 秒），断言 `agent_conversation_event` 实际 `INSERT` 行数与事务提交次数从 **3,000 次**降至 **`<= 25 次`**，且拼回完整文本 100% 一致。
2. **零多余 `FOR UPDATE` 验证**：检查 SQL 日志断言 `append_event` 不再发 `SELECT ... FOR UPDATE` 与 `UPDATE agent_conversation`。
3. **子池隔离验证**：并发发起 16 个 Agent 会话（设 `global_agent=4, global_llm=16`），断言 Agent 主流同时活跃数 `<= 4`，剩余 12 个 `global_llm` 槽位仍可供文件抽取/分析正常使用。
4. **整流总超时测试**：模拟滴流超过 `stream_total_timeout_seconds`，断言按时中断并释放全部槽位。
5. **量化验收红线**：DB 事务降幅 `>= 98%`、零内部重复 JSON 编解码、慢客户端不拖死 `global_llm`。
