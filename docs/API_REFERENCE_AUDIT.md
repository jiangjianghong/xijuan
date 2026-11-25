# 全量接口手册审核记录

审核日期：2026-11-25。源码基线：`b842a57`。已直接修订 [API_FULL_REFERENCE.md](API_FULL_REFERENCE.md)，本次只改文档。

## 核查范围与方法

采用三个并行审查组分别核对文件管线、提取检索、分析与类型，再交叉复核公共接口、运行时配置及章节之间的约定。逐接口读取路由、Pydantic 请求模型和实际响应组装代码；涉及默认值、并发、重试、页码和落库时序时继续追到服务实现。源码与旧 AGENTS/旧文档冲突时按当前源码描述。

`register_routers()` 当前有 **83 个方法/路径组合，其中 81 个进入 OpenAPI**；另有 `app.py` 的公开 `GET /health`，共列出 **84 项**。两个隐藏路由为手册读取与 Agent HTML。登录兼容路径单独计数；框架文档页、重定向和静态资源另在总手册 17.3 说明。下方逐项清单覆盖这些接口。

五个支持三模式的入口分别是上传、通用阶段重试、提取快捷重试、分析快捷重试、独立分析，共 **15 种接口与模式组合**，均已提供请求与输出示例。同步/异步共用的响应结构和流式事件表明确引用其完整定义。仅支持同步或流式的调试/Agent 接口按实际能力说明。

## 主要修正

