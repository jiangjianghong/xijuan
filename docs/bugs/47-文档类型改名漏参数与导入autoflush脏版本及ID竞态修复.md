# 47 · 文档类型改名漏参数与导入 autoflush 脏版本及 ID 竞态修复（对应评估编号 #56）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `47 / 57`（第 6 波：日志存储治理、边界校验与配置版本一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#56` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：`PUT /doctype/{type_id}` 补更新 `TypeParam.type_id` + `import` 使用 `db.no_autoflush` + `copy_from`/`import` ID 生成冲突重试与 `<=100` 截断 + `delete_field`/`delete_rule` 统一先父后子锁序 + 捕获 1213/1205 |
| 前置依赖 | `02-多实例启动锁与自动迁移版本快路径优化.md`、`11-文档类型强制删除事务解耦与冗余索引清理.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `blue_print/doctype_router.py:274-315`：`PUT /doctype/{type_id}` 重命名 `type_id` 时更新了文件/字段/规则/版本表，**但遗漏了 `TypeParam.type_id`**；且全量拉取历史版本 ORM 对象在内存逐行改写大 JSON。
- `model/database.py:45-49` + `blue_print/doctype_router.py:1211-1242` + `model/tables.py:488-543`：`import` 添加 `new_field` 后，在 `:1236-1240` 重映射进阶字段 `depend_fields` **之前**执行了 `:1222` `select(ExtractionField)`，触发 `autoflush` 与 `before_flush` 钩子 `_snapshot_new_config_rows`，把**未重映射的旧依赖**固化进 `ExtractionFieldVersion` V1！
- `blue_print/doctype_router.py:405-428, 746-773, 827-869, 892-914, 1117, 1130-1181, 1256-1298, 1322-1344`：`copy_from`/`import` 无锁全表读 ID 生成副本后缀，并发撞主键 500；`_copy_{suffix}` 拼接未做 `VARCHAR(100)` 截断；`TypeParam` N+1 查询且并发先查后插撞主键。
- `blue_print/extraction_router.py:244, 376, 533-560` & `blue_print/analysis_router.py:123, 194, 329-340`：`delete_field`/`delete_rule` 未锁父行且**先删子表再删父表**（与 `upsert`/`rename` 锁序相反）；`upsert` 未捕获 1213/1205 间隙锁死锁。
- （正向核实：版本号递增本身已对父表行加 `with_for_update()`，并非无锁 `MAX(version)+1`。）

## 二、根因、触发条件与实证影响

1. **改名后类型入参静默丢失**：`PUT /doctype/old` 改为 `new` 后，原 `TypeParam` 仍挂在 `old` 下成为孤儿记录。
2. **导入进阶字段 V1 版本永久脏数据**：因 `autoflush=True` 提前刷库，V1 快照固化了源类型的旧 `field_id`，后续按 V1 回溯/执行将依赖错误字段。
3. **并发复制/导入必 500 与超长溢出**：两路并发同时算出相同 `A_0002` 或 `A_copy` 直接 500；源 ID 接近 100 字符时拼接 `_copy_N` 报 `DataError 1406`。
4. **删除与编辑锁序反转**：并发删改同一字段/规则容易触发 InnoDB 1213 死锁。
5. **实证依据**：静态逐行核实。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 严格统一所有配置表锁序为「**先锁父表主行（`FOR UPDATE`），再改/删子表版本行，最后改/删父表行**」。
- 所有副本 ID 生成函数强制遵守 `max_length=100`。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- 可选为 `ExtractionFieldUpdate` / `AnalysisRuleUpdate` 增加 `expected_updated_at: Optional[datetime] = None` 实现指定版本编辑乐观锁（不强制必传以保持向后兼容）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`blue_print/doctype_router.py`**
   - **重命名补齐 `TypeParam`**：在 `:274-315` 增加：
     ```python
     await db.execute(
         update(TypeParam).where(TypeParam.type_id == old_type_id).values(type_id=new_type_id)
     )
     ```
     并将历史版本表 `type_id` 字段修改改为 SQL 批更新（`JSON_SET` 或仅更新 `type_id` 列，避免把全历史大 JSON 拉进 Python 内存）；捕获 `IntegrityError` 返 409。
   - **修复 `import` 脏 V1**：将整个字段构造、ID 分配与进阶依赖/占位符重映射阶段包裹在 **`with db.no_autoflush:`** 内，全部映射就绪后再统一 `await db.flush()` 触发 `before_flush` 快照 V1！
   - **ID 截断与竞态重试**：抽统一 `_build_copy_id(base_id, suffix, max_len=100)` 截断基础 ID 预留后缀空间；`copy_from`/`import` 捕获 `IntegrityError` 与 `1213` 自动回滚重试（最多 3 次，每次重读已有 ID 集合）；`TypeParam` 改为单条 `IN` 批量预读并 `ON DUPLICATE KEY UPDATE`。
   - **并发建类型/项目**：`POST /doctype`、`POST /doctype/projects` 与 `import(create_type_if_missing=True)` 捕获 `IntegrityError` 返回 409 或重读复用。

2. **`blue_print/extraction_router.py` & `blue_print/analysis_router.py`**
   - `delete_field`/`delete_rule` 统一改为：先 `SELECT ... FROM extraction_field/analysis_rule WHERE ... FOR UPDATE` 锁父行 → 校验无引用（同锁内消除 TOCTOU）→ 删子表版本 → 删父行。
   - `upsert_field`/`upsert_rule` 对 MySQL `OperationalError`（错误码 `1213` 死锁 / `1205` 锁等待超时）增加有限退避重试（最多 2 次）；传入 `expected_updated_at` 时校验不匹配返回 409。

### 3.4 兼容性与防踩坑注意事项
- `with db.no_autoflush:` 仅抑制本次作用域内的隐式 flush，不会改变 `model/database.py` 的全局 session 行为（避免波及其他依赖 autoflush 的业务代码）。
- 若 `import` 含互相引用或不存在的 `depend_fields`，保持原语义向调用方返回未映射依赖列表而非静默丢弃。

## 四、测试计划与验收标准

1. **改名保留 `TypeParam` 测试（本地 `127.0.0.1` MySQL）**：创建含 3 个 `TypeParam` 的类型，调用 `PUT /doctype/{old}` 改名为 `new`，断言 3 个参数全部可在 `GET /doctype/new/params` 查出。
2. **导入 V1 干净快照测试**：导入含普通字段 `f_a` 与引用 `<field_result>f_a</field_result>` 的进阶字段 `f_b` 到已有冲突的目标类型（触发 ID 重映射为 `f_a_0002`、`f_b_0002`），断言 `ExtractionFieldVersion` V1 中 `f_b_0002` 的 `depend_fields` 与 prompt 占位符均已是 **`f_a_0002`**！
3. **并发复制/导入与超长 ID 测试**：2 路并发对同一源类型调 `copy_from`，断言均成功无 500；98 字符长 `field_id` 复制后长度 `<= 100` 不报 1406。
4. **删改并发测试**：并发执行 `upsert_field` 与 `delete_field`，断言无未捕获 1213 500。
5. **量化验收红线**：零改名丢参数、零导入脏 V1、零并发副本 ID 500、零超列宽 1406。
