# 40 · 抽取与分析原子 Upsert 落库隔离与 as_completed 流式推进（对应评估编号 #39）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `40 / 57`（第 5 波：抽取、分析、VL、文本计算与独立分析引擎） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#39` |
| 严重级别 | `P1` |
| 来源 | `延续 E14/E18 + 新发现` |
| 最终采纳方案 | 方案 A：MySQL `INSERT ... ON DUPLICATE KEY UPDATE`（带 `run_version` 条件守卫）+ 单字段异常隔离 + `reason` 安全截断 + `analysis_service` 改 `as_completed` 逐条产出；**测试直连本地 `configs/config.yaml` 中 `127.0.0.1` 的 MySQL 验证** |
| 前置依赖 | `14-同文件并发互斥CAS与执行版本隔离.md`、`39-抽取与分析计算前释放只读事务及快照按需加载.md` |
| 后续受影响任务 | `44` |

## 一、问题描述与精确代码定位

- `service/analysis_service.py:704-766`：无锁先 `SELECT` 再 `INSERT`；复合主键冲突后 `_persist_file_computation_safely` 构造失败空值二次写入，命中 `if existing:` **直接覆盖并发方已提交的成功结果**！
- `service/analysis_service.py:207-209, 826-857, 881-901`：用 `[await task for task in tasks]` 等待最慢规则算完才返回全组列表并开始写库/回调/SSE；逐条 `SELECT + INSERT + COMMIT`（N+1 事务）。
- `service/extraction_service.py:3871-3931`：`_persist_field_computation` 无锁先查后插且 **`commit()` 无 `try/except`**，单字段冲突或 `reason` 超 `Text`（65535 字节）直接穿透取消整组其余字段，**连坐整份文件 `extracting_failed`**！
- `model/tables.py:447-448, 454, 472-473`：`ExtractionResult.reason` 与 `AnalysisResult.reason` 均为 `Text`（64 KB）。

## 二、根因、触发条件与实证影响

1. **主键冲突后失败覆盖成功（`E14`）**：并发分析或独立分析 `persist=true` 撞 `(file_id, rule_id)` 主键时，异常处理把正确结果覆盖成空值失败记录。
2. **单字段落库失败击穿整文件**：抽取服务 `_persist_field_computation` 末尾 `commit()` 未捕获异常，1 个字段超 64 KB `reason` 或主键冲突导致整份文件 100 个字段全部作废。
3. **N+1 `SELECT` 与队头延迟（`E18`）**：20 条新规则执行 22 SELECT + 20 INSERT + 21 commit；且分析服务必须等最慢规则完成（如 180s 超时）才开始写库与推送首条结果。
4. **实证依据**：**已复现 `E14`**（`("ok", 2)` 被覆盖为 `("", 1)`）；**已复现 `E18`**（43 SQL / 21 提交）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 本项目生产与测试统一为 **MySQL**（无需为 SQLite 内存适配绕路编写劣质先查后插兼容路径），直接使用 `sqlalchemy.dialects.mysql.insert(...).on_duplicate_key_update(...)`。
- **绝对禁止**在 `IntegrityError` 兜底分支覆写已存在记录；**绝对禁止**单字段落库失败连坐取消同文件其余字段。
- 保留 `full` 模式下每条结果提交后立即推送 `field_done`/`rule_done` 回调的契约（已由 `35` 异步队列无损提速）。

### 3.2 数据模型 / 配置变更（纳入 `02` 迁移）
- 为 `extraction_result` 与 `analysis_result` 新增可选列：`run_version BIGINT NOT NULL DEFAULT 0`（配合 `14` 版本守卫，防旧执行器结果覆盖新版本结果）。
- 应用层截断 `reason` 至 UTF-8 安全上限 `60000` 字节（保留截断标记），兼容现有 `Text` 列，避免必须在线改大表 `MEDIUMTEXT`。

### 3.3 分文件改造清单与核心实现逻辑

