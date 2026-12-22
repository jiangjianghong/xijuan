# 37 · 文本匹配默认字面量与 RE2 线性正则防 ReDoS（对应评估编号 #36）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `37 / 57`（第 5 波：抽取、分析、VL、文本计算与独立分析引擎） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#36` |
| 严重级别 | `P0` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：关键词默认字面量 + 显式正则模式引入 `google-re2` 线性时间引擎（或兼容降级超时检查）+ 缓存 `TextProjection` 与短路 `has_match()` |
| 前置依赖 | 无 |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `service/text_matching.py:44-51, 73-86, 152-163`：`compile_keyword()` 直接调标准库 `re.compile`（仅校验语法）；`TextProjection.spans()` 在主事件循环同步执行 `finditer`（`ignore_whitespace=True` 时还在投影文本与原文上跑两遍并先排序后 `yield`）。
- `service/extraction_service.py:1813`、`service/search_ranking.py:48-53, 69-70, 113`：对同一批 chunks 连续 **3 次**重建全量 `TextProjection`。

## 二、根因、触发条件与实证影响

1. **ReDoS 永久冻结单进程事件循环**：用户配置的 `keywords`/`section_pattern`/`table_match_keywords` 包含嵌套量词（如 `(a+)+b`、`(.*)*金额`、`(\d+\s*)+元`）时，在主事件循环同步触发指数级回溯，100% 占死主线程 CPU 致全站失联。
2. **重复投影与丧失短路能力**：`next(text.spans(...), None)` 在 `ignore_whitespace=True` 下仍会跑完投影全量正则与原文全量正则并排序后才返回首项；3 次重建 `array("Q")` 浪费大量内存与 CPU。
3. **实证依据**：**已实证 `N06`**（仅 24 字符 `'a'*23+'c'` 匹配 `(a+)+b` 耗时 **436.3 ms**；30 字符约 28 秒，35 字符约 15 分钟）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 默认安全：新增或常规关键词优先字面量匹配；确需正则时必须受线性时间引擎 `re2`（或严格超时）约束，**绝不允许不受控的回溯正则进入主事件循环**。
- 复用 `TextProjection` 缓存并补齐短路 `has_match()`。

### 3.2 数据模型 / 配置变更
- `pyproject.toml`：引入 `google-re2`（若 Windows 预编译轮子不可用，则备选 `regex` 库并强制 `timeout=0.5` + `to_thread`）。
- 保存字段配置时校验关键词长度上限（如 `<= 256`）与正则安全性（可先尝试 `re2.compile`；含不支持语法时明确提示或显式走受控超时 `regex`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/text_matching.py`**
   - 优先使用 `re2` 编译正则（`re2.compile(pattern, options)`）；`compile_keyword()` 对纯字面量（或显式 `use_regex=False`）走 `re.escape(keyword)` 线性编译。
   - 新增短路方法 `TextProjection.has_match(keyword, case_sensitive=True)`：直接调用 `pattern.search(...)` 命中即返回 `True`，不收集全量 spans 也不排序。
   - 大文档批量匹配（如 `search_context`/`search_rule`/`search_chunk_db`）配合 `to_thread` 执行避免阻塞事件循环。

2. **`service/extraction_snapshot.py` & `service/search_ranking.py` & `service/extraction_service.py`**
   - 在 `FileExtractionSnapshot` 上缓存按 `ignore_whitespace` 区分的 `chunk_projections`（仅构建一次），`search_chunk_db`、`compute_keyword_weights`、`score_segment` 全部复用同一份只读投影对象。

### 3.4 兼容性与防踩坑注意事项
- **存量正则兼容性排查**：在切换前用脚本扫描现有数据库中 `extraction_field` 的全部关键词/正则，确认是否存在依赖反向引用 `\1` 或前瞻 `(?=...)` 的表情表达式；若存在，仅对该极少数合法语法走 `regex`（带 `timeout=0.2` 且在 `to_thread` 执行），并拦截嵌套量词危险模式。
- 注意 `TextProjection` 在 `ignore_whitespace=True` 时缓存需控制仅对含空白忽略需求的文档构建。

## 四、测试计划与验收标准

1. **回归 `N06` 防 ReDoS 测试**：
   - 使用 `(a+)+b` 匹配 `'a'*49+'c'` 与 `'a'*100+'c'`，断言耗时 **`< 10ms`** 且主循环定时器无阻塞（无挂死）。
2. **存量功能回归**：`tests/test_text_matching.py`、`tests/test_search_ranking.py`、`tests/test_keyword_search_merge.py` 全部通过。
3. **投影复用验证**：spy `TextProjection.build`，单次 `search_chunk_db` + `ranking` 仅构建 `1` 次而非 `3` 次。
4. **量化验收红线**：零主循环 ReDoS 冻结；`ignore_whitespace=True` 下 `has_match()` 首命中即短路。
