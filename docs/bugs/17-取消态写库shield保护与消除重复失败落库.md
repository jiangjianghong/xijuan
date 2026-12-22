# 17 · 取消态写库 shield 保护与消除重复失败落库（对应评估编号 #08）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `17 / 57`（第 2 波：核心索引、状态机与多实例数据一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#08` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：`anyio.CancelScope(shield=True)` + 短总超时（3s）保护取消态落库 + 消除阶段与编排层双重失败写库 |
| 前置依赖 | `15-管线完成态唯一提交与防通知取消降级.md`、`16-流式管线生成器aclosing清理与ContextVar修复.md` |
| 后续受影响任务 | `18` |

## 一、问题描述与精确代码定位

- `service/stage_status.py:66-123`：`mark_file_failed_with_retry()` 在取消态直接 `await session.rollback()` / `execute()` / `commit()` / `sleep()`，仅捕获 `Exception`，无 `shield`、无短总超时。
- `service/invocation_log_service.py:60-67, 96-107`：`track_analysis_call` 与 `track_file_call` 在取消/退出时无 `shield`，仅捕 `Exception`。
- 各阶段失败路径（如 `service/parse_service.py:270`）先调 `mark_file_failed`，异常上抛到 `pipeline_service` 后又再调一次 `mark_file_failed_with_retry`。

## 二、根因、触发条件与实证影响

1. **anyio level-triggered CancelScope 击穿落库**：Starlette `StreamingResponse` 内部使用 anyio 取消作用域。进入 `except CancelledError` 后，作用域依然处于“已取消”状态，此时任何未 shield 的 `await`（包括 `rollback`/`execute`/`commit`/`sleep`）都会立即再次抛出 `CancelledError`，导致 `files.progress` 永久停留在 `*ing`、`invocation_log` 永久停留在 `running`。
2. **重复写库与 47 秒重试风暴**：单次阶段失败写库两次；且数据库抖动时 `mark_file_failed_with_retry` 执行退避 `1+2+4=7s` 加上最多 4 次 `pool_timeout=10s`，最坏阻塞 **47 秒**，反而进一步拖垮连接池。
3. **实证依据**：静态源码核实（并配合 `01` 中 `get_db()` 改为 `except BaseException`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 取消态写库必须满足：**被 shield 保护免受二次取消打断**，同时**严格限制总耗时不超过 3 秒**（超时立刻放弃并记告警，依赖 `13` 的租约过期兜底）。
- 每次阶段失败只落库 **1 次**。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/stage_status.py`**
   - 新增辅助函数 `mark_file_failed_shielded(file_id, failed_stage, error, run_version=None, timeout=3.0, **extra)`：
     ```python
     with anyio.CancelScope(shield=True):
         try:
             await asyncio.wait_for(
                 _mark_file_failed_once_with_new_session(...),
                 timeout=timeout,
             )
         except (TimeoutError, Exception) as exc:
             logger.warning(
                 "取消/失败态落库未完成（交由租约巡检兜底）: file_id={}, stage={}, error={}",
                 file_id, failed_stage, exc,
             )
     ```
   - `mark_file_failed_with_retry` 缩短取消态路径的重试次数/总超时（取消态仅尝试 1 次短超时，非取消态常规瞬断最多退避 `0.5s + 1.0s` 且总预算 `<= 5s`）；均受 `WHERE progress != 'complete' AND run_version = :ver` 守卫（联动 `14`/`15`）。
   - 对非 `BaseException` 取消的常规失败，若异常已携带 `_xijuan_failure_marked = True` 标记则跳过重复写库（仅在日志中记录）。

2. **各阶段服务（`parse_service.py` 等）**
   - 推荐由 `pipeline_service` 统一写失败状态（阶段内部仅做资源清理，如 `mineru_task_id` 终态清理透传异常字段）；若保留阶段内写失败，则写成功后给抛出的异常挂 `exc._xijuan_failure_marked = True`（或用自定义包装状态），避免上层重复写库。

3. **`service/invocation_log_service.py:60-67, 96-107`**
   - `finally` / 取消分支收尾 `finalize_file_log` 与 `safe_update_log` 同样包裹 `with anyio.CancelScope(shield=True):` + `asyncio.wait_for(..., timeout=3.0)`。
   - **安全注意**：`track_file_call` 内不要在取消时对外部共享 `session` 执行可能触发阻塞的回滚，收尾日志一律使用独立短会话。

### 3.4 兼容性与防踩坑注意事项
- `anyio.CancelScope(shield=True)` 只保护内部 await 不被外层 anyio 作用域中断；如果外层是纯 `asyncio.Task.cancel()`，仍需配合 `asyncio.shield`（可封装统一上下文/helper `shield_async(coro, timeout=3.0)`：同时用 `anyio.CancelScope(shield=True)` 与 `asyncio.shield` 并做好 task 异常回收防 warning）。
- 切勿在 shield 块内做长退避 `sleep` 或调用外部 HTTP 回调（回调由 `35` 异步队列负责）。

## 四、测试计划与验收标准

1. **anyio `CancelScope` 取消落库测试（本地 `127.0.0.1` MySQL）**：
   - 在 `with anyio.CancelScope() as scope:` 内模拟 `scope.cancel()` 并触发 `mark_file_failed_shielded` 和 `track_file_call` 收尾；
   - 断言数据库状态成功更新为 `*_failed`、调用日志成功退出 `running`。
2. **DB 卡顿超时保护测试**：
   - mock 失败落库内部 `await asyncio.sleep(10)`，断言 `mark_file_failed_shielded(..., timeout=0.3)` 在 `~0.3s` 内返回，不阻塞停机与取消链路。
3. **单次写库验证**：
   - 注入解析阶段异常，断言对 `files` 表的失败 `UPDATE` 执行次数为 **`1`**（而非 2 次）。
4. **量化验收红线**：取消态下写库成功率 100%（DB 可用时）；DB 不可用时最坏耗时 `<= 3s`。
