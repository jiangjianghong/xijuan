# 35 · 回调纯内存异步保序队列与 full 全明细不裁剪（尽力而为语义）（对应评估编号 #33）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `35 / 57`（第 4 波：公网 Milvus 线程池异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#33` |
| 严重级别 | `P1` |
| 来源 | `延续 P1-6 + 深化` |
| 最终采纳方案 | **纯内存有界异步保序队列（`best-effort` 尽力而为投递语义）**（**严格保留 `callback_mode=full` 每字段/每规则完整字段明细不裁剪**）+ 复用 `08` 共享 `callback_client` + 大载荷 `to_thread` 序列化 + per-host 并发限流 + 短熔断 + 终态有限退避重试 |
| 前置依赖 | `08-全局共享HTTP连接池与统一退避及联网搜索限流.md`、`15-管线完成态唯一提交与防通知取消降级.md` |
| 后续受影响任务 | `44` |

## 一、问题描述与精确代码定位

- `utils/callback.py:34-64`：每次回调新建 `httpx.AsyncClient`；标量 `timeout=2.5` 最坏耗时 7.5s；HTTP `>= 400` 仅打 `logger.debug` 静默吞掉；无重试、无熔断、无目标并发控制。
- `service/pipeline_service.py:558-765, 1435-1678`：主协程同步 `await notify_callback(...)`，位于 `global_pipeline` 槽位内；`parsing stage_done` 携带整份 `content` + `middle_json`（主线程同步 `json.dumps` 二次转义）。
- `service/extraction_service.py:4054-4060`、`service/analysis_service.py:846, 859`、`blue_print/analysis_router.py:521-568`：逐项 `field_done`/`rule_done` 同步阻塞写库主循环；独立分析多 item 并发回调无上限与无保序。

## 二、根因、触发条件与实证影响

1. **阻塞管线与槽位**：`full` 模式下每个字段/规则完成都串行 `await` 回调；接收端慢或宕机时，50 个字段文档额外阻塞 **125–375 秒**，全程霸占 `global_pipeline(4)` 并拖慢下一字段落库与普通→进阶屏障。
2. **大载荷主循环卡顿**：`parsing stage_done` 将几十 MB 已序列化 `middle_json` 字符串再次 JSON 转义编码，主线程卡顿数百 ms 且极易在 2.5s `write` 超时里白费算力。
3. **无熔断与无连接复用**：接收端宕机时 50 次事件仍逐个等满超时，每次新建 TCP+TLS 连接。
4. **实证依据**：静态逐行核实（容量估算见上）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束（明确投递语义边界）
- **字段完整性硬约束**：`callback_mode=full` 下**100% 完整保留每一条 `field_done`、`rule_done` 与 `stage_done` 的全部字段与明细信息，不做任何字段精简或抽样**。
- **投递语义边界声明（「有界、非阻塞、宕机不丢、严格保序」四者无法同时成立）**：
  1. 本方案采用纯内存队列，对外承诺的投递语义是 **`best-effort`（尽力而为）**，**而非持久化 `at-least-once`**：进程 `SIGKILL` / 断电 / OOM 时内存中尚未发出的回调允许丢失，需由调用方通过状态查询接口兜底；
  2. **队列满时的确定性取舍**：非终态事件（`field_done` / `rule_done` / 阶段入口）在队列已满时**快速丢弃**并记录 `WARNING` 日志 + 递增可观测丢弃计数器，**绝不阻塞主管线**；终态事件（`stage_done` / `complete` / `*_failed` / `task_done` / `task_failed`）优先入队（最多允许 `100ms` 短暂反压，超时同样记录告警不永久挂死管线）；
  3. **保序范围**：仅在单进程存活且未发生满队丢弃 / 熔断跳过的同一 `file_id` / `task_id` 序列内保证 FIFO 发送顺序；
  4. 若未来业务确需**跨宕机不丢（`at-least-once`）**，应演进为独立数据库 Outbox 表（而非继续堆叠纯内存逻辑）。
- 通过异步解耦、共享连接池、后台序列化与短熔断四管齐下，在明确 `best-effort` 语义下实现高吞吐推送。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `CallbackConfig` 新增可选热配置字段：
  - `timeout: float = Field(2.5, ge=0.5, le=60.0)`（保留现有默认 `2.5`）
  - `queue_maxsize: int = Field(2000, ge=100, le=50000)`
  - `max_concurrency_per_host: int = Field(4, ge=1, le=32)`
  - `serialize_thread_threshold_bytes: int = Field(1024 * 1024, ge=65536)`（>1 MiB 放 `to_thread` 序列化）
  - `terminal_retry_count: int = Field(3, ge=0, le=5)`（终态事件 `stage_done`/`complete`/`stage_failed`/`task_done`/`task_failed` 有限退避重试）
  - `circuit_fail_threshold: int = Field(5, ge=2, le=50)`（连续失败触发短熔断，默认冷却 `15s`）

