# 44 · 独立分析热配置限额与 Worker 池及任务状态一致性（对应评估编号 #41）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `44 / 57`（第 5 波：抽取、分析、VL、文本计算与独立分析引擎） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#41` |
| 严重级别 | `P1` |
| 来源 | `延续 E09/E20/E21 + 深化` |
| 最终采纳方案 | 方案 A + **可热配置参数**：`analysis` 组新增 `max_batch_items`、`max_batch_total_rules`、`stream_queue_maxsize` + 固定 worker 池公平轮转 + `source=file` 校验完成态 + 先写 `analysis_task` 再完成日志 + `stream` 有界队列 |
| 前置依赖 | `05-设置路由异步化写盘与Windows原子替换重试.md`、`35-回调纯内存异步保序队列与full全明细无损提速.md`、`40-抽取与分析原子Upsert落库隔离与as_completed流式推进.md` |
| 后续受影响任务 | `45`、`46` |

## 一、问题描述与精确代码定位

- `model/schemas.py:957`：`AnalysisRunRequest.items` 仅 `min_length=1` 无上界。
- `service/analysis_run_service.py:570-608`：一次性创建全部 `items × rules` 个 `asyncio.Task` 挂在限流器上（`E09`）。
- `service/analysis_run_service.py:326-364, 370-412, 490-511`：`source=file, persist=true` 不校验 `File.progress` 是否完成，读半成品字段并无锁 `SELECT+INSERT` 覆写 `analysis_result`。
- `blue_print/analysis_router.py:524-568`：async 模式终态先完成 `invocation_log` 再写 `analysis_task.result`（双份巨型 JSON 易撞 `max_allowed_packet`），写失败被吞造成四方状态分叉（`E21`）；规则回调并发无上限。
- `blue_print/analysis_router.py:584`：`stream` 模式 `asyncio.Queue()` 无 `maxsize`。
- `blue_print/analysis_router.py:652`：仅有单条 `GET /analysis/tasks/{task_id}`，缺分页列表接口。

## 二、根因、触发条件与实证影响

1. **协程风暴与惊群（`E09`）**：500 items × 50 rules 一次创建 25,000 个 Task 撑爆内存与调度开销。
2. **四方状态分叉（`E21`）**：`analysis_task.result` 因过大写库失败时，`invocation_log` 已标完成、`analysis_result` 已落库、回调已推 `task_failed`、而 `analysis_task` 仍停留在 `analyzing`！
3. **半成品脏写**：对 `extracting` 中文件调 `source=file, persist=true` 直接拿残缺字段算结论并覆写结果表。
4. **慢流 OOM**：无界 `asyncio.Queue()` 在慢 SSE 客户端下无限积压含完整 `source_refs` 的事件。
5. **实证依据**：已复现 `E09`（500 规则，4 执行 / 496 等待）、`E20`（共享 `global_analysis` 生效）、`E21`（库仍 `analyzing`、回调 `task_failed`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束（按用户确认）
- **相关批量限额全部挂进 `analysis` 组支持热配置**（`analysis` 已在 `settings_service.py` 的 `OPEN_GROUPS` 内，现读 `get_config().analysis` 即刻生效，无需重启）。
- 回调全走 `35` 的纯内存异步保序队列（保留 `full` 每条规则完整明细）。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `AnalysisConfig` 新增热配置字段（并同步加进 `ui/js/settings.js`）：
  ```python
  max_batch_items: int = Field(200, ge=1, le=5000)
  max_batch_total_rules: int = Field(2000, ge=1, le=50000)
  stream_queue_maxsize: int = Field(256, ge=16, le=4096)
  ```
- 接口层动态读取 `get_config().analysis` 校验 `len(items) <= max_batch_items` 且 `items × rules <= max_batch_total_rules`（超限返 **HTTP 422 / 400** 附清晰中文提示与当前上限值）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/analysis_run_service.py`**
   - **固定宽度 worker 池替代全量 `create_task`**：创建 `worker_count = min(total_tasks, independent_analysis_limit * 2)` 个常驻消费协程，从内存有界待执行列表按请求轮转拉取 `(item_idx, rule_idx)` 执行；不再一次建出 25,000 个 Task。
   - **`source=file` 完成态校验**：`load_file_snapshots` 同时读取 `File.progress` 与 `File.run_version`；默认拒绝 `progress != 'complete'` 的文件（返 item 级明确错误`"文件尚未完成提取，无法执行分析"`）；`persist_analysis_results` 复用 `40` 的原子 `ON DUPLICATE KEY UPDATE`（带 `run_version` 守卫）。

2. **`blue_print/analysis_router.py`**
   - **修正终态写入顺序（消灭 `E21`）**：先写 `analysis_task`（失败带 2 次短重试；若确因 `max_allowed_packet` 失败，降级写入精简状态摘要 + `result_truncated=true` 指引从 `analysis_result`/明细查询），**确认 `analysis_task` 落盘后再更新 `invocation_log` 完成并触发终态回调**；彻底保证「查询与回调同以已提交版本为准」。
   - **`stream` 模式**：改为 `asyncio.Queue(maxsize=cfg.stream_queue_maxsize)` 产生反压（客户端断开 `finally` 取消 `worker_task` 已有保护维持不变）。
   - **回调解耦**：`on_rule_done` 改走 `35` 的 `enqueue_callback`。
   - **新增分页任务列表接口** `GET /analysis/tasks`（`page>=1, page_size 1..100`，排除巨型 `result` 列仅投影摘要）。

### 3.4 兼容性与防踩坑注意事项
- 确认 `tests/test_analysis_run_service.py` / `tests/test_analysis_run_router.py` 中的测试批次均在默认 `200 / 2000` 之内；若需测试超限拒绝，用 `replace_config` 动态调小阈值即可。
- 记住 `analysis_task` 写入若成功而 `invocation_log` 写入失败，仅记告警日志，绝不反向覆盖 `analysis_task` 为失败！

## 四、测试计划与验收标准

1. **热配置动态限额测试**：热更 `analysis.max_batch_items=2`，发 3 item 请求断言立刻返回 422/400；调回 200 后立刻放行。
2. **回归 `E09` worker 池验证**：提交 25×20=500 条规则，断言同时存活的执行 `Task` 数不超过 worker 池上限且全部 500 条完成。
3. **回归 `E21` 终态一致性测试**：mock `set_task_state("complete", result=huge)` 首次撞包大小错，断言降级重试写入摘要后，`analysis_task` 与回调状态一致（不再出现库 `analyzing` / 回调 `task_failed` 分叉）。
4. **`source=file` 半成品保护测试**：对 `extracting` 中文件发 `source=file, persist=true`，断言返回明确 item 错误且不写脏 `analysis_result`。
5. **量化验收红线**：零无界协程创建、零 `E21` 四方状态分叉、三项限额 100% 热配置生效。
