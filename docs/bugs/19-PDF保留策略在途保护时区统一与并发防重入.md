# 19 · PDF 保留策略在途保护时区统一与并发防重入（对应评估编号 #07）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `19 / 57`（第 2 波：核心索引、状态机与多实例数据一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#07` |
| 严重级别 | `P0` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：进程内 `asyncio.Lock` 防重入与合并脏位 + 过滤排除在途/可续接/保护窗文件 + 统一 MySQL `NOW()` 时钟 + `to_thread` 扫盘 + 修正 `FileNotFoundError` 扣减 + 孤儿定期清理 |
| 前置依赖 | `18-管线六入口取消兜底统一与移除串行保留任务.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `service/retention_service.py:27`：同步 `_try_unlink()`。
- `service/retention_service.py:34-90`：`enforce_pdf_retention()` 无锁防重入；未过滤 `File.progress`；使用容器本地 `datetime.now()`；`exists()`/`glob()`/`stat()`/`unlink()` 全在主循环同步执行；`:46` 查询后未 `rollback()` 即开始扫盘；`:84-87` 删失败未扣减 `total`。
- `model/tables.py:231`：`File.create_time` 使用 MySQL `func.now()`。
- `service/init_service.py:508-530, 563`：孤儿 PDF 仅在重启时清理。

## 二、根因、触发条件与实证影响

1. **误删在途与可续接文件**：未排除 `queued`/`parsing`/`extracting`（VL 阶段需读原 PDF）以及含有效 `mineru_task_id` 的文件；单文件大于 `max_total_bytes` 时甚至会删掉刚上传的文件本身。
2. **时区错配 1 秒内误删全部新文件**：`File.create_time` 由 MySQL `func.now()` 写入，代码却用容器本地 `datetime.now()`（naive）比较。若 MySQL 为 UTC 而容器设为 `TZ=Asia/Shanghai`（+8h），只要开启 `max_retention_minutes < 480`，所有刚上传的 PDF 在计算上都会显得"已过期数小时"而被瞬间清光！
3. **无锁重入双倍过度淘汰**：两协程并发淘汰时，A 删掉旧文件 X 后，B 删 X 遇 `FileNotFoundError` 返回 `False`，B 未扣减 `total` 继续误删本应保留的更新文件 Y。
4. **同步扫盘阻塞主循环**：目录文件数上万时 `glob()`/`stat()` 冻结单进程事件循环。
5. **实证依据**：静态源码核实；当前 `configs/config.yaml` 中两项阈值均为 `0`（关闭）故尚未爆雷，但开启后立刻触发。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `storage` 策略语义不变：**只删物理 PDF，不动数据库记录**。
- 严格保护在途文件、可续接任务文件与近期上传保护窗文件（默认 15 分钟）。
- 本次多实例下各实例仅管理本机挂载目录（暂不考虑跨实例共享存储，见 `02`）。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `StorageConfig` 可选新增 `protect_recent_minutes: int = Field(15, ge=1)`（保护刚上传文件不被误删）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/retention_service.py`**
   - 增加进程内 `_retention_lock = asyncio.Lock()` 与 `_retention_dirty = False`：若已持锁直接置 `dirty=True` 并立即返回；持锁方结束循环前若 `dirty` 为真再补跑 1 轮（合并重复触发）。
   - **统一 MySQL 时钟**：通过短会话查询：
     ```python
     db_now = (await session.execute(select(func.now()))).scalar_one()
     ```
     同时一次查出可淘汰候选（排除所有活跃/待续接状态）：
     ```python
     PROTECTED_STATES = ("queued", "parsing", "table_name_validating", "tableing", "chunking", "embedding", "extracting", "analyzing")
     stmt = (
         select(File.file_id, File.create_time, File.progress, File.mineru_task_id)
         .order_by(File.create_time.asc(), File.file_id.asc())
     )
     ```
     查询完毕**立即 `await session.rollback()` 释放 DB 连接**！
   - 构建 `protected_ids`（`progress in PROTECTED_STATES` 或 `mineru_task_id is not None` 或 `(db_now - create_time) < timedelta(minutes=protect_recent_minutes)`）。
   - 将目录扫描（`os.scandir`）、孤儿判定（不在 DB 且 `mtime` 距今超 `protect_recent_minutes`）和删除动作**全部放入 `asyncio.to_thread()`** 执行。
   - **修正双倍淘汰**：`_try_unlink(path)` 返回三态 `"deleted" | "missing" | "error"`；遇 `"deleted"` 或 `"missing"` 均从 `total` 中扣减该文件先前记录的 `size`！
   - **孤儿清理**：运行期顺带删除超过保护窗且 DB 中无记录的磁盘孤儿 `.pdf` 与残留 `.part` 临时文件（配合 `20`）。

2. **`service/retention_service.py` 定时循环**：预留 `asyncio.Event` 唤醒机制（供 `45` 热更 `cleanup_interval_minutes` 时立即生效）。

### 3.4 兼容性与防踩坑注意事项
- 若文件在 `create_time` 相同的一秒内批量上传，增加 `File.file_id.asc()` 作为稳定次排序键。
- 注意 `os.scandir` 扫孤儿文件时用 `entry.stat().st_mtime`（与宿主机时钟比）对比保护窗，而 DB 业务文件 TTL 一律与 MySQL `func.now()` 对比，两者时钟不混用。

## 四、测试计划与验收标准

1. **时区错配免疫测试（本地 `127.0.0.1` MySQL）**：
   - 模拟 `db_now` 与容器 `datetime.now()` 相差 8 小时、`max_retention_minutes=30`，断言刚上传 1 分钟的 PDF 绝不被删除。
2. **在途与可续接保护测试**：
   - 构造 `queued`/`parsing`/`extracting` 及含 `mineru_task_id` 的过期旧文件，断言启用 `max_total_bytes=1` 与 `max_retention_minutes=1` 后均**完好保留**。
3. **并发防重入与防双倍淘汰测试**：
   - 5 路并发调用 `enforce_pdf_retention()`，mock 首个文件已先被另一协程删除（返回 `missing`），断言实际保留的较新文件数符合 `max_total_bytes` 预期，无超额误删。
4. **孤儿清理测试**：在 `uploads/` 放置无 DB 记录且 mtime 为 2 小时前的 `.pdf` 与 `.part` 文件，运行清理后断言被移除，刚创建 1 分钟的孤儿临时文件保留。
5. **量化验收红线**：零误删在途文件、零时区误删、扫描删除期间主循环零阻塞。