| 范围 | 原有遗漏或不准确处 | 已按源码补正 | 主要依据 |
|---|---|---|---|
| 接口覆盖 | 缺字段/规则历史版本、主认证、访问控制、Agent 等接口 | 重建接口清单并链接全部详细小节，补健康与服务页面 | `blue_print/__init__.py`、各路由模块、`xijuan_agent/router.py`、`app.py` |
| 认证 | 登录路径及程序密钥使用方式不完整 | 主路径 `/auth/*`、兼容 `/settings/*`、Bearer Key、Cookie/IP 统一权限、来源和安全头 | `utils/auth_middleware.py`、`blue_print/auth_router.py` |
| 访问控制 | Key/白名单管理与输出遗漏 | 读取、创建、启停、删除、轮换的参数/示例；完整 Key 仅创建/轮换展示；共用配置版本锁 | `blue_print/access_control_router.py`、`service/access_control_service.py` |
| 通用响应 | HTTP 状态与业务 code、裸 JSON/SSE/PDF 被混同 | 列明信封例外、HTTP 200 下业务失败、建流前错误与流内 error | `model/schemas.py`、各路由响应组装 |
| 请求模型覆盖 | 可覆盖组、别名与 extra_params 不全 | 六个模型组的字段/约束、密钥语义、浅合并与字段/规则覆盖优先级 | `utils/model_config.py`、`utils/config.py`、各客户端 |
| 版本与快照 | 上传/重试版本选择及返回遗漏 | `field_versions/rule_versions/config_versions`、受理时快照、指定版本可修改、历史结果版本 | `service/config_version_service.py`、`blue_print/file_router.py:595` |
| 文件统计 | range 枚举/默认值及输出不准 | `all/1h/24h/today/yesterday/3d/7d/30d/90d/365d`，默认30d；逐项输出与时间口径 | `blue_print/file_router.py:211`、`model/schemas.py:1077` |
| 文件详情 | 误以为 detail 内嵌全文和结果 | 明确为元数据、阶段时间、实参及配置版本，内容/结果独立查询 | `blue_print/file_router.py:1339`、`model/schemas.py:1039` |
| 文件内容 | 全文回调与按页读取语义混淆 | content 接口返回逐页数组；parsing 回调才携完整 Markdown/middle_json/page_mapping | `blue_print/file_router.py:1203`、`service/pipeline_service.py` |
| 文件状态 | 缺 queued 与队列边界 | 补排队、启动恢复、失败态、单项失败不必导致文件失败 | `service/pipeline_gate.py`、`service/init_service.py` |
| 上传与重试 | 三模式示例不足，边界过度简化 | 四个入口各有三模式示例；补未知 mode 差异、必填实参、Milvus 前置、阶段清理与时间重置 | `blue_print/file_router.py:595`、`:934`、`service/pipeline_service.py` |
| 文件 SSE | 规则事件名及输出键不准 | 使用 `rule_analyzed`；区分 extracted_value/result_value/current 与回调 value/result/index；列全事件字段 | `service/pipeline_service.py:336`、`:385`、`service/extraction_service.py:4137` |
| 回调 | 等价全文、提交时序与可靠性承诺不实 | embedding 无 data；逐次 await、无重试；4xx/5xx 不抛错；stage_done 后提交失败仍可能 stage_failed | `utils/callback.py`、`service/extraction_service.py:4044`、`service/analysis_service.py:852` |
| 字段配置 | 缺 BM25/hybrid、空值重试、附加参数与版本 | 补8种文本检索、两种 hybrid 策略、完整通道配置和保存配方 | `model/schemas.py:330`、`service/extraction_service.py:3156` |
| 调试 | 同步与流式字段/能力混写 | 分别列 config/field_id/version/params/model_config、真实 llm_output、VL/hybrid 进度及结果差异 | `blue_print/extraction_router.py:475`、`:603`、`:739` |
| 匹配 | exact/contains/fuzzy 描述与实际算法不一致 | 补正则 fullmatch/search、模糊阈值、横向空白处理和错误边界 | `service/text_matching.py` |
| 页码与溯源 | 模型范围与程序范围上限混同，VL 来源页被虚构 | 模型单区间≤50页、ref 范围最多前5页；progressive.key_pages=null；合并 hybrid 多来源 | `service/extraction_service.py:82`、`:349`、`:391` |
| 检索 | 搜索返回被误认为父块且漏标量字段 | 公开 search 返回 Milvus 子块与 parent_chunk_id；不做内部父块回填/rerank；阈值固定≥ | `blue_print/search_router.py`、`utils/milvus_client.py:264` |
| 分析执行 | source/field_values/persist、依赖筛选和并发不完整 | values/file 两来源、持久化限制、规则版本、按键覆盖门控、item/规则双层并发 | `model/schemas.py:788`、`service/analysis_run_service.py:103`、`:554` |
| 独立任务 | task 响应 code/结构及生命周期不准 | 三模式关联 task_id，只有 async 建轮询任务；result 为 total_items/items；无虚构 TTL | `blue_print/analysis_router.py:593`、`service/analysis_task_store.py` |
| 类型配置 | 项目/血缘、复制导入及配置版本语义混淆 | 保留真实项目接口；区别复制和导入的 ID/依赖映射/参数/项目血缘；config_version 为 count/latest | `blue_print/doctype_router.py:706`、`:1037`、`:1077` |
| 运行监控 | 使用旧 VL 信号量结构 | 改为当前10个展示池、汇总、事件和60桶历史，注明单进程口径 | `utils/concurrency.py`、`service/runtime_monitor_service.py` |
| 调用日志 | 被当作模型调用记录，过滤项和详情形状不准 | 改为三类业务调用、实际过滤条件、脱敏原始请求、阶段时间和裸结果下载 | `blue_print/invocation_router.py`、`service/invocation_log_service.py` |
| 日志流 | heartbeat 时间和身份失效遗漏 | ts 是单调时钟；会话/Key/IP 失效可发 auth_required 后结束 | `blue_print/log_router.py`、`utils/auth_context.py` |
| Agent | 缺接口/事件/历史/图片说明 | 裸 files JSON；data.type SSE；id 累计覆盖；历史筛选、图片、工具、压缩及错误示例 | `xijuan_agent/router.py`、`xijuan_agent/agent.py:160`、`xijuan_agent/context.py` |
| 运行配置 | 缺组/字段、可空约束、默认值与客户端继承误套 | 按当前模型列19组137字段、访问条目嵌套表与3份可校验 YAML | `utils/config.py`、`utils/auth_config.py` |
| 数据模型 | 表清单与 Milvus 结构过时 | 当前15张关系表、版本/任务/日志/参数等表、ORM与DB默认差异、10个Milvus字段及子块关系 | `model/tables.py`、`utils/milvus_client.py` |
| 分块与向量输入 | 表格拆分仍写8192字符，max_chunk_size被当执行硬上限 | 改为本地8192 Token阈值；max_chunk_size仅参与配置联合校验，子块目标128个当前长度单位 | `service/chunk_service.py:350`、`service/subchunk_service.py`、`utils/llm_client.py:372` |
| MinerU | 旧探针与异步轮询描述 | 单次 multipart POST；完整探针与160/80/40/25前缀、双侧固定可靠窗口和页投影 | `service/mineru_client.py`、`service/parse_service.py`、`utils/page_mapping.py` |
| 文档可用性 | 附录编号/锚点、无效 JSON/curl、输出例子自相矛盾 | 统一15.x附录、按真实前端解析器重建目录和链接，修示例转义与数值 | `ui/js/api-docs.js` 及最终手册示例校验 |

