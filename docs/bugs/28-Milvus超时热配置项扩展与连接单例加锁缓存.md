# 28 · Milvus 超时热配置项扩展与连接单例加锁缓存（对应评估编号 #27）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `28 / 57`（第 4 波：公网 Milvus 纯异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#27` |
| 严重级别 | `P0` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A + **热配置扩展**：新增分级超时与 gRPC keepalive 配置项并开放进 `settings_service.py` 热配置白名单 + 单例加锁与集合对象双检缓存 + 禁用裸建连接 |
| 前置依赖 | `05-设置路由异步化写盘与Windows原子替换重试.md` |
| 后续受影响任务 | `29`、`30` |

## 一、问题描述与精确代码定位

- `utils/milvus_client.py:176`（`connections.connect`）、`:195`（`has_collection`）、`:196/210/223`（`Collection`/`load`）、`:221`（`create_index`）、`:253`（`insert`）、`:261`（`flush`）、`:295`（`search`）、`:329`（`search_iterator`）、`:392`（`delete`）：**全部未传 `timeout`**，且未配置 gRPC keepalive。
- `utils/milvus_client.py:178-224, 396-413`：`get_milvus_client()` 无锁竞态；`ensure_collection()` 未判 `self._collection is not None`，每次必发公网控制面 RPC（`has_collection`/`describe`/`load`）。
- `service/file_vector_index.py:153-154`：`query_iterator` 无 `timeout`，且每次调用必走 `ensure_collection()`。
- 裸建连接点：`service/search_service.py:44-46`、`service/pipeline_service.py:833-834, 1333-1334`、`blue_print/doctype_router.py:541-542`。
- `service/settings_service.py:24-40`：`OPEN_GROUPS` 未开放 `milvus` 的超时/keepalive 子字段热配置。

## 二、根因、触发条件与实证影响

1. **公网远端无超时永久挂死**：当前 Milvus 部署在公网远端，高 RTT 与抖动下遇 NAT 静默断链/TCP 半开时，无 `timeout` 与 keepalive 会导致 RPC 永久挂起（主循环冻死全站，线程则逐渐耗尽线程池）。
2. **单例竞态与控制面 RTT 放大**：冷启动并发调用会重复建连建索引；`ensure_collection()` 每次都走公网控制面 RPC；多处裸建 `MilvusClient().connect()` 反复覆盖全局 `alias="default"` 连接，干扰其他并发 RPC。
3. **实证依据**：静态逐行核实（结合公网远端部署现状）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束（按用户确认）
- **仅开放 Milvus 超时与 keepalive 子字段支持热配置**，严格保持 `host`/`port`/`user`/`password`/`collection_name`/`nlist`/`index_type`/`metric_type` 为只读/需重启字段（防止误改连接目标或集合名破坏运行态）。
- 本任务先把配置模型、热配置白名单、单例加锁与超时透传落地；`30` 阶段 1 基于此封装有界专用线程池异步化（规避 `pymilvus 2.6.8` 实验类 `AsyncMilvusClient` 风险），阶段 2 经独立 PoC 验证后再评估切换原生异步客户端。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `MilvusConfig` 新增字段：
  ```python
  connect_timeout: float = Field(10.0, ge=1.0, le=120.0)
  rpc_timeout: float = Field(30.0, ge=1.0, le=300.0)
  insert_timeout: float = Field(60.0, ge=1.0, le=600.0)
  flush_timeout: float = Field(60.0, ge=1.0, le=600.0)
  keep_alive_time_ms: int = Field(30000, ge=5000, le=300000)
  keep_alive_timeout_ms: int = Field(10000, ge=1000, le=60000)
  ```
- `service/settings_service.py`：
  - 将 `"milvus"` 加入 `OPEN_GROUPS`，并新增 `MILVUS_EDITABLE = {"connect_timeout", "rpc_timeout", "insert_timeout", "flush_timeout", "keep_alive_time_ms", "keep_alive_timeout_ms"}`（对齐 `EMBEDDING_EDITABLE` 白名单机制！）；其余字段（含密码/host/collection_name）拒绝通过设置 API 修改。
- `ui/js/settings.js`：增加「Milvus 超时与保活」编辑分组（前端校验范围与 Pydantic 一致）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/milvus_client.py`**
   - 给 `get_milvus_client()` 与 `ensure_collection()` 添加双检锁（`threading.Lock` 保护同步单例，供 `30` 演进为 `asyncio.Lock`）。
   - `ensure_collection(force_refresh: bool = False)`：若 `self._collection is not None and not force_refresh`，直接缓存返回（零公网控制面 RPC）；遇集合不存在/被重建异常时自动触发 1 次 `force_refresh=True`。
   - 所有 RPC 每次调用**现读 `get_config().milvus` 最新超时值**（确保热配置**即时生效**无需重启！），`connect` 透传 gRPC keepalive 参数。
   - **禁止裸建连接**：将 `search_service.py`、`pipeline_service.py`、`doctype_router.py` 中的 `MilvusClient().connect()` 全部改为 `get_milvus_client()` 单例调用。

2. **`service/settings_service.py`**：
   - 在字段校验逻辑中加入 `MILVUS_EDITABLE` 白名单检查；若 `keep_alive_*` 发生变更，通过 `05` 的 `on_config_swapped` 回调标记客户端按需重连生效（超时参数本就是每次调用现读，即时生效）。

### 3.4 兼容性与防踩坑注意事项
- 确认 `pymilvus 2.6.8` 的 `connections.connect` 支持 gRPC channel options（如 `grpc_options={"grpc.keepalive_time_ms": ..., "grpc.keepalive_timeout_ms": ...}`）并在单测中实测参数透传不报错（阶段 2 若评估 `AsyncMilvusClient` 需单独验证）。
- 严格校验设置 API 拒绝修改 `milvus.password`/`milvus.host`/`milvus.collection_name`（维持安全边界）。

## 四、测试计划与验收标准

1. **热配置白名单测试**：
   - `PATCH /settings/config` 修改 `milvus.rpc_timeout=45` 成功并立即被下次 RPC 读取；
   - `PATCH /settings/config` 尝试修改 `milvus.host` 或 `milvus.password` 返回 **400/422 拒绝**。
2. **双检缓存验证**：连续调用 10 次 `ensure_collection()`，断言远端 `has_collection`/`load` 控制面 RPC 仅执行 **`1` 次**。
3. **超时生效测试**：mock 远端挂载超时，断言所有 RPC 调用签名均携带对应分级 `timeout` 参数。
4. **量化验收红线**：零裸 `MilvusClient().connect()`；Milvus 超时热更即时生效；非白名单字段 100% 拒绝。
