# 06 · 认证 Argon2id 移出全局锁防主循环冻结（对应评估编号 #19）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `06 / 57`（第 1 波：基础设施与底层安全底座） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#19` |
| 严重级别 | `P0` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：将 `PasswordHasher().verify()` 移出 `self._lock` + 独立有界并发信号量（上限 4）与专用线程池隔离 AnyIO 40 线程池 |
| 前置依赖 | 无 |
| 后续受影响任务 | `07` |

## 一、问题描述与精确代码定位

- `service/settings_auth_service.py:60`：`self._lock = threading.RLock()` 全局可重入锁。
- `service/settings_auth_service.py:94-108`：`authenticate()` 在持有 `self._lock` 期间同步调用 `PasswordHasher().verify(encoded, supplied)`。
- `service/settings_auth_service.py:135-143`：`validate()` 获取同一把 `self._lock`。
- `utils/auth_middleware.py:173`：纯 `async` 中间件在**事件循环主线程**同步调用 `self.auth.validate(...)`。
- `blue_print/settings_router.py:132`：`def login(...)` 同步路由运行在 AnyIO 默认 40 线程池中。

## 二、根因、触发条件与实证影响

1. **持锁执行重型哈希**：`argon2-cffi` 默认参数为 `Argon2id(time_cost=3, memory_cost=65536 KiB = 64 MiB, parallelism=4)`，单次校验耗约 **73ms**（容器限核下可达 150–500ms）并分配 64 MiB 内存。
2. **跨线程阻塞全站事件循环**：任何客户端发起 `POST /auth/login`（即便密码错误）都会持锁 73ms+；与此同时，所有携带 Cookie 的请求在 `AuthMiddleware:173` 同步抢同一把锁，导致单进程异步事件循环被直接冻结。
3. **AnyIO 线程池与内存双重风险**：分散 IP 的并发登录/爆破会占满 AnyIO 默认 40 线程池（饿死 `asyncio.to_thread` 的文件写盘、PyMuPDF 解析与其他同步路由）；若仅简单把 `verify` 移出锁而不限并发，40 并发 Argon2id 将瞬间峰值分配 `40 × 64 MiB = 2.5 GiB` 触发 OOM。
4. **实证依据**：**已实证 `N01`**（1 次错误登录即让主事件循环上的 `auth.validate(token)` 阻塞 **72.9 ms**）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `SettingsAuthService` 同步方法 `authenticate()` 兼容既有单元测试与调用方，同时新增供 `async def login` 使用的异步入口 `authenticate_async()`。
- 严格限制 Argon2id 并发执行数（默认 `4`，内存峰值封顶 `~256 MiB`），与全局 AnyIO 线程池彻底隔离。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。
- 内部常量：`AUTH_VERIFY_CONCURRENCY = 4`，专用 `ThreadPoolExecutor(max_workers=AUTH_VERIFY_CONCURRENCY, thread_name_prefix="argon2")`。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/settings_auth_service.py`**
   - 预创建并复用单个 `PasswordHasher()` 实例（避免每次构造开销）。
   - 将 `authenticate()` 拆为三阶段：
     - **阶段 1（短持锁，微秒级）**：`prepare_auth_check(client_ip)` —— 检查该 IP 是否锁定（锁定立即抛 `LoginRateLimitedError`），读取当前 `(expected_user, expected_plain, encoded_hash, credential_fp)` 快照，**立刻释放 `self._lock`**。
     - **阶段 2（锁外，有界并发）**：`_verify_credentials(snapshot, username, password)` —— 在无锁状态下执行 `self._hasher.verify(encoded_hash, supplied)` 或常量时间明文比较（注意：即使用户名错误也执行校验或常量时间分支，避免用户枚举时序差异）。
     - **阶段 3（短持锁，微秒级）**：`finalize_auth_check(client_ip, valid, credential_fp)` —— 若失败则递增失败次数（满 5 次锁 5 分钟）；若成功则清除失败记录、清理过期会话、生成 `token`（**仅当当前凭证指纹仍等于 `credential_fp` 时才签发**，防止验证期间管理员刚改密码出现竞态）。
   - `authenticate()` 同步调用阶段 1 → 阶段 2（经 `threading.BoundedSemaphore(4)` 限流）→ 阶段 3。
   - 新增 `async def authenticate_async(...)`：使用 `asyncio.Semaphore(4)` 排队（可设短排队超时，超限快拒 `LoginRateLimitedError` / 429），在专用 `argon2` 线程池中运行阶段 2，不占用 AnyIO 40 线程池。
   - 释放专用线程池的方法 `shutdown_auth_executor()`，在 `app.py` `lifespan` 关闭时调用。

2. **`blue_print/settings_router.py:132`（`/auth/login` 与兼容路径 `/settings/login`）**
   - 将 `def login(...)` 改为 `async def login(...)`，调用 `await settings_auth.authenticate_async(...)`。
   - 排队超限或并发打满时返回 HTTP 429 + `Retry-After`，其余错误保持既有状态码与文案不变。

### 3.4 兼容性与防踩坑注意事项
- 验证过程中管理员并发改密：阶段 3 二次核对 `_credential_fingerprint() == credential_fp`，不匹配则按认证失败拒绝签发旧密码会话。
- 仍保持 `migrate_admin_password` 仅在启动 `lifespan` 中经 `asyncio.to_thread` 执行一次，运行时不写 YAML。
- 勿在阶段 2 未设上限的情况下直接放开 `to_thread`，必须经 `AUTH_VERIFY_CONCURRENCY = 4` 限制并发内存。

## 四、测试计划与验收标准

1. **回归 `N01` 阻塞实验**：
   - 在工作线程启动 `authenticate()`（错误密码），10ms 后在主事件循环调用 `validate(token)`，断言 `validate_blocked_ms < 2.0 ms`。
2. **并发登录与内存/线程池隔离测试**：
   - 并发发起 20 路 `POST /auth/login`（错误密码），同时在主循环发 `/health` 与 AnyIO `to_thread` 探针，断言：`/health` 延迟 `<10ms`、`to_thread` 探针不被阻塞、Argon2 同时活跃校验数 `<= 4`。
3. **改密竞态测试**：
   - 在阶段 2 校验期间修改管理员密码哈希，断言阶段 3 拒绝签发旧密码会话。
4. **单测回归**：`tests/test_settings_auth_service.py`、`tests/test_settings_router.py` 全部通过。
5. **量化验收红线**：并发登录下 `validate()` 耗时 `<1ms`、RSS 增量严格受限于 4 路 Argon2id（`~256 MiB`）。
