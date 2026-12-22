# 31 · Embedding 批次 TaskGroup 收尾与流式分批写向量（对应评估编号 #32）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `31 / 57`（第 4 波：公网 Milvus 纯异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#32` |
| 严重级别 | `P1` |
| 来源 | `延续 E11 + 深化` |
| 最终采纳方案 | 方案 A：`asyncio.TaskGroup` 确保失败取消并等待全部子批次 + 固定宽度 worker 队列流式截断 + 攒批即异步写 Milvus 并释放内存 + 截断报错响应体日志 |
| 前置依赖 | `04-并发限流器跨线程热更修复与局部池引用计数.md`、`08-全局共享HTTP连接池与统一退避及联网搜索限流.md`、`30-Milvus全链路迁移AsyncMilvusClient与移除强制flush.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `utils/llm_client.py:412-485`（`get_embeddings`）：
  - `:478-480` `await asyncio.gather(*tasks)` 默认在首个异常时立刻抛错但不取消其余子任务；
  - `:418` 与 `:482-483` 异常穿透后关闭共享客户端/注销 limiter，其余仍在跑或退避的批次成为孤儿任务；
  - `:424` 进入限流器前在单 tick 内同步对全部子块执行 `truncate_text_to_tokens`；
  - `:445` API 已返回真实 `usage` 仍重复估算 token；
  - `:460` 记录 `e.response.text` 未截断长度（遇大 HTML 502 页刷爆日志）。
- `service/embedding_service.py:36-40, 82-99`：先收齐全部 20,000 × 4096 维 `embeddings`（纯 Python 堆 **2.5–3 GB**），再一次性行转列提交 Milvus。

## 二、根因、触发条件与实证影响

1. **孤儿批次继续跑与报错风暴（`E11`）**：任一批次失败（4xx/重试耗尽）后，其余批次仍在后台继续发请求或争抢 `global_embedding` 令牌，并在客户端关闭后触发大量 `Task exception was never retrieved`。
2. **主循环同步截断冻结**：20,000 子块一次切 625 个协程并同步跑完 20,000 次 `truncate_text_to_tokens`，同时驻留全部 payload。
3. **4096 维全量驻留内存**：大文件向量化期间单文件即可吃掉 2.5–3 GB 堆内存，4 管线并发极易 OOM。
4. **实证依据**：**已复现 `E11`**（首批抛错后共享客户端已关闭，另 **7 个批次**仍存活未结束）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 借助 `08` 的共享 `model_client` 与 `04` 的 `task_limiter_scope`，彻底杜绝孤儿批次与早关连接。
- 向量化与写入流式衔接：每完成 1 个 Milvus 插入窗口（如 1,000 条）立即异步写入并释放浮点列表内存，将峰值内存降至原来的 **~1/10**。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `utils/config.py` `EmbeddingConfig` 可选新增 `milvus_flush_window: int = Field(1000, ge=100, le=5000)`（内部流水线每攒满多少条即触发一次异步 Milvus `insert`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/llm_client.py`（`get_embeddings`）**
   - 改为固定宽度 worker 池（worker 数 = `min(len(batches), task_embedding_limit)`）消费 `asyncio.Queue` 中的批次索引，包裹在 `async with asyncio.TaskGroup() as tg:` 中（并用 `04` 的 `task_limiter_scope`）；任一批次失败时 `TaskGroup` **自动取消并等待全部兄弟 worker 完全退出**后才向上抛 `ExceptionGroup`（可解包抛出首个业务异常保持调用契约兼容）。
   - 文本截断放入 worker 真正取出该批后执行（并走 `asyncio.to_thread`），避免单个 tick 内全量截断阻塞主循环。
   - 错误日志截断：`e.response.text[:500]`。
   - 仅当 API 未返回 `usage` 时才估算 token（联动 `32`）。

2. **`service/embedding_service.py`**
   - 将全量 `embed → 全量 submit` 改为**窗口流水线**：按 `milvus_flush_window`（如每 1,000 条子块）分片：
     1. 写入前先 `await milvus_client.delete_by_file_id(file_id)` 清理可能的旧残余；
     2. 逐片调 `get_embeddings(...)` → 立即 `await milvus_client.insert(window_rows)` → 释放本片 `embeddings` 引用；
     3. 任一片段失败（含取消）立即尽力调用 `delete_by_file_id(file_id)` 清理前序已写入片段，防止残缺脏向量！
   - 若外部调用方仍直接调用 `get_embeddings(texts)` 要求返回完整列表，保留原函数签名与返回契约，新增内部 `embed_windows(...)` 供 `embedding_service` 流式消费。

### 3.4 兼容性与防踩坑注意事项
- `asyncio.TaskGroup` 抛出的 `ExceptionGroup` 须注意在外层捕获并按原调用方期望解包首个子异常（否则现有 `except httpx.HTTPStatusError` 或 `pytest.raises` 可能失效！）。
- 注意确保所有写入窗口共用 `run_version` 检查（联动 `14`），避免过期任务继续写 Milvus。

## 四、测试计划与验收标准

1. **回归 `E11` 零孤儿批次测试**：模拟 8 个并发批次中第 1 批抛 `ValueError`，断言异常返回时刻其余 7 个任务**全部处于 `cancelled/done` 状态**（`pending_batches == 0`），零 `Task exception was never retrieved` 告警。
2. **流式窗口内存与失败回滚测试**：对 5,000 条子块设 `milvus_flush_window=1000`，模拟第 3 个窗口写入失败，断言：前 2 窗口已触发 `insert`、失败后立即触发 `delete_by_file_id` 清理脏数据。
3. **日志截断测试**：返回 100 KB HTML 502 错页，断言错误日志中响应体被截断至 `<= 500` 字符。
4. **量化验收红线**：`E11` 孤儿批次数 `== 0`；20,000 子块向量化峰值内存较改造前下降 `>= 70%`。
