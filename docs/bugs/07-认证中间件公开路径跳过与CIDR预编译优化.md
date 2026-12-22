# 07 · 认证中间件公开路径跳过与 CIDR 预编译优化（对应评估编号 #21）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `07 / 57`（第 1 波：基础设施与底层安全底座） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#21` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：公开路径跳过 `validate()` + 会话惰性清理与指纹缓存 + `_failures` LRU 淘汰防全局拒登 DoS + CIDR/API Key 预编译索引 + 短路单次 `client_ip` |
| 前置依赖 | `06-认证Argon2id移出全局锁防主循环冻结.md` |
| 后续受影响任务 | `36` |

## 一、问题描述与精确代码定位

- `utils/auth_middleware.py:30-32`：`in_networks()` 每次请求实时调用 `ipaddress.ip_network(net)` 解析全部 CIDR。
- `utils/auth_middleware.py:115-118`：`api_key_identity()` 线性 $O(K)$ 遍历 `api_keys`。
- `utils/auth_middleware.py:173`：在 `if not public:` **之前**无条件调用 `self.auth.validate(request.cookies.get(COOKIE_NAME))`。
- `utils/auth_middleware.py:182-187`：API Key 认证通过后未短路，仍执行 IP 白名单计算且重复调用 `client_ip(request)` 2 次。
- `service/settings_auth_service.py:66-76, 90-92, 135-143`：`_cleanup_sessions` 每次全表遍历 `_sessions`；`_credential_fingerprint` 每次 `repr`+SHA256；`_failures` 满 4096 条即全局拒登（抛 `LoginRateLimitedError`）。

## 二、根因、触发条件与实证影响

1. **公开资源无谓争锁**：浏览器拉取 `/ui/js/*`、`/ui/css/*`、`/health` 等公开资源均会携带 Cookie，全部进入 `_lock` 全表扫描 `_sessions`。
2. **分散 IP 触发全站拒登 DoS**：`_failures` 上限 4096；攻击者用 4096 个不同来源 IP 各输错 1 次密码，5 分钟内所有新 IP 的合法管理员登录都在 `:76` 被直接返回 429。
3. **高额逐请求 CPU 浪费**：满配 200 条 CIDR 白名单 + 50 条可信代理时，每次请求实测消耗 **~0.65 ms** 纯主循环 CPU；即使已通过 `Bearer` API Key 校验也不短路跳过；配合 `36`（原 `/log/stream` 逐行鉴权）会被放大成百上千倍。
4. **实证依据**：静态源码核实 + 微基准实测（200 条 CIDR 解析 ~0.65ms/次）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `AuthMiddleware` 纯 ASGI 特性、CSRF 校验、`X-Forwarded-For` 右向左逐跳剥离逻辑与全部公开路径集合不变。
- 预编译快照随 `AppConfig` 不可变对象绑定，配置热更新时自动替换，零脏缓存。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。
- 在 `utils/auth_config.py` 或 `utils/auth_middleware.py` 新增轻量不可变索引结构 `CompiledAccessControl`（含 `trusted_proxies: tuple[IPNetwork, ...]`、`ip_allowlist: tuple[IPNetwork, ...]`、`api_keys_by_hash: dict[str, APIKeyEntry]`），按 `id(access_control_cfg)` 缓存（单槽或 `WeakKeyDictionary`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/auth_middleware.py`**
   - 将 `:173` 的 `authenticated = self.auth.validate(...)` 移入 `if not public:` 分支内部（`/auth/session` 与 `/settings/session` 路由内部自身已校验会话）。
   - 短路鉴权逻辑：
     ```python
     key_id = api_key_identity(request.headers.get("authorization"))
     if key_id:
         identity = f"key:{key_id}"
     else:
         ip = client_ip(request)
         if in_networks(ip, compiled.ip_allowlist):
             identity = f"ip:{ip}"
         else:
             # 401 / 303 redirect
     ```
   - `client_ip()` 与 `in_networks()` 全部读取 `compiled.trusted_proxies` / `compiled.ip_allowlist` 预编译网络对象；`api_key_identity()` 对 Authorization token 求 SHA256 hex 后 O(1) 查 `compiled.api_keys_by_hash`，命中后再执行 `secrets.compare_digest` 复核并校验 `enabled` 与 `expires_at`。

2. **`service/settings_auth_service.py`**
   - `_credential_fingerprint()` 按 `(username, password, password_hash)` 元组缓存哈希结果（仅凭证字段对象变化时重算）。
   - `validate()` 改为**惰性清理**：查单个 token，若过期直接 `pop` 该键返回 `False`；全量 `_cleanup_sessions(now)` 仅在 `authenticate()` 签发时或距上次清理超过 `60s` 时执行。
   - `_get_active_failure()` 满 4096 项时：
     1. 先清理已过期的失败状态；
     2. 若仍满额，优先淘汰 `locked_until <= now`（未锁定）中 `last_failed_at` 最旧的条目（LRU），绝不因为攻击者用大量未锁定 IP 试探就全局拒绝新 IP 的合法登录；若 4096 条**全部处于锁定态**，仍淘汰最早到期的记录并打 `WARNING` 日志告警。

### 3.4 兼容性与防踩坑注意事项
- 若 `access_control` 被热更新，`CompiledAccessControl` 因 `AppConfig` 实例被 `replace_config` 替换（新对象或新 `id`）而自动重建，确保撤销的 API Key / IP 白名单**立即生效**。
- 避免缓存 `id()` 在 GC 复用地址时的极端撞号风险：直接将 `(version_or_tuple, compiled)` 作为缓存键，或把 `compiled` 挂在 `AccessControlConfig` 私有属性/弱引用上。
- 注意 `api_keys_by_hash` 查找时同样要兼容过期时间 `expires_at` 动态判定（不可把 `expired` 固化进缓存）。

## 四、测试计划与验收标准

1. **公开路径零锁测试**：对 `settings_auth.validate` 打 spy，请求 `/health`、`/ui/js/app.js`（带 Cookie），断言调用次数为 `0`。
2. **LRU 防全局拒登 DoS 测试**：向 `_failures` 塞入 4096 个不同 IP 各 1 次失败记录，再用第 4097 个新 IP 输入正确密码登录，断言登录成功且不抛 `LoginRateLimitedError`。
3. **API Key 短路与热撤销测试**：使用有效 API Key 访问接口，断言 `client_ip` 与 `in_networks` 调用次数为 `0`；禁用该 Key 后下一次请求立刻返回 401。
4. **性能基准**：200 条 CIDR 满配下连续校验 1,000 次耗时由 ~650ms 降至 `<30ms`。
5. **单测回归**：`tests/test_access_control.py`、`tests/test_settings_auth_service.py` 全绿。
