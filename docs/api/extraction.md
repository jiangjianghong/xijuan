# 字段提取配置接口 /extraction

> 对应服务版本 0.3.0

管理字段提取配置（table / text / vl 三类源）与调试。详细配置配方（各源类型的 `search_config` / `vl_config` / 占位符规则、端到端范例、错误排查）见 [extraction-config 指南](../guides/extraction-config.md)，本页只做接口参考。

字段的长期默认版本、版本名称、只读预览及历史版本接口，见 [配置版本指南](../guides/config-versions.md)。

## 列出字段配置

按 `priority` 升序返回字段配置。`type_id` 为空返回全量，非空按精确匹配过滤。

- 方法路径：`GET /extraction/fields`
- 认证：需要有效凭证；具体权限见 [登录与接口访问控制](auth.md#权限边界)

**查询参数**

<!-- AUTOGEN:query-params GET /extraction/fields -->
| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| type_id | string | 否 |  | 按文档类型精确过滤字段配置；空串返回全部。 |
<!-- /AUTOGEN:query-params -->

**响应体**

<!-- AUTOGEN:response GET /extraction/fields status=200 -->
_data 为数组，每个元素：_

| 字段 | 类型 | 可空 | 说明 |
|---|---|:--:|---|
| field_id | string | 否 |  |
| type_id | string | 是 |  |
| field_name | string | 否 |  |
| source_type | SourceTypeEnum | 否 |  |
| enabled | integer | 是 |  |
| priority | integer | 是 |  |
| use_llm | integer | 是 |  |
| empty_retry_enabled | boolean | 是 |  |
| empty_retry_count | integer | 是 |  |
| table_name_pattern | string | 是 |  |
| table_match_type | TableMatchTypeEnum | 是 |  |
| table_match_keywords | array[string] | 是 |  |
| table_match_max_results | integer | 是 |  |
| table_system_prompt | string | 是 |  |
| table_match_prompt | string | 是 |  |
| table_extract_prompt | string | 是 |  |
| search_type | SearchTypeEnum | 是 |  |
| search_config | object | 是 | 结构详见 [search_config](../reference/data-model.md#extraction_field) |
| text_system_prompt | string | 是 |  |
| text_extract_prompt | string | 是 |  |
| vl_method | VLMethodEnum | 是 |  |
| vl_config | object | 是 | 结构详见 [vl_config](../reference/data-model.md#extraction_field) |
| vl_system_prompt | string | 是 |  |
| vl_extract_prompt | string | 是 |  |
| is_advanced | integer | 是 |  |
| depend_fields | array[string] | 是 |  |
| created_at | string | 是 | 创建时间 |
| updated_at | string | 是 | 更新时间 |
<!-- /AUTOGEN:response -->

**版本元数据**

| 字段 | 类型 | 说明 |
|---|---|---|
| version | integer | 当前最新版本号，至少为 1。 |
| available_versions | integer[] | 可用版本号，升序。 |
| default_version | integer/null | 固定默认版本；null 表示动态跟随最新版本。 |
| version_names | object | 版本号到名称的映射；键为字符串版本号，值为名称或 null，例如 `{"1":"初始版","2":"正式版"}`。 |

**状态码 / 错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 200 | 成功 | ResponseWrapper |

## 新增/更新字段配置（upsert）

按 `field_id`（**全局唯一**）upsert。

- 方法路径：`POST /extraction/fields`
- 认证：需要有效凭证；具体权限见 [登录与接口访问控制](auth.md#权限边界)
- Content-Type：`application/json`

**请求体**

<!-- AUTOGEN:request-body POST /extraction/fields -->
| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| field_id | string | 是 | — | 字段 ID，匹配 `^[a-zA-Z0-9_]+$`（最长 100），**全局唯一**。 |
| type_id | string | 否 | default | 归属文档类型，默认 `default`。 |
| field_name | string | 是 | — | 字段显示名（最长 200）。 |
| source_type | SourceTypeEnum | 是 | — | 来源类型：`table` / `text` / `vl`（决定下面哪组字段生效）。 |
| enabled | integer | 否 | 1 | 是否启用（1/0）。 |
| priority | integer | 否 | 0 | 执行优先级，数字越小越先（升序）。 |
| use_llm | integer | 否 | 1 | 是否走 LLM 二次抽取（1/0，默认 1）。置 0 时跳过占位符校验与 LLM 调用，直接返回检索原文；**仅 text / table 生效**，vl 恒需模型。 |
| empty_retry_enabled | boolean | 否 | False |  |
| empty_retry_count | integer | 否 | 2 |  |
| table_name_pattern | string | 否 | — | [table] 表名匹配模式（配合 `table_match_type`）。 |
| table_match_type | TableMatchTypeEnum | 否 | — | [table] 匹配方式：`exact` / `fuzzy` / `contains` / `llm`。 |
| table_match_keywords | array[string] | 否 | — | [table] 匹配关键词列表。 |
| table_match_max_results | integer | 否 | — | [table] 最多命中表数。 |
| table_system_prompt | string | 否 | — | [table] LLM system prompt（可空）。 |
| table_match_prompt | string | 否 | — | [table] table_match_type=llm 时的自定义匹配提示词；空=用系统默认。须含 {table_list} 占位符，输出格式段由系统固定追加。 |
| table_extract_prompt | string | 否 | — | [table] 抽取 prompt；`source_type=table` 时须含至少一个 `<search_result>标签</search_result>`。 |
| search_type | SearchTypeEnum | 否 | — | [text] 检索方式：`context` / `section` / `rule` / `chunk_db` / `bm25` / `vector_db` / `page` / `hybrid`。 |
| search_config | object | 否 | — | [text] 检索配置（自由 JSON，键随 `search_type` 不同）：
`context` / `rule` 先补齐窗口边界内的 HTML 表格，再合并同一关键词的重叠或相接窗口；`max_results` 按每个关键词合并后的片段计数，`max_total_results` 控制总条数（缺省等于 `max_results × 关键词数`，0=不设额外总量上限）。合并后长度可超过单次窗口长度，注入模型时仍逐页标注，不同关键词分别保留占位符标签。
关键词直接按 Python 正则解释；`ignore_whitespace=true` 时忽略行内空格、制表符和全角空格，保留换行并映射回原文坐标（默认 false）。
- `context`：`keywords`[必] / `ignore_whitespace`(false) / `context_before`(200) / `context_after`(200) / `max_results`(5) / `sort_order`(asc)
- `section`：`section_pattern` / `ignore_whitespace`(false) / `section_match_type`|`match_type`(contains) / `threshold`(0.8) / `max_results`(3) / `sort_order`(asc)；`section_match_type=llm` 时另可配 `section_match_prompt`（自定义匹配提示词，空=用系统默认，须含 `{section_list}`）
- `rule`：`keywords`[必] / `ignore_whitespace`(false) / `stop_words`(默认中文标点集) / `direction`(forward) / `min_length`(2) / `max_length`(200) / `max_results`(5) / `sort_order`(asc)
- `chunk_db`：`keywords`[必] / `ignore_whitespace`(false) / `keyword_filter` / `max_results`|`top_k`(10) / `sort_order`(asc)
- `bm25`：`query_text`（单串或数组，数组=多路检索，每路一个独立占位符标签） / `top_k`(10) / `k1`(1.5) / `b`(0.75)
- `vector_db`：`query_text`（单串或数组，数组=多路检索，每路一个独立占位符标签） / `top_k`（可选，不配则走阈值+相对分差）/ `score_threshold` / `score_ratio`(0.85)
- `page`：`page_range`（如 `"1-3"` / `"all"` / `"2"`）/ `max_length`(30000，末尾截断)；进阶字段另可配 `page_source_field`（来源普通字段 ID，取其模型自报页码派生区间并覆盖 `page_range`）/ `max_pages`（派生区间最大跨度）（结构详见 [search_config](../reference/data-model.md#extraction_field)） |
| text_system_prompt | string | 否 | — | [text] LLM system prompt（可空）。 |
| text_extract_prompt | string | 否 | — | [text] 抽取 prompt；`source_type=text` 时须含至少一个 `<search_result>标签</search_result>`。 |
| vl_method | VLMethodEnum | 否 | — | [vl] 方法：`vl_model` / `vl_progressive` / `vl_locate`；`source_type=vl` 时必填。 |
| vl_config | object | 否 | — | [vl] VL 配置（自由 JSON，键随 `vl_method` 不同）：
- **三种方法共用**：`page_range`(默认 `"all"`，如 `"1-3,5"`) / `max_pages`(候选页上限，超出取前 N 页；缺省不限) / `max_pixels`
- **进阶字段共用**：`page_source_field`(来源普通字段 ID，取其模型自报页码派生**离散**目标页，覆盖手填 `page_range`；来源字段无页码则该字段失败)
- `vl_model`：指定页一次性塞 VL
- `vl_progressive`：`field_hints`("") / `batch_size`(2) / 可选 `batch_prompt_template`（占位符 `{history}` `{field_hints}` `{page_label}` `{total_pages}` `{scan_scope}`）
- `vl_locate`：`field_hints`("") / `grid_pages`(6) / `grid_cols`(3) / `max_concurrent`(20) / `key_pages_limit`(6，定位**后**看几页高清，区别于定位**前**的 `max_pages`) / `fallback_pages`(3，定位全空时取候选页前 N 个) / 可选 `locate_prompt_template`（占位符 `{field_hints}` `{page_labels}` `{position_map}` `{grid_rows}` `{grid_cols}`）（结构详见 [vl_config](../reference/data-model.md#extraction_field)） |
| vl_system_prompt | string | 否 | — | [vl] LLM system prompt（可空）。 |
| vl_extract_prompt | string | 否 | — | [vl] 抽取 prompt；`source_type=vl` 时必填，且须含 `reason` 与 `value` 关键字（大小写不敏感；实际发送时固定要求先 reason 后 value）。 |
| is_advanced | integer | 否 | 0 | 是否进阶字段（1/0，默认 0）。置 1 时该字段在**全部普通字段抽完后**执行，配置内可用 `<field_result>字段ID</field_result>` 引用普通字段的提取值；**只能引用同类型的普通字段**，否则 400。 |
| depend_fields | array[string] | 否 | — | 进阶字段引用的普通字段 ID 列表。**由服务端扫描配置算出并覆盖**，请求传入无效；`GET /extraction/fields` 回传。 |
<!-- /AUTOGEN:request-body -->

**版本控制字段**（与完整字段配置一起放在 JSON 请求体中）

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| version | integer/null | 否 | null | 严格正整数。省略或传 null：新字段创建 V1，已有字段创建下一版本；传已有版本号则修改该版本的完整配置。 |
| version_name | string/null | 否 | null | 本次写入版本的名称，最长 200 字符，首尾空白会被去除。创建新版本时设置名称；修改已有版本时传入则更新名称，省略则保留原名称。版本选择仍使用整数 version。 |

```jsonc
{
  "field_id": "company_name",
  "type_id": "financial_report",
  "field_name": "公司名称",
  "version_name": "财报正式版",
  "source_type": "text",
  "search_type": "context",
  "search_config": { "keywords": ["公司名称"], "context_after": 200, "max_results": 3 },
  "text_extract_prompt": "从内容提取公司名称：\n<search_result>命中片段</search_result>\n请先输出 reason，再输出 value；输出 {\"reason\": \"依据\", \"value\": \"结果\"}。"
}
```

**请求示例（curl）**

```bash
curl -X POST http://localhost:5019/extraction/fields \
  -H "Content-Type: application/json" -d @field.json
```

**响应体**

<!-- AUTOGEN:response POST /extraction/fields status=200 -->
| 字段 | 类型 | 可空 | 说明 |
|---|---|:--:|---|
| field_id | string | 是 | 字段 ID |
<!-- /AUTOGEN:response -->

版本保存成功时，`data.version` 为本次新建或修改的版本号，`data.latest_version` 为保存后的最新版本号。响应不回显版本名称；名称保存后可通过字段列表的 `version_names` 或历史版本接口的 `name` 读取。

**状态码 / 错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 200 | 已创建 / 已更新 | ResponseWrapper（`message` 区分） |
| 409 | `field_id` 已被其它 `type_id` 占用 | ResponseWrapper |
| 422 | 提示词缺 `<search_result>` 占位符 / vl 缺 `value`·`reason` 等校验失败 | Pydantic 错误体 |

> 校验规则详见 [extraction-config 指南](../guides/extraction-config.md)。`use_llm=0` 时放宽提示词必填。

**进阶字段（`is_advanced=1`）**

- `is_advanced=1` 表示该字段在**全部普通字段抽完后**执行，其配置里可用 `<field_result>字段ID</field_result>` 引用普通字段的提取结果（关键词、表格匹配词、`search_config` 内字符串、各类提示词、`vl_config.field_hints`/模板均支持）。
- **只能引用同类型的普通字段**：引用的 `field_id` 不存在于该 `type_id`、或本身是进阶字段，返回 **400**。
- `depend_fields` 由服务端扫描配置算出后写库并在 `GET /extraction/fields` 回传，**请求体传入的值会被覆盖**。
- `search_type=page` 时可配 `search_config.page_source_field`（+ 可选 `max_pages`）按来源字段的模型自报页码联动取文，详见 [extraction-config 指南](../guides/extraction-config.md#6-进阶字段字段引用--页码联动)。

## 字段版本查询与命名

字段版本接口如下，均需有效凭证：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/extraction/fields/{field_id}/versions` | 查询版本列表；每个版本含 `version`、`name`、`config`、`created_at`、`updated_at`。 |
| GET | `/extraction/fields/{field_id}/versions/{version}` | 查询指定版本；`name` 与 `config` 位于 `data` 顶层。 |
| PATCH | `/extraction/fields/{field_id}/versions/{version}/name` | 仅修改版本名称，请求体为 `{"name":"财报正式版"}`；名称最长 200 字符。 |
| PUT | `/extraction/fields/{field_id}/default-version` | 设置长期默认版本；请求体为 `{"version":2}`，传 null 表示跟随最新。 |
| DELETE | `/extraction/fields/{field_id}/versions/{version}` | 删除可删除的历史版本；最新版本及当前固定默认版本不能删除。 |

单独改名示例：

```bash
curl -X PATCH 'http://localhost:5019/extraction/fields/company_name/versions/2/name' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"name":"财报正式版"}'
```

`GET /extraction/fields` 用 `version_names` 返回名称映射；历史列表和单版本查询用 `name` 返回名称。旧数据没有版本快照时，名称返回 null 或映射为空。

## 删除字段配置

**硬删除**字段配置本身；该字段历史写入的 `extraction_result` **不级联清理**。

- 方法路径：`DELETE /extraction/fields/{field_id}`
- 认证：需要有效凭证；具体权限见 [登录与接口访问控制](auth.md#权限边界)

**路径参数**

<!-- AUTOGEN:path-params DELETE /extraction/fields/{field_id} -->
| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| field_id | string | 是 | 字段配置 ID（全局唯一，匹配 `^[a-zA-Z0-9_]+$`，最长 100）。 |
<!-- /AUTOGEN:path-params -->

**状态码 / 错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 200 | 已删除 | ResponseWrapper（`data: null`） |
| 404 | 字段不存在 | ResponseWrapper |

## 检查字段 ID 是否存在

只读探测 `field_id` 是否已被占用（保存前查重）。**全局**查存在性，故 `exists=true` 也可能是被其它类型占用。

- 方法路径：`GET /extraction/fields/{field_id}/check`
- 认证：需要有效凭证；具体权限见 [登录与接口访问控制](auth.md#权限边界)

**路径参数**

<!-- AUTOGEN:path-params GET /extraction/fields/{field_id}/check -->
| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| field_id | string | 是 | 字段配置 ID（全局唯一，匹配 `^[a-zA-Z0-9_]+$`，最长 100）。 |
<!-- /AUTOGEN:path-params -->

**响应体**

<!-- AUTOGEN:response GET /extraction/fields/{field_id}/check status=200 -->
| 字段 | 类型 | 可空 | 说明 |
|---|---|:--:|---|
| exists | boolean | 是 | 是否已存在 |
<!-- /AUTOGEN:response -->

**状态码 / 错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 200 | 无论是否存在 | ResponseWrapper（`data.exists`） |

## 获取提示词模板默认值

下发各类提示词模板的**系统默认值**，无参数、只读常量，不查库。供前端渲染「LLM 匹配高级设置」、提供「恢复默认」、做「是否改过」比对，避免前端硬编码模板副本落后于后端。

- 方法路径：`GET /extraction/match-prompt-defaults`
- 认证：需要有效凭证；具体权限见 [登录与接口访问控制](auth.md#权限边界)

**响应体**

<!-- AUTOGEN:response GET /extraction/match-prompt-defaults status=200 -->
| 字段 | 类型 | 可空 | 说明 |
|---|---|:--:|---|
| section | string | 是 | 章节 LLM 匹配默认模板 |
| table | string | 是 | 表格 LLM 匹配默认模板 |
| output_instruction | string | 是 | 系统固定追加的输出格式段（只读） |
| vl_batch | string | 是 | vl_progressive 批次提示词默认模板 |
| vl_locate | string | 是 | vl_locate 定位提示词默认模板 |
<!-- /AUTOGEN:response -->

匹配模板（`section` / `table`）留空时即为字段实际使用的内容；`output_instruction` 是系统**恒定追加**到匹配模板末尾的输出格式段，用户不可编辑，仅供只读展示。详见 [extraction-config 指南 · LLM 匹配提示词](../guides/extraction-config.md#74-llm-匹配提示词可配置)。

**状态码 / 错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 200 | 成功 | ResponseWrapper |

## 字段提取调试（同步）

传 `field_id`（用已存配置）或 `config`（临时配置）二选一，均需 `file_id`。返回检索结果、渲染后 prompt、LLM/VL 输出、解析后的值。

- 方法路径：`POST /extraction/test`
- 认证：需要有效凭证；具体权限见 [登录与接口访问控制](auth.md#权限边界)
- Content-Type：`application/json`

**请求体**

<!-- AUTOGEN:request-body POST /extraction/test -->
| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| model_config | object | 否 | — | 可选。按模型分组部分覆盖本次调用；未传字段沿用服务器设置，并发仍由服务器控制。完整字段、类型和约束见 [model_config](../API_FULL_REFERENCE.md#17-请求级模型配置-model_config)。 |
| file_id | string | 是 | — | 目标文件 ID（须已完成 parsing，文本类需 `file_content`，VL 类需 `uploads/{file_id}.pdf`）。 |
| field_id | string | 否 | — | 已保存字段配置 ID；与 `config` 二选一。 |
| config | object | 否 | — | 临时字段配置 dict（结构同 `ExtractionFieldCreate`）；与 `field_id` 二选一。 |
| params | object | 否 | — |  |
<!-- /AUTOGEN:request-body -->

```jsonc
{ "file_id": "a1b2c3...", "field_id": "company_name" }
```

**响应体**

<!-- AUTOGEN:response POST /extraction/test status=200 -->
| 字段 | 类型 | 可空 | 说明 |
|---|---|:--:|---|
| search_results | array[object] | 是 | 检索结果（形态随 source_type/search_type 不同） |
| llm_input | string | 是 | 渲染后的 prompt |
| llm_output | string | 是 | LLM/VL 原始输出 |
| extracted_value | string | 是 | 解析后的值 |
| reason | string | 是 | 抽取理由 |
| pages | array[integer] | 是 | 模型自报参考页（1-indexed int 数组）；VL / use_llm=0 / 模型未返回时为 [] |
| source_pages | array[integer] | 是 | 可用页码：pages 优先、程序命中页兜底。键恒存在，无命中时为 [] |
| resolved_refs | object | 是 |  |
| hybrid | object | 是 |  |
| debug_events | array[object] | 是 |  |
<!-- /AUTOGEN:response -->

**状态码 / 错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 200 | 成功 | ResponseWrapper |
| 400 | 既未传 `field_id` 也未传 `config` | ResponseWrapper |
| 404 | 字段或文件内容不存在 | ResponseWrapper |
| 500 | 提取异常 | ResponseWrapper |

> `search_results` 形态随 `source_type` / `search_type` 不同；VL 字段的 `llm_output` 即 `extracted_value`（直出 JSON）。

## 字段提取流式调试（SSE）

SSE 分步推送：检索结果 → prompt → LLM/VL 响应 → 最终结果。入参与 `/extraction/test` 相同。

- 方法路径：`POST /extraction/test/stream`
- 认证：需要有效凭证；具体权限见 [登录与接口访问控制](auth.md#权限边界)
- Content-Type：`application/json`

**请求体**

<!-- AUTOGEN:request-body POST /extraction/test/stream -->
| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| model_config | object | 否 | — | 可选。按模型分组部分覆盖本次调用；未传字段沿用服务器设置，并发仍由服务器控制。完整字段、类型和约束见 [model_config](../API_FULL_REFERENCE.md#17-请求级模型配置-model_config)。 |
| file_id | string | 是 | — | 目标文件 ID（须已完成 parsing，文本类需 `file_content`，VL 类需 `uploads/{file_id}.pdf`）。 |
| field_id | string | 否 | — | 已保存字段配置 ID；与 `config` 二选一。 |
| config | object | 否 | — | 临时字段配置 dict（结构同 `ExtractionFieldCreate`）；与 `field_id` 二选一。 |
| params | object | 否 | — |  |
<!-- /AUTOGEN:request-body -->

响应为 `text/event-stream`，事件清单见 [sse.md](sse.md)。VL 进度事件（`pdf_loaded` / `progressive_batch` / `locate_locate` / `locate_extract`）**仅** SSE 推送。

调试进阶字段（`is_advanced=1`）时，流首先推 `resolved_refs` 事件（`data` 即 provenance：`_resolved_refs` / `_page_link`），再进入常规事件序列；引用解析失败（如页码来源字段无模型自报页码）直接推 `error` 并终止。调试用的是该文件**已落库**的普通字段提取结果，故需先跑过一次提取。

**状态码 / 错误**

| 状态码 | 触发条件 | 响应体 |
|---|---|---|
| 200 | SSE 流 | text/event-stream |
| 400 / 404 | 同 `/extraction/test` | ResponseWrapper |
