# 05 · 设置路由异步化写盘与 Windows 原子替换重试（对应评估编号 #22）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `05 / 57`（第 1 波：基础设施与底层安全底座） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#22` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：`read_config`/`update_config` 磁盘与 YAML 操作移入 `asyncio.to_thread` + 返回主循环后再更新 limiter + Windows `os.replace` 短退避重试 |
| 前置依赖 | `04-并发限流器跨线程热更修复与局部池引用计数.md` |
| 后续受影响任务 | `22`、`28`、`44`、`45` |

## 一、问题描述与精确代码定位

- `blue_print/settings_router.py:170-202`：`async def read_config` 与 `async def update_config` 在事件循环主线程同步调用 `SettingsService`。
- `service/settings_service.py:175, 228-230, 285-344`：类变量 `_write_lock = RLock()`；内部同步执行 `_load_document`、`ruamel.yaml` 解析/序列化、`validate_encoding`（首次切编码会同步读 tiktoken 词表并算 SHA256）、`os.fsync`、`os.replace`。
- `blue_print/access_control_router.py:57-96`：6 个同步 `def` 路由运行在 AnyIO 线程池，共用同一把 `SettingsService._write_lock`。

## 二、根因、触发条件与实证影响

1. **主循环抢跨线程 `RLock` 阻塞全站**：当 `/settings/access` 在线程池持锁读写 `config.yaml` 与 `os.fsync` 时，主事件循环进入 `GET/PATCH /settings/config` 会直接在 `with self._write_lock:` 上同步挂起；慢盘或首次校验 tiktoken 词表会进一步冻结全部并发请求与 `/health`。
2. **Windows 原子替换冲突**：在 Windows 上，杀软实时扫描（Defender）、编辑器或未持锁读操作打开目标 `config.yaml` 或刚写入的临时文件时，`os.replace(temp_path, self.config_path)` 直接抛 `PermissionError (WinError 5 / WinError 32)`，导致配置保存、API Key 创建或白名单修改返回 500。
3. **实证依据**：静态源码核实（并配合 `#23`/`N04` 验证异步写盘拆分后的线程边界）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `SettingsService` 对外 API、HMAC 版本乐观锁校验、密钥只写不读语义与 YAML 注释保留完全不变。
- 磁盘 I/O 与校验全在工作线程执行；内存热更限流器在主事件循环执行（并已有 `04` 的 `call_soon_threadsafe` 双保险）。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/settings_service.py`**
   - `_write_atomic()` 对 `os.replace` 增加针对 `PermissionError` 的有界退避重试：
     ```python
     _REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.3)
     for idx, delay in enumerate((0.0, *_REPLACE_RETRY_DELAYS)):
         if delay:
             time.sleep(delay)
         try:
             os.replace(temp_path, self.config_path)
             break
         except PermissionError as exc:
             if idx >= len(_REPLACE_RETRY_DELAYS):
                 raise ConfigWriteError(f"配置文件被占用，替换失败: {exc}") from exc
     ```
     并在异常退出时确保清理 `temp_path`（避免残留 `.tmp` 垃圾文件）。
   - 将 `update_config()` 拆出纯同步落盘方法 `persist_config_update(...) -> tuple[AppConfig, dict[str, int], dict[str, Any]]`：在 `_write_lock` 内完成读 YAML → 校验 → 写临时文件 → `fsync` → 原子替换 → `replace_config(new_cfg)`，返回 `(new_cfg, new_limits, response_payload)`，**不在锁内调用异步相关回调**。
   - 保留原 `update_config(...)` 作为兼容封装（调用 `persist_config_update` 后再调用 `replace_limiters(new_limits)`），确保同步调用方与既有测试不受影响。
   - 新增可回调通知钩子（如 `on_config_swapped`），供后续 `45`（`storage.cleanup_interval_minutes` 热更立即唤醒清理循环）与 `28`（Milvus 超时配置变更）订阅。

2. **`blue_print/settings_router.py:170-202`**
   - `read_config()`：改为 `return await asyncio.to_thread(service.read_config)`。
   - `update_config()`：
     ```python
     new_cfg, new_limits, payload = await asyncio.to_thread(
         service.persist_config_update, ...
     )
     replace_limiters(new_limits)
     notify_config_swapped(new_cfg)
     return ResponseWrapper(data=payload)
     ```
   - 同样将其他可能触发 `_write_lock` 的 `async def` 设置端点改为 `to_thread` 执行。

### 3.4 兼容性与防踩坑注意事项
- 不可在 `replace_config(new_cfg)` 之前释放 `_write_lock`（否则两个并发配置更新可能出现磁盘是新版本 B、内存被旧版本 A 覆盖的撕裂）。
- `on_config_swapped` 回调必须捕获并记录异常，不得影响已成功落盘的配置保存响应。
- `tests/test_settings_service.py` 需保持全部通过。

## 四、测试计划与验收标准

1. **事件循环非阻塞测试**：monkeypatch `_write_atomic` 在写入时 `time.sleep(0.3)`，并发调用 `PATCH /settings/config` 与 `asyncio.sleep(0.01)` 探针，断言探针延迟 `<20ms`。
2. **并发锁隔离测试**：线程池并发调用 `access_control_service` 写 Key 与主循环调用 `GET /settings/config`，断言主循环无冻结且无版本号错乱。
3. **Windows 替换重试测试**：mock `os.replace` 前 2 次抛 `PermissionError(13, "Access denied")`，第 3 次成功，断言保存成功且无临时文件残留；连续 6 次失败时抛出 `ConfigWriteError` 并清理临时文件。
4. **并发热更生效测试**：更新 `concurrency.global_llm` 与 `task_extraction`，断言返回主循环后限流器容量立即同步更新。
5. **量化验收红线**：慢盘 300ms 时 `/health` 延迟 `<20ms`；57 项相关设置单测全绿。
