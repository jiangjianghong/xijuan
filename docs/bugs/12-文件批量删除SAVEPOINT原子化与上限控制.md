# 12 · 文件批量删除 SAVEPOINT 原子化与上限控制（对应评估编号 #04）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `12 / 57`（第 2 波：核心索引、状态机与多实例数据一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#04` |
| 严重级别 | `P0` |
| 来源 | `延续 3dbf0bf` |
| 最终采纳方案 | 方案 A：逐项 SAVEPOINT（`db.begin_nested()`）+ 去重排序 + `max_length=200` + 事务失效熔断 + 合并单一后台清理任务 |
| 前置依赖 | `11-文档类型强制删除事务解耦与冗余索引清理.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `blue_print/file_router.py:487-536`：`batch_delete_files`（`DELETE /file/batch`）。
- `model/schemas.py:1143-1144`：`BatchDeleteRequest.file_ids: List[str]` 无长度上下界校验。

## 二、根因、触发条件与实证影响

1. **无 SAVEPOINT 致半删提交**：循环 `for file_id in request.file_ids:`（`:502`）在同一事务内逐个执行 1 次全列 `SELECT FileModel`（含大 JSON `config_snapshot`）+ 6 条独立 `DELETE`（`:512-517`）。局部异常被 `except Exception`（`:521-524`）吞掉并 append `failed_ids`，但**未回滚已删子表**，最终 `:526` `await db.commit()` 把残缺半删直接提交。
2. **会话失效致整批失真 500**：若遇 MySQL 1205/1213/断连导致 SQLAlchemy session 进入 `DEACTIVE`，后续迭代全抛 `PendingRollbackError` 进 `failed_ids`，最终 `:526` `commit()` 抛 500，此前已计入 `deleted_count` 的文件全被隐式回滚。
3. **无去重排序与无上限**：数千个 `file_ids` 长时间持锁，逆序批删触发 AB-BA 死锁（1213），且 `BackgroundTasks` 串行挂入 N 个独立外部清理任务。
4. **实证依据**：**已复现 `E15`**（第 1 张子表删除后、第 2 张前注入异常，接口返回 `{"deleted_count": 0, "failed_ids": ["partial"]}`，但 `file_content` 已被提交删除为 0 行，文件仍为 `complete`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持响应格式 `BatchDeleteResponse(deleted_count, failed_ids)` 与**逐项成功语义**完全向后兼容。
- 必须确保单个文件要么 6 张表 + `files` 行全部删除、要么丝毫不动（严禁半删）。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `model/schemas.py:1143-1144`：
  ```python
  class BatchDeleteRequest(BaseModel):
      file_ids: List[str] = Field(..., min_length=1, max_length=200)
  ```
  元素校验 `^[a-zA-Z0-9_-]{1,64}$`（与 `46` 对齐）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`blue_print/file_router.py:487-536`（`batch_delete_files`）**
   - 入口去重排序：`target_ids = sorted(set(request.file_ids))`。
   - 逐项使用 SAVEPOINT：
     ```python
     deleted_ids: list[str] = []
     failed_ids: list[str] = []
     for file_id in target_ids:
         try:
             async with db.begin_nested():
                 exists = (
                     await db.execute(
                         select(FileModel.file_id).where(FileModel.file_id == file_id).with_for_update()
                     )
                 ).scalar_one_or_none()
                 if not exists:
                     failed_ids.append(file_id)
                     continue
                 # 与 14 联动：若文件处于在途执行态且未先取消，则拒绝删除记入 failed_ids
                 await _delete_file_rows(db, file_id)
             deleted_ids.append(file_id)
         except Exception as exc:
             logger.warning("批量删除单个文件失败: file_id={}, error={}", file_id, exc)
             failed_ids.append(file_id)
             if not db.is_active:
                 # 会话已失效：立即回滚并中止剩余循环，避免假成功计数与 PendingRollbackError 风暴
                 await rollback_if_broken(db)
                 deleted_ids.clear()
                 failed_ids = list(target_ids)
                 break
     if deleted_ids:
         await db.commit()
         background_tasks.add_task(_cleanup_deleted_files_batch, deleted_ids)
     ```
   - 抽取共享 `_delete_file_rows(db, file_id)` 按固定顺序删 6 表（`analysis_result` → `extraction_result` → `file_chunk` → `file_table` → `file_content` → `files`），且不查 `config_snapshot`。
   - **更强隔离备选（实现简单、无会话连坐）**：把循环体内改为每个 `file_id` 开独立短事务 `async with get_session_factory()() as s:`，这样即使 `f2` 触发断连/1213，`f1` 已提交的删除和 `deleted_ids` 依然绝对真实一致！推荐直接采用独立短事务版（与 SAVEPOINT 同样满足逐项语义，且彻底规避整批回滚失真）。

### 3.4 兼容性与防踩坑注意事项
- 采用独立短事务版时，批删入口路由可移除 `Depends(get_db)` 减少连接占用。
- `deleted_count = len(deleted_ids)` 严格只在对应事务/SAVEPOINT 提交**成功之后**才追加。
- 后台清理统一复用 `11` 的 `_cleanup_deleted_files_batch(deleted_ids)`，只向 `BackgroundTasks` 挂 1 个批量任务。

## 四、测试计划与验收标准

1. **回归 `E15` 半删测试（本地 `127.0.0.1` MySQL）**：
   - 预置 `partial`（6 表各 1 行）与 `ok`（6 表各 1 行），注入删除 `partial` 第 2 张子表前抛 `RuntimeError`；
   - 断言响应 `deleted_count == 1, failed_ids == ["partial"]`，`partial` 的 6 张表**全部仍为 1 行**，`ok` 全部为 0 行，后台清理仅收到 `["ok"]`。
2. **乱序并发死锁测试**：两路并发分别传 `["f1", "f2", "f3"]` 与 `["f3", "f2", "f1"]`，断言零 1213 死锁。
3. **上限校验测试**：传空列表或 201 个 ID 返回 HTTP 422。
4. **量化验收红线**：故障注入下零半删数据、响应计数与 DB 真实行数 100% 一致。
