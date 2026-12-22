# 36 · 日志异步 enqueue 轮转与日志接口倒序分块及鉴权节流（对应评估编号 #24）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `36 / 57`（第 4 波：公网 Milvus 纯异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#24` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：`loguru` 开启 `enqueue=True` + 大小/按天双限轮转 + `/log/recent` & `/log/stream` 倒序按块 `to_thread` 读取 + 并发订阅上限 + `session_valid()` 周期节流 |
| 前置依赖 | `07-认证中间件公开路径跳过与CIDR预编译优化.md`、`09-容器优雅停机资源限制与可回滚发布加固.md` |
| 后续受影响任务 | `54` |

## 一、问题描述与精确代码定位

- `logs/__init__.py:115-132`：两个 `logger.add` 均未设 `enqueue=True`；文件 sink 为 `level="DEBUG"`、`rotation="00:00"`、`retention="30 days"`、`compression="zip"`，**无单文件大小上限**。
- `logs/__init__.py:53-68`：每条未绑定 context 的日志同步执行 2 次正则匹配。
- `blue_print/log_router.py:129-137`：`_tail_lines()` 从第 0 字节顺序读完整日志文件。
- `blue_print/log_router.py:141-266`：全程在 `async def` 中同步 `glob`/`stat`/`open`/`readline`；无最大并发 SSE 订阅上限；突发日志下 `yield` 挂起持续占住文件句柄；`:223, 250` **每推送 1 行日志执行 1 次完整 `session_valid()`**。

## 二、根因、触发条件与实证影响

1. **主循环同步写盘与午夜 ZIP 冻死**：高并发 DEBUG 日志在主事件循环同步写 stderr 与磁盘；跨天 00:00 首条日志会同步 ZIP 压缩数百 MB~GB 的前日日志，直接冻结服务数秒至数十秒。
2. **Windows 句柄锁冲突**：00:00 轮转/压缩撞上 `/log/stream` 打开当日日志文件时抛 `WinError 32`。
3. **从头读全文件与逐行鉴权 CPU 风暴**：无大小上限的按天日志每次开日志页都从字节 0 读到 EOF；突发万行日志 × 多订阅者时，每行调用一次 `session_valid()`（触发 SHA256 或 CIDR 校验）直接打爆 CPU。
4. **首尾小竞态**：先 `_tail_lines` 再 `position = path.stat().st_size`，两步间新日志会丢失。
5. **实证依据**：静态逐行核实。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `/log/files`、`/log/recent`、`/log/stream` 现有响应格式与 `auth_required` 失效通知契约完全不变。
- 严格保留 `_resolve_log_file` 现有防路径穿越校验。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `logs/__init__.py` 支持通过环境变量控制文件日志级别（默认 `INFO` 或保持 `DEBUG` 可配置：`APP_LOG_LEVEL`）与轮转大小（默认 `50 MB`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`logs/__init__.py`**
   - 对 stderr 与文件两个 `logger.add` 均开启 **`enqueue=True`**（异步后台线程写盘与刷日志，主循环零阻塞）；
   - `rotation` 改为大小与跨天双限（自定义函数：文件大小 `>= 50 MB` 或跨天 `00:00` 均触发轮转）；
   - Windows 下压缩/清理可捕获 `PermissionError` 推迟至下轮重试而非报错中断（已在 `09` 的 `lifespan` 关闭段补充 `logger.complete()` 刷空队列）。

2. **`blue_print/log_router.py`**
   - **倒序分块 `_tail_lines_with_offset(path, lines, chunk_size=65536)`**：从文件末尾倒序 `seek` 按 64 KB 分块读取直到凑够 `lines` 行或到达文件头；**同时返回 `(result_lines, end_offset)`**，彻底消除读尾与取 offset 之间的丢行竞态。
   - 全部 `glob`/`stat`/倒序读尾/增量 `read` 统一经 **`asyncio.to_thread()`** 执行。
   - **批读即关句柄**：每次轮询在工作线程读取最多如 200 行增量后**立刻关闭文件句柄**再返回主循环 `yield`（彻底消除慢客户端挂起在 `yield` 占用句柄，也避免 Windows 轮转锁冲突）。
   - **鉴权节流**：将 `session_valid()` 从「每行调用 1 次」改为「每批/至少间隔 `1.5s` 检查 1 次」（仍满足会话/Key/IP 撤销后 1–2s 内发 `auth_required` 并断开）。
   - **并发订阅上限**：模块级计数限制 `/log/stream` 最大并发连接数（如 `MAX_LOG_SUBSCRIBERS = 20`，超限返 **HTTP 429**）。

### 3.4 兼容性与防踩坑注意事项
- `enqueue=True` 后台线程在单元测试 patch `logger.add` 时不会影响现有离线测试。
- 文件轮转后 `_latest_log_file()` 发生变化时，需把 `position` 重置为 `0` 从新文件头读取，避免跳过新文件前几行。

## 四、测试计划与验收标准

1. **大文件倒序 tail 性能测试**：生成 100 MB 合成日志文件，调用 `GET /log/recent?lines=200`，断言耗时 `<50ms`、返回末尾精确 200 行且主循环无阻塞。
2. **鉴权节流验证**：spy `session_valid()`，在 0.2s 内突发写入 1,000 行日志推送给 `/log/stream`，断言 `session_valid()` 调用次数 `<= 2`（而非 1,000）。
3. **订阅上限测试**：打开 20 个 `/log/stream` 连接后发起第 21 个，断言返回 **HTTP 429**；关闭 1 个后第 21 个可正常接入。
4. **句柄与轮转测试**：慢客户端挂起消费时检查文件句柄未持续打开。
5. **量化验收红线**：零主循环同步大文件扫描、零逐行鉴权放大、单日志文件严格受 `50 MB` 轮转限制。
