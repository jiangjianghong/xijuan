# 08 · 全局共享 HTTP 连接池与统一退避及联网搜索限流（对应评估编号 #31）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `08 / 57`（第 1 波：基础设施与底层安全底座） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#31` |
| 严重级别 | `P1` |
| 来源 | `延续 3dbf0bf` |
| 最终采纳方案 | 方案 A：常驻共享 `httpx.AsyncClient` 连接池 + 分阶段超时 + `trust_env=False` + Full Jitter & `Retry-After` + `web_search` 限流（**当前无代理配置项，不做动态代理重建逻辑**） |
| 前置依赖 | `03-并发原语FIFO单点唤醒与防GC丢唤醒改造.md` |
| 后续受影响任务 | `09`、`21`、`22`、`31`、`33`、`35`、`49` |

## 一、问题描述与精确代码定位

- `utils/llm_client.py:128, 240, 418`（`chat_completion`、`chat_completion_stream_events`、`get_embeddings` 每次新建 `httpx.AsyncClient`）
- `utils/vl_client.py:85`（放在 `for attempt` 循环**内部**，连单次重试都反复新建/销毁客户端，且将 `resp.json()` 与 token 估算包在 `global_vl` 槽位内）
- `utils/rerank_client.py:47`、`utils/web_search.py:94`、`utils/callback.py:46`（均每次新建 `AsyncClient`）
- 硬编码 `2 ** attempt` 退避点（无 jitter、不解析 `Retry-After`）：`utils/llm_client.py:160,175,311,320,459,470`、`utils/vl_client.py:111,124`、`utils/rerank_client.py:77,86`、`utils/web_search.py:127`
- `utils/web_search.py:54-130`（无并发限流器、未前置校验空 `api_key`/`base_url`）

## 二、根因、触发条件与实证影响

1. **短连接风暴与端口耗尽**：每次模型调用或回调通知都重做 DNS + TCP + TLS 握手，高并发下大量连接堆积 `TIME_WAIT`，Windows（默认约 16,384 临时端口、TIME_WAIT 120–240s）易触发端口/FD 耗尽。
2. **标量超时无建连快败与总时长上限**：`httpx.AsyncClient(timeout=T)` 等价于 `connect=T, read=T, write=T, pool=T`。既无法快速失败（建连傻等 60s/180s），又防不住慢速滴流（每 59s 吐 1 token 永久霸占槽位；回调标称 2.5s 实际最坏 7.5s）。
3. **429 惊群重试**：无随机抖动且忽略 `Retry-After`，上游限流时 8–16 路并发同时在 1s/2s/4s 齐射重试。
4. **`trust_env=True` 代理劫持风险**：宿主机环境变量 `HTTP_PROXY`/`HTTPS_PROXY` 或 `~/.netrc` 可能意外劫持内网模型或回调请求。
5. **`web_search` 无限流**：多文件分析 + 独立分析 + Agent 并发调用可直接打爆外部博查 QPS 配额。
6. **正向核实**：4 个底层模型限流器均在 `asyncio.sleep` 退避之前退出 `limiter.context`，退避期间不占底层令牌。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- **不做动态代理重建逻辑**（已确认当前 `config.yaml` 无 HTTP 代理配置项）。
- 使用纯常驻连接池并在 `lifespan` 关闭；显式关闭 `trust_env=False`。
- 所有重试退避统一收敛到单一工具函数。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `ConcurrencyConfig` 新增可选字段：`global_web_search: int = Field(8, ge=1)`（默认兼容旧 `config.yaml`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **新增 `utils/http_pool.py`**
   - 维护两个进程级共享客户端（按事件循环延迟初始化或 `lifespan` 初始化）：
     - `model_client`：`Limits(max_connections=200, max_keepalive_connections=60, keepalive_expiry=30.0)`、`trust_env=False`、`follow_redirects=False`、默认 `Timeout(connect=10.0, pool=10.0, write=30.0, read=60.0)`；
     - `callback_client`：`Limits(max_connections=100, max_keepalive_connections=30, keepalive_expiry=30.0)`、`trust_env=False`、`follow_redirects=False`、`Timeout(connect=2.0, pool=2.0, write=2.5, read=2.5)`；
   - 提供 `init_http_pools()`、`get_model_client()`、`get_callback_client()`、`close_http_pools()`；
   - 统一实现 `build_httpx_timeout(read_timeout: float, connect_timeout: float = 10.0) -> httpx.Timeout`；
   - 统一实现退避函数 `compute_retry_delay(attempt: int, retry_after_header: str | None = None, base: float = 1.0, cap: float = 30.0) -> float`：
     - 优先解析 `Retry-After`（支持整数秒与 HTTP-date 格式），并夹逼在 `[0.1, cap]`；
     - 否则采用 Full Jitter：`random.uniform(0, min(cap, base * (2 ** attempt)))`。

