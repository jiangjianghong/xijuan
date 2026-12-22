# 25 · MinerU 异步提交轮询解耦与 parsing 副状态兼容（对应评估编号 #12）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `25 / 57`（第 3 波：上传入口与 MinerU 异步解析全链路改造） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#12` |
| 严重级别 | `P1` |
| 来源 | `db87fb6 变化 / 延续 P1-2` |
| 最终采纳方案 | **方案 B（下游零破坏兼容 + 两阶段演进版）**：异步模式先拆分为「提交落库 → 释放 `global_pipeline` → 后台轻量轮询 → 就绪重新入队推进下游」；**默认不扩大远端并发（`max_remote_inflight` 默认继承现有 `mineru.queue_width`）**；**对外 `files.progress` 保持 `"parsing"` 不动，新增可选透出副字段 `parsing_substage`** |
| 前置依赖 | `13`、`14`、`20`、`23`、`24` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `service/pipeline_gate.py:36-79`：`pipeline_slot` 全程持有 `global_pipeline=4`。
- `service/parse_service.py:213-241`：`is_mineru_async` 分支仍用 `async with limiter.context(...)` 包裹整个 `parse_pdf` 的 `probe → submit → poll → sleep → fetch_result`。
- `blue_print/file_router.py:570, 610, 824, 1078, 1099, 1122`：全 6 个入口在等待 MinerU 异步完成期间均持续占死 `global_pipeline` 槽位。

## 二、根因、触发条件与实证影响

1. **假异步、真阻塞**：`db87fb6` 虽改为短轮询，但等待远端 MinerU 渲染/OCR 的数分钟至数小时内，`global_pipeline(4)` 和 `mineru_parse(1)` 双重信号量均不释放。
2. **跨解析器饥饿（HOL 阻塞）**：4 个慢 MinerU 任务同时到达时，1 个在远端执行、3 个占死其余管线名额干等 `mineru_parse`，即使 `pymupdf_parse(4)` 全空、下游 LLM 池全空，所有快文件与 `retry/analyzing` 都无法启动。
3. **实证依据**：**已复现 `E06`（sync）与 `N03`（async）**（`N03` 设 `global_pipeline=2, queue_width=1`，两个异步 MinerU 进入轮询后 `fast_started_while_mineru_polling = false`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束（按用户确认）
- **严禁在解耦时默认扩大远端并发**：`max_remote_inflight` 设为可选字段且**默认 `None`（严格继承当前 `mineru.queue_width`，默认 `1`）**，仅由运维在确认远端 MinerU GPU/队列承载能力后显式调大，防止解耦瞬间把远端打爆。
- **两阶段落地（先拆资源等待与管线槽位，不强绑重型持久调度器）**：
  - **阶段 1（优先落地）**：先在 `service/parse_service.py` 拆分「提交 / 远端等待 / 拉取推进」并释放 `global_pipeline` 槽位，配合轻量**进程内后台轮询器**（读取 `files` 表 `parsing_substage='remote_polling'` 与 `13` 阶段 1 租约字段），立刻解决 `E06`/`N03` 队头阻塞；
  - **阶段 2（演进增强）**：待 `13` 阶段 2 的 `job_run` 持久任务表上线后，再升级为跨实例持久轮询调度器。
- **对外兼容性铁律**：
  - `files.progress` **保持 `"parsing"` 不变**（失败态仍为 `"parsing_failed"`），不修改任何既有枚举值、既有字段语义或既有接口路径；
  - 前端 `ui/js/utils.js`、`statistics.js` 与全部老下游轮询方**零改动即可无缝兼容**；
  - **新增可选字段 `parsing_substage`**（在 `files`、`job_run` 以及 `/file/{id}/status`、`/file/processing`、`/file/{id}/detail` 响应中作为**新增字段**透出），取值为：
    - `"submitting"`：正在占用短 `mineru_submit` 槽位上传 PDF 至 MinerU；
    - `"remote_polling"`：已取得并落库 `mineru_task_id`，**已释放 `global_pipeline` 槽位**，等待后台统一轻量轮询器检出完成；
    - `"fetching"`：远端已完成，正在重新占用 `global_pipeline` 槽位拉取结果落库并推进 `tableing → complete`；
    - `null`：非 MinerU 异步解析或已进入后续阶段。

### 3.2 数据模型 / 配置变更
- 复用 `13` 已添加的 `files.parsing_substage` 与 `job_run.parsing_substage`、`job_run.status='remote_polling'`。
- `model/schemas.py` 在 `FileStatusResponse`、`FileProcessingItem`、`FileDetailResponse` 新增可选字段：`parsing_substage: Optional[str] = None`。
- `utils/config.py` `MineruConfig` 新增可选字段（支持热配置）：
  - `max_remote_inflight: Optional[int] = Field(None, ge=1)`（同时挂在远端 MinerU 活跃解析的任务上限；**默认 `None` 表示严格继承现有 `mineru.queue_width`（默认 `1`）**，不擅自放大远端并发！仅在运维确认远端容量后手工调大）
  - `submit_concurrency: int = Field(1, ge=1)`（同时向 MinerU 上传 PDF 的短槽位上限；默认与 `queue_width` 对齐，可按带宽独立微调）
  - `coordinator_poll_seconds: float = Field(3.0, ge=1.0, le=30.0)`（后台统一批量轮询器扫描周期）