1. **原子 Upsert 写法（MySQL `on_duplicate_key_update` + `run_version` 条件守卫）**
   ```python
   from sqlalchemy import func
   from sqlalchemy.dialects.mysql import insert as mysql_insert

   stmt = mysql_insert(ExtractionResult).values(**row_values)
   stmt = stmt.on_duplicate_key_update(
       field_version=func.IF(stmt.inserted.run_version >= ExtractionResult.run_version, stmt.inserted.field_version, ExtractionResult.field_version),
       extracted_value=func.IF(stmt.inserted.run_version >= ExtractionResult.run_version, stmt.inserted.extracted_value, ExtractionResult.extracted_value),
       reason=func.IF(stmt.inserted.run_version >= ExtractionResult.run_version, stmt.inserted.reason, ExtractionResult.reason),
       source_refs=func.IF(stmt.inserted.run_version >= ExtractionResult.run_version, stmt.inserted.source_refs, ExtractionResult.source_refs),
       model_pages=func.IF(stmt.inserted.run_version >= ExtractionResult.run_version, stmt.inserted.model_pages, ExtractionResult.model_pages),
       token_usage=func.IF(stmt.inserted.run_version >= ExtractionResult.run_version, stmt.inserted.token_usage, ExtractionResult.token_usage),
       run_version=func.GREATEST(ExtractionResult.run_version, stmt.inserted.run_version),
   )
   ```
   （`analysis_result` 同构处理！）——一条原子 SQL 同时消除先查后插 `SELECT`、消除 1062 主键冲突、防止旧 `run_version` 覆盖新结果！

2. **`service/extraction_service.py`（`_persist_field_computation`）**
   - `reason` 写入前执行 `truncate_utf8_bytes(reason, 60000)`；
   - 包裹单字段 `try...except Exception as exc:`：捕获失败后 `await rollback_if_broken(session)`，把该字段结果标记为 `success=False, value="", reason=format_exception(exc)` 返回并打错误日志，**继续处理其余字段，绝不连坐整文件失败**。

3. **`service/analysis_service.py`**
   - 删除 `_persist_file_computation_safely` 中「构造失败空值二次覆写」的危险逻辑；
   - `_compute_file_rules` 重构为基于 `asyncio.as_completed` 的异步生成器 `_iter_file_rules(...)`（对齐 `extraction_service._iter_field_group`，含 `except BaseException` 取消全部未完成 task 并等待退出），算完一条立刻短事务原子 Upsert 落库 + 推送 `rule_done` / SSE！

### 3.4 兼容性与防踩坑注意事项
- 若未来有独立单测使用内存 SQLite，应**明确标注本测试集针对本地 MySQL 运行**（`configs/config.yaml` 中 `127.0.0.1` 的 MySQL 实例），不退化回有竞态的 `SELECT -> INSERT`。
- 注意 MySQL 8.0.20+ 对 `VALUES(col)` 的弃用告警，SQLAlchemy 的 `stmt.inserted.col` 会自动生成兼容的 `AS new_values` 或 `VALUES()`（实测确认本地 MySQL 版本无语法错）。

## 四、测试计划与验收标准（直接连本地 `127.0.0.1` MySQL 执行）

1. **真实 MySQL 并发 Upsert & 回归 `E14` 测试**：
   - 使用 `configs/config.yaml` 中的本地 `127.0.0.1` MySQL 测试库，起 8 路并发协程同时对同一 `(file_id, rule_id)` 与 `(file_id, field_id)` 执行不同 `run_version`（1..8）的 Upsert；
   - 断言：零 `IntegrityError`、零 `1213 Deadlock`、最终落库结果严格为 `run_version == 8` 的成功值（绝不被低版本或失败空值覆盖）。
2. **单字段超限隔离测试**：
   - 构造 3 个字段，其中第 2 个字段 `reason` 为 120 KB 文本（并测试故意注入单条落库报错），断言第 1、3 个字段正常成功落库，整份文件不崩溃。
3. **N+1 `SELECT` 消除验证**：
   - 统计 20 条新规则落库的 SQL 类型计数，断言 `SELECT` 存在性查询降至 **`0` 次**。
4. **`as_completed` 流式首结果验证**：
   - 规则 A 耗时 50ms、规则 B 耗时 500ms，断言规则 A 在 `~50ms` 即落库并发出 `rule_done`（不等待规则 B）。
5. **量化验收红线**：本地 MySQL 真库零覆盖、零单字段连坐、零存在性 `SELECT` 查询。
