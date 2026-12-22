# 30 · Milvus 有界线程池异步化与移除强制 flush（及实验类 AsyncMilvusClient 演进门禁）（对应评估编号 #28）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `30 / 57`（第 4 波：公网 Milvus 异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#28` |
| 严重级别 | `P0` |
| 来源 | `延续 P1-5 + 深化` |
| 最终采纳方案 | **两阶段方案**：**阶段 1（立即落地）**引入有界专用 `ThreadPoolExecutor` 异步封装同步 `pymilvus` 调用（零实验 SDK 风险，100% 兼容 `29` 小文件精确路径与现有迭代器）+ 移除 `insert` 末尾强制 `flush()` + 失败尽力回滚脏批 + 纯分析零连接 Milvus；**阶段 2（可选演进）**仅经独立 PoC 压测验证后才替换内部执行层为 `AsyncMilvusClient` |
| 前置依赖 | `28-Milvus超时热配置项扩展与连接单例加锁缓存.md`、`29-取消单文件内存暴力向量检索统一走Milvus过滤ANN.md` |
| 后续受影响任务 | `31`、`32`、`50` |

## 一、问题描述与精确代码定位

- `service/embedding_service.py:99`：`submit_to_milvus()` 主事件循环同步调用 `insert()` 与 `flush()`。
- `service/search_service.py:44-53`：`/search` 主循环同步 `connect`/`ensure_collection`/`search`。
- `service/pipeline_service.py:833-874, 1333-1377`：`run_from_stage*` 主循环同步连 Milvus 与删向量（即使只重试 `extracting`/`analyzing` 也先无条件连 Milvus）。
- `blue_print/doctype_router.py:541-545`：级联删除串行同步删向量。
- `service/extraction_service.py:1998, 2005`：冷启动同步初始化；`search_candidates` 依赖 `search_iterator`。
- `utils/milvus_client.py:240-262`：多批 `insert` 末尾强调 `collection.flush()`，且第 $K$ 批失败不清理前 $K-1$ 批脏向量。

## 二、根因、触发条件与实证影响

1. **同步 gRPC 冻死事件循环**：20,000 × 4096 维向量切 ~11 批 × 32 MiB 经公网同步 `insert` + `flush()`，可冻结整个单进程事件循环数秒至数分钟。
2. **强制 `flush()` 制造写入风暴**：并发写入时每次 `insert` 都强刷磁盘 segment，诱发服务端大量小 segment 与 Compaction/索引重建风暴。
3. **部分写入脏向量**：第 $K$ 批失败后前 $K-1$ 批残留 Milvus，数据库只标 `embedding_failed`。
4. **实证依据**：**已复现 `E12`**（150ms 同步 `insert` 使 10ms 定时器延迟至 `150.9ms`）；**已复现 `E03`**（纯 `analyzing` 重试仍连接 Milvus 1 次）。已现场核实 `.venv` 中 `pymilvus 2.6.8` 的 `AsyncMilvusClient` 文档明确标注为 **`EXPERIMENTAL`**（`AsyncMilvusClient is an EXPERIMENTAL class which only provides part of MilvusClient's methods`，且缺失 `query_iterator` 与 `search_iterator`），不宜直接一步全切生产主链路。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- **稳妥分两阶段落地，规避实验 SDK 生产风险**：
  - **阶段 1（立即落地，主实施路径）**：统一对外暴露 `async def` 接口，内部使用**有界专用线程池 `ThreadPoolExecutor(max_workers=cfg.thread_pool_size, thread_name_prefix="milvus-io")`**（默认 `8`）执行同步 `pymilvus` 调用；**移除 `insert` 末尾强制 `flush()`**、失败尽力回滚脏批、消除纯 `extracting`/`analyzing` 重试对 Milvus 的连接。该方案零实验类风险，且 100% 兼容 `29` 的小文件精确路径（`query_iterator`）与现有 `search_iterator`。
  - **阶段 2（可选演进，需 PoC 门禁）**：仅当独立 PoC 压测验证 `AsyncMilvusClient`（或未来 `pymilvus` 稳定版异步客户端）在公网断链重连、超时、分页检索均稳定无缺陷后，才在 `utils/milvus_client.py` 内部替换执行层；由于阶段 1 已对外统一为 `async def`，届时所有业务调用方**零改动无缝切换**。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更；沿用 `28` 的超时与 keepalive 热配置项。
