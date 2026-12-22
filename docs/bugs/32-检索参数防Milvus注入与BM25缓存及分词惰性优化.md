# 32 · 检索参数防 Milvus 注入与 BM25 缓存及分词惰性优化（对应评估编号 #35）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `32 / 57`（第 4 波：公网 Milvus 纯异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#35` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：`SearchRequest` 严格校验 + Milvus `expr` 安全转义 + 表格子块 65535 字节截断 + BM25 索引缓存到 snapshot 且线程化 + Rerank 候选上限 + tokenizer 惰性估算与加锁 |
| 前置依赖 | `30-Milvus全链路迁移AsyncMilvusClient与移除强制flush.md` |
| 后续受影响任务 | `42`、`46`、`53` |

## 一、问题描述与精确代码定位

- `utils/milvus_client.py:88, 293, 328, 391`：`expr = f'file_id == "{file_id}"'` 直接拼接未转义；`chunk_content` 列上限为 `VARCHAR(65535)` 字节。
- `model/schemas.py:1066-1070` & `service/search_service.py:30-56`：`SearchRequest.top_k` 无上界、`query` 无长度上限且全文打日志、`file_id` 无字符白名单。
- `service/subchunk_service.py:65`：大表格子块原样保留，未按 UTF-8 字节截断至 `<= 65535`。
- `service/bm25_search.py:66-142`：每次检索全量重新正则分词与建 2-gram 倒排，并在 `documents` 中保留无用原始 token 列表；`candidate_only=True` 不截断 `top_k`。
- `service/extraction_service.py:2426-2430, 2499-2506, 2806, 4421` & `blue_print/extraction_router.py:786`：抽取链路直接在事件循环主线程同步跑 `search_bm25`，且无上限候选直传 Rerank（按 keyword 串行）。
- `utils/tokenizer.py:65-97, 119-155`：`get_encoding` `lru_cache` 无并发锁；`truncate_text_to_tokens` 退格循环最坏 $O(K \cdot \text{max\_tokens})$。
- `utils/llm_client.py:136-142, 264-270, 298-304, 442-447` & `utils/vl_client.py:96-102`：即使上游已返回真实 `usage`，仍急切执行 `estimate_messages_tokens` + `count_tokens`。
- `utils/rerank_client.py:31`：`retry_count=0` 会跳过循环静默返回 `[]`。

## 二、根因、触发条件与实证影响

1. **Milvus 过滤表达式注入（`N05`）**：传入 `file_id='a" or file_id != "'` 直接拼出 `file_id == "a" or file_id != ""`，绕过文件隔离边界或触发语法错 500；`top_k=999999` 校验通过。
2. **大表格超 65535 字节致整文件向量化失败**：含 HTML 标签/英文的超长表格子块直接触发 Milvus `insert` 报错。
3. **BM25 主循环反复建索引 + Rerank 过载**：每个字段（叠加 `empty_retry`）重复在主线程分词建索引，且 `candidate_only=True` 把成百上千条候选全量塞给 Rerank API 触发 400/413。
4. **分词浪费 CPU 与冷加载竞态**：每次 LLM/VL 响应即使有真实 `usage` 也白跑一遍全量 JSON 序列化 + BPE 编码。
5. **实证依据**：`N05` 实证注入表达串与 `top_k=999999` 通过校验；其余静态逐行核实。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持对外 `/search`、BM25 与 `record_token_usage` 契约兼容。
- 安全边界双保险：入口 Pydantic 白名单校验 + Milvus 底层 `json.dumps` 转义。

### 3.2 数据模型 / 配置变更
- 无 DDL 变更。
- `model/schemas.py` `SearchRequest` 收紧校验：
  - `query: str = Field(..., min_length=1, max_length=4000)`
  - `top_k: int = Field(10, ge=1, le=100)`
  - `file_id: Optional[str] = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")`
  - `score_threshold` 增加 `math.isfinite` 校验。

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/milvus_client.py` & `service/search_service.py`**：
   - 新增辅助函数 `_file_id_expr(file_id)`：`return f"file_id == {json.dumps(file_id, ensure_ascii=False)}"`（以及批量 `_file_ids_expr` 使用 `json.dumps` 列表）；
   - `search_service.py:30` 日志改为 `query[:200]`。

2. **`service/subchunk_service.py:65`**：写入/返回前增加 UTF-8 字节安全截断函数 `truncate_utf8_bytes(text, max_bytes=65535)`（不截断多字节 UTF-8 字符中间）。

3. **`service/bm25_search.py` & `service/extraction_snapshot.py`**：
   - 抽出轻量 `BM25Index`（只保存 `doc_lengths: list[int]`、`avgdl: float`、`postings: dict[str, list[tuple[int, int]]]`，**构建完毕立刻释放原始 token 列表**）；
   - 在 `FileExtractionSnapshot` 上懒构建并缓存 `bm25_index`；抽取链路全部改为经 `asyncio.to_thread` 构建与查询；
   - `candidate_only=True` 路径增加合理候选上限 `min(len(hits), max(top_k * 5, 50))` 防止打爆 Rerank。

4. **`utils/tokenizer.py` & `utils/llm_client.py` & `utils/vl_client.py` & `utils/rerank_client.py`**：
   - `get_encoding()` 使用模块级 `threading.Lock()` 保护冷加载；
   - `truncate_text_to_tokens()` 改用二分搜索或 `encode_ordinary` 一次性切片解码（消除 $O(K \cdot \text{max\_tokens})$ 逐 token 重编码）；
   - `record_token_usage()` 新增惰性参数（或调用点先判 `if not has_actual_usage(usage):` 再估算 `estimated_prompt/completion`），常规带 `usage` 的上游响应零多余 BPE 编码！
   - `rerank_client.py:31` 修正为 `attempts = max(1, int(retry_count or 1))`。

### 3.4 兼容性与防踩坑注意事项
- 若有 `SearchRequest` 单元测试使用 `top_k > 100` 或带特殊字符测试 ID，需对齐新安全边界。
- `BM25Index` 在 `FileExtractionSnapshot` 构建后是纯只读对象，跨多线程 `to_thread` 并发查询完全线程安全。

## 四、测试计划与验收标准

1. **回归 `N05` 注入与边界测试**：向 `POST /search` 传入 `file_id='a" or file_id != "'` 或 `top_k=500` 或 `query=""`，断言均返回 **HTTP 422**；直接调 `_file_id_expr` 验证引号被安全转义。
2. **UTF-8 截断测试**：对 80 KB 中文+emoji 表格子块截断后断言 `len(s.encode("utf-8")) <= 65535` 且无乱码解码错误。
3. **BM25 缓存验证**：同一文档连续执行 10 个 BM25 字段抽取，断言建索引函数仅执行 `1` 次；`candidate_only=True` 对 1000 命中文档传给 Rerank 的候选数受上限保护。
4. **惰性估算测试**：上游返回完整 `usage` 时，断言 `estimate_messages_tokens` 调用次数为 **`0`**。
5. **量化验收红线**：零 Milvus 表达式注入面、零超 65535 字节写入失败、零多余 BPE 估算。