### 3.3 分文件改造清单与核心实现逻辑

1. **新增后台轻量轮询调度器 `service/mineru_poller.py`（`lifespan` 常驻启动，分两阶段）**
   - **阶段 1（轻量进程内轮询器）**：周期（`coordinator_poll_seconds`）按 `files` 表 `progress='parsing' AND parsing_substage='remote_polling'` 与 `13` 阶段 1 租约字段扫描待查任务（不强依赖 `job_run` 表）；
   - **阶段 2（持久调度器）**：待 `13` 阶段 2 上线 `job_run` 后，切换为如下 SQL 扫描跨实例任务：
     ```sql
     SELECT run_id, file_id, run_version, mineru_task_id, mineru_task_fingerprint, updated_at
     FROM job_run
     WHERE status = 'remote_polling' AND parsing_substage = 'remote_polling'
       AND (lease_expires_at IS NULL OR lease_expires_at < NOW())
     ORDER BY updated_at ASC LIMIT 50
     ```
   - 抢到短租约后，使用共享 `model_client`（`08`）按任务并发上限（如 `Semaphore(8)`）轻量调用 `GET /tasks/{id}`（含 `21`/`22` 的白名单与退避容错）：
     - 仍在运行：刷新租约心跳并释放短租约，等待下一轮；
     - 已失败/未知终态超过 3 次：按 `23` 原子标 `parsing_failed` 与清 ID；
     - 已完成（`_COMPLETED_STATES`）：推进为 `parsing_substage='fetching'`，投递给下游推进器（抢 `global_pipeline` 槽位 → `24` 流式拉取结果 → 写 `file_content` → 推进 `tableing → complete`）。

2. **`service/parse_service.py`（异步提交早释放）**
   - 当 `is_mineru_async` 为真时：
     - 仅在 `mineru_submit` 短槽位内执行 `probe`（若有匹配指纹的 `mineru_task_id`）或 `POST /tasks` 上传；
     - 落库 `mineru_task_id` + `mineru_task_fingerprint` + `files.progress='parsing', files.parsing_substage='remote_polling'` + `job_run.status='remote_polling', lease_expires_at=NULL`；
     - **立刻返回特殊信号 `DeferredRemoteParsing(run_id, task_id)`，释放 `global_pipeline` 槽位！**
   - 仅当 `sync` 模式或 `pymupdf` 快速解析时维持原有内联推进流程。

3. **兼容 `mode=sync` / `mode=stream` 调用方**
   - 在 `file_router.py` 中，若提交得到 `DeferredRemoteParsing`，**先释放 `global_pipeline` 槽位**，然后轻量循环监听 DB 中该 `run_id` 的状态变化（每 1–2s 查一次短投影，不占任何管线令牌），遇到 `parsing_progress` 照常发 SSE、到达终态后返回最终响应或推送 `complete`/`error`。

4. **兼容 `retry/parsing` 与取消**
   - 若文件正处于 `remote_polling` 态，支持正常拒绝并发重试（409），或在用户明确取消/强制删除时调用 `23` 的 `cancel_remote_task` 并将 `job_run` 标记 `cancelled`。

### 3.4 兼容性与防踩坑注意事项
- **绝不把 `remote_polling` 写入 `files.progress`！** `files.progress` 永远只取既有枚举 `"parsing"`。
- `mineru_poller` 仅在启用 `request_mode=async` 且存在 `remote_polling` 行时发请求，零任务时仅做 1 条极轻量的索引查询（`ix_job_run_poll`）。
- 为多实例兼容：轮询器抢单必须走 `13` 的原子 `lease` 抢占，防止两个实例同时拉取同一已完成任务的结果。
- `sync`/`stream` 兼容等待期间不持 `global_pipeline`，也不持 DB 连接（每次查完立刻释放）。

## 四、测试计划与验收标准

1. **回归 `N03` 解除队头阻塞测试（本地 `127.0.0.1` MySQL）**：
   - 默认不放大并发测试：不显式设置 `max_remote_inflight` 时，验证远端活跃任务数严格不超过现有 `mineru.queue_width`（默认 `1`）；
   - 显式设 `global_pipeline=2, submit_concurrency=2, max_remote_inflight=4`，提交 4 个处于慢远端解析的异步 MinerU 任务；
   - 断言：4 个文件落盘 `mineru_task_id` 后，`global_pipeline.active == 0`、`files.progress == "parsing"`、`files.parsing_substage == "remote_polling"`；此时提交的 PyMuPDF 快速任务与 `retry/analyzing` **立刻启动并完成**！
2. **老下游兼容性验证**：
   - 断言 `/file/{id}/status` 仍返回 `progress="parsing"`，原有字段名与类型全部未变，仅多出可选字段 `parsing_substage`。
3. **多实例防重复拉取测试**：
   - 启动两个 `mineru_poller` 实例同时扫描同一已完成的 `remote_polling` 任务，断言仅 1 个实例抢到 `fetching` 租约并完成下游推进。
4. **流式/同步等待不占槽测试**：`mode=stream` 提交异步 MinerU 后等待期间，断言 `global_pipeline.active == 0` 且 SSE 仍正常收到 `parsing_progress` 与最终 `complete`。
5. **量化验收红线**：异步等待期 `global_pipeline` 占用为 `0`；原有字段 100% 兼容。
