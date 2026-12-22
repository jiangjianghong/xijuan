# 46 · 全站 Pydantic 与路由参数边界校验系统化补齐（对应评估编号 #55）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `46 / 57`（第 6 波：日志存储治理、边界校验与配置版本一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#55` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 优化版：固定安全硬约束（防崩溃/死锁/注入）+ 合理默认集合/字符串上界（与 `10`/`12`/`32`/`38`/`43`/`44` 协同对齐，消除遗漏项） |
| 前置依赖 | `10`、`32`、`38`、`43`、`44` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- 涉及 `model/schemas.py` 多处请求模型及对应路由：`blue_print/file_router.py`、`blue_print/doctype_router.py`、`blue_print/extraction_router.py`、`blue_print/analysis_router.py`、`blue_print/search_router.py`。
- 具体遗漏位置汇总：`model/schemas.py:63, 96-98, 205-207, 238, 263, 298-306, 387-391, 412-440, 629-657, 756-765, 856-862, 956-957, 1016-1052, 1066-1070, 1144`。

## 二、根因、触发条件与实证影响

1. **大量接口缺乏输入上界与合法域校验**：任意异常/恶意调用传入 `0`、负数、`NaN`、超长列表/字典/字符串时，不在 API 入口（422）拦截，而是直达底层引发 `ZeroDivisionError` 500、Milvus 注入、OOM、超大单事务锁超时或 `Semaphore(0)` 死锁。
2. **分散修复易遗漏**：此前各文档已各自覆盖核心接口，本任务做**全仓系统化清查与统一兜底**，确保 `model/schemas.py` 无死角。
3. **实证依据**：`N05` 实证 `SearchRequest` 接受 `top_k=999999` 与注入串、`file_router.list_files` 无 `page_size` 下界；`E13` 实证 `vl_config.max_concurrent=0` 挂死。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 区分两类边界：
  - **固定安全硬约束**（不随业务量放松）：`page >= 1`、`page_size: 1..100`、`file_id` 字符白名单、`vl_config` 数值安全上下界、布尔整型 `0..1`、`score_threshold` 有限数；
  - **合理默认容量上界**（兼容现有正常业务规模，必要时可挂配置）：批删/批改/导入条数与字典键数上限。
- 已有良好边界维持不动：`GET /invocations`（`1..100`）、`GET /doctype/list`（`1..500`）、`xijuan_agent/router.py`（`<=50/100`）。

### 3.2 完整校验补齐清单（逐项核对 `model/schemas.py` 与路由）

| 文件位置 | 模型 / 参数 | 补齐校验规则 |
|---|---|---|
| `blue_print/file_router.py:94-95` | `GET /file/list` (`page`, `page_size`) | `page: 1..100000`、`page_size: 1..100`（与 `10` 对齐） |
| `model/schemas.py:1144` | `BatchDeleteRequest.file_ids` | `min_length=1, max_length=200`；元素 `^[a-zA-Z0-9_-]{1,64}$`（与 `12` 对齐） |
| `model/schemas.py:238, 263` | `DocTypeBatchDeleteRequest.type_ids` / `BatchAssignProjectRequest.type_ids` | `min_length=1, max_length=100`；元素 `max_length=64` |
| `model/schemas.py:1066-1070` | `SearchRequest` (`query`, `top_k`, `file_id`, `score_threshold`) | `query: 1..4000`、`top_k: 1..100`、`file_id` 正则、有限数（与 `32` 对齐） |
| `model/schemas.py:298-306` | `FileContextQueryRequest` | `context_*: 0..5000`、`query: 1..2000`、`max_matches: 1..500`（与 `43` 对齐） |
| `model/schemas.py:629-657` | `vl_config.*` | 见 `38` 全字段范围（防 0/负/超大像素） |
| `model/schemas.py:957` | `AnalysisRunRequest.items` | 运行时读 `44` 热配置 `analysis.max_batch_items`（默认 `200`）与 `max_batch_total_rules`（`2000`） |
| `model/schemas.py:205-207` | `ExportPayload` (`params`, `fields`, `rules`) | `params: max_length=200`、`fields: max_length=500`、`rules: max_length=500`；`type_id` 校验 `^[a-zA-Z0-9_-]{1,64}$` |
| `model/schemas.py:856-862, 956` | `AnalysisRunItem` (`field_values`, `rule_ids`, `params`, `rule_versions`) | dict 键数 `<= 500`、`rule_ids <= 200`、单字符串值 `<= 200_000` 字符（防恶意巨包） |
| `model/schemas.py:63` | `DocTypeCreate.enabled` | `ge=0, le=1` |
| `model/schemas.py:96-98` | `CopyConfigsRequest.*` | `field_ids`/`rule_ids` `max_length=500`、`target_type_id` `max_length=64` |
| `model/schemas.py:387-391` | BM25 `top_k` | `ge=1, le=200` |
| `model/schemas.py:412-440, 756-765` | `ExtractionFieldCreate` / `AnalysisRuleCreate` | `enabled`/`use_llm`/`is_advanced`: `0..1`、`table_match_max_results: 1..200`、`table_match_keywords` 条数 `<= 50` 且单项 `<= 256`、`field_id`/`rule_id`: `^[a-zA-Z0-9_.:-]{1,100}$`、Prompt 字段 `<= 100_000` |
| `model/schemas.py:1016-1052` | `ExtractionTestRequest` / `AnalysisTestRequest` | `file_id: 1..64`、`config`/`params` 键数 `<= 200` |

### 3.3 分文件改造清单与核心实现逻辑
- 在 `model/schemas.py` 顶部定义可复用约束别名与 validator：`SafeId`、`FiniteFloat`、`bounded_dict_validator(max_keys, max_str_len)`。
- 逐一应用到上述模型并统一用清晰中文错误文案。
- 排查 `blue_print/doctype_router.py:127-128` `q` 参数补 `max_length=200` 并转义 LIKE 通配符 `%`/`_`。

### 3.4 兼容性与防踩坑注意事项
- 上线前核查现有生产导出/导入 JSON 与批量分析样本，确保正常业务载荷（尤其是大型 `field_values` 或复杂字段 `prompt`）远低于默认上界；`ImportConfigsRequest.target_type_id` 同样补 `^[a-zA-Z0-9_-]{1,64}$`（兼容现有全部类型 ID）。
- 注意 `field_id`/`rule_id` 正则若历史数据包含中文字符，务必先扫描存量 `extraction_field`/`analysis_rule` 表确认后再确定正则（若含中文则改用仅拦截空白/控制字符与 `max_length=100`！）。

## 四、测试计划与验收标准

1. **参数化边界单测 `tests/test_schema_bounds.py`**：
   - 覆盖上表全部 14 组模型的「合法极值通过」与「越界 0 / 负数 / `NaN` / 超长数组 / 超长字符串返回 `ValidationError` / HTTP 422」。
2. **存量配置兼容性校验**：对本地库全部 `doc_type`、`extraction_field`、`analysis_rule` 记录跑一遍对应 Schema 校验，确保 **100% 合法通过**（零误伤历史数据）。
3. **量化验收红线**：`model/schemas.py` 高频批量与数值字段零裸无界定义；越界请求统一返回 HTTP 422。
