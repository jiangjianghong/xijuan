# 14 · 同文件并发互斥 CAS 与执行版本隔离（对应评估编号 #02）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `14 / 57`（第 2 波：核心索引、状态机与多实例数据一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#02` |
| 严重级别 | `P0` |
| 来源 | `延续 3dbf0bf` |
| 最终采纳方案 | 方案 B：受理短事务 `FOR UPDATE` + `run_version` CAS（冲突 409）+ 冻结每版快照 + 前置校验先于删下游合并单事务 + 全阶段 `run_version` 条件写 |
| 前置依赖 | `13-持久任务表租约恢复与多版本状态机底座.md` |
| 后续受影响任务 | `15`、`23`、`25`、`40`、`45` |

## 一、问题描述与精确代码定位

- `blue_print/file_router.py:922-950, 953-1057, 1116-1158`：`delete_file` 与 `retry_file` 无状态校验、无 `FOR UPDATE`、排队前即覆写 `parser` 与 `config_snapshot`。
- `service/pipeline_service.py:837-897, 928, 977, 1022, 1093`（`run_from_stage_stream`）与 `:1337-1399, 1429, 1461, 1502, 1559`（`run_from_stage`）：先 `DELETE` 下游表并提交，再在第二事务重置时间戳，最后才校验 PDF/正文/分块存在。
- `service/extraction_service.py:4001` & `service/analysis_service.py:663`：延迟至阶段开始才读 `files.config_snapshot`。
- `model/tables.py:257-301, 444-485`：子表无外键，删除在途文件后管线继续写回永久孤儿数据。

## 二、根因、触发条件与实证影响

1. **并行重试互污快照**：两次重试分别提交规则版本 1 和 2，因无互斥锁且提前覆写 `files.config_snapshot`，两个并发执行器都读到版本 2。
2. **先删后验毁数据**：`retry/parsing` 排队期间若 PDF 被删，拿到槽位后会先删光全部历史成果再抛 `FileNotFoundError`；两事务重置窗口内崩溃会留下结果全空的 `complete` 文件。
3. **删后回写永久孤儿**：删除在途文件后无共享执行权，在途管线继续写子表与 Milvus；`files` 行已不存在导致清理任务永远扫不到这些孤儿数据。
4. **实证依据**：**已复现 `E02`**（并发峰值 `2`，两执行器均观察到版本 `[2, 2]`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 同一 `file_id` 在任意时刻**至多只有一个生效的 `active_run_id` / `run_version`**；并发冲突操作统一返回 **HTTP 409 Conflict**（支持可选请求头 `Idempotency-Key` 幂等返回已有任务）。
- 所有阶段写库与失败补写均核对 `run_version`，旧执行器发现版本过期立刻停止并放弃写回。

### 3.2 数据模型 / 配置变更
- 复用 `13` 新增的 `files.run_version`、`files.active_run_id`、`job_run.run_id`、`job_run.config_snapshot`。
- 为 `extraction_result` / `analysis_result`（配合 `40`）新增可选列 `run_version BIGINT NOT NULL DEFAULT 0`；为 `job_run` 增加可选唯一索引 `uk_job_run_idem (idempotency_key)`（若传递 `Idempotency-Key`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **受理层原子抢占（`blue_print/file_router.py:retry_file` & `delete_file`）**
   - `retry_file` 短事务内 `SELECT ... FROM files WHERE file_id=:id FOR UPDATE`：
     - 若传入 `Idempotency-Key` 且已存在同键 `job_run`，直接返回已有任务信息；
     - 若 `active_run_id IS NOT NULL` 且对应 `job_run` 租约未过期（`status IN ('queued','running','remote_polling')`），立即返回 **HTTP 409**（附带当前 `active_run_id` 与阶段）；
     - **先做前置校验**（`parsing` 确认 PDF 存在或有可续接 `mineru_task_id`；`tableing`/`chunking` 确认 `file_content` 存在；`embedding` 确认 `file_chunk` 存在），失败直接 400 且不改任何数据；
     - 校验通过后：`run_version += 1` → 新建 `job_run`（**冻结本次独立 `config_snapshot` 与 `parser`**）→ 更新 `files.active_run_id = run_id, files.run_version = new_ver, files.progress = 'queued'`（**不覆写旧 `files.config_snapshot`**，待执行成功切换或阶段推进时按版本读取 `job_run.config_snapshot`）。
   - `delete_file`：在 `FOR UPDATE` 内若检测到活跃未过期 `active_run_id`，先取消本进程内对应 `active_tasks[file_id]` 或返回 **HTTP 409**（默认拒绝删除正在执行的文件，除非传 `force=true` 取消并递增 `run_version` 作废旧执行器）。

