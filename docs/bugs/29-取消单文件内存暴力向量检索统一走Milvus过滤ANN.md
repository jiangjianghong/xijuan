# 29 · 取消单文件内存暴力向量检索统一走 Milvus 过滤 ANN（对应评估编号 #29）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `29 / 57`（第 4 波：公网 Milvus 纯异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#29` |
| 严重级别 | `P0` |
| 来源 | `延续 E16 + 重大新发现` |
| 最终采纳方案 | **方案 B**：取消应用层单文件内存暴力向量索引拉取（移除 `query_iterator` 全量拉取与 `np.array` 矩阵），统一走 Milvus 服务端按 `file_id` 过滤的 ANN 检索 |
| 前置依赖 | `28-Milvus超时热配置项扩展与连接单例加锁缓存.md` |
| 后续受影响任务 | `30`、`39`、`50` |

## 一、问题描述与精确代码定位

- `service/file_vector_index.py:72`：`l2_normalize()` 非原地拷贝矩阵（再分配一份 327 MB）。
- `service/file_vector_index.py:109-118`：`select_parent_hits()` 在事件循环主线程执行 `(20000, 4096) @ (4096,)` 与 Python `zip`。
- `service/file_vector_index.py:136-166`：`_drain_iterator()` 拉空全部 `query_iterator` 后才判断 `len(rows) > limit`。
- `service/file_vector_index.py:189, 197-209`：只把网络拉取放进 `to_thread`，却把 `np.array` 拆箱与 `l2_normalize` 留在主事件循环线程执行。
- 调用点：`service/extraction_snapshot.py:141`、`service/extraction_service.py:1961`、`xijuan_agent/tools.py:575`。

## 二、根因、触发条件与实证影响

1. **巨额堆内存与 OOM（`E16`）**：4096 维下 pymilvus 返回 `list[float]` 约 `131 KB/条`。20,000 条单文件瞬时峰值：Python `rows` **2.62 GB** + `np.array` **327 MB** + 归一化副本 **327 MB** ≈ **3.3 GB**（4 管线并发 ≈ **13 GB**！）。超限 10 万子块文件会先拉入 ~13 GB 内存后再丢弃降级。
2. **主循环硬冻结（`N11`）**：实测仅 **4,000 × 4096 行**，`load_ms = 549.2 ms`，10ms 定时器被硬冻结至 **549.2 ms**；满阈值 20,000 行约冻结单进程主循环 **2.75 秒**！
3. **跨请求无 singleflight 惊群**：多用户 Agent 对话或调试并发命中同大文件时，重复经公网拉取数百 MB 原始浮点向量。
4. **附加重大收益（联动 `30`）**：移除 `file_vector_index.py` 的全量拉取后，全仓再无任何 `query_iterator` 依赖，直接打通 `30` 全面迁移至 `pymilvus 2.6.8` 原生 `AsyncMilvusClient`！

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 彻底取消在应用进程内存中拉取、缓存全量 4096 维浮点矩阵的路径；向量相似度计算**100% 交由 Milvus 服务端完成**。
- 保持对外检索结果结构（命中父块、子块、最高分、按分数排序与 `score_ratio` 阈值过滤）完全兼容。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `MilvusConfig` 标记 `max_bruteforce_subchunks` 为兼容弃用字段（保留字段定义避免加载旧 `config.yaml` 报未知字段错，默认值与文档注明已停用内存暴力路径；并可新增可选 `ann_nprobe: int = Field(64, ge=8, le=4096)` 调优服务端过滤 ANN 召回率）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/extraction_snapshot.py` & `service/extraction_service.py`**
   - 移除 `load_extraction_snapshot()` 中调用 `load_file_vector_index()` 拉取全量向量矩阵的逻辑（不再向 `FileExtractionSnapshot` 挂数百 MB 浮点数组）；
   - `vector_db` 检索路径（`extraction_service.py:1947-2025`）统一走 `_search_vector_db_ann()`（传入 `file_id` 过滤表达式、足够宽的 `candidate_limit` 与 `score_ratio`/`max_results` 在应用层去重聚合父块）。
   - 注意针对 `IVF_FLAT` 过滤小集合场景，适当放大 `search_params={"metric_type": ..., "params": {"nprobe": max(64, cfg.ann_nprobe)}}` 或使用 Milvus `hints="iterative_filter"`（核实 Milvus 服务端版本支持），避免小文件召回率偏低。

2. **`xijuan_agent/tools.py:569-582, 687-701`**
   - 移除 `AgentFileContext` 中缓存的 `FileVectorIndex`（同步消除单轮 ~6.5 GB 内存爆炸，联动 `50`）；统一直接调 Milvus 服务端过滤 ANN 检索。

3. **`service/file_vector_index.py`**
   - 移除 `query_iterator` 全量拉取、`np.array` 转换与 `l2_normalize` 大矩阵代码；保留兼容薄壳/只读父块映射工具（或确认无外部依赖后归档删除），同步排查关联单测。

### 3.4 兼容性与防踩坑注意事项
- **召回率回归必做**：在测试集（如 10 个包含 `vector_db` 字段的真实业务 PDF）上对比改造前后 Top-K 父块命中率与抽取准确率；若 `IVF_FLAT` 在特定 `nlist=4096` 下小文件召回不足，调高 `nprobe`（如 `128–256`）或为 `file_id` 在 Milvus 集合开启标量索引（`create_index("file_id")` / `partition_key`）。
- 确保 `config.yaml` 中现有 `max_bruteforce_subchunks: 20000` 不会触发 Pydantic 校验错误。

## 四、测试计划与验收标准

1. **内存与冻结归零验证**：
   - 执行 4 路并发 `vector_db` 抽取 + Agent 多文件向量搜索，断言应用层零 `query_iterator` 调用、单文件向量阶段内存增量 `<10 MiB`（对比原先 3.3 GB）、主循环定时器延迟 `<15ms`。
2. **召回率对比验证**：
   - 选取典型小/中/大文档跑抽取对比，验证命中父块召回率满足业务预期（如 `>= 95%` 匹配原精确结果）。
3. **旧配置兼容测试**：加载包含 `max_bruteforce_subchunks: 20000` 的 `config.yaml` 不报错。
4. **量化验收红线**：应用进程零全量浮点矩阵加载、零 `N11` 主循环冻结、`E16` 问题从根源彻底消失。