## 源码现状与待处理问题

以下是审查中核实的实现行为或缺陷，已在总手册相关小节如实说明，本次未修改业务代码。

| 问题 | 影响与当前处理方式 | 源码依据 |
|---|---|---|
| judge 使用子串归一化 | 先检查 true/“是”，再 false/“否”；“不是”会被判 true，unknown 等可作为成功文本返回。不能只靠 success 判断有效布尔 | `service/analysis_service.py:368–377` |
| 类型改 ID 未迁移参数定义 | TypeParam.type_id 留在旧类型，且文件 config_snapshot 内旧 type_id 不会一并改写 | `blue_print/doctype_router.py:242–337` |
| 字段/规则列表漏 extra_params | 已保存有值仍返回 schema 默认 null，真实值可从版本详情 config 读取 | `blue_print/extraction_router.py:140–179`、`blue_print/analysis_router.py:75–96` |
| required 实参只查缺键 | 显式空串/null 可覆盖默认并通过必填检查；null 归一空串 | `service/type_param_store.py:81–156` |
| 批量项目 affected 不是实际行数 | 使用请求目标数量，可能包含不存在的类型 ID | `blue_print/doctype_router.py:1470–1488` |
| 同步提取调试错误映射不一致 | try 块内部抛出的文件内容404会被转500；部分抽取器内部异常降级为空值，HTTP200也不保证成功 | `blue_print/extraction_router.py:669–712` |
| 分析调试流覆盖 version | 所有事件的 data.version 均被覆盖为规则版本，重提取事件原字段版本不能据此恢复 | `blue_print/analysis_router.py:699–701` |
| 导入未复用全部保存校验 | 可能接受保存接口拒绝的旧配置；copy skip 的已有副本也不自动进入新依赖映射 | `model/schemas.py:79–188`、`blue_print/doctype_router.py:706–928`、`:1077–1342` |
| 输出 schema 是提示约束 | 不对模型最终 JSON 各字段逐项执行所声明类型校验 | `utils/output_schema.py`、`service/analysis_service.py:610–655` |
| 规则嵌套校验边界 | 空 expression 可保存；web_search.query 的非字符串值可能直接触发 AttributeError，不能统称422 | `model/schemas.py:727–746` |
| 重试没有同文件执行互斥 | 非失败文件也可重试；并发重试可能相互清理/覆盖，调用方需避免同文件重叠执行 | `blue_print/file_router.py:934–978`、`service/pipeline_service.py:750` |
| 部分历史配置项没有运行时读者 | chunking.max_chunk_size 仅参与配置约束，milvus.search_topk 当前未被检索服务读取；不能宣称设置后会直接改变执行硬上限或默认召回数 | `utils/config.py:69–78`、全项目调用检索 |
| calc 不做单位换算 | 会剥离非数学字符，1万元会变1；比较符被剥离，未知字段提示中的 e/E/数字可能污染公式 | `service/analysis_service.py:504–551` |

## 验证结果及边界

| 检查 | 结果 |
|---|---|
| 从当前路由构建 OpenAPI，与详细小节逐项匹配 | 81/81；83个注册组合均有详细说明，另列health |
| 业务输入字段覆盖 | 249个path/query/body/form字段均在对应小节提及；12处OpenAPI Cookie依赖统一由认证约定说明 |
| 三模式示例 | 5个入口 × 3模式，共15种组合 |
| JSON fenced 示例 | 182个可解析 |
| SSE data 示例 | 50条可解析 |
| curl JSON请求体 | 39个通过相应真实Pydantic请求模型 |
| 完整字段配置保存配方 | 25个通过 ExtractionFieldCreate |
| 配置 YAML / 默认及约束 | 3份 YAML 单独与合并校验通过；19组137字段默认和模型约束一致 |
| 页码聚合参考实现 | 10个用例与后端隔离纯函数一致 |
| 前端阅读器目录与锚点 | 292个标题、233处内部链接，无失效链接 |
| 最终相关现有测试 | **260 passed，6 failed**，15.67秒；失败原因见下方 |