2. **单事务清理 + 重置时间戳 + 切换状态（`service/pipeline_service.py`）**
   - 删除 `run_from_stage*` 先删数据、第二事务重置时间戳、第三事务改状态的分裂写法；
   - 在**执行器领取租约后、进入目标阶段前**执行单事务原子校验与准备：
     1. 核对 `files.run_version == job_run.run_version`；
     2. 再次校验前置数据非空；
     3. 同一事务内：按固定顺序清理目标阶段及下游 DB 表 + 重置对应 `start_*`/`end_*` 时间戳为 `NULL` + 设置 `files.progress = target_stage` + `error = NULL`；
     4. 提交后再将 Milvus 清理任务异步执行（仅在需要清理的阶段）。

3. **全阶段执行版本守卫（Fence Check）**
   - `extraction_service` / `analysis_service` 一律读取 `job_run.config_snapshot`（而非易被污染的 `files.config_snapshot`）。
   - 公共辅助函数 `assert_run_active(session, file_id, run_version)`：所有阶段 `UPDATE files ... WHERE file_id=:id AND run_version=:ver`；若 `rowcount == 0` 立即抛出 `StaleRunError`（编排层静默丢弃并退出，不把文件标为失败！）。
   - `save_file_content`/`save_tables`/`save_chunks` 落库前在同一事务校验 `files.run_version == run_version`（同时彻底杜绝删除在途文件后写入永久孤儿数据）。

4. **兼容 `source=file, persist=true` 的独立分析**
   - 独立分析持久化结果时必须核对当前文件处于非在途状态且 `run_version` 未变化（详见 `44`）。

### 3.4 兼容性与防踩坑注意事项
- `files.config_snapshot` 保留为「最近一次生效版本的快照」，兼容现有 `/file/{id}/detail`、`extraction`/`analysis` 查询接口；执行器内部读 `job_run.config_snapshot`。
- 进程内 `active_tasks: dict[str, asyncio.Task]` 仅用于本机快速取消，跨实例正确性 100% 由数据库 `run_version` 与 `lease` 保障。

## 四、测试计划与验收标准

1. **回归 `E02` 并发重试测试（本地 `127.0.0.1` MySQL）**：
   - 同时发起 2 次异步重试分别带规则版本 1 和 2，断言 1 次受理成功（200/202）、1 次返回 **409**，执行器仅启动 1 次且读取到的正是获胜请求提交的版本。
2. **先验后删保护测试**：
   - 对 `complete` 文件发起 `retry/parsing` 但预先移除磁盘 PDF（且无 `mineru_task_id`），断言返回错误且原 `file_content`/`file_table`/`file_chunk`/`extraction_result`/`analysis_result` **行数全部完好**。
3. **过期版本栅栏测试**：
   - 手动在 DB 递增 `files.run_version` 模拟新任务接管后，让旧执行器尝试写结果与失败状态，断言旧执行器抛出 `StaleRunError`、零覆盖新结果且不篡改 `files.progress`。
4. **删除在途文件防孤儿测试**：`force=true` 删除后断言无新的子表记录被旧执行器写回。
5. **量化验收红线**：同文件并发 10 路重试最多 1 路成功其余 409；零跨版本配置污染；零孤儿子表行。