2. **`utils/llm_client.py` / `utils/vl_client.py` / `utils/rerank_client.py` / `utils/callback.py`**
   - 全部替换为复用 `get_model_client()` / `get_callback_client()`（禁止内部再 `async with httpx.AsyncClient(...)` 销毁共享池）；
   - 逐次请求显式传 `timeout=build_httpx_timeout(...)`，并在非流式外层增加总时长 `asyncio.timeout(total_budget)`；
   - **`vl_client.py:85`**：把客户端移出重试循环，并将 `resp.json()` 与 `estimate_multimodal_messages_tokens` 移出 `global_vl` 的 `limiter.context` 块（尽早归还视觉令牌）；
   - 全部 `asyncio.sleep(2 ** attempt)` 替换为 `asyncio.sleep(compute_retry_delay(attempt, resp.headers.get("retry-after")))`。

3. **`utils/web_search.py`**
   - 前置校验 `api_key` 与 `base_url` 非空（为空直接快速失败返回错误，不发 HTTP 不重试）；
   - 接入 `get_limiter("global_web_search", cfg.concurrency.global_web_search)`（仅包裹 `client.post`，退避前退出）；
   - 复用 `get_model_client()` 与 `compute_retry_delay()`。

4. **`app.py`**：`lifespan` 启动调 `init_http_pools()`，关闭调 `await close_http_pools()`。

### 3.4 兼容性与防踩坑注意事项
- 单元测试若直接 `monkeypatch` `httpx.AsyncClient`，须同步检查并适配涉及 `llm_client`/`vl_client`/`rerank_client`/`web_search`/`callback` 的测试桩（或让 `get_model_client()` 保持易 mock 的轻量工厂接口）。
- `callback_client` 的 `timeout` 需尊重热配置 `callback.timeout`：在每次 `post` 调用时现读 `_resolve_timeout()` 并传参 `timeout=build_httpx_timeout(t, connect_timeout=min(t, 2.0))`。
- 禁止使用 `client.aclose()` 意外关闭共享池；仅允许在 `lifespan` 关闭钩子中释放。

## 四、测试计划与验收标准

1. **连接复用验证**：本地起模拟 HTTP 服务连续发起 50 次 `chat_completion` 与回调，统计服务端接收的 TCP 新建连接数（应远小于 50，正常为 1–4 条复用连接）。
2. **退避与 `Retry-After` 单测**：
   - `Retry-After: 3` 返回 `3.0`；`Retry-After: 999` 被夹逼至 `cap=30.0`；HTTP-date 格式正确解析；
   - 无 header 时连续 20 次采样分布落在 `(0, min(cap, base*2**attempt)]` 且存在随机分散（非固定常量）。
3. **`web_search` 限流与空配置测试**：10 路并发 `bocha_web_search`（限额 2），观测峰值 `== 2`；空 `api_key` 零 HTTP 请求立即报错。
4. **`vl_client` 释放时机测试**：模拟 `resp.json()` 延迟时，`global_vl` 活跃计数已提前归零。
5. **量化验收红线**：单次调用新建 `AsyncClient` 数为 `0`；`trust_env` 均为 `False`；相关客户端单测全绿。