最终测试命令：

```bash
.venv/Scripts/python.exe -m pytest tests/test_api_docs_parser.py tests/test_api_reference_router.py tests/test_check_docs_sync.py tests/test_gen_doc_tables.py tests/test_runtime_router.py tests/test_settings_router.py tests/test_access_control.py tests/test_settings_auth_service.py tests/test_settings_service.py tests/test_runtime_history.py tests/test_invocation_logs.py tests/test_xijuan_agent.py tests/test_request_model_config.py tests/test_model_timeout_config.py -q --tb=short
```

6个失败均属于 `tests/test_request_model_config.py::test_file_three_modes_pass_model_config` 的 parse/retry × sync/async/stream 参数组合：测试的模拟 DB Result 返回 SimpleNamespace，没有新增配置快照查询需要的 `scalars()`，在 `service/config_version_service.py:99` 报 AttributeError。业务源码和该测试均未被本次文档修改触碰；本次保留失败事实，未改 mock 使测试变绿。

验证未启动真实 MySQL、Milvus、MinerU 或模型服务，没有上传业务 PDF 或进行真实回调投递；因此不构成生产端到端兼容性证明。示例的服务地址、凭证、文件ID、配置版本均为演示值，需要替换，并满足各例注明的类型/字段/规则前置条件。参数关键词覆盖和JSON解析是辅助检查，具体语义另经源码人工核对。

现有 `scripts/check_docs_sync.py` 主要核查 AUTOGEN 标记及既有 OpenAPI 文件，不能单独证明这份手写总手册准确；本次额外从当前路由构建 schema、检查请求模型、完整配置及实际前端锚点。

## 逐接口复核清单

下表每项均核对参数位置/类型/默认/限制、实际输出、示例和异常边界。简单接口共用信封或同形输出表；兼容路径引用同一语义。页面与二进制输出按其实际协议说明。

