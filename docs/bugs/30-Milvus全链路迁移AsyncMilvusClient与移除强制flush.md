# 30 · Milvus 全链路迁移 AsyncMilvusClient 与移除强制 flush（对应评估编号 #28）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `30 / 57`（第 4 波：公网 Milvus 纯异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#28` |
| 严重级别 | `P0` |
| 来源 | `延续 P1-5 + 深化` |
| 最终采纳方案 | **方案 B1（纯 `AsyncMilvusClient`）**：利用 `pymilvus 2.6.8` 原生 `AsyncMilvusClient` 全链路纯异步化；`search_candidates()` 改用 `search(limit/offset)` 替代 `search_iterator`；移除 `insert` 末尾强制 `flush()`；失败尽力回滚脏批 |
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
4. **实证依据**：**已复现 `E12`**（150ms 同步 `insert` 使 10ms 定时器延迟至 `150.9ms`）；**已复现 `E03`**（纯 `analyzing` 重试仍连接 Milvus 1 次）。已现场核实 `pymilvus 2.6.8` 原生具备 `AsyncMilvusClient`（支持 `insert/search/query/delete/load_collection/has_collection/describe_collection/flush/close` 且全部带 `timeout`，仅缺 `query_iterator` 与 `search_iterator`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束（按用户确认选定 B1）
- 全仓彻底迁移至 **纯 `AsyncMilvusClient`**，无需再维护同步 gRPC 客户端和专用 Milvus 线程池！
- 随着 `29` 移除了 `query_iterator`，唯一需要替代的是 `search_candidates()` 中的 `search_iterator`，改用 `AsyncMilvusClient.search()` + 分批 `limit/offset`（受最大候选上限保护，例如 `max_candidates=2000`）。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更；沿用 `28` 的超时与 keepalive 热配置项。
- `MilvusConfig` 可选新增 `consistency_level: Literal["Strong", "Session", "Bounded", "Eventually"] = "Bounded"`。

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/milvus_client.py`（全面异步化重构）**
   - 内部持有 `self._async_client: AsyncMilvusClient | None = None` 与 `self._lock = asyncio.Lock()`。
   - 构建连接 `uri = f"http://{cfg.host}:{cfg.port}"`（若配置支持 https/tls 可透传），传入 `user`、`password`、`timeout=cfg.connect_timeout` 与 gRPC keepalive options。
   - 全部核心方法改为 `async def` 并显式透传 `28` 的分级热超时：
     - `ensure_collection(force_refresh=False)`：`has_collection` / `describe_collection` / `create_collection` / `create_index` / `load_collection`（带双检锁与缓存）；
     - `insert(rows)`：继续沿用 32 MiB 保守分批逻辑 `plan_insert_batches`，**移除末尾强制 `flush()`**；捕获任一批次异常时，尽力执行 `await self.delete_by_file_id(file_id)` 清理前序脏批后再上抛！
     - `search(query_vectors, top_k, file_id=None, ...)`：透传 `consistency_level` 与 `timeout=cfg.rpc_timeout`；
     - **`search_candidates(query_vector, file_id, max_candidates, score_threshold, ...)`**：改用 `AsyncMilvusClient.search` 循环分页（如每页 `batch=200`, `offset=0, 200, ...`），边拉边按 `score_threshold` / `score_ratio` 早停，彻底摆脱 `search_iterator`！
     - `delete_by_file_id(file_id)` 与 `delete_by_file_ids(file_ids)`（每批 100 个拼接转义表达式）。
     - `close()`：调用 `await self._async_client.close()`，接入 `app.py` `lifespan` 关闭。

2. **全部调用点切换 `await`**：
   - `service/embedding_service.py:99`
   - `service/search_service.py:44-53`
   - `service/extraction_service.py:1998-2012`（不再需要 `asyncio.to_thread`）
   - `service/pipeline_service.py:833-874, 1333-1377`：**仅当 `stage in ("parsing", "tableing", "chunking", "embedding")` 且类型开启向量化时**才调用 `delete_by_file_id`（纯 `extracting`/`analyzing` 重试零 Milvus 调用！）。
   - `blue_print/doctype_router.py`（配合 `11` 提交后批量异步清理）。

### 3.4 兼容性与防踩坑注意事项
- **Milvus `offset + limit` 硬上限**：Milvus 服务端默认 `offset + limit <= 16384`；`search_candidates` 必须对 `max_candidates` 封顶（如 `<= 2000`），且在满足 `max_results` 父块去重数或分数跌破 `score_ratio * best_score` 时立即早停。
- **立即可见性**：移除强制 `flush()` 后，写入完成立刻检索若需确保可见，可使用 `consistency_level="Session"`（或依赖 Milvus 2.x growing segment 默认 `Bounded` 约 1–3s 可见）。
- 注意检查 `service/init_service.py` 建表/启动检查逻辑同步切为 `await`。

## 四、测试计划与验收标准

1. **回归 `E12` 非阻塞测试**：注入 150ms 异步模拟 `insert`，10ms 定时器必须在 `~10–15ms` 内准时触发（零事件循环阻塞）。
2. **回归 `E03` 纯分析零 Milvus 调用测试**：执行 `retry/analyzing` 与 `retry/extracting`，断言 Milvus 连接/删除调用次数均为 **`0`**。
3. **分批写入失败回滚测试**：模拟 3 批 `insert` 中第 2 批抛错，断言自动触发 `delete_by_file_id` 清理第 1 批脏向量。
4. **`search_candidates` 分页早停测试**：验证按分数下降在达到 `score_ratio` 阈值或父块上限后立即停止翻页，不再使用 `search_iterator`。
5. **真实 Milvus 联调验证（如在隔离 collection）**：验证 `AsyncMilvusClient` `insert` → 不调用 `flush()` → `search` 立即可查且 gRPC keepalive 无报错。
6. **量化验收红线**：全仓零同步 `pymilvus` `Collection`/`connections` 业务调用；零 `insert` 强制 `flush()`；零 `E12` 阻塞。
