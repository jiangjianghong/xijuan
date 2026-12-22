# 21 · MinerU 异步任务未知状态收敛与提交下载超时约束（对应评估编号 #13）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `21 / 57`（第 3 波：上传入口与 MinerU 异步解析全链路改造） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#13` |
| 严重级别 | `P1` |
| 来源 | `db87fb6 新增` |
| 最终采纳方案 | 方案 A（定制）：**`mineru.parse_timeout` 保持不动（不缩小值、不加小上限）**；启用 `_ACTIVE_STATES` 白名单快速失败 + `_submit_async_task`/`_fetch_async_result` 受 `deadline` 约束 |
| 前置依赖 | `08-全局共享HTTP连接池与统一退避及联网搜索限流.md` |
| 后续受影响任务 | `22`、`23`、`24` |

## 一、问题描述与精确代码定位

- `service/mineru_client.py:24-34`：`_ACTIVE_STATES` 集合已定义（`pending`, `queued`, `processing`, `running`, `started`, `waiting`, `waiting-file`），但**全文件零引用（死代码）**。
- `service/mineru_client.py:360-377, 520-532`：仅判断 `_COMPLETED_STATES` 与 `_FAILED_STATES`，其余任意未知字符串或空串 `""` 均被视作仍在运行中继续轮询。
- `service/mineru_client.py:399, 424-429, 434-443, 552-557`：`_submit_async_task()` 与 `_fetch_async_result()` 未传入/截断 `remaining = deadline - time.monotonic()`。
- `configs/config.yaml`：`mineru.parse_timeout = 90000`（按用户业务确认：存在超大文件需要超长时间解析，**保持此配置值不变**）。

## 二、根因、触发条件与实证影响

1. **未知终态空转 25 小时**：当远端 MinerU 返回未收录终态（如 `"expired"`、`"timeout"`、`"aborted"`、`"rejected"`）或响应异常导致 `status` 为空串时，因为未启用 `_ACTIVE_STATES` 白名单，客户端会持续轮询 **45,000 次** 直至耗尽 `parse_timeout=90000s`（25 小时）。
2. **`submit` / `result` 突破总 `deadline`**：`_submit_async_task` 最坏 `3 × submit_timeout + 3s = 183s`，`_fetch_async_result` 最坏 `3 × result_timeout + 3s = 363s`，均不受总 `deadline` 约束；且 `httpx` 标量超时防不住慢速滴流响应。
3. **实证依据**：**已实证 `N02`**（远端返回 `{"task_id": "t1", "status": "expired"}` 时客户端一直轮询直至触发 `TimeoutError`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- **严格保留 `mineru.parse_timeout` 现有配置值（如 `90000`）与无小上限特性**，保障超大 PDF 的合法超长解析不被误杀！
- 仅收紧「**明确的未知/空状态**」与「**单次提交/拉取越过 `deadline`**」两类确定性失控路径。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `MineruConfig` **不**修改 `parse_timeout` 默认值，**不**添加 `le=14400` 之类的小上限。
- 若后续联调发现远端 MinerU 有新增合法进行中状态字符串，直接补充进 `_ACTIVE_STATES`（或可选开放配置字段 `extra_active_states: list[str] = []` 便于免发版扩展）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/mineru_client.py`**
   - **启用 `_ACTIVE_STATES` 白名单（轮询主循环）**：
     ```python
     unknown_state_count = 0
     MAX_UNKNOWN_STATES = 3
     ...
     if status in _COMPLETED_STATES:
         break
     if status in _FAILED_STATES:
         raise MineruTaskTerminalError(...)
     if status not in _ACTIVE_STATES:
         unknown_state_count += 1
         logger.warning(
             "MinerU 返回未知任务状态 ({}/{}): task_id={}, status={!r}",
             unknown_state_count, MAX_UNKNOWN_STATES, task_id, status,
         )
         if unknown_state_count >= MAX_UNKNOWN_STATES:
             raise MineruTaskTerminalError(
                 f"MinerU 任务连续返回未知状态 {unknown_state_count} 次 "
                 f"(task_id={task_id}, status={status!r})"
             )
         continue
     unknown_state_count = 0
     ```
   - **探测函数 `_probe_resume_task`**：同样复用 `_ACTIVE_STATES` 判断，遇未知状态返回 `"unknown"`（交由调用方打告警并按需重提或报错，不再盲目当成 `"active"`）。
   - **全链路受 `deadline` 约束**：
     - 整个 `_parse_pdf_async()` 包裹 `async with asyncio.timeout_at(deadline):`；
     - `_submit_async_task(..., deadline=deadline)` 与 `_fetch_async_result(..., deadline=deadline)` 在每次请求前计算 `remaining = deadline - time.monotonic()`，若 `<= 0` 立刻抛 `TimeoutError`；请求超时取 `min(float(stage_timeout), remaining)`，退避 sleep 取 `min(delay, remaining)`。

### 3.4 兼容性与防踩坑注意事项
- **上线前务必核对生产 MinerU 实际状态枚举**：避免遗漏合法进行中状态（如 `"in_progress"`、`"parsing"`、`"converting"`）而被误判为未知状态提前终止！连续 3 次阈值可吸收偶发一次异常报文，但合法状态必须全收录。
- 复用 `08` 的 `build_httpx_timeout`，不要使用标量超时。

## 四、测试计划与验收标准

1. **回归 `N02` 未知状态快速失败测试**：
   - 模拟远端连续返回 `status="expired"` 或 `status=""`，断言在 `3` 次轮询后立即抛出 `MineruTaskTerminalError`（不再空转到 `TimeoutError`）。
2. **合法状态偶发抖动容错测试**：
   - 模拟第 1 次返回 `""`、第 2 次返回 `"processing"`、第 3 次返回 `"completed"`，断言 `unknown_state_count` 被清零并正常完成。
3. **总 `deadline` 约束测试**：
   - 设 `timeout=0.3, submit_timeout=5, result_timeout=5`，模拟提交与拉取慢响应，断言整体耗时严格在 `~0.3s` 附近触发 `TimeoutError`。
4. **`parse_timeout=90000` 兼容性测试**：断言 `MineruConfig(parse_timeout=90000)` 正常通过校验且不告警。
5. **量化验收红线**：未知终态 `3` 次轮询内收敛；`parse_timeout` 大值完全可用；`test_mineru_client.py` 全部通过。