### 3.3 分文件改造清单与核心实现逻辑

1. **重构 `utils/callback.py`（`CallbackDispatcher`）**
   - **per-key 保序分片队列**：按 `scope_key = f"{callback_url}|{file_id or task_id}"` 维护保序 FIFO 子队列（或单文件单异步队列 + 固定后台发送 worker 池），严格保证同一文件/任务内的事件顺序为：`parsing → stage_done → ... → field_done×N → extracting stage_done → rule_done×N → analyzing stage_done → complete`。
   - **非阻塞入队**：管线与分析主循环调用 `enqueue_callback(...)`（`put_nowait`），**耗时 < 0.05ms，彻底脱离 `global_pipeline` 槽位与 DB 提交循环**。当全局内存队列已满时，严格按 3.1 策略取舍：非终态事件快速丢弃 + 打 `WARNING` 日志并递增 `callback_dropped_total` 指标；终态事件最多短暂反压 `100ms` 优先保送。
   - **复用 `08` 共享 `callback_client`**：同域名全部 `field_done`/`rule_done` 复用 Keep-Alive 连接。
   - **大载荷后台序列化**：估算 payload 体积超阈值（如包含 `middle_json` 的 `parsing stage_done`）时，在 `await asyncio.to_thread(lambda p: json.dumps(p, ensure_ascii=False).encode("utf-8"), payload)` 完成编码后以 `content=raw_bytes, headers={"Content-Type": "application/json"}` 发送，不冻结主事件循环。
   - **per-host 并发限流与短熔断器**：
     - 同一 `netloc` 通过 `Semaphore(max_concurrency_per_host)` 控制最大并发推送；
     - 若某目标连续网络超时/5xx 达 `circuit_fail_threshold` 次，打开短熔断（`15s`）：期间非终态事件快速跳过或短暂等待后记告警（**终态事件仍穿透熔断尝试 1 次**），熔断半开恢复后自动回归正常发送。
   - **分级日志与终态重试**：`resp.status_code >= 400` 升级为 `logger.warning`；终态事件失败按 `08` 的 `compute_retry_delay` 有限重试 `terminal_retry_count` 次。
   - **`lifespan` 优雅排空**：停机时停止接受新事件并 `drain(timeout=5.0)` 尽量刷空内存队列。

2. **`service/pipeline_service.py`、`service/extraction_service.py`、`service/analysis_service.py`、`blue_print/analysis_router.py`**
   - 保持现有全部 `payload` 字典字段完全不变（`full` 模式下每个 `field_done`/`rule_done` 原封不动传入 `enqueue_callback`）。

### 3.4 兼容性与防踩坑注意事项
- 因为采用**纯内存队列**，须在文档与运维说明中明确：极端 `SIGKILL`/断电时内存中尚未发出的回调会丢失（可通过 `09` 优雅停机排空与调用方轮询状态接口兜底）。
- 确保 `callback_mode=full` 与 `callback_mode=simple` 的对外载荷 schema 与事件序列 100% 保持不变。
- 若存在 `tests/test_callback_server.py` / `tests/test_callback_mode.py` 测试，需在测试收尾处调用 `await flush_callback_queue()` 再做断言。

## 四、测试计划与验收标准

1. **黑洞接收端非阻塞测试**：回调地址指向延迟 2.5s 超时的本地 mock 服务，执行 50 个字段文档处理，断言管线释放 `global_pipeline` 槽位耗时**不因回调增加超过 1s**。
2. **`full` 字段明细不裁剪与正常态保序测试**：队列未满且未触发熔断时，验证所有 50 个 `field_done` 与全部 `stage_done` 的字段键、值、`reason`、`source_refs`、`source_pages` 均 100% 完整且按入队顺序到达；模拟队列打满时验证非终态事件触发 `WARNING` 与丢弃计数递增、终态事件优先保送且主管线不挂死。
3. **大载荷主循环非阻塞测试**：入队 30 MB `parsing stage_done`，并发跑 10ms 定时器探针，断言探针延迟 `<20ms`。
4. **熔断与终态重试测试**：接收端连续 5 次返回 503 后触发熔断；终态 `complete` 仍执行有限退避重试并于服务恢复后送达。
5. **单测回归**：`tests/test_callback_mode.py`、`tests/test_callback_server.py`、`tests/test_analysis_run_callback.py` 全部通过。