| 方法 | 路径 | 总手册详细小节 | 复核 |
|---|---|---|---|
| GET | `/file/list` | [3.1 GET /file/list 分页查询文件列表](API_FULL_REFERENCE.md#3-1-get-/file/list-分页查询文件列表) | 已核对 |
| GET | `/file/processing` | [3.2 GET /file/processing 查询处理中队列](API_FULL_REFERENCE.md#3-2-get-/file/processing-查询处理中队列) | 已核对 |
| GET | `/file/stats` | [3.20 GET /file/stats 文件处理统计](API_FULL_REFERENCE.md#3-20-get-/file/stats-文件处理统计) | 已核对 |
| POST | `/file/context_query` | [3.3 POST /file/context_query 文件片段上下文查询](API_FULL_REFERENCE.md#3-3-post-/file/contextquery-文件片段上下文查询) | 已核对 |
| DELETE | `/file/batch` | [3.4 DELETE /file/batch 批量删除文件](API_FULL_REFERENCE.md#3-4-delete-/file/batch-批量删除文件) | 已核对 |
| POST | `/file/parse` | [3.5 POST /file/parse 上传 PDF 并启动处理管线](API_FULL_REFERENCE.md#3-5-post-/file/parse-上传-pdf-并启动处理管线) | 已核对 |
| GET | `/file/{file_id}/status` | [3.6 GET /file/{file_id}/status 查询文件处理状态](API_FULL_REFERENCE.md#3-6-get-/file/fileid/status-查询文件处理状态) | 已核对 |
| GET | `/file/{file_id}/pdf` | [3.7 GET /file/{file_id}/pdf 下载/预览原始 PDF](API_FULL_REFERENCE.md#3-7-get-/file/fileid/pdf-下载/预览原始-pdf) | 已核对 |
| DELETE | `/file/{file_id}` | [3.8 DELETE /file/{file_id} 删除单个文件](API_FULL_REFERENCE.md#3-8-delete-/file/fileid-删除单个文件) | 已核对 |
| POST | `/file/{file_id}/retry/{stage}` | [3.9 POST /file/{file_id}/retry/{stage} 从指定阶段重试](API_FULL_REFERENCE.md#3-9-post-/file/fileid/retry/stage-从指定阶段重试) | 已核对 |
| POST | `/file/{file_id}/retry/extracting` | [3.10 POST /file/{file_id}/retry/extracting 快捷重试字段提取](API_FULL_REFERENCE.md#3-10-post-/file/fileid/retry/extracting-快捷重试字段提取) | 已核对 |
| POST | `/file/{file_id}/retry/analyzing` | [3.11 POST /file/{file_id}/retry/analyzing 快捷重试逻辑分析](API_FULL_REFERENCE.md#3-11-post-/file/fileid/retry/analyzing-快捷重试逻辑分析) | 已核对 |
| GET | `/file/{file_id}/tables` | [3.12 GET /file/{file_id}/tables 查询文件表格列表](API_FULL_REFERENCE.md#3-12-get-/file/fileid/tables-查询文件表格列表) | 已核对 |
| GET | `/file/{file_id}/chunks` | [3.13 GET /file/{file_id}/chunks 查询文件分块列表](API_FULL_REFERENCE.md#3-13-get-/file/fileid/chunks-查询文件分块列表) | 已核对 |
| POST | `/file/{file_id}/recompute_page_mapping` | [3.14 POST /file/{file_id}/recompute_page_mapping 重算页码映射](API_FULL_REFERENCE.md#3-14-post-/file/fileid/recomputepagemapping-重算页码映射) | 已核对 |
| GET | `/file/{file_id}/outline` | [3.15 GET /file/{file_id}/outline 查询章节大纲](API_FULL_REFERENCE.md#3-15-get-/file/fileid/outline-查询章节大纲) | 已核对 |
| GET | `/file/{file_id}/content` | [3.16 GET /file/{file_id}/content 按页返回 Markdown 内容](API_FULL_REFERENCE.md#3-16-get-/file/fileid/content-按页返回-markdown-内容) | 已核对 |
| GET | `/file/{file_id}/extraction` | [3.17 GET /file/{file_id}/extraction 查询字段提取结果](API_FULL_REFERENCE.md#3-17-get-/file/fileid/extraction-查询字段提取结果) | 已核对 |
| GET | `/file/{file_id}/analysis` | [3.18 GET /file/{file_id}/analysis 查询逻辑分析结果](API_FULL_REFERENCE.md#3-18-get-/file/fileid/analysis-查询逻辑分析结果) | 已核对 |
| GET | `/file/{file_id}/detail` | [3.19 GET /file/{file_id}/detail 查询完整文件详情](API_FULL_REFERENCE.md#3-19-get-/file/fileid/detail-查询完整文件详情) | 已核对 |
| GET | `/extraction/match-prompt-defaults` | [4.1 GET /extraction/match-prompt-defaults 获取提示词模板默认值](API_FULL_REFERENCE.md#4-1-get-/extraction/match-prompt-defaults-获取提示词模板默认值) | 已核对 |
| GET | `/extraction/fields` | [4.2 GET /extraction/fields 查询字段配置](API_FULL_REFERENCE.md#4-2-get-/extraction/fields-查询字段配置) | 已核对 |
| POST | `/extraction/fields` | [4.3 POST /extraction/fields 新增字段 / 新版本 / 修改指定版本](API_FULL_REFERENCE.md#4-3-post-/extraction/fields-新增字段-/-新版本-/-修改指定版本) | 已核对 |
| GET | `/extraction/fields/{field_id}/versions` | [4.8 GET /extraction/fields/{field_id}/versions 查询字段全部版本](API_FULL_REFERENCE.md#4-8-get-/extraction/fields/fieldid/versions-查询字段全部版本) | 已核对 |
| GET | `/extraction/fields/{field_id}/versions/{version}` | [4.9 GET /extraction/fields/{field_id}/versions/{version} 查询指定版本](API_FULL_REFERENCE.md#4-9-get-/extraction/fields/fieldid/versions/version-查询指定版本) | 已核对 |
| DELETE | `/extraction/fields/{field_id}` | [4.4 DELETE /extraction/fields/{field_id} 删除字段配置](API_FULL_REFERENCE.md#4-4-delete-/extraction/fields/fieldid-删除字段配置) | 已核对 |
| GET | `/extraction/fields/{field_id}/check` | [4.5 GET /extraction/fields/{field_id}/check 检查字段 ID 是否存在](API_FULL_REFERENCE.md#4-5-get-/extraction/fields/fieldid/check-检查字段-id-是否存在) | 已核对 |
| POST | `/extraction/test` | [4.6 POST /extraction/test 字段提取同步调试](API_FULL_REFERENCE.md#4-6-post-/extraction/test-字段提取同步调试) | 已核对 |
| POST | `/extraction/test/stream` | [4.7 POST /extraction/test/stream 字段提取流式调试](API_FULL_REFERENCE.md#4-7-post-/extraction/test/stream-字段提取流式调试) | 已核对 |
| GET | `/analysis/rules` | [5.1 GET /analysis/rules 查询分析规则](API_FULL_REFERENCE.md#5-1-get-/analysis/rules-查询分析规则) | 已核对 |
| POST | `/analysis/rules` | [5.2 POST /analysis/rules 新增/更新分析规则](API_FULL_REFERENCE.md#5-2-post-/analysis/rules-新增/更新分析规则) | 已核对 |
| GET | `/analysis/rules/{rule_id}/versions` | [5.9 GET /analysis/rules/{rule_id}/versions 查询规则版本列表](API_FULL_REFERENCE.md#5-9-get-/analysis/rules/ruleid/versions-查询规则版本列表) | 已核对 |
| GET | `/analysis/rules/{rule_id}/versions/{version}` | [5.10 GET /analysis/rules/{rule_id}/versions/{version} 查询规则版本详情](API_FULL_REFERENCE.md#5-10-get-/analysis/rules/ruleid/versions/version-查询规则版本详情) | 已核对 |
| DELETE | `/analysis/rules/{rule_id}` | [5.3 DELETE /analysis/rules/{rule_id} 删除分析规则](API_FULL_REFERENCE.md#5-3-delete-/analysis/rules/ruleid-删除分析规则) | 已核对 |
| GET | `/analysis/rules/{rule_id}/check` | [5.4 GET /analysis/rules/{rule_id}/check 检查规则 ID 是否存在](API_FULL_REFERENCE.md#5-4-get-/analysis/rules/ruleid/check-检查规则-id-是否存在) | 已核对 |
| POST | `/analysis/test` | [5.5 POST /analysis/test 逻辑分析同步调试](API_FULL_REFERENCE.md#5-5-post-/analysis/test-逻辑分析同步调试) | 已核对 |
| GET | `/analysis/tasks/{task_id}` | [5.8 GET /analysis/tasks/{task_id} 查询独立分析任务](API_FULL_REFERENCE.md#5-8-get-/analysis/tasks/taskid-查询独立分析任务) | 已核对 |
| POST | `/analysis/run` | [5.6 POST /analysis/run 独立逻辑分析执行](API_FULL_REFERENCE.md#5-6-post-/analysis/run-独立逻辑分析执行) | 已核对 |
| POST | `/analysis/test/stream` | [5.7 POST /analysis/test/stream 逻辑分析流式调试](API_FULL_REFERENCE.md#5-7-post-/analysis/test/stream-逻辑分析流式调试) | 已核对 |
| POST | `/search` | [7.1 POST /search 向量相似度检索](API_FULL_REFERENCE.md#7-1-post-/search-向量相似度检索) | 已核对 |
| GET | `/doctype/list` | [6.1 GET /doctype/list 查询文档类型列表](API_FULL_REFERENCE.md#6-1-get-/doctype/list-查询文档类型列表) | 已核对 |
| POST | `/doctype` | [6.2 POST /doctype 新增/更新文档类型](API_FULL_REFERENCE.md#6-2-post-/doctype-新增/更新文档类型) | 已核对 |
| PUT | `/doctype/{type_id}` | [6.3 PUT /doctype/{type_id} 更新文档类型，可改 ID](API_FULL_REFERENCE.md#6-3-put-/doctype/typeid-更新文档类型-可改-id) | 已核对 |
| GET | `/doctype/{type_id}/params` | [6.9 GET /doctype/{type_id}/params 查询类型入参定义](API_FULL_REFERENCE.md#6-9-get-/doctype/typeid/params-查询类型入参定义) | 已核对 |
| POST | `/doctype/{type_id}/params` | [6.10 POST /doctype/{type_id}/params 新增/更新类型入参](API_FULL_REFERENCE.md#6-10-post-/doctype/typeid/params-新增/更新类型入参) | 已核对 |
| DELETE | `/doctype/{type_id}/params/{param_key}` | [6.11 DELETE /doctype/{type_id}/params/{param_key} 删除类型入参](API_FULL_REFERENCE.md#6-11-delete-/doctype/typeid/params/paramkey-删除类型入参) | 已核对 |
| DELETE | `/doctype/{type_id}` | [6.4 DELETE /doctype/{type_id} 删除文档类型](API_FULL_REFERENCE.md#6-4-delete-/doctype/typeid-删除文档类型) | 已核对 |
| POST | `/doctype/batch_delete` | [6.5 POST /doctype/batch_delete 批量删除文档类型](API_FULL_REFERENCE.md#6-5-post-/doctype/batchdelete-批量删除文档类型) | 已核对 |
| POST | `/doctype/{type_id}/copy_from` | [6.6 POST /doctype/{type_id}/copy_from 从源类型复制配置](API_FULL_REFERENCE.md#6-6-post-/doctype/typeid/copyfrom-从源类型复制配置) | 已核对 |
| GET | `/doctype/{type_id}/export` | [6.7 GET /doctype/{type_id}/export 导出类型配置](API_FULL_REFERENCE.md#6-7-get-/doctype/typeid/export-导出类型配置) | 已核对 |
| GET | `/doctype/{type_id}/config_version` | [6.12 GET /doctype/{type_id}/config_version 查询配置版本](API_FULL_REFERENCE.md#6-12-get-/doctype/typeid/configversion-查询配置版本) | 已核对 |
| POST | `/doctype/import` | [6.8 POST /doctype/import 从 JSON 载荷导入配置](API_FULL_REFERENCE.md#6-8-post-/doctype/import-从-json-载荷导入配置) | 已核对 |
| GET | `/doctype/projects` | [6.13 GET /doctype/projects 查询项目列表](API_FULL_REFERENCE.md#6-13-get-/doctype/projects-查询项目列表) | 已核对 |
| POST | `/doctype/projects` | [6.14 POST /doctype/projects 新增/更新项目](API_FULL_REFERENCE.md#6-14-post-/doctype/projects-新增/更新项目) | 已核对 |
| DELETE | `/doctype/projects/{project_id}` | [6.15 DELETE /doctype/projects/{project_id} 删除项目](API_FULL_REFERENCE.md#6-15-delete-/doctype/projects/projectid-删除项目) | 已核对 |
| POST | `/doctype/batch_assign_project` | [6.16 POST /doctype/batch_assign_project 批量归类类型到项目](API_FULL_REFERENCE.md#6-16-post-/doctype/batchassignproject-批量归类类型到项目) | 已核对 |
| POST | `/doctype/{type_id}/promote` | [6.17 POST /doctype/{type_id}/promote 标记为模板](API_FULL_REFERENCE.md#6-17-post-/doctype/typeid/promote-标记为模板) | 已核对 |
| POST | `/doctype/{type_id}/demote` | [6.18 POST /doctype/{type_id}/demote 取消模板标记](API_FULL_REFERENCE.md#6-18-post-/doctype/typeid/demote-取消模板标记) | 已核对 |
| GET | `/log/files` | [11.1 GET /log/files 查询日志文件列表](API_FULL_REFERENCE.md#11-1-get-/log/files-查询日志文件列表) | 已核对 |
| GET | `/log/recent` | [11.2 GET /log/recent 查询最近日志](API_FULL_REFERENCE.md#11-2-get-/log/recent-查询最近日志) | 已核对 |
| GET | `/log/stream` | [11.3 GET /log/stream 实时日志流](API_FULL_REFERENCE.md#11-3-get-/log/stream-实时日志流) | 已核对 |
| GET | `/api-reference` | [17.2 GET /api-reference 读取总手册](API_FULL_REFERENCE.md#17-2-get-/api-reference-读取总手册) | 已核对 |
| POST | `/settings/login` | [8.1 POST /auth/login 管理员登录（兼容 POST /settings/login）](API_FULL_REFERENCE.md#8-1-post-/auth/login-管理员登录-兼容-post-/settings/login) | 已核对 |
| GET | `/settings/session` | [8.2 GET /auth/session 查询 Cookie 会话（兼容 GET /settings/session）](API_FULL_REFERENCE.md#8-2-get-/auth/session-查询-cookie-会话-兼容-get-/settings/session) | 已核对 |
| GET | `/settings/config` | [8.3 GET /settings/config 读取运行时配置](API_FULL_REFERENCE.md#8-3-get-/settings/config-读取运行时配置) | 已核对 |
| PATCH | `/settings/config` | [8.4 PATCH /settings/config 更新运行时配置](API_FULL_REFERENCE.md#8-4-patch-/settings/config-更新运行时配置) | 已核对 |
| POST | `/settings/logout` | [8.5 POST /auth/logout 退出登录（兼容 POST /settings/logout）](API_FULL_REFERENCE.md#8-5-post-/auth/logout-退出登录-兼容-post-/settings/logout) | 已核对 |
| POST | `/auth/login` | [8.1 POST /auth/login 管理员登录（兼容 POST /settings/login）](API_FULL_REFERENCE.md#8-1-post-/auth/login-管理员登录-兼容-post-/settings/login) | 已核对 |
| GET | `/auth/session` | [8.2 GET /auth/session 查询 Cookie 会话（兼容 GET /settings/session）](API_FULL_REFERENCE.md#8-2-get-/auth/session-查询-cookie-会话-兼容-get-/settings/session) | 已核对 |
| POST | `/auth/logout` | [8.5 POST /auth/logout 退出登录（兼容 POST /settings/logout）](API_FULL_REFERENCE.md#8-5-post-/auth/logout-退出登录-兼容-post-/settings/logout) | 已核对 |
| GET | `/settings/access` | [8.6 GET /settings/access 读取访问控制](API_FULL_REFERENCE.md#8-6-get-/settings/access-读取访问控制) | 已核对 |
| POST | `/settings/access/keys` | [8.7 POST /settings/access/keys 创建 API Key](API_FULL_REFERENCE.md#8-7-post-/settings/access/keys-创建-api-key) | 已核对 |
| POST | `/settings/access/allowlist` | [8.8 POST /settings/access/allowlist 创建 IP 白名单](API_FULL_REFERENCE.md#8-8-post-/settings/access/allowlist-创建-ip-白名单) | 已核对 |
| PATCH | `/settings/access/{kind}/{entry_id}` | [8.9 PATCH /settings/access/{kind}/{entry_id} 启用/禁用条目](API_FULL_REFERENCE.md#8-9-patch-/settings/access/kind/entryid-启用/禁用条目) | 已核对 |
| DELETE | `/settings/access/{kind}/{entry_id}` | [8.10 DELETE /settings/access/{kind}/{entry_id} 删除条目](API_FULL_REFERENCE.md#8-10-delete-/settings/access/kind/entryid-删除条目) | 已核对 |
| POST | `/settings/access/keys/{entry_id}/rotate` | [8.11 POST /settings/access/keys/{entry_id}/rotate 重新生成密钥](API_FULL_REFERENCE.md#8-11-post-/settings/access/keys/entryid/rotate-重新生成密钥) | 已核对 |
| GET | `/runtime/concurrency` | [9.1 GET /runtime/concurrency 查询并发池状态](API_FULL_REFERENCE.md#9-1-get-/runtime/concurrency-查询并发池状态) | 已核对 |
| GET | `/invocations` | [10.1 GET /invocations 分页查询调用日志](API_FULL_REFERENCE.md#10-1-get-/invocations-分页查询调用日志) | 已核对 |
| GET | `/invocations/{log_id}/result.json` | [10.3 GET /invocations/{log_id}/result.json 下载结果快照](API_FULL_REFERENCE.md#10-3-get-/invocations/logid/result-json-下载结果快照) | 已核对 |
| GET | `/invocations/{log_id}` | [10.2 GET /invocations/{log_id} 查询调用详情](API_FULL_REFERENCE.md#10-2-get-/invocations/logid-查询调用详情) | 已核对 |
| GET | `/agent` | [16.1 GET /agent/files 搜索可引用文件](API_FULL_REFERENCE.md#16-1-get-/agent/files-搜索可引用文件) | 已核对 |
| GET | `/agent/files` | [16.1 GET /agent/files 搜索可引用文件](API_FULL_REFERENCE.md#16-1-get-/agent/files-搜索可引用文件) | 已核对 |
| POST | `/agent/stream` | [16.2 POST /agent/stream 流式问答](API_FULL_REFERENCE.md#16-2-post-/agent/stream-流式问答) | 已核对 |
| GET | `/health` | [17.1 GET /health 存活检查](API_FULL_REFERENCE.md#17-1-get-/health-存活检查) | 已核对 |
