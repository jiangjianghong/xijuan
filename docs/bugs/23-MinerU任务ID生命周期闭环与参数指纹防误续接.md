# 23 · MinerU 任务 ID 生命周期闭环与参数指纹防误续接（对应评估编号 #15）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `23 / 57`（第 3 波：上传入口与 MinerU 异步解析全链路改造） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#15` |
| 严重级别 | `P1` |
| 来源 | `db87fb6 新增` |
| 最终采纳方案 | 方案 A：拿令牌后读取 + 独立短会话重试写 ID + `save_file_content` 成功后才清空 + `401/403` 不误清 + `completed→404` 回落重提 + 参数指纹防误续接 + 尽力取消远端任务 |
| 前置依赖 | `02-多实例启动锁与自动迁移版本快路径优化.md`、`14-同文件并发互斥CAS与执行版本隔离.md`、`21-MinerU异步任务未知状态收敛与提交下载超时约束.md` |
| 后续受影响任务 | `25` |

## 一、问题描述与精确代码定位

- `service/parse_service.py:128-149`：在抢到 `mineru_parse` **之前**读取 `existing_mineru_task_id`（排队期间可能过期）。
- `service/parse_service.py:205-211`：`_save_mineru_task_id()` 直接复用外层 `session`，无 `rollback_if_broken`、无重试、`String(128)` 超长会抛 `DataError`。
- `service/parse_service.py:245-251`：在 `build_page_mapping` 和 `save_file_content` **之前**就提前清除了 `mineru_task_id=None`。
- `service/parse_service.py:262-276`：`MineruTaskTerminalError` 分支单独 `UPDATE mineru_task_id=None`（失败被吞且未合并进 `mark_file_failed`）。
- `service/pipeline_service.py:837-847, 1337-1347`：`retry/parsing` 不清旧 `mineru_task_id`。
- `service/mineru_client.py:417-432, 509-514`：`probe` 报 `miss` 未清死 ID；`completed` 后拉取 `/result` 返 404 不自动重提；`401/403` 被归为 `MineruTaskTerminalError` 误清有效 ID。
- `service/pipeline_service.py:107, 132`：`_parse_file_with_stream_progress` 子 Task 共享父 `session`，二次取消可能与外层 `rollback` 并发访问同一 session。

## 二、根因、触发条件与实证影响

1. **落库失败浪费 GPU 重算**：`save_file_content` 若因瞬断或大包失败，因 `mineru_task_id` 已提前清空，重试必须重新提交远端解析。
2. **参数/地址变更误续接与跨文件串读**：修改 `max_parse_pages`、`backend` 或 `mineru.base_url` 后调用 `retry/parsing`，仍续接旧 `task_id` 返回旧参数结果（换服撞号甚至串读）。
3. **鉴权抖动误清有效 ID**：网关短暂返回 `401/403` 会清空正在远端正常执行的有效 `task_id`。
4. **取消/删除不通知远端**：本地取消释放令牌后远端 GPU 仍继续运行，容易引起远端并发溢出。
5. **实证依据**：静态逐行核实（`db87fb6` 新增逻辑）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 将 `mineru_task_id` 与**任务参数指纹**强绑定，确保「只有在目标服务与解析参数完全一致时才续接」。
- 所有 `mineru_task_id` 的写入与清空均受 `run_version` 守卫（联动 `14`）。

### 3.2 数据模型 / 配置变更（纳入 `02` 迁移并递增 `CURRENT_SCHEMA_VERSION`）
- `files` 表新增可空列：`mineru_task_fingerprint VARCHAR(64) NULL`。
- `job_run` 表（`13`）同步维护 `mineru_task_id` 与 `mineru_task_fingerprint`（指纹 = `sha256(f"{base_url.rstrip('/')}|{backend}|{max_parse_pages or 'all'}")`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/parse_service.py`**
   - 拿到解析槽位后再从 DB 重新读取 `(mineru_task_id, mineru_task_fingerprint)`；仅当 `existing_fingerprint == current_fingerprint` 且未显式传 `force_reparse=True` 时才作为 `resume_task_id` 传入。
   - `_save_mineru_task_id(task_id, fingerprint)` 改为使用**独立短会话** + `1/2/4s` 重试（带 `WHERE file_id=:id AND run_version=:ver`），校验 `1 <= len(task_id) <= 128`；彻底消除流式子任务与外层 `session` 的并发冲突。
   - **延后清空**：移除 `:248` 的提前清空，仅在 `save_file_content` 成功提交**之后**才原子置 `mineru_task_id=None, mineru_task_fingerprint=None`。
   - **原子终态清理**：`MineruTaskTerminalError` 不再单独发容易失败的 `UPDATE`，而是将 `mineru_task_id=None, mineru_task_fingerprint=None` 直接传给 `mark_file_failed(..., mineru_task_id=None, mineru_task_fingerprint=None)` 的 `**extra`。

2. **`service/mineru_client.py`**
   - 区分 `MineruAuthError`（`401`/`403`）与 `MineruTaskTerminalError`（`404`/任务 `failed`）：遇 `401/403` **抛出认证错误，不清 `mineru_task_id`**，`_probe_resume_task` 遇 `401/403` 也不当成 `"miss"`。
   - 当 `probe` 返回 `"completed"` 但紧接着 `_fetch_async_result` 返回 `404` 时，允许自动回落重提交 **1 次**（先清旧 ID 再重新 `POST /tasks`）。
   - `probe` 返回 `"miss"` 时回调 `on_task_cleared()` 先清旧死 ID，防重提失败时残留死 ID。
   - 新增尽力取消函数 `cancel_remote_task(base_url, task_id)`（如 `DELETE {base_url}/tasks/{id}`，超时 `2s`，失败/不支持 404/405 仅打 `DEBUG/WARNING`），在本地取消或删除文件时异步触发。

3. **`blue_print/file_router.py`**
   - `retry/parsing` 支持可选参数 `force_reparse: bool = Query(False)`；当存在有效且指纹匹配的 `mineru_task_id`（且非 `force_reparse`）时，允许即使本地原 PDF 已被清理也能尝试续接拉取结果。

### 3.4 兼容性与防踩坑注意事项
- 存量 `mineru_task_id IS NOT NULL` 但 `mineru_task_fingerprint IS NULL` 的旧记录，首次重试可做保守处理：允许当 `force_reparse=False` 时尝试探测 1 次（或统一视作不匹配重提，避免串读风险，推荐后者并记录日志）。
- 取消远端接口若目标 MinerU 版本未实现（返回 404/405），切勿向上抛错干扰本地取消流程。

## 四、测试计划与验收标准

1. **延后清空测试（本地 `127.0.0.1` MySQL）**：mock `save_file_content` 抛异常，断言数据库 `files.mineru_task_id` **仍保留**；修复落库后重试成功续接且未重新 `POST /tasks`。
2. **指纹防误续接测试**：改变 `backend` / `max_parse_pages` / `base_url` 后调用 `retry/parsing`，断言跳过旧 `task_id` 重新提交新任务。
3. **`401/403` 保护测试**：模拟轮询返回 HTTP 401/403，断言抛出 `MineruAuthError` 且 `mineru_task_id` 未被清空。
4. **`completed → 404` 自动回落测试**：模拟 `probe` 返回 `completed`、`/result` 返回 404，断言自动清空旧 ID 并重提交 1 次完成解析。
5. **量化验收红线**：零参数变更误续接、零 `401/403` 误清 ID、零子任务共享父 `session` 冲突。
