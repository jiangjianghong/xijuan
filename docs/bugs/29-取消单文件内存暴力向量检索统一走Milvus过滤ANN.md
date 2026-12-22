# 29 · 单文件精确向量检索内存线程治理与 ANN 语义对齐（对应评估编号 #29）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `29 / 57`（第 4 波：公网 Milvus 线程池异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#29` |
| 严重级别 | `P0` |
| 来源 | `延续 E16 + 重大新发现` |
| 最终采纳方案 | **保留小文件精确路径（修净 OOM 与主循环阻塞）+ 大文件与 Agent 多文件走语义对齐后的 Milvus 过滤 ANN**；降阈值并先计数/边拉边截断、`np.array` 与原地 L2 归一化全入 `to_thread`、Agent 移除 20 份常驻矩阵、补齐 `_search_vector_db_ann` 的父块去重与 `score_ratio` 口径（待真实业务集召回率回归达标后，可经阈值置 `0` 切换全 ANN） |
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
4. **为什么不直接一刀切砍掉精确路径**：`service/file_vector_index.py:3-8` 明确记录了单文件精确路径的来由——当前集合采用 `IVF_FLAT (nlist=4096, nprobe=16)`，单文件过滤仅探 `0.4%` 的簇，会**静默丢召回**；且对比 `service/extraction_service.py:1961-2025`，现有 `_search_vector_db_ann()` 在非 `candidate_only` 分支**未应用 `score_ratio`**，且先按子块 `top_k` 检索再去重父块会导致命中父块数缩水，与精确路径语义不等价。故最优策略是先**保留小文件精确路径并修净 OOM/主循环阻塞**，同时对齐 ANN 路径语义，把“全面切 ANN”作为召回回归达标后的可选配置切换！

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- **保留小文件精确路径（保障抽取召回零回退），同时彻底根除大文件 OOM、双份矩阵分配与主循环硬冻结**。
- 大文件（超出 `max_bruteforce_subchunks`）及 Agent 多文件检索一律走语义对齐后的 Milvus 服务端过滤 ANN，**禁止**跨请求或多文件常驻原始浮点向量矩阵。
- 仅在真实业务集完成 ANN 召回率回归验证确认不掉点后，才通过将 `max_bruteforce_subchunks` 设为 `0` 全面切至 ANN（无需二次改代码）。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `MilvusConfig` 调整/新增字段（支持热配置）：
  - `max_bruteforce_subchunks: int = Field(4000, ge=0, le=20000)`（由默认 `20000` 降为安全值 `4000`；`4000 × 4096 float32 ≈ 62.5 MiB` 单份矩阵峰值可控；设为 `0` 时关闭精确路径全走 ANN）
  - `ann_nprobe: int = Field(64, ge=8, le=4096)`（调优大文件过滤 ANN 召回率）

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/file_vector_index.py`（修净 OOM 与主循环冻结）**
   - **先计数/边拉边截断**：在 `_drain_iterator()` 拉取 `query_iterator` 前先执行轻量的计数查询（或**每批累加超 `limit` 立刻 `break` 并 `iterator.close()`**），严禁拉空 10 万条子块后再丢弃降级！
   - **全流程线程化 + 原地归一化**：将 `query_iterator` 拉取、`np.array(..., dtype=np.float32)` 拆箱、**原地 L2 归一化**（`matrix /= norms` 替代 `return matrix / norms`，砍半瞬时峰值内存！）及 `select_parent_hits()` 矩阵点积全部放入 `30` 提供的有界 Milvus 线程池执行，彻底消除 `N11` 主循环冻结。
   - **即时释放原始列表**：构造完 `np.ndarray` 后立刻释放 Python `list[float]` 中间引用，避免双份长期驻留。

2. **`service/extraction_snapshot.py` & `service/extraction_service.py`（短生命周期 + ANN 语义对齐）**
   - 单文件 `FileVectorIndex` 仅在当前文件抽取阶段按需加载并短生命周期使用，**不**在无关阶段预加载，也**不**跨请求常驻。
   - **修复 `_search_vector_db_ann()` 语义偏差**：对齐精确路径口径——扩大子块候选拉取量（避免同一父块多子块挤占 `top_k`）→ **按 `parent_chunk_id` 去重取最高子块分** → **应用绝对 `score_threshold`** → **应用 `score_ratio` 相对分差（非 `candidate_only` 分支补齐！）** → 按 `top_k`/`max_results` 截断；同时透传 `nprobe=max(64, cfg.ann_nprobe)`（若服务端支持则评估 `hints="iterative_filter"`）。

3. **`xijuan_agent/tools.py:569-582, 687-701`（彻底移除 Agent 20 份常驻矩阵）**
   - 移除 `AgentFileContext` 中缓存 20 份 `FileVectorIndex` 的代码（消除单轮 ~6.5 GB 内存爆炸，联动 `50`）；Agent 多文件向量搜索统一直接走语义对齐后的 Milvus 过滤 ANN 检索。

### 3.4 兼容性与防踩坑注意事项
- **召回率回归门禁**：如需将 `max_bruteforce_subchunks` 调至 `0` 全面下线精确路径，必须在真实业务集（至少 10 个含 `vector_db` 字段的 PDF）上验证 Top-K 父块命中率与字段抽取准确率均无回退。
- 小文件精确路径依赖 `query_iterator`，与 `30` 阶段 1（有界 `ThreadPoolExecutor` 异步封装同步 `pymilvus`）天然 100% 兼容，不会触发实验类 `AsyncMilvusClient` 的接口缺失限制。

## 四、测试计划与验收标准

1. **超限停拉与内存冻结归零验证**：
   - 构造超过 `max_bruteforce_subchunks`（4000）的大文件（如 10 万子块模拟数据），断言 `_drain_iterator()` 在超限后立即停拉切入 ANN，不拉空全集、不 OOM；
   - 在 4,000 × 4096 行精确路径压测中，断言 `np.array` 构建、原地 L2 归一化与点积均在后台线程运行，10ms 事件循环定时器延迟 `< 15ms`（消除 `N11`）；
   - 断言 Agent 20 文件并发向量搜索零 `FileVectorIndex` 常驻缓存。
2. **ANN 语义一致性与召回率验证**：
   - 单测验证 `_search_vector_db_ann()` 在非 `candidate_only` 分支下正确执行「父块去重（取最高子块分）→ 绝对阈值 → `score_ratio` → 截断」，与精确路径输出口径一致；
   - 小文件默认保留精确路径，召回率 **100% 零回退**；将 `max_bruteforce_subchunks=0` 时在测试集对比召回率达标后再评估默认切换。
3. **量化验收红线**：大文件超限即停、零双份矩阵拷贝、零 `N11` 主循环冻结、零 Agent 20 份矩阵常驻。