- `MilvusConfig` 可选新增：
  - `thread_pool_size: int = Field(8, ge=1, le=64)`（阶段 1 有界专用线程池上限，防止公网 Milvus 抖动时耗尽 asyncio 默认共享线程池！）
  - `consistency_level: Literal["Strong", "Session", "Bounded", "Eventually"] = "Bounded"`

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/milvus_client.py`（阶段 1：有界线程池异步封装 + 去强制 `flush()`）**
   - 维护懒初始化的专用 `self._executor = ThreadPoolExecutor(max_workers=cfg.thread_pool_size, thread_name_prefix="milvus-io")`（与 `threading.Lock` 保护的单例同步客户端配合），提供统一辅助 `async def _run_in_executor(fn, *args, **kwargs)`。
   - 全部核心方法对外改为 `async def` 并显式透传 `28` 的分级热超时：
     - `ensure_collection(force_refresh=False)`：带双检锁与缓存，放进专用线程池；
     - `insert(rows)`：继续沿用 32 MiB 保守分批逻辑 `plan_insert_batches`，**移除末尾强制 `flush()`**；捕获任一批次异常时，尽力执行 `await self.delete_by_file_id(file_id)` 清理前序脏批后再上抛！
     - `search(query_vectors, top_k, file_id=None, ...)`：透传 `consistency_level` 与 `timeout=cfg.rpc_timeout`；
     - `search_candidates(...)`：阶段 1 继续安全复用 `search_iterator`（在专用线程池中运行并透传 `timeout` 与早停上限）；若未来进入阶段 2 切换 `AsyncMilvusClient`，再改用 `search(limit/offset)` 替代并受 `offset + limit <= 16384` 约束。
     - `delete_by_file_id(file_id)` 与 `delete_by_file_ids(file_ids)`（每批 100 个拼接转义表达式）。
     - `close()`：在 `app.py` `lifespan` 关闭时安全 `executor.shutdown(wait=False, cancel_futures=True)` 并释放连接。

2. **全部调用点切换 `await`**：
   - `service/embedding_service.py:99`
   - `service/search_service.py:44-53`
   - `service/extraction_service.py:1998-2012`（统一走 `await client.search(...)` / `await client.search_candidates(...)`，不再散落裸 `asyncio.to_thread` 挤占默认线程池）
   - `service/pipeline_service.py:833-874, 1333-1377`：**仅当 `stage in ("parsing", "tableing", "chunking", "embedding")` 且类型开启向量化时**才调用 `delete_by_file_id`（纯 `extracting`/`analyzing` 重试零 Milvus 调用！）。
   - `blue_print/doctype_router.py`（配合 `11` 提交后批量异步清理）。

### 3.4 兼容性与防踩坑注意事项
- **为什么用专用有界线程池而非默认 `asyncio.to_thread`**：公网 Milvus 抖动时，裸 `asyncio.to_thread` 会把事件循环共享的默认线程池占满，进而拖死文件 I/O、PyMuPDF、`tiktoken` 等所有其他线程任务；专用 `milvus-io` 线程池可做到故障域彻底隔离。
- **立即可见性**：移除强制 `flush()` 后，写入完成立刻检索若需确保可见，可使用 `consistency_level="Session"`（或依赖 Milvus 2.x growing segment 默认 `Bounded` 约 1–3s 可见）。
- **阶段 2 准入门禁**：启动 `AsyncMilvusClient` PoC 前须核实 `pymilvus` 新版本是否已摘除 `EXPERIMENTAL` 标注，并实测公网断链重连与并发超时稳定性。
- 注意检查 `service/init_service.py` 建表/启动检查逻辑同步切为 `await`。

## 四、测试计划与验收标准

1. **回归 `E12` 非阻塞测试**：注入 150ms 模拟同步 `insert` 到 `milvus-io` 专用线程池，10ms 事件循环定时器必须在 `~10–15ms` 内准时触发（零事件循环阻塞），且同时运行的普通 `asyncio.to_thread` 任务不受 Milvus 线程池打满影响。
2. **回归 `E03` 纯分析零 Milvus 调用测试**：执行 `retry/analyzing` 与 `retry/extracting`，断言 Milvus 连接/删除调用次数均为 **`0`**。
3. **分批写入失败回滚测试**：模拟 3 批 `insert` 中第 2 批抛错，断言自动触发 `delete_by_file_id` 清理第 1 批脏向量。
4. **移除强制 `flush()` 验证**：验证 `insert` 成功路径零 `flush()` 调用，且在隔离 collection 中 `insert` → `search` 可见性符合 `consistency_level` 预期。
5. **量化验收红线**：主事件循环零同步 `pymilvus` 调用；零挤占默认 `asyncio` 共享线程池；零 `insert` 强制 `flush()`；零 `E12` 阻塞；零生产启用未验证的 `EXPERIMENTAL` `AsyncMilvusClient`。
