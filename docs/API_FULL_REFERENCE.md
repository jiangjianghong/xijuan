# 析卷 AI 全量接口手册

> 对应服务版本 0.3.0
> Base URL 示例：`http://localhost:5019`
> 覆盖范围：当前源码注册的全部业务接口，OpenAPI 内共 81 个方法/路径组合，另说明手册读取、健康检查和工作台页面。本文档是自包含手册：接口 schema、业务语义、调用示例、参数说明、副作用、错误细节、配置指南、数据模型、枚举、架构说明均在本文内说明。核对日期：2026-11-25；源码实现优先于历史文档。

## 0. 系统架构与处理流程

本系统的核心目标是把上传的 PDF 转换为可检索、可溯源、可自动判断的结构化结果。一次完整处理按 MinerU 解析、表格识别、文本分块、向量入库、字段提取、逻辑分析六个阶段推进；类型关闭 enable_embedding 时跳过向量计算/入库并继续下游；接口层负责提交任务、查询状态、管理配置、调试规则和读取结果。

### 0.1 读者视角

| 读者 | 建议阅读顺序 | 重点 |
|---|---|---|
| 接入方 / 调用方 | 系统流程 -> 公共约定 -> `/file/parse` -> 回调 / SSE -> 结果查询接口 | 如何上传、如何等待完成、如何读取结果 |
| 配置维护者 | 文档类型 -> 字段提取 -> 逻辑分析 -> 调试接口 -> 复制 / 导入导出 | 如何为不同文件类型配置字段和规则 |
| 前端开发 | 接口总览 -> 文件状态 / 详情 -> 回调 / SSE -> source_refs / 页码 | 如何展示队列、详情、PDF 定位和错误 |
| 后端维护者 | 架构分层 -> 状态机 -> 数据模型 -> 配置项 | 如何理解边界、副作用和已知风险 |

### 0.2 逻辑架构

| 层级 | 目录 / 模块 | 职责 | 关键输出 |
|---|---|---|---|
| HTTP 接入层 | `app.py`、`blue_print/` | 注册 FastAPI 应用、路由、静态 UI、SSE / PDF 响应 | `/file`、`/extraction`、`/analysis`、`/doctype`、`/search`、`/log`、`/auth`、`/settings`、`/runtime`、`/invocations`、`/api-reference`、`/agent` |
| 业务编排层 | `service/pipeline_service.py` | 编排六阶段处理、失败标记、从阶段重试、回调 / SSE 事件 | `files.progress`、阶段产物、最终结果 |
| 阶段服务层 | `service/parse_service.py`、`table_service.py`、`chunk_service.py`、`embedding_service.py`、`extraction_service.py`、`analysis_service.py` | 执行每个具体阶段 | Markdown、表格、分块、向量、字段结果、分析结果 |
| 配置与模型层 | `model/`、`utils/config.py` | SQLAlchemy ORM、Pydantic schema、配置加载 | MySQL 表、请求 / 响应模型、运行时配置 |
| 外部依赖层 | MinerU、OpenAI-compatible LLM / Embedding / VL、Milvus、MySQL | PDF 解析、语言模型、视觉模型、向量库、关系库 | 解析内容、模型输出、向量召回、持久化数据 |
| 前端展示层 | `ui/` | 文件列表、处理队列、文件详情弹窗、字段 / 规则配置、日志查看 | `/ui` 静态页面 |

### 0.3 核心数据流

```text
PDF 上传
  -> /file/parse 创建 files 记录并落盘到 vl_model.pdf_storage_dir（默认 uploads/{file_id}.pdf）
  -> parsing: MinerU 解析 PDF 为 Markdown / middle_json / page_mapping
  -> tableing: 从 Markdown 表格块提取表名、表格内容和页码
  -> chunking: 把正文和表格切成可检索分块
  -> embedding: 将 MySQL 父块切为向量子块写入 Milvus；类型关闭时跳过计算/入库
  -> extracting: 使用提交时选定的字段版本快照，执行 table / text / vl 与进阶字段抽取
  -> analyzing: 使用提交时选定的规则版本快照，执行 judge / calc / custom
  -> complete: 文件进入完成态，调用方读取 extraction / analysis / detail
```

### 0.4 六阶段处理管线

| 阶段 | progress | 入口服务 | 主要动作 | 主要产物 | 失败态 |
|---|---|---|---|---|---|
| PDF 解析 | `parsing` | `parse_service` | 调 MinerU，生成 Markdown、middle_json，构建页码映射 | `file_content` | `parsing_failed` |
| 表格识别 | `tableing` | `table_service` | 提取 HTML 表格块，用 LLM / 回退规则识别表名 | `file_table` | `tableing_failed` |
| 文本分块 | `chunking` | `chunk_service` | 递归切分 Markdown，表格作为独立块处理 | `file_chunk` | `chunking_failed` |
| 向量入库 | `embedding` | `embedding_service` | 父块再切子块，调 embedding API 写 Milvus；类型关闭时跳过 | Milvus 向量 | `embedding_failed` |
| 字段提取 | `extracting` | `extraction_service` | 按 `type_id` 加载字段，执行 table / text / vl 抽取 | `extraction_result` | `extracting_failed` |
| 逻辑分析 | `analyzing` | `analysis_service` | 按 `type_id` 加载规则，执行 judge / calc / custom | `analysis_result` | `analyzing_failed` |

### 0.5 配置隔离与执行关系

每个文件只绑定一个 `type_id`。字段配置 `extraction_field` 和分析规则 `analysis_rule` 都按 `type_id` 隔离，上传/重试提交时按同类型配置和所选 field_versions/rule_versions 保存文件配置快照，执行按快照的 enabled 状态筛选。未指定版本取当前最新；存在快照时，执行期间编辑配置不会改变该文件选定的字段/规则。历史文件缺快照才回退同类型当前启用配置。跨类型复用不能直接共享配置，需要通过复制、导入或派生类型生成独立副本；复制后修改源类型不会影响目标类型。

`field_id` 与 `rule_id` 在当前实现中是全局唯一，不只是类型内唯一。保存配置时，如果同一个 ID 已被其它 `type_id` 占用，会返回冲突错误。

### 0.6 运行模式与通知方式

| 场景 | 调用方式 | 返回方式 | 适用对象 |
|---|---|---|---|
| 后台处理 | `mode=async` | 立即返回任务 ID / 文件 ID，后续靠轮询或回调 | 前端上传、外部系统异步集成 |
| 阻塞处理 | `mode=sync` | 接口阻塞直到执行完成或失败 | 小文件、脚本调试、测试环境 |
| 流式处理 | `mode=stream` | SSE 分阶段返回事件 | 需要实时进度展示的页面或命令行 |
| 回调通知 | `callback_url` | 非 stream 模式按对应接口约定 POST 事件；simple 省略单项完成通知 | 外部业务系统接收处理结果 |

### 0.7 结果读取路径

| 目标 | 推荐接口 | 说明 |
|---|---|---|
| 查处理进度 | `GET /file/{file_id}/status` | 只读基础状态和错误 |
| 查完整详情 | `GET /file/{file_id}/detail` | 读取文件元数据、阶段时间、入参和配置版本；内容和结果分别查询 |
| 查原始 Markdown | `GET /file/{file_id}/content` | 基于 page_mapping 返回逐页 Markdown 数组，不含 middle_json；无映射时返回 [] |
| 查表格 | `GET /file/{file_id}/tables` | 读取 tableing 产物 |
| 查分块 | `GET /file/{file_id}/chunks` | 读取 chunking 产物 |
| 查字段结果 | `GET /file/{file_id}/extraction` | 字段抽取值、理由、页码、溯源 |
| 查分析结果 | `GET /file/{file_id}/analysis` | 规则结论、依赖字段、溯源 |
| 查 PDF | `GET /file/{file_id}/pdf` | 原始 PDF 二进制，可能因保留策略被清理 |

### 0.8 核心对象关系

| 对象 | 主键 / 标识 | 上游来源 | 下游使用方 | 说明 |
|---|---|---|---|---|
| 文档类型 | `type_id` | `/doctype` 创建或导入 | 文件、字段、规则 | 隔离不同文件格式的配置集合 |
| 文件记录 | `file_id` | `/file/parse` 上传创建 | 全部阶段服务、结果查询 | 每次上传生成新 ID，同名文件不复用 |
| 原始 PDF | `<vl_model.pdf_storage_dir>/{file_id}.pdf`（默认 uploads） | 上传时落盘 | PDF 预览、VL 抽取 | 可能被保留策略清理；清理后 PDF 预览和 VL 会失败 |
| 解析内容 | `file_content.file_id` | parsing 阶段 | tableing、chunking、page 检索、页码映射 | 保存 Markdown、middle_json、page_mapping |
| 表格产物 | `file_id + table_index` | tableing 阶段 | table 字段抽取、表格查看 | 表名由 LLM 或回退规则得到 |
| 分块产物 | `file_id + chunk_id` | chunking 阶段 | MySQL 文本检索、embedding | 普通文本按规则切分，表格通常作为独立块 |
| 向量数据 | `file_id + chunk_id` | embedding 阶段 | `/search`、`vector_db` 字段抽取 | Milvus 存子块向量，经 parent_chunk_id 对应 MySQL 父块，不随回调下发 |
| 字段配置 | `field_id` | `/extraction/fields` | extracting 阶段、调试接口 | 当前实现全局唯一，按 `type_id` 隔离执行 |
| 字段结果 | `file_id + field_id` | extracting 阶段 | `/file/{id}/extraction`、analysis 规则 | 包含 reason、value、pages、source_pages、source_refs |
| 分析规则 | `rule_id` | `/analysis/rules` | analyzing 阶段、独立分析 | 当前实现全局唯一，按 `type_id` 隔离执行 |
| 分析结果 | `file_id + rule_id` | analyzing 阶段或 source=file、persist=true 的 `/analysis/run` | `/file/{id}/analysis` | 包含结论、理由、依赖字段值和溯源 |

核心关系可以简化为：`type_id` 决定配置集合，`file_id` 串联全部阶段产物，`field_id` 决定抽取结果，`rule_id` 决定分析结论。调用方读取结果时，通常以 `file_id` 为入口；配置维护时，通常以 `type_id` 为入口。

---

## 目录

- [0. 系统架构与处理流程](#0-系统架构与处理流程)
  - [0.1 读者视角](#0-1-读者视角)
  - [0.2 逻辑架构](#0-2-逻辑架构)
  - [0.3 核心数据流](#0-3-核心数据流)
  - [0.4 六阶段处理管线](#0-4-六阶段处理管线)
  - [0.5 配置隔离与执行关系](#0-5-配置隔离与执行关系)
  - [0.6 运行模式与通知方式](#0-6-运行模式与通知方式)
  - [0.7 结果读取路径](#0-7-结果读取路径)
  - [0.8 核心对象关系](#0-8-核心对象关系)
- [1. 公共约定](#1-公共约定)
  - [1.1 服务入口](#1-1-服务入口)
  - [1.2 通用响应信封](#1-2-通用响应信封)
  - [1.3 通用状态码](#1-3-通用状态码)
  - [1.4 处理管线与进度状态](#1-4-处理管线与进度状态)
  - [1.5 ID 与隔离规则](#1-5-id-与隔离规则)
  - [1.6 分页约定](#1-6-分页约定)
  - [1.7 请求级模型配置 model_config](#1-7-请求级模型配置-modelconfig)
  - [1.8 身份、来源检查与示例调用约定](#1-8-身份-来源检查与示例调用约定)
- [2. 接口总览](#2-接口总览)
- [3. 文件处理接口 /file](#3-文件处理接口-/file)
  - [3.1 GET /file/list 分页查询文件列表](#3-1-get-/file/list-分页查询文件列表)
  - [3.2 GET /file/processing 查询处理中队列](#3-2-get-/file/processing-查询处理中队列)
  - [3.3 POST /file/context_query 文件片段上下文查询](#3-3-post-/file/contextquery-文件片段上下文查询)
  - [3.4 DELETE /file/batch 批量删除文件](#3-4-delete-/file/batch-批量删除文件)
  - [3.5 POST /file/parse 上传 PDF 并启动处理管线](#3-5-post-/file/parse-上传-pdf-并启动处理管线)
  - [3.6 GET /file/{file_id}/status 查询文件处理状态](#3-6-get-/file/fileid/status-查询文件处理状态)
  - [3.7 GET /file/{file_id}/pdf 下载/预览原始 PDF](#3-7-get-/file/fileid/pdf-下载/预览原始-pdf)
  - [3.8 DELETE /file/{file_id} 删除单个文件](#3-8-delete-/file/fileid-删除单个文件)
  - [3.9 POST /file/{file_id}/retry/{stage} 从指定阶段重试](#3-9-post-/file/fileid/retry/stage-从指定阶段重试)
  - [3.10 POST /file/{file_id}/retry/extracting 快捷重试字段提取](#3-10-post-/file/fileid/retry/extracting-快捷重试字段提取)
  - [3.11 POST /file/{file_id}/retry/analyzing 快捷重试逻辑分析](#3-11-post-/file/fileid/retry/analyzing-快捷重试逻辑分析)
  - [3.12 GET /file/{file_id}/tables 查询文件表格列表](#3-12-get-/file/fileid/tables-查询文件表格列表)
  - [3.13 GET /file/{file_id}/chunks 查询文件分块列表](#3-13-get-/file/fileid/chunks-查询文件分块列表)
  - [3.14 POST /file/{file_id}/recompute_page_mapping 重算页码映射](#3-14-post-/file/fileid/recomputepagemapping-重算页码映射)
  - [3.15 GET /file/{file_id}/outline 查询章节大纲](#3-15-get-/file/fileid/outline-查询章节大纲)
  - [3.16 GET /file/{file_id}/content 按页返回 Markdown 内容](#3-16-get-/file/fileid/content-按页返回-markdown-内容)
  - [3.17 GET /file/{file_id}/extraction 查询字段提取结果](#3-17-get-/file/fileid/extraction-查询字段提取结果)
  - [3.18 GET /file/{file_id}/analysis 查询逻辑分析结果](#3-18-get-/file/fileid/analysis-查询逻辑分析结果)
  - [3.19 GET /file/{file_id}/detail 查询完整文件详情](#3-19-get-/file/fileid/detail-查询完整文件详情)
  - [3.20 GET /file/stats 文件处理统计](#3-20-get-/file/stats-文件处理统计)
- [4. 字段提取接口 /extraction](#4-字段提取接口-/extraction)
  - [4.1 GET /extraction/match-prompt-defaults 获取提示词模板默认值](#4-1-get-/extraction/match-prompt-defaults-获取提示词模板默认值)
  - [4.2 GET /extraction/fields 查询字段配置](#4-2-get-/extraction/fields-查询字段配置)
  - [4.3 POST /extraction/fields 新增字段 / 新版本 / 修改指定版本](#4-3-post-/extraction/fields-新增字段-/-新版本-/-修改指定版本)
  - [4.4 DELETE /extraction/fields/{field_id} 删除字段配置](#4-4-delete-/extraction/fields/fieldid-删除字段配置)
  - [4.5 GET /extraction/fields/{field_id}/check 检查字段 ID 是否存在](#4-5-get-/extraction/fields/fieldid/check-检查字段-id-是否存在)
  - [4.6 POST /extraction/test 字段提取同步调试](#4-6-post-/extraction/test-字段提取同步调试)
  - [4.7 POST /extraction/test/stream 字段提取流式调试](#4-7-post-/extraction/test/stream-字段提取流式调试)
  - [4.8 GET /extraction/fields/{field_id}/versions 查询字段全部版本](#4-8-get-/extraction/fields/fieldid/versions-查询字段全部版本)
  - [4.9 GET /extraction/fields/{field_id}/versions/{version} 查询指定版本](#4-9-get-/extraction/fields/fieldid/versions/version-查询指定版本)
  - [4.10 PATCH /extraction/fields/{field_id}/versions/{version}/name 修改字段版本名称](#4-10-patch-/extraction/fields/fieldid/versions/version/name-修改字段版本名称)
  - [4.11 PUT /extraction/fields/{field_id}/default-version 设置字段固定默认版本](#4-11-put-/extraction/fields/fieldid/default-version-设置字段固定默认版本)
  - [4.12 DELETE /extraction/fields/{field_id}/versions/{version} 删除字段历史版本](#4-12-delete-/extraction/fields/fieldid/versions/version-删除字段历史版本)
- [5. 逻辑分析接口 /analysis](#5-逻辑分析接口-/analysis)
  - [5.1 GET /analysis/rules 查询分析规则](#5-1-get-/analysis/rules-查询分析规则)
  - [5.2 POST /analysis/rules 新增/更新分析规则](#5-2-post-/analysis/rules-新增/更新分析规则)
  - [5.3 DELETE /analysis/rules/{rule_id} 删除分析规则](#5-3-delete-/analysis/rules/ruleid-删除分析规则)
  - [5.4 GET /analysis/rules/{rule_id}/check 检查规则 ID 是否存在](#5-4-get-/analysis/rules/ruleid/check-检查规则-id-是否存在)
  - [5.5 POST /analysis/test 逻辑分析同步调试](#5-5-post-/analysis/test-逻辑分析同步调试)
  - [5.6 POST /analysis/run 独立逻辑分析执行](#5-6-post-/analysis/run-独立逻辑分析执行)
  - [5.7 POST /analysis/test/stream 逻辑分析流式调试](#5-7-post-/analysis/test/stream-逻辑分析流式调试)
  - [5.8 GET /analysis/tasks/{task_id} 查询独立分析任务](#5-8-get-/analysis/tasks/taskid-查询独立分析任务)
  - [5.9 GET /analysis/rules/{rule_id}/versions 查询规则版本列表](#5-9-get-/analysis/rules/ruleid/versions-查询规则版本列表)
  - [5.10 GET /analysis/rules/{rule_id}/versions/{version} 查询规则版本详情](#5-10-get-/analysis/rules/ruleid/versions/version-查询规则版本详情)
  - [5.11 PATCH /analysis/rules/{rule_id}/versions/{version}/name 修改规则版本名称](#5-11-patch-/analysis/rules/ruleid/versions/version/name-修改规则版本名称)
  - [5.12 PUT /analysis/rules/{rule_id}/default-version 设置规则固定默认版本](#5-12-put-/analysis/rules/ruleid/default-version-设置规则固定默认版本)
  - [5.13 DELETE /analysis/rules/{rule_id}/versions/{version} 删除规则历史版本](#5-13-delete-/analysis/rules/ruleid/versions/version-删除规则历史版本)
- [6. 文档类型接口 /doctype](#6-文档类型接口-/doctype)
  - [6.1 GET /doctype/list 查询文档类型列表](#6-1-get-/doctype/list-查询文档类型列表)
  - [6.2 POST /doctype 新增/更新文档类型](#6-2-post-/doctype-新增/更新文档类型)
  - [6.3 PUT /doctype/{type_id} 更新文档类型，可改 ID](#6-3-put-/doctype/typeid-更新文档类型-可改-id)
  - [6.4 DELETE /doctype/{type_id} 删除文档类型](#6-4-delete-/doctype/typeid-删除文档类型)
  - [6.5 POST /doctype/batch_delete 批量删除文档类型](#6-5-post-/doctype/batchdelete-批量删除文档类型)
  - [6.6 POST /doctype/{type_id}/copy_from 从源类型复制配置](#6-6-post-/doctype/typeid/copyfrom-从源类型复制配置)
  - [6.7 GET /doctype/{type_id}/export 导出类型配置](#6-7-get-/doctype/typeid/export-导出类型配置)
  - [6.8 POST /doctype/import 从 JSON 载荷导入配置](#6-8-post-/doctype/import-从-json-载荷导入配置)
  - [6.9 GET /doctype/{type_id}/params 查询类型入参定义](#6-9-get-/doctype/typeid/params-查询类型入参定义)
  - [6.10 POST /doctype/{type_id}/params 新增/更新类型入参](#6-10-post-/doctype/typeid/params-新增/更新类型入参)
  - [6.11 DELETE /doctype/{type_id}/params/{param_key} 删除类型入参](#6-11-delete-/doctype/typeid/params/paramkey-删除类型入参)
  - [6.12 GET /doctype/{type_id}/config_version 查询配置版本](#6-12-get-/doctype/typeid/configversion-查询配置版本)
  - [6.13 GET /doctype/projects 查询项目列表](#6-13-get-/doctype/projects-查询项目列表)
  - [6.14 POST /doctype/projects 新增/更新项目](#6-14-post-/doctype/projects-新增/更新项目)
  - [6.15 DELETE /doctype/projects/{project_id} 删除项目](#6-15-delete-/doctype/projects/projectid-删除项目)
  - [6.16 POST /doctype/batch_assign_project 批量归类类型到项目](#6-16-post-/doctype/batchassignproject-批量归类类型到项目)
  - [6.17 POST /doctype/{type_id}/promote 标记为模板](#6-17-post-/doctype/typeid/promote-标记为模板)
  - [6.18 POST /doctype/{type_id}/demote 取消模板标记](#6-18-post-/doctype/typeid/demote-取消模板标记)
- [7. 向量检索接口 /search](#7-向量检索接口-/search)
  - [7.1 POST /search 向量相似度检索](#7-1-post-/search-向量相似度检索)
- [8. 管理员认证与系统设置 /auth、/settings](#8-管理员认证与系统设置-/auth-/settings)
  - [8.1 POST /auth/login 管理员登录（兼容 POST /settings/login）](#8-1-post-/auth/login-管理员登录-兼容-post-/settings/login)
  - [8.2 GET /auth/session 查询 Cookie 会话（兼容 GET /settings/session）](#8-2-get-/auth/session-查询-cookie-会话-兼容-get-/settings/session)
  - [8.3 GET /settings/config 读取运行时配置](#8-3-get-/settings/config-读取运行时配置)
  - [8.4 PATCH /settings/config 更新运行时配置](#8-4-patch-/settings/config-更新运行时配置)
  - [8.5 POST /auth/logout 退出登录（兼容 POST /settings/logout）](#8-5-post-/auth/logout-退出登录-兼容-post-/settings/logout)
  - [8.6 GET /settings/access 读取访问控制](#8-6-get-/settings/access-读取访问控制)
  - [8.7 POST /settings/access/keys 创建 API Key](#8-7-post-/settings/access/keys-创建-api-key)
  - [8.8 POST /settings/access/allowlist 创建 IP 白名单](#8-8-post-/settings/access/allowlist-创建-ip-白名单)
  - [8.9 PATCH /settings/access/{kind}/{entry_id} 启用/禁用条目](#8-9-patch-/settings/access/kind/entryid-启用/禁用条目)
  - [8.10 DELETE /settings/access/{kind}/{entry_id} 删除条目](#8-10-delete-/settings/access/kind/entryid-删除条目)
  - [8.11 POST /settings/access/keys/{entry_id}/rotate 重新生成密钥](#8-11-post-/settings/access/keys/entryid/rotate-重新生成密钥)
  - [8.12 POST /settings/models/list 获取模型列表](#8-12-post-/settings/models/list-获取模型列表)
  - [8.13 POST /settings/models/test 测试模型连接](#8-13-post-/settings/models/test-测试模型连接)
- [9. 运行时监控接口 /runtime](#9-运行时监控接口-/runtime)
  - [9.1 GET /runtime/concurrency 查询并发池状态](#9-1-get-/runtime/concurrency-查询并发池状态)
- [10. 业务调用日志接口 /invocations](#10-业务调用日志接口-/invocations)
  - [10.1 GET /invocations 分页查询调用日志](#10-1-get-/invocations-分页查询调用日志)
  - [10.2 GET /invocations/{log_id} 查询调用详情](#10-2-get-/invocations/logid-查询调用详情)
  - [10.3 GET /invocations/{log_id}/result.json 下载结果快照](#10-3-get-/invocations/logid/result-json-下载结果快照)
- [11. 日志接口 /log](#11-日志接口-/log)
  - [11.1 GET /log/files 查询日志文件列表](#11-1-get-/log/files-查询日志文件列表)
  - [11.2 GET /log/recent 查询最近日志](#11-2-get-/log/recent-查询最近日志)
  - [11.3 GET /log/stream 实时日志流](#11-3-get-/log/stream-实时日志流)
- [12. 异步回调契约](#12-异步回调契约)
  - [12.1 适用接口、投递与时序](#12-1-适用接口-投递与时序)
  - [12.2 文件管线回调信封](#12-2-文件管线回调信封)
  - [12.3 stage_done 完整负载](#12-3-stagedone-完整负载)
  - [12.4 独立分析任务回调](#12-4-独立分析任务回调)
- [13. SSE 流式事件契约](#13-sse-流式事件契约)
  - [13.1 传输格式与流分类](#13-1-传输格式与流分类)
  - [13.2 文件管线事件与字段](#13-2-文件管线事件与字段)
  - [13.3 独立分析流](#13-3-独立分析流)
  - [13.4 调试、日志与助手流](#13-4-调试-日志与助手流)
- [14. 枚举与关键结构速查](#14-枚举与关键结构速查)
  - [14.1 枚举](#14-1-枚举)
  - [14.2 source_refs 结构要点](#14-2-sourcerefs-结构要点)
  - [14.3 pages 与 source_pages](#14-3-pages-与-sourcepages)
  - [14.4 占位符规则](#14-4-占位符规则)
- [15. 附录](#15-附录)
  - [15.1 附录导航](#15-1-附录导航)
  - [15.2 逻辑分析配置手册](#15-2-逻辑分析配置手册)
  - [15.3 config.yaml 配置手册](#15-3-config-yaml-配置手册)
  - [15.4 字段提取配置手册](#15-4-字段提取配置手册)
  - [15.5 source_refs 溯源结构与页码定位](#15-5-sourcerefs-溯源结构与页码定位)
  - [15.6 库表结构](#15-6-库表结构)
  - [15.7 枚举值与状态机](#15-7-枚举值与状态机)
  - [15.8 MinerU 解析集成](#15-8-mineru-解析集成)
- [16. 文档智能体接口 /agent](#16-文档智能体接口-/agent)
  - [16.1 GET /agent/files 搜索可引用文件](#16-1-get-/agent/files-搜索可引用文件)
  - [16.2 GET /agent/conversations 会话列表](#16-2-get-/agent/conversations-会话列表)
  - [16.3 GET /agent/conversations/{conversation_id} 会话详情](#16-3-get-/agent/conversationsconversation_id-会话详情)
  - [16.4 PATCH /agent/conversations/{conversation_id} 更新会话](#16-4-patch-/agent/conversationsconversation_id-更新会话)
  - [16.5 POST /agent/stream 流式问答](#16-5-post-/agent/stream-流式问答)
  - [16.6 GET /agent/skills 查询 Skill](#16-6-get-/agent/skills-查询-skill)
  - [16.7 GET /agent/conversations/{conversation_id}/attachments/{attachment_id} 读取页图](#16-7-get-/agent/conversationsconversation_id/attachmentsattachment_id-读取页图)
  - [16.8 POST /agent/conversations/{conversation_id}/suggestions 生成推荐追问](#16-8-post-/agent/conversationsconversation_id/suggestions-生成推荐追问)
- [17. 健康检查、手册读取与服务页面](#17-健康检查-手册读取与服务页面)
  - [17.1 GET /health 存活检查](#17-1-get-/health-存活检查)
  - [17.2 GET /api-reference 读取总手册](#17-2-get-/api-reference-读取总手册)
  - [17.3 HTML、静态资源与跳转](#17-3-html-静态资源与跳转)

## 1. 公共约定

### 1.1 服务入口

| 项 | 说明 |
|---|---|
| 默认服务地址 | `http://localhost:5019` |
| Swagger UI | `GET /docs` |
| OpenAPI JSON | 运行服务可暴露 FastAPI OpenAPI schema；本文档已把当前接口结构和业务说明写入正文 |
| 前端页面 | `GET /ui/` |
| 鉴权 | 所有受保护接口（含系统设置、Key 管理、删除与日志）均接受管理员 Cookie、Bearer API Key 或 IP/CIDR 白名单；详见第 8 章 |
| JSON 编码 | UTF-8，接口消息、字段名、日志和错误文本大量使用中文 |

示例采用 Bash/curl 语法，`<API_KEY>`、`<FILE_ID>`、`<VERSION>` 等需替换为真实值。PowerShell 请使用 curl.exe，并按本地 Shell 调整续行和引号。

### 1.2 通用响应信封

大多数 JSON 接口返回 `ResponseWrapper`；例外包括智能体 `/agent/*` 业务接口、`/health`、`/invocations/{log_id}/result.json` 的裸 JSON，SSE、PDF、图片二进制、HTML 与重定向也不包信封。

| 字段 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `code` | integer | 是 | 业务状态码。成功通常为 `200`；少量业务校验失败会在 HTTP 200 下返回 `code=400` |
| `message` | string | 是 | 人类可读消息，默认 `success` |
| `data` | any/null | 是 | 业务负载；没有业务负载时仍输出 data:null |

成功示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {"file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340"}
}
```

HTTPException 错误示例：

```json
{"detail": "文件不存在"}
```

Pydantic 422 校验错误示例：

```json
{
  "detail": [
    {
      "type": "value_error",
      "loc": ["body", "expression"],
      "msg": "expression 必须包含至少一个 <field_result>字段标识</field_result> 占位符"
    }
  ]
}
```

### 1.3 通用状态码

| HTTP | 典型场景 | 响应形态 |
|---|---|---|
| `200` | 成功、异步任务已受理、批量操作完成、SSE 建连、PDF 下载 | `ResponseWrapper` / SSE / PDF |
| `400` | 参数值不合法、业务前置校验失败 | `{"detail":"..."}` 或 `ResponseWrapper` |
| `401` | 无有效 Cookie、Bearer Key 或白名单；账号密码错误 | {"detail":"..."} |
| `403` | 来源检查拒绝；登录或有效 Cookie 写请求缺安全头 | {"detail":"..."} |
| `404` | 文件、字段、规则、类型、项目、日志文件、原始 PDF 不存在 | `{"detail":"..."}` 或 `ResponseWrapper` |
| `409` | ID 被其它类型占用、删除存在依赖但未强制 | `{"detail":"..."}` 或 `ResponseWrapper` |
| `422` | 字段类型、正则、枚举、模型级校验失败，或设置/访问控制业务校验拒绝 | detail 校验数组，或 {"detail":"业务错误"} |
| `429` | 管理员登录失败达到限速 | {"detail":"..."} |
| `500` | 外部依赖或内部执行异常 | {"detail":"..."} 或 ResponseWrapper |
| `503` | Agent 模型未配置，或 Uvicorn proxy headers 配置冲突 | {"detail":"..."} |

### 1.4 处理管线与进度状态

文件先排队等待当前进程管线令牌，再进入 6 阶段；queued 不是第七个处理阶段：

```text
queued -> parsing -> tableing -> chunking -> embedding -> extracting -> analyzing -> complete
```

每个运行态都有对应失败态：`parsing_failed`、`tableing_failed`、`chunking_failed`、`embedding_failed`、`extracting_failed`、`analyzing_failed`。失败时 `files.error` 保存错误。服务启动恢复把残留 `*ing` 改为对应 `*_failed`；queued 因内存后台任务丢失改为 parsing_failed，需显式重试。独立分析任务及调用日志分别恢复失败状态，不自动续跑，并清理相应孤儿阶段数据。

### 1.5 ID 与隔离规则

| 对象 | 字段 | 规则 |
|---|---|---|
| 文件 | `file_id` | 由 `type_id`、文件名、纳秒时间戳、随机盐生成 SHA256 前 32 位；每次上传都生成新 ID，同名文件不去重 |
| 文档类型 | `type_id` | `^[a-zA-Z0-9_-]+$`，最长 64。文件、字段配置、规则配置按此隔离 |
| 字段配置 | `field_id` | `^[a-zA-Z0-9_]+$`，最长 100。当前实现全局唯一，不能跨 `type_id` 复用同 ID |
| 分析规则 | `rule_id` | `^[a-zA-Z0-9_]+$`，最长 100。当前实现全局唯一，不能跨 `type_id` 复用同 ID |

### 1.6 分页约定

`GET /file/list` 固定返回 `data={items,total,page,page_size,total_pages}`。`GET /doctype/list` 为兼容旧调用方，只有同时传入 `page` 和 `page_size` 才返回 `data={items,total}`；否则返回 `data=[...]`。

---

### 1.7 请求级模型配置 `model_config`

上传主流程、指定阶段重试、独立逻辑分析、字段提取调试和逻辑分析调试均支持可选 `model_config`，同步、异步和流式模式语义一致。允许字段是设置模型组的受限子集：`extraction`、`analysis`、`table_name_validation`、`rerank`、`vl_model`、`embedding`。

字段按“只覆盖请求中出现的键”合并；不传的分组/字段继续使用服务器设置。字段值会按与设置相同的 Pydantic 规则校验，未知分组、未知字段、类型错误或数值越界会拒绝请求。

所有分组及其字段都是可选的，没有额外的请求级固定默认值。`model_config` 整体不传、传 `null` 或传 `{}` 均表示沿用设置；分组值必须是对象，分组传 `{}` 表示该组不覆盖，传 `null` 则校验失败。只有下表明确标为可空的字段才接受 `null`，例如 `extraction.api_key=null` 不合法。

| 分组 | 可覆盖字段 | 类型与约束 | 说明 |
|---|---|---|---|
| `extraction` | `base_url` | string | OpenAI 兼容 API 根地址 |
|  | `model` | string | 文本/表格抽取模型 |
|  | `api_key` | string | API Key；传 `""` 表示本次不发送 `Authorization` |
|  | `timeout` | integer >= 1 | 单次文本模型请求超时秒数 |
|  | `retry_count` | integer >= 1 | 最大请求尝试次数，包含首次调用；`1` 表示不重试 |
|  | `max_context_length` | integer >= 1 | 检索证据兼容字符上限；同时作为表名上文的字符上限 |
|  | `max_context_tokens` | integer >= 1 | 使用设置页当前 `tokenizer.encoding` 估算完整抽取提示词预算，超限时裁剪证据；固定提示词已超限则停止请求 |
|  | `temperature` | number >= 0 | 采样温度 |
|  | `top_p` | number 0..1 或 null | nucleus sampling；`null` 表示不发送该参数 |
|  | `extra_params` | object | 按键合并到请求顶层；可按供应商要求包含嵌套的 `extra_body` |
| `analysis` | `base_url` | string | 逻辑分析模型 API 根地址；分析模型不回退到 extraction |
|  | `model` | string | judge/custom 模型 |
|  | `api_key` | string | API Key；空字符串不发送鉴权头 |
|  | `retry_count` | integer >= 1 | 最大请求尝试次数，包含首次调用；`1` 表示不重试 |
|  | `max_context_tokens` | integer >= 1 | judge/custom 最终提示词 Token 上限；超限时拒绝发送，不截断依赖字段值 |
|  | `temperature` | number >= 0 | 采样温度 |
|  | `top_p` | number 0..1 或 null | nucleus sampling；`null` 表示不发送该参数 |
|  | `extra_params` | object | 按键合并到请求顶层；可按供应商要求包含嵌套的 `extra_body` |
|  | `calc_precision` | integer >= 0 | calc 结果小数位数 |
|  | `judge_timeout` | integer >= 1 | judge/custom 请求超时秒数 |
| `rerank` | `base_url` | string | Cohere-compatible Rerank API 根地址；客户端追加 `/rerank` |
|  | `model` | string | Rerank 模型名 |
|  | `api_key` | string | API Key；空字符串不发送鉴权头 |
|  | `timeout` | integer >= 1 | 单次 Rerank 请求超时秒数 |
|  | `retry_count` | integer >= 1 | 最大请求尝试次数，包含首次调用 |
| `table_name_validation` | `base_url` / `model` | string 或 null | 表名识别 API 根地址、模型名；空字符串或 `null` 时继承本次调用的 extraction 对应值 |
|  | `api_key` | string 或 null | `null` 时继承本次调用的 extraction 密钥；空字符串表示不发送鉴权头 |
|  | `timeout` | integer >= 1 或 null | 单次请求超时秒数；`null` 时继承 extraction.timeout |
|  | `retry_count` | integer >= 1 或 null | 包含首次调用的最大尝试次数；`null` 时继承 extraction.retry_count |
|  | `max_context_length` | integer >= 1 或 null | 表名前文字符上限；`null` 时继承 extraction.max_context_length |
|  | `max_context_tokens` | integer >= 1 或 null | 表名校验上下文 Token 上限；`null` 时继承 extraction.max_context_tokens |
|  | `max_context_lines` | integer >= 1 或 null | 表名前文行数上限；`null` 时使用 3 行 |
|  | `temperature` | number >= 0 或 null | `null` 时继承本次调用的 extraction.temperature |
|  | `top_p` | number 0..1 或 null | `null` 时继承本次调用的 extraction.top_p；继承结果仍为 `null` 时不发送 |
|  | `extra_params` | object 或 null | 按键合并到请求顶层；未设置思考参数（`enable_thinking`/`reasoning_effort`/`thinking`）时继承 extraction 中的 `enable_thinking` 与 `reasoning_effort`，其它参数不继承 |
| `vl_model` | `base_url` / `api_key` / `model` | string | VL API 根地址、Key、模型名 |
|  | `temperature` | number >= 0 | VL 采样温度 |
|  | `max_tokens` | integer >= 1 | VL 最大输出 token 数 |
|  | `timeout` | integer >= 1 | VL 单次请求超时秒数 |
|  | `default_max_pixels` | integer >= 1 | VL 默认图片像素上限；字段 vl_config 已指定 max_pixels 时优先使用字段值 |
|  | `extra_params` | object | 按键合并到请求顶层；可按供应商要求包含嵌套的 `extra_body` |
| `embedding` | `base_url` / `model` / `api_key` | string | 向量模型配置；兼容 `model_name` 别名。为保证 Milvus 维度一致，不能覆盖 `embedding_dim`、`batch_size`、`timeout`、`retry_count` |

以下设置不会被请求级配置修改：所有 `concurrency.*`、`table_name_validation.max_concurrency`、`vl_model.global_max_concurrency`、`vl_model.pdf_storage_dir`，以及 embedding 的只读字段。这样同一服务的请求级模型切换仍共用服务器并发池和存储策略。

兼容以下别名。推荐使用规范字段；同一请求同时传别名与规范字段时，值必须相同，否则拒绝请求。

| 适用分组 | 兼容别名 | 规范字段 |
|---|---|---|
| extraction、table_name_validation | `llm_base_url` | `base_url` |
| extraction、table_name_validation | `llm_model` | `model` |
| extraction、table_name_validation | `llm_api_key` | `api_key` |
| extraction、table_name_validation | `llm_timeout` | `timeout` |
| extraction、table_name_validation | `llm_retry_count` | `retry_count` |
| embedding | `model_name` | `model` |

```json
{
  "model_config": {
    "extraction": {"base_url": "https://example.com/v1", "model": "extract-model", "api_key": "your-key", "temperature": 0.2},
    "analysis": {"base_url": "https://example.com/v1", "model": "judge-model", "judge_timeout": 120},
    "table_name_validation": {"model": "table-title-model", "max_context_lines": 5},
    "vl_model": {"model": "vision-model", "max_tokens": 8192},
    "embedding": {"model": "embedding-model"}
  }
}
```

| 接口 | 传入位置 |
|---|---|
| `POST /file/parse` | multipart 表单字段 `model_config`，值为 JSON 对象字符串，与 `file` 一起提交 |
| `POST /file/{file_id}/retry/{stage}`（含快捷重试） | 可选 JSON 请求体 `{"model_config": {...}}`；原 `mode`、回调参数仍放 query |
| `POST /analysis/run` | JSON 请求体顶层 `model_config`，同一次批次全部 items 共用 |
| `POST /extraction/test`、`POST /extraction/test/stream` | JSON 请求体顶层 `model_config`，与字段 `config` 并列 |
| `POST /analysis/test`、`POST /analysis/test/stream` | JSON 请求体顶层 `model_config`；`re_extract=true` 时临时抽取也使用其中的抽取/VL/Embedding 配置 |

覆盖按字段进行：未传分组或字段继续读取服务器设置。`extra_params` 的键须为字符串，除 model/messages/stream 外可传供应商 JSON 参数，按键浅合并到请求顶层，覆盖 `temperature`、`top_p` 等标准参数；`model`、`messages`、`stream` 由系统控制。请求附加参数与服务器默认按键合并，空对象不会清空已有键，嵌套对象不深合并。字段/规则级 extra_params 之后仍能覆盖同名参数。比如 `{"reasoning_effort":"low"}` 或 `{"enable_thinking":true}` 会作为顶层参数发送，`{"extra_body":{"enable_thinking":true}}` 会保留嵌套结构。`api_key` 直接传字符串，空字符串表示本次调用不使用密钥，不接受设置读取接口的 `{configured: bool}` 或设置更新的 secrets 操作。兼容 `embedding.model_name` 及 extraction/table_name_validation 的 `llm_base_url`、`llm_model`、`llm_api_key`、`llm_timeout`、`llm_retry_count` 别名；别名与规范字段值冲突时拒绝请求。

配置仅在本次调用及其子任务中生效，不修改 YAML、进程设置或文件记录；后续重试若要继续使用相同模型，需要再次传入。不同请求独立隔离，仍共用服务器的全局和任务并发限制。`concurrency`、旧模型并发字段及 `vl_model.pdf_storage_dir` 不允许覆盖。Embedding 与设置一样只开放 `base_url`、`model`（或 `model_name`）、`api_key`；所选模型需要与现有 Milvus 向量数据及集合维度匹配。

上传表单 JSON 非法、未知分组/字段或参数值非法返回 HTTP 400；重试的配置语义错误返回 HTTP 400（请求体结构错误为 422）；分析与调试 JSON schema 校验失败为 HTTP 422。校验在提交任务前完成，传入密钥在调用日志中脱敏。表名模型按逐字段 null/空字符串规则继承本次 extraction；analysis 不继承 extraction。请求级 api_key 显式空字符串不发鉴权头；未覆盖且服务器密钥为空时，文本客户端保留 Bearer EMPTY 兼容逻辑。

上传示例：

```bash
curl -X POST 'http://localhost:5019/file/parse?mode=async' \
  -H 'Authorization: Bearer <API_KEY>' \
  -F 'file=@example.pdf' \
  -F 'model_config={"extraction":{"model":"extract-model","temperature":0.2},"analysis":{"model":"judge-model"}}'
```

重试示例：

```bash
curl -X POST 'http://localhost:5019/file/FILE_ID/retry/analyzing?mode=sync' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"model_config":{"analysis":{"base_url":"https://example.com/v1","model":"judge-model","api_key":"your-key"}}}'
```


### 1.8 身份、来源检查与示例调用约定

| 方式 | 请求中如何提供 | 适用范围 |
|---|---|---|
| 管理员会话 | Cookie: xijuan_session=<SESSION> | 全部受保护接口；有效 Cookie 的 POST/PUT/PATCH/DELETE 另带 X-Requested-With: XMLHttpRequest |
| API Key | Authorization: Bearer <API_KEY> | 全部受保护接口；完整 Key 以 xj_ 开头，不支持 X-API-Key 或 URL 查询密钥 |
| IP 白名单 | 实际来源 IP 命中启用的 IP/CIDR 条目 | 全部受保护接口，来源端口不参与匹配 |

本文 curl 为 Bash 语法；Windows PowerShell 可使用 curl.exe 并按 shell 调整续行和引号。<API_KEY>/<FILE_ID>/<VERSION> 等为待替换占位符，不是可使用的真实值。省略鉴权头的简化示例仍需要已有 Cookie 或来源白名单。登录接口始终要求 X-Requested-With: XMLHttpRequest；有效管理员 Cookie 优先于 Key/IP，因此同时携带有效 Cookie 的写请求仍需安全头。

来源检查适用于公开和受保护接口：拒绝 Sec-Fetch-Site: cross-site，提供 Origin 时须与当前入口或 access_control.allowed_origins 精确匹配；浏览器跨站页面导航存在跳转登录页的例外。allowed_origins 不授予身份，也不等同 CORS 全放行。命令行通常不发送 Origin/Fetch-Site。可信代理仅由 YAML trusted_proxies 声明，逐跳剥离 X-Forwarded-For；必须以 --no-proxy-headers 启动 Uvicorn，避免原始对端被覆盖。

## 2. 接口总览

当前 register_routers() 注册 83 个方法/路径组合，其中 81 个出现在 OpenAPI；另有 app.py 注册的 GET /health，共列出 84 项。兼容登录路径单独计数；框架文档页、重定向及静态资源见 17.3，不逐文件计数。点击说明可跳转参数表、响应字段和示例。

| 方法 | 路径 | 说明 / 详细章节 | OpenAPI |
|---|---|---|:--:|
| GET | `/file/list` | [3.1 GET /file/list 分页查询文件列表](#3-1-get-/file/list-分页查询文件列表) | 是 |
| GET | `/file/processing` | [3.2 GET /file/processing 查询处理中队列](#3-2-get-/file/processing-查询处理中队列) | 是 |
| GET | `/file/stats` | [3.20 GET /file/stats 文件处理统计](#3-20-get-/file/stats-文件处理统计) | 是 |
| POST | `/file/context_query` | [3.3 POST /file/context_query 文件片段上下文查询](#3-3-post-/file/contextquery-文件片段上下文查询) | 是 |
| DELETE | `/file/batch` | [3.4 DELETE /file/batch 批量删除文件](#3-4-delete-/file/batch-批量删除文件) | 是 |
| POST | `/file/parse` | [3.5 POST /file/parse 上传 PDF 并启动处理管线](#3-5-post-/file/parse-上传-pdf-并启动处理管线) | 是 |
| GET | `/file/{file_id}/status` | [3.6 GET /file/{file_id}/status 查询文件处理状态](#3-6-get-/file/fileid/status-查询文件处理状态) | 是 |
| GET | `/file/{file_id}/pdf` | [3.7 GET /file/{file_id}/pdf 下载/预览原始 PDF](#3-7-get-/file/fileid/pdf-下载/预览原始-pdf) | 是 |
| DELETE | `/file/{file_id}` | [3.8 DELETE /file/{file_id} 删除单个文件](#3-8-delete-/file/fileid-删除单个文件) | 是 |
| POST | `/file/{file_id}/retry/{stage}` | [3.9 POST /file/{file_id}/retry/{stage} 从指定阶段重试](#3-9-post-/file/fileid/retry/stage-从指定阶段重试) | 是 |
| POST | `/file/{file_id}/retry/extracting` | [3.10 POST /file/{file_id}/retry/extracting 快捷重试字段提取](#3-10-post-/file/fileid/retry/extracting-快捷重试字段提取) | 是 |
| POST | `/file/{file_id}/retry/analyzing` | [3.11 POST /file/{file_id}/retry/analyzing 快捷重试逻辑分析](#3-11-post-/file/fileid/retry/analyzing-快捷重试逻辑分析) | 是 |
| GET | `/file/{file_id}/tables` | [3.12 GET /file/{file_id}/tables 查询文件表格列表](#3-12-get-/file/fileid/tables-查询文件表格列表) | 是 |
| GET | `/file/{file_id}/chunks` | [3.13 GET /file/{file_id}/chunks 查询文件分块列表](#3-13-get-/file/fileid/chunks-查询文件分块列表) | 是 |
| POST | `/file/{file_id}/recompute_page_mapping` | [3.14 POST /file/{file_id}/recompute_page_mapping 重算页码映射](#3-14-post-/file/fileid/recomputepagemapping-重算页码映射) | 是 |
| GET | `/file/{file_id}/outline` | [3.15 GET /file/{file_id}/outline 查询章节大纲](#3-15-get-/file/fileid/outline-查询章节大纲) | 是 |
| GET | `/file/{file_id}/content` | [3.16 GET /file/{file_id}/content 按页返回 Markdown 内容](#3-16-get-/file/fileid/content-按页返回-markdown-内容) | 是 |
| GET | `/file/{file_id}/extraction` | [3.17 GET /file/{file_id}/extraction 查询字段提取结果](#3-17-get-/file/fileid/extraction-查询字段提取结果) | 是 |
| GET | `/file/{file_id}/analysis` | [3.18 GET /file/{file_id}/analysis 查询逻辑分析结果](#3-18-get-/file/fileid/analysis-查询逻辑分析结果) | 是 |
| GET | `/file/{file_id}/detail` | [3.19 GET /file/{file_id}/detail 查询完整文件详情](#3-19-get-/file/fileid/detail-查询完整文件详情) | 是 |
| GET | `/extraction/match-prompt-defaults` | [4.1 GET /extraction/match-prompt-defaults 获取提示词模板默认值](#4-1-get-/extraction/match-prompt-defaults-获取提示词模板默认值) | 是 |
| GET | `/extraction/fields` | [4.2 GET /extraction/fields 查询字段配置](#4-2-get-/extraction/fields-查询字段配置) | 是 |
| POST | `/extraction/fields` | [4.3 POST /extraction/fields 新增字段 / 新版本 / 修改指定版本](#4-3-post-/extraction/fields-新增字段-/-新版本-/-修改指定版本) | 是 |
| GET | `/extraction/fields/{field_id}/versions` | [4.8 GET /extraction/fields/{field_id}/versions 查询字段全部版本](#4-8-get-/extraction/fields/fieldid/versions-查询字段全部版本) | 是 |
| GET | `/extraction/fields/{field_id}/versions/{version}` | [4.9 GET /extraction/fields/{field_id}/versions/{version} 查询指定版本](#4-9-get-/extraction/fields/fieldid/versions/version-查询指定版本) | 是 |
| PATCH | `/extraction/fields/{field_id}/versions/{version}/name` | [4.10 PATCH /extraction/fields/{field_id}/versions/{version}/name 修改字段版本名称](#4-10-patch-/extraction/fields/fieldid/versions/version/name-修改字段版本名称) | 是 |
| PUT | `/extraction/fields/{field_id}/default-version` | [4.11 PUT /extraction/fields/{field_id}/default-version 设置字段固定默认版本](#4-11-put-/extraction/fields/fieldid/default-version-设置字段固定默认版本) | 是 |
| DELETE | `/extraction/fields/{field_id}/versions/{version}` | [4.12 DELETE /extraction/fields/{field_id}/versions/{version} 删除字段历史版本](#4-12-delete-/extraction/fields/fieldid/versions/version-删除字段历史版本) | 是 |
| DELETE | `/extraction/fields/{field_id}` | [4.4 DELETE /extraction/fields/{field_id} 删除字段配置](#4-4-delete-/extraction/fields/fieldid-删除字段配置) | 是 |
| GET | `/extraction/fields/{field_id}/check` | [4.5 GET /extraction/fields/{field_id}/check 检查字段 ID 是否存在](#4-5-get-/extraction/fields/fieldid/check-检查字段-id-是否存在) | 是 |
| POST | `/extraction/test` | [4.6 POST /extraction/test 字段提取同步调试](#4-6-post-/extraction/test-字段提取同步调试) | 是 |
| POST | `/extraction/test/stream` | [4.7 POST /extraction/test/stream 字段提取流式调试](#4-7-post-/extraction/test/stream-字段提取流式调试) | 是 |
| GET | `/analysis/rules` | [5.1 GET /analysis/rules 查询分析规则](#5-1-get-/analysis/rules-查询分析规则) | 是 |
| POST | `/analysis/rules` | [5.2 POST /analysis/rules 新增/更新分析规则](#5-2-post-/analysis/rules-新增/更新分析规则) | 是 |
| GET | `/analysis/rules/{rule_id}/versions` | [5.9 GET /analysis/rules/{rule_id}/versions 查询规则版本列表](#5-9-get-/analysis/rules/ruleid/versions-查询规则版本列表) | 是 |
| GET | `/analysis/rules/{rule_id}/versions/{version}` | [5.10 GET /analysis/rules/{rule_id}/versions/{version} 查询规则版本详情](#5-10-get-/analysis/rules/ruleid/versions/version-查询规则版本详情) | 是 |
| PATCH | `/analysis/rules/{rule_id}/versions/{version}/name` | [5.11 PATCH /analysis/rules/{rule_id}/versions/{version}/name 修改规则版本名称](#5-11-patch-/analysis/rules/ruleid/versions/version/name-修改规则版本名称) | 是 |
| PUT | `/analysis/rules/{rule_id}/default-version` | [5.12 PUT /analysis/rules/{rule_id}/default-version 设置规则固定默认版本](#5-12-put-/analysis/rules/ruleid/default-version-设置规则固定默认版本) | 是 |
| DELETE | `/analysis/rules/{rule_id}/versions/{version}` | [5.13 DELETE /analysis/rules/{rule_id}/versions/{version} 删除规则历史版本](#5-13-delete-/analysis/rules/ruleid/versions/version-删除规则历史版本) | 是 |
| DELETE | `/analysis/rules/{rule_id}` | [5.3 DELETE /analysis/rules/{rule_id} 删除分析规则](#5-3-delete-/analysis/rules/ruleid-删除分析规则) | 是 |
| GET | `/analysis/rules/{rule_id}/check` | [5.4 GET /analysis/rules/{rule_id}/check 检查规则 ID 是否存在](#5-4-get-/analysis/rules/ruleid/check-检查规则-id-是否存在) | 是 |
| POST | `/analysis/test` | [5.5 POST /analysis/test 逻辑分析同步调试](#5-5-post-/analysis/test-逻辑分析同步调试) | 是 |
| GET | `/analysis/tasks/{task_id}` | [5.8 GET /analysis/tasks/{task_id} 查询独立分析任务](#5-8-get-/analysis/tasks/taskid-查询独立分析任务) | 是 |
| POST | `/analysis/run` | [5.6 POST /analysis/run 独立逻辑分析执行](#5-6-post-/analysis/run-独立逻辑分析执行) | 是 |
| POST | `/analysis/test/stream` | [5.7 POST /analysis/test/stream 逻辑分析流式调试](#5-7-post-/analysis/test/stream-逻辑分析流式调试) | 是 |
| POST | `/search` | [7.1 POST /search 向量相似度检索](#7-1-post-/search-向量相似度检索) | 是 |
| GET | `/doctype/list` | [6.1 GET /doctype/list 查询文档类型列表](#6-1-get-/doctype/list-查询文档类型列表) | 是 |
| POST | `/doctype` | [6.2 POST /doctype 新增/更新文档类型](#6-2-post-/doctype-新增/更新文档类型) | 是 |
| PUT | `/doctype/{type_id}` | [6.3 PUT /doctype/{type_id} 更新文档类型，可改 ID](#6-3-put-/doctype/typeid-更新文档类型-可改-id) | 是 |
| GET | `/doctype/{type_id}/params` | [6.9 GET /doctype/{type_id}/params 查询类型入参定义](#6-9-get-/doctype/typeid/params-查询类型入参定义) | 是 |
| POST | `/doctype/{type_id}/params` | [6.10 POST /doctype/{type_id}/params 新增/更新类型入参](#6-10-post-/doctype/typeid/params-新增/更新类型入参) | 是 |
| DELETE | `/doctype/{type_id}/params/{param_key}` | [6.11 DELETE /doctype/{type_id}/params/{param_key} 删除类型入参](#6-11-delete-/doctype/typeid/params/paramkey-删除类型入参) | 是 |
| DELETE | `/doctype/{type_id}` | [6.4 DELETE /doctype/{type_id} 删除文档类型](#6-4-delete-/doctype/typeid-删除文档类型) | 是 |
| POST | `/doctype/batch_delete` | [6.5 POST /doctype/batch_delete 批量删除文档类型](#6-5-post-/doctype/batchdelete-批量删除文档类型) | 是 |
| POST | `/doctype/{type_id}/copy_from` | [6.6 POST /doctype/{type_id}/copy_from 从源类型复制配置](#6-6-post-/doctype/typeid/copyfrom-从源类型复制配置) | 是 |
| GET | `/doctype/{type_id}/export` | [6.7 GET /doctype/{type_id}/export 导出类型配置](#6-7-get-/doctype/typeid/export-导出类型配置) | 是 |
| GET | `/doctype/{type_id}/config_version` | [6.12 GET /doctype/{type_id}/config_version 查询配置版本](#6-12-get-/doctype/typeid/configversion-查询配置版本) | 是 |
| POST | `/doctype/import` | [6.8 POST /doctype/import 从 JSON 载荷导入配置](#6-8-post-/doctype/import-从-json-载荷导入配置) | 是 |
| GET | `/doctype/projects` | [6.13 GET /doctype/projects 查询项目列表](#6-13-get-/doctype/projects-查询项目列表) | 是 |
| POST | `/doctype/projects` | [6.14 POST /doctype/projects 新增/更新项目](#6-14-post-/doctype/projects-新增/更新项目) | 是 |
| DELETE | `/doctype/projects/{project_id}` | [6.15 DELETE /doctype/projects/{project_id} 删除项目](#6-15-delete-/doctype/projects/projectid-删除项目) | 是 |
| POST | `/doctype/batch_assign_project` | [6.16 POST /doctype/batch_assign_project 批量归类类型到项目](#6-16-post-/doctype/batchassignproject-批量归类类型到项目) | 是 |
| POST | `/doctype/{type_id}/promote` | [6.17 POST /doctype/{type_id}/promote 标记为模板](#6-17-post-/doctype/typeid/promote-标记为模板) | 是 |
| POST | `/doctype/{type_id}/demote` | [6.18 POST /doctype/{type_id}/demote 取消模板标记](#6-18-post-/doctype/typeid/demote-取消模板标记) | 是 |
| GET | `/log/files` | [11.1 GET /log/files 查询日志文件列表](#11-1-get-/log/files-查询日志文件列表) | 是 |
| GET | `/log/recent` | [11.2 GET /log/recent 查询最近日志](#11-2-get-/log/recent-查询最近日志) | 是 |
| GET | `/log/stream` | [11.3 GET /log/stream 实时日志流](#11-3-get-/log/stream-实时日志流) | 是 |
| GET | `/api-reference` | [17.2 GET /api-reference 读取总手册](#17-2-get-/api-reference-读取总手册) | 否 |
| POST | `/settings/login` | [8.1 POST /auth/login 管理员登录（兼容 POST /settings/login）](#8-1-post-/auth/login-管理员登录-兼容-post-/settings/login) | 是 |
| GET | `/settings/session` | [8.2 GET /auth/session 查询 Cookie 会话（兼容 GET /settings/session）](#8-2-get-/auth/session-查询-cookie-会话-兼容-get-/settings/session) | 是 |
| GET | `/settings/config` | [8.3 GET /settings/config 读取运行时配置](#8-3-get-/settings/config-读取运行时配置) | 是 |
| PATCH | `/settings/config` | [8.4 PATCH /settings/config 更新运行时配置](#8-4-patch-/settings/config-更新运行时配置) | 是 |
| POST | `/settings/logout` | [8.5 POST /auth/logout 退出登录（兼容 POST /settings/logout）](#8-5-post-/auth/logout-退出登录-兼容-post-/settings/logout) | 是 |
| POST | `/auth/login` | [8.1 POST /auth/login 管理员登录（兼容 POST /settings/login）](#8-1-post-/auth/login-管理员登录-兼容-post-/settings/login) | 是 |
| GET | `/auth/session` | [8.2 GET /auth/session 查询 Cookie 会话（兼容 GET /settings/session）](#8-2-get-/auth/session-查询-cookie-会话-兼容-get-/settings/session) | 是 |
| POST | `/auth/logout` | [8.5 POST /auth/logout 退出登录（兼容 POST /settings/logout）](#8-5-post-/auth/logout-退出登录-兼容-post-/settings/logout) | 是 |
| GET | `/settings/access` | [8.6 GET /settings/access 读取访问控制](#8-6-get-/settings/access-读取访问控制) | 是 |
| POST | `/settings/access/keys` | [8.7 POST /settings/access/keys 创建 API Key](#8-7-post-/settings/access/keys-创建-api-key) | 是 |
| POST | `/settings/access/allowlist` | [8.8 POST /settings/access/allowlist 创建 IP 白名单](#8-8-post-/settings/access/allowlist-创建-ip-白名单) | 是 |
| PATCH | `/settings/access/{kind}/{entry_id}` | [8.9 PATCH /settings/access/{kind}/{entry_id} 启用/禁用条目](#8-9-patch-/settings/access/kind/entryid-启用/禁用条目) | 是 |
| DELETE | `/settings/access/{kind}/{entry_id}` | [8.10 DELETE /settings/access/{kind}/{entry_id} 删除条目](#8-10-delete-/settings/access/kind/entryid-删除条目) | 是 |
| POST | `/settings/access/keys/{entry_id}/rotate` | [8.11 POST /settings/access/keys/{entry_id}/rotate 重新生成密钥](#8-11-post-/settings/access/keys/entryid/rotate-重新生成密钥) | 是 |
| POST | `/settings/models/list` | [8.12 POST /settings/models/list 获取模型列表](#8-12-post-/settings/models/list-获取模型列表) | 是 |
| POST | `/settings/models/test` | [8.13 POST /settings/models/test 测试模型连接](#8-13-post-/settings/models/test-测试模型连接) | 是 |
| GET | `/runtime/concurrency` | [9.1 GET /runtime/concurrency 查询并发池状态](#9-1-get-/runtime/concurrency-查询并发池状态) | 是 |
| GET | `/invocations` | [10.1 GET /invocations 分页查询调用日志](#10-1-get-/invocations-分页查询调用日志) | 是 |
| GET | `/invocations/{log_id}/result.json` | [10.3 GET /invocations/{log_id}/result.json 下载结果快照](#10-3-get-/invocations/logid/result-json-下载结果快照) | 是 |
| GET | `/invocations/{log_id}` | [10.2 GET /invocations/{log_id} 查询调用详情](#10-2-get-/invocations/logid-查询调用详情) | 是 |
| GET | `/agent` | [16.1 GET /agent/files 搜索可引用文件](#16-1-get-/agent/files-搜索可引用文件) | 否 |
| GET | `/agent/files` | [16.1 GET /agent/files 搜索可引用文件](#16-1-get-/agent/files-搜索可引用文件) | 是 |
| GET | `/agent/conversations` | [16.2 GET /agent/conversations 会话列表](#16-2-get-/agent/conversations-会话列表) | 是 |
| GET | `/agent/conversations/{conversation_id}` | [16.3 GET /agent/conversations/{conversation_id} 会话详情](#16-3-get-/agent/conversationsconversation_id-会话详情) | 是 |
| PATCH | `/agent/conversations/{conversation_id}` | [16.4 PATCH /agent/conversations/{conversation_id} 更新会话](#16-4-patch-/agent/conversationsconversation_id-更新会话) | 是 |
| POST | `/agent/stream` | [16.5 POST /agent/stream 流式问答](#16-5-post-/agent/stream-流式问答) | 是 |
| GET | `/agent/skills` | [16.6 GET /agent/skills 查询 Skill](#16-6-get-/agent/skills-查询-skill) | 是 |
| GET | `/agent/conversations/{conversation_id}/attachments/{attachment_id}` | [16.7 GET /agent/conversations/{conversation_id}/attachments/{attachment_id} 读取页图](#16-7-get-/agent/conversationsconversation_id/attachmentsattachment_id-读取页图) | 是 |
| POST | `/agent/conversations/{conversation_id}/suggestions` | [16.8 POST /agent/conversations/{conversation_id}/suggestions 生成推荐追问](#16-8-post-/agent/conversationsconversation_id/suggestions-生成推荐追问) | 是 |
| GET | `/health` | [17.1 GET /health 存活检查](#17-1-get-/health-存活检查) | 否 |

## 3. 文件处理接口 `/file`

`/file` 是管线入口和结果查询入口。上传接口会新建 `files` 记录，并按 `type_id` 使用对应字段配置和分析规则；查询接口从 `files`、`file_content`、`file_table`、`file_chunk`、`extraction_result`、`analysis_result` 等表读取阶段产物。

### 3.1 `GET /file/list` 分页查询文件列表

按 `create_time DESC` 查询文件列表，可按 `progress` 与 `type_id` 精确过滤。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/list` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<FileListResponse>` |
| 副作用 | 无 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `page` | integer | 否 | `1` | 页码，从 1 开始 |
| `page_size` | integer | 否 | `20` | 每页条数 |
| `status` | string | 否 | `""` | 按 `files.progress` 精确过滤；空串不过滤 |
| `type_id` | string | 否 | `""` | 按文档类型精确过滤；空串返回全部类型 |

响应字段（路径相对于 `data`，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `items` | object[] | 本页文件数组，按 create_time 倒序 |
| `total` | integer | 过滤后的总数量 |
| `page` | integer | 请求页码回显 |
| `page_size` | integer | 请求每页条数回显 |
| `total_pages` | integer | 总页数；无文件时仍为 1 |
| `items[].file_id` | string | 文件 ID |
| `items[].file_name` | string | 上传时的文件名 |
| `items[].file_size` | integer | 原始文件大小，单位字节 |
| `items[].progress` | string | queued、六阶段运行态、*_failed 或 complete，兼容遗留状态 |
| `items[].type_id` | string | 文档类型 ID，历史空值回退 default |
| `items[].error` | string/null | 文件级错误信息，无错误时通常为 null |
| `items[].create_time` | string(date-time)/null | ISO 8601 创建时间，当前不附加时区偏移 |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/list?page=1&page_size=20&type_id=default&status=complete"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "items": [
      {
        "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
        "file_name": "年度报告.pdf",
        "file_size": 2048576,
        "progress": "complete",
        "type_id": "default",
        "error": null,
        "create_time": "2026-08-07T09:30:00"
      }
    ],
    "total": 1,
    "page": 1,
    "page_size": 20,
    "total_pages": 1
  }
}
```

注意事项：

- `status` 是精确匹配，不支持多状态、模糊匹配或前缀过滤。
- `total_pages` 在无数据时仍返回 `1`，这是当前源码逻辑。
- 文件列表只返回基础字段；阶段起止时间请查询 `/file/{file_id}/detail`。


参数边界：源码没有限制 page/page_size 的最小值或上限。接入方应传 page>=1、page_size>=1；page_size=0 在有数据时可能触发除零异常，不能认为所有非法分页都会返回 422。

### 3.2 `GET /file/processing` 查询处理中队列

返回当前仍处于运行态的文件，供前端队列轮询使用。运行态集合包含 `queued`、`parsing`、`table_name_validating`、`tableing`、`chunking`、`embedding`、`extracting`、`analyzing`。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/processing` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<ProcessingItem[]>` |
| 副作用 | 无 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `type_id` | string | 否 | `""` | 为空返回全部类型；非空只返回该类型处理中文件 |

响应字段（路径相对于 `data` 的数组元素，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `file_name` | string | 上传时的文件名 |
| `progress` | string | queued、六阶段运行态、*_failed 或 complete，兼容遗留状态 |
| `type_id` | string | 文档类型 ID，历史空值回退 default |
| `type_name` | string/null | 文档类型名称，左连接无记录时为 null |
| `project_id` | string/null | 所属项目 ID，未分组或左连接无记录时为 null |
| `create_time` | string(date-time)/null | ISO 8601 创建时间，当前不附加时区偏移 |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/processing?type_id=financial_report"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
      "file_name": "年度报告.pdf",
      "progress": "extracting",
      "type_id": "financial_report",
      "type_name": "财务报告",
      "project_id": "finance_project",
      "create_time": "2026-08-07T09:30:00"
    }
  ]
}
```

注意事项：

- 接口最多返回 500 条，按 `create_time DESC` 排序。
- 失败态和 `complete` 不会出现在结果里。
- `type_name`、`project_id` 来自 `doc_type` 左连接，类型记录缺失时可能为 `null`。

### 3.3 `POST /file/context_query` 文件片段上下文查询

按文件 Markdown 全文查询关键词或文本片段，返回命中上下文、页码、bbox，以及可选的全部分块列表。适合前端定位某段文字或调试抽取溯源。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/file/context_query` |
| Content-Type | `application/json` |
| 响应 | `ResponseWrapper<FileContextQueryResponse>` |
| 副作用 | 无 |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | string | 是 | 无 | 目标文件 ID |
| `query` | string | 是 | 无 | 查询文本；会去除首尾空白，空串 422 |
| `query_type` | string | 否 | `keyword` | `keyword` 或 `text_fragment` |
| `context_before` | integer | 否 | `200` | 命中点前截取字符数，最小 0 |
| `context_after` | integer | 否 | `200` | 命中点后截取字符数，最小 0 |
| `case_sensitive` | boolean | 否 | `false` | 是否大小写敏感 |
| `include_all_chunks` | boolean | 否 | `true` | 是否返回全部分块并标记命中 |

响应字段（路径相对于 `data`，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `query` | string | 去除首尾空白后的查询文本 |
| `query_type` | string | 请求枚举回显；两种值当前都执行字面量匹配 |
| `matched` | boolean | 是否至少命中一次 |
| `match_count` | integer | 全文全部非重叠命中数 |
| `matches` | object[] | 按出现位置升序的全部命中，未命中为 [] |
| `chunks` | object[] | 按 chunk_index 升序的全部分块；include_all_chunks=false 为 [] |
| `matches[].match_index` | integer | 命中序号，从 1 开始 |
| `matches[].keyword` | string | query 回显 |
| `matches[].position` | integer | 命中起点，与 match_start_pos 相同 |
| `matches[].match_start_pos` | integer | 命中全文字符起点，从 0 开始 |
| `matches[].match_end_pos` | integer | 命中全文字符终点，不包含该位置 |
| `matches[].context_start_pos` | integer | 上下文全文字符起点 |
| `matches[].context_end_pos` | integer | 上下文全文字符终点，不包含该位置 |
| `matches[].context` | string | 命中及前后窗口文本，文首文尾截断 |
| `matches[].page_num` | string | PDF 页码字符串，例如 2 或 2-3；无映射时为空字符串 |
| `matches[].bboxes` | object<string,any>[] | 命中区间对应的块级框数组；无框为 [] |
| `chunks[].file_id` | string | 文件 ID |
| `chunks[].chunk_id` | string | 分块 ID |
| `chunks[].chunk_index` | integer | 分块序号，从 0 开始 |
| `chunks[].total_chunks` | integer | 该文件总分块数 |
| `chunks[].chunk_content` | string | 分块正文 |
| `chunks[].start_pos` | integer | 全文字符起点，从 0 开始 |
| `chunks[].end_pos` | integer | 全文字符终点，不包含该位置 |
| `chunks[].page_num` | string | PDF 页码字符串，例如 2 或 2-3；无映射时为空字符串 |
| `chunks[].hit` | boolean | 分块与任一命中区间相交时为 true |
| `chunks[].hit_count` | integer | 与本分块相交的命中个数，跨块命中可能在多个分块计数 |
| `matches[].bboxes[].page_num` | integer | PDF 页码，从 1 开始 |
| `matches[].bboxes[].bbox` | number[4] | [x0,y0,x1,y1] 原始页坐标，非 0～1 归一坐标 |
| `matches[].bboxes[].page_size` | number[2]（可省略） | [width,height]；原映射没有尺寸时省略此键 |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST http://localhost:5019/file/context_query \
  -H "Content-Type: application/json" \
  -d '{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","query":"注册资本","context_before":50,"context_after":200}'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
    "query": "注册资本",
    "query_type": "keyword",
    "matched": true,
    "match_count": 1,
    "matches": [
      {
        "match_index": 1,
        "keyword": "注册资本",
        "position": 1280,
        "match_start_pos": 1280,
        "match_end_pos": 1284,
        "context_start_pos": 1230,
        "context_end_pos": 1484,
        "context": "公司名称：示例公司。注册资本：1000万元。经营范围...",
        "page_num": "2",
        "bboxes": [{"page_num": 2, "bbox": [88.0, 120.0, 507.0, 150.0], "page_size": [595.0, 842.0]}]
      }
    ],
    "chunks": [
      {
        "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
        "chunk_id": "9f86d081884c7d659a2feaa0c55ad015",
        "chunk_index": 0,
        "total_chunks": 12,
        "chunk_content": "...",
        "start_pos": 1000,
        "end_pos": 1500,
        "page_num": "2",
        "hit": true,
        "hit_count": 1
      }
    ]
  }
}
```

错误与边界：

| 状态 | 条件 | 说明 |
|---|---|---|
| `200` | 未命中 | `matched=false`、`match_count=0`，不视为错误 |
| `404` | 文件内容不存在 | 文件未完成 parsing 或内容记录缺失 |
| `422` | `file_id` / `query` 为空 | Pydantic 校验失败 |


检索语义：keyword/text_fragment 当前均对全文执行转义后的字面量匹配，不做分词、模糊或语义搜索；正则符号按普通字符处理。file_id/query 均去除首尾空白后校验非空。字符位置是 Python 字符索引，不是 UTF-8 字节偏移；终点为半开区间。

### 3.4 `DELETE /file/batch` 批量删除文件

批量删除文件及关联数据。MySQL 关联表同步删除并提交，Milvus 向量和原始 PDF 通过后台任务逐个清理。

| 项 | 说明 |
|---|---|
| 方法 | `DELETE` |
| 路径 | `/file/batch` |
| Content-Type | `application/json` |
| 响应 | `ResponseWrapper<BatchDeleteResponse>` |
| 副作用 | 删除 MySQL 文件数据，后台删除 Milvus 向量和原始 PDF（配置目录，默认 `uploads/{file_id}.pdf`） |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `file_ids` | string[] | 是 | 无 | 要删除的文件 ID 列表；不存在或删除异常的 ID 进入 `failed_ids` |

响应字段（路径相对于 `data`，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `deleted_count` | integer | 成功删除的文件数 |
| `failed_ids` | string[] | 不存在或处理失败的 ID，完全成功时为 [] |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X DELETE http://localhost:5019/file/batch \
  -H "Content-Type: application/json" \
  -d '{"file_ids":["3f2a7d4b0c2e45a98e0d6a5c1b8f9340","missing_id"]}'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "deleted_count": 1,
    "failed_ids": ["missing_id"]
  }
}
```

注意事项：

- 不存在 ID 加入 failed_ids 后继续。列表可为空，且不自动去重，重复 ID 首次删除后可能成为失败项。SQL 删除在同一事务内最终一次 commit；数据库异常可能影响整个事务，不能把每个 ID 当成独立事务。
- 后台清理 Milvus / PDF 失败只记录 warning，不改变已返回的删除结果。
- 删除范围包含 `file_content`、`file_table`、`file_chunk`、`extraction_result`、`analysis_result`、`files`；不删除调用日志和字段/规则/文档类型配置。

### 3.5 `POST /file/parse` 上传 PDF 并启动处理管线

上传 PDF，创建全新的 `file_id` 和文件记录，并以 `async`、`sync` 或 `stream` 模式运行六阶段管线。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/file/parse` |
| Content-Type | `multipart/form-data` |
| 响应 | `async/sync` 返回 `ResponseWrapper`；`stream` 返回 SSE |
| 副作用 | 新增 `files`，落盘 PDF，写入各阶段产物，可能写 Milvus，可能触发 PDF 保留策略清理 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `mode` | string | 否 | `async` | `async` 后台处理立即返回；`sync` 阻塞到完成；`stream` 返回 SSE。源码中非 `async` / `stream` 的值按同步处理 |
| `type_id` | string | 否 | `default` | 文档类型 ID，决定字段/规则配置作用域 |
| `callback_url` | string | 否 | 无 | `async` / `sync` 模式可用；阶段开始、阶段完成、字段/规则完成都会 POST 回调；`stream` 模式忽略 |
| `callback_mode` | string | 否 | `full` | 回调粒度：`full` 保留 `field_done`/`rule_done`；`simple` 跳过逐条事件，抽取/分析阶段只发一次 `stage_done`（`results` 仍完整）。`stream` 忽略 |

表单字段：

| 字段 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `file` | file | 是 | PDF 文件；大小受 `mineru.max_file_size` 限制 |
| `model_config` | string | 否 | 请求级模型覆盖的 JSON 对象字符串；字段清单见 1.7，未传字段沿用设置，并发仍使用服务器配置 |
| `params` | string | 否 | 文档类型入参的 JSON 对象字符串；标量值或 null |
| `field_versions` | string | 否 | field_id 到正整数版本的 JSON 对象字符串，如 {"revenue":2}；未指定项用最新版本 |
| `rule_versions` | string | 否 | rule_id 到正整数版本的 JSON 对象字符串；未指定项用最新版本 |

`params` 中的 key 必须已由类型入参管理接口定义，可通过 `GET /doctype/{type_id}/params` 查询。服务端按“默认值 <- 本次传入值覆盖”合并参数，并把完整快照写入 `files.input_params`；字段和规则配置中的 `<param>参数标识</param>` 会使用该快照渲染。`null` 会归一为空字符串，未传 `params` 等价于空对象。

参数校验发生在生成 `file_id`、建档和写入原始 PDF 之前。非法 JSON、顶层不是对象、值为对象/数组、含未知 key，或缺少无默认值的必填参数，都会直接返回 HTTP `400`，且不会产生文件记录或落盘文件。

异步请求示例（假设 contract 类型已创建并定义 current_date/year/include_tax 入参）：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/parse?type_id=contract&mode=async" \
  -F "file=@report.pdf" \
  -F 'params={"current_date":"2026-09-01","year":2025,"include_tax":true}'
```

同步请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/parse?type_id=default&mode=sync&callback_url=http://127.0.0.1:9000/callback" \
  -F "file=@report.pdf"
```

流式请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" -N -X POST "http://localhost:5019/file/parse?type_id=default&mode=stream" \
  -F "file=@report.pdf"
```

异步响应示例：

```json
{
  "code": 200,
  "message": "文件已提交处理（异步）",
  "data": {"file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340", "config_versions": {"field_versions":{"company_name":1},"rule_versions":{}}}
}
```

同步响应示例：

```json
{
  "code": 200,
  "message": "文件处理完成",
  "data": {"file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340", "config_versions": {"field_versions":{"company_name":1},"rule_versions":{}}}
}
```

错误与边界：

| 状态 | 条件 | 说明 |
|---|---|---|
| HTTP `200` + `code=400` | 文件超过大小限制 | 响应 `message` 包含限制大小 |
| HTTP `400` | `type_id` 不存在 | 不建档、不写盘 |
| HTTP `400` | `params` 非法、含未知 key 或缺少必填参数 | `detail` 返回具体校验原因；不建档、不写盘 |
| `500` | 同步模式管线异常 | 异常向上传播为接口失败 |
| 后台日志错误 | 异步模式管线异常 | 接口已返回；失败写入文件状态和日志 |

关键细节：

- 每次上传都会生成新 `file_id`，不会因为文件名相同而复用旧记录。
- `params` 落库的是合并默认值后的完整快照；后续 retry 沿用上传时的值，不受类型默认值之后修改的影响。
- 上传时会尝试把原始 PDF 写到 `vl_model.pdf_storage_dir` 指定目录（默认 `uploads/{file_id}.pdf`），VL 字段和 PDF 预览依赖该文件；写盘失败只记 warning，不阻断管线。
- `callback_url` 每次回调超时默认 2.5 秒（`callback.timeout` 可配），失败不影响主流程。
- `callback_mode=simple` 时不发 `field_done`/`rule_done`，接收端只能看到阶段起止与终态汇总，无法拿到「N/M 字段完成」的中途进度。
- `mode=stream` 的响应是 SSE，不再返回 JSON 信封。


响应字段（sync/async，相对于 data）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 本次新建文件 ID；不是独立分析 task_id |
| `config_versions` | object | 受理时选定的配置快照版本映射，含未启用配置 |
| `config_versions.field_versions` | object<string,integer> | field_id → 正整数版本；无字段为 {} |
| `config_versions.rule_versions` | object<string,integer> | rule_id → 正整数版本；无规则为 {} |


流式响应示例（节选，完整字段见第 13 章）：

```text
event: parsing_start
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"parsing_start","message":"开始 MinerU 解析"}

event: field_extracted
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"field_extracted","message":"字段提取完成: 公司名称","field_id":"company_name","field_name":"公司名称","extracted_value":"示例公司","reason":"第一页明确列示","success":true,"current":1,"total":1}

event: complete
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"complete","message":"文件处理完成"}

```

异步后续读取：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/status"
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/extraction"
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/analysis"
```

先轮询 /status，见 complete 或 *_failed 后读取结果/错误；queued 表示等待全局管线并发槽。同步成功也只给 ID 和版本，完整结果另行查询；流式首个管线事件带 file_id，排队期间可能没有事件。

- 上传受理时固定同类型全部字段、规则配置快照。配置版本不等于类型 config_version 聚合版本。所选 ID/版本不存在、跨类型版本或进阶依赖不合法为 HTTP 400，发生在建档前。
- 非法 model_config 为 HTTP 400；缺 file 或非法 callback_mode 为 HTTP 422。field_versions/rule_versions 的版本必须是正整数，不接受布尔、小数或字符串。
- params 已显式给出的空字符串/null 会覆盖默认值；当前必填检查仅针对未提供且无非空默认值的键。布尔实参保存为字符串 True/False，数值也转字符串。
- 仅校验类型存在，禁用类型仍可上传。路由不校验 PDF 扩展名/MIME/文件头，后续取决于解析服务。
- 同步成功/complete 只说明管线跑至末尾，单字段、单规则失败可能被收敛为失败结果而继续。

### 3.6 `GET /file/{file_id}/status` 查询文件处理状态

查询单个文件的基础信息、当前进度和错误文本。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/status` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<FileStatusResponse>` |
| 副作用 | 无 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `file_id` | string | 是 | 目标文件 ID |

响应字段（路径相对于 `data`，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `file_name` | string | 上传时的文件名 |
| `file_size` | integer | 原始文件大小，单位字节 |
| `progress` | string | queued、六阶段运行态、*_failed 或 complete，兼容遗留状态 |
| `type_id` | string | 文档类型 ID，历史空值回退 default |
| `error` | string/null | 文件级错误信息，无错误时通常为 null |
| `create_time` | string(date-time)/null | ISO 8601 创建时间，当前不附加时区偏移 |
| `updated_at` | string(date-time)/null | ISO 8601 最后更新时间 |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/status"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
    "file_name": "年度报告.pdf",
    "file_size": 2048576,
    "progress": "extracting",
    "type_id": "default",
    "error": null,
    "create_time": "2026-08-07T09:30:00",
    "updated_at": "2026-08-07T09:31:20"
  }
}
```

错误：`404` 表示文件不存在。

### 3.7 `GET /file/{file_id}/pdf` 下载/预览原始 PDF

返回上传时落盘的原始 PDF 字节，供前端 PDF 预览和定位。响应不是 JSON。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/pdf` |
| 请求体 | 无 |
| 响应 | `application/pdf` |
| 副作用 | 无 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `file_id` | string | 是 | 文件 ID；源码会做 `[\w-]+` 白名单校验防路径穿越 |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" -L "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/pdf" -o preview.pdf
```

响应头要点：

| Header | 说明 |
|---|---|
| `Content-Type: application/pdf` | PDF 原始字节 |
| `Content-Disposition: inline; filename="{file_id}.pdf"` | 浏览器内联预览 |

错误：

| 状态 | 条件 |
|---|---|
| `404` | PDF 不存在、历史文件未落盘、被保留策略清理、`file_id` 不符合白名单 |

### 3.8 `DELETE /file/{file_id}` 删除单个文件

删除单个文件及全部关联数据。MySQL 同步提交，Milvus 向量和 PDF 后台清理。

| 项 | 说明 |
|---|---|
| 方法 | `DELETE` |
| 路径 | `/file/{file_id}` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<null>` |
| 副作用 | 删除 `files` 及阶段产物、结果；后台清理 Milvus 和 PDF |

响应字段（外层信封）：

| 字段 | 类型 | 说明 |
|---|---|---|
| （data 本身） | null | 成功时为空，message 为“文件已删除” |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X DELETE "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340"
```

响应示例：

```json
{"code": 200, "message": "文件已删除", "data": null}
```

错误：`404` 表示文件不存在。

### 3.9 `POST /file/{file_id}/retry/{stage}` 从指定阶段重试

清理目标阶段及下游产物后重跑。既可重试失败文件，也可重跑已完成文件，当前没有强制检查失败状态。

路径参数 stage（string，必填）：tableing/chunking/embedding/extracting/analyzing；旧别名 table_name_validating 归一为 tableing。不支持 parsing，须重新上传并生成新 file_id。


| 参数 | 位置 | 类型 | 必填 | 默认 | 约束与说明 |
|---|---|---|:--:|---|---|
| `file_id` | path | string | 是 | 无 | 已存在文件 ID；不存在 404 |
| `mode` | query | string | 否 | async | sync/async/stream；源码只有 sync/stream 显式分支，其余值按 async 处理 |
| `callback_url` | query | string/null | 否 | 无 | sync/async 发送回调，stream 忽略 |
| `callback_mode` | query | string | 否 | full | full/simple，其他值 422；stream 忽略粒度 |
| `model_config` | JSON body | object/null | 否 | 无 | 请求级模型覆盖，字段见 1.7；未知分组/字段或非法值 400 |
| `field_versions` | JSON body | object<string,integer>/null | 否 | 无 | 正整数且非布尔，省略项用最新版本；analyzing 禁止非空映射 |
| `rule_versions` | JSON body | object<string,integer>/null | 否 | 无 | 正整数且非布尔；省略项使用最新版本 |

请求体整体可省略或传 {}。版本 JSON 类型、数值格式不符 schema 为 422；版本不存在、ID 不属于该类型为 400。沿用上传时 input_params，不接受重传类型实参。

通常重试受理时重新选择字段与规则快照，未指定版本使用最新；analyzing 保留文件原字段快照（无原快照才取最新字段），只重选规则。所有起点都会重置本阶段及下游起止时间。

响应字段（sync/async，相对于 data）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `config_versions` | object | 受理时选定的配置快照版本映射，含未启用配置 |
| `config_versions.field_versions` | object<string,integer> | field_id → 正整数版本；无字段为 {} |
| `config_versions.rule_versions` | object<string,integer> | rule_id → 正整数版本；无规则为 {} |

同步请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/chunking?mode=sync" \
  -H "Content-Type: application/json" \
  -d '{"field_versions":{},"rule_versions":{}}'
```

同步响应（示例类型只有一个字段且无规则）：

```json
{
  "code": 200,
  "message": "已从 chunking 阶段重试完成",
  "data": {
    "config_versions": {
      "field_versions": {
        "company_name": 1
      },
      "rule_versions": {}
    }
  }
}
```

异步请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/chunking?mode=async" \
  -H "Content-Type: application/json" \
  -d '{"field_versions":{},"rule_versions":{}}'
```

异步响应（示例类型只有一个字段且无规则）：

```json
{
  "code": 200,
  "message": "已从 chunking 阶段开始重试",
  "data": {
    "config_versions": {
      "field_versions": {
        "company_name": 1
      },
      "rule_versions": {}
    }
  }
}
```

流式请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -N -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/chunking?mode=stream" \
  -H "Content-Type: application/json" \
  -d '{"field_versions":{},"rule_versions":{}}'
```

流式响应（节选）：

```text
event: resume
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"resume","message":"已完成: MinerU 解析、AI 校验表格名称，从「分块」阶段继续","completed_stages":["parsing","tableing"],"resume_stage":"chunking"}

event: complete
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"complete","message":"文件处理完成"}

```

async 接受响应不另发 task_id/file_id；用请求中的 file_id 轮询 `GET /file/{file_id}/status`，或通过回调 complete/stage_failed 确认终态。sync 执行异常传播为 HTTP 500；SSE 建立后异常为 error 事件；async 异常发生在受理响应之后。完整结果另查 extraction/analysis。

清理范围（执行期间逐步提交，不是全管线原子事务）：

| 起点 | 清理产物 | 保留产物 |
|---|---|---|
| tableing | 表格、分块、向量、抽取/分析结果 | 解析内容与 PDF |
| chunking | 分块、向量、抽取/分析结果 | 表格及上游 |
| embedding | 向量、抽取/分析结果 | 分块及上游 |
| extracting | 抽取/分析结果 | 向量及上游 |
| analyzing | 分析结果 | 抽取结果及上游 |

缺文件内容（tableing/chunking）、缺分块（embedding）在执行中失败，这些检查发生在清理后。所有起点都先初始化 Milvus，即使只重跑 analyzing 也可能因其连接失败而失败。路由没有同文件互斥或正在运行的拒绝检查，请避免并发重跑同一文件。

### 3.10 `POST /file/{file_id}/retry/extracting` 快捷重试字段提取

清理目标阶段及下游产物后重跑。既可重试失败文件，也可重跑已完成文件，当前没有强制检查失败状态。


| 参数 | 位置 | 类型 | 必填 | 默认 | 约束与说明 |
|---|---|---|:--:|---|---|
| `file_id` | path | string | 是 | 无 | 已存在文件 ID；不存在 404 |
| `mode` | query | string | 否 | async | sync/async/stream；源码只有 sync/stream 显式分支，其余值按 async 处理 |
| `callback_url` | query | string/null | 否 | 无 | sync/async 发送回调，stream 忽略 |
| `callback_mode` | query | string | 否 | full | full/simple，其他值 422；stream 忽略粒度 |
| `model_config` | JSON body | object/null | 否 | 无 | 请求级模型覆盖，字段见 1.7；未知分组/字段或非法值 400 |
| `field_versions` | JSON body | object<string,integer>/null | 否 | 无 | 正整数且非布尔，省略项用最新版本；analyzing 禁止非空映射 |
| `rule_versions` | JSON body | object<string,integer>/null | 否 | 无 | 正整数且非布尔；省略项使用最新版本 |

请求体整体可省略或传 {}。版本 JSON 类型、数值格式不符 schema 为 422；版本不存在、ID 不属于该类型为 400。沿用上传时 input_params，不接受重传类型实参。

通常重试受理时重新选择字段与规则快照，未指定版本使用最新；analyzing 保留文件原字段快照（无原快照才取最新字段），只重选规则。所有起点都会重置本阶段及下游起止时间。

响应字段（sync/async，相对于 data）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `config_versions` | object | 受理时选定的配置快照版本映射，含未启用配置 |
| `config_versions.field_versions` | object<string,integer> | field_id → 正整数版本；无字段为 {} |
| `config_versions.rule_versions` | object<string,integer> | rule_id → 正整数版本；无规则为 {} |

同步请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/extracting?mode=sync" \
  -H "Content-Type: application/json" \
  -d '{"field_versions":{},"rule_versions":{}}'
```

同步响应（示例类型只有一个字段且无规则）：

```json
{
  "code": 200,
  "message": "已从 extracting 阶段重试完成",
  "data": {
    "config_versions": {
      "field_versions": {
        "company_name": 1
      },
      "rule_versions": {}
    }
  }
}
```

异步请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/extracting?mode=async" \
  -H "Content-Type: application/json" \
  -d '{"field_versions":{},"rule_versions":{}}'
```

异步响应（示例类型只有一个字段且无规则）：

```json
{
  "code": 200,
  "message": "已从 extracting 阶段开始重试",
  "data": {
    "config_versions": {
      "field_versions": {
        "company_name": 1
      },
      "rule_versions": {}
    }
  }
}
```

流式请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -N -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/extracting?mode=stream" \
  -H "Content-Type: application/json" \
  -d '{"field_versions":{},"rule_versions":{}}'
```

流式响应（节选）：

```text
event: resume
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"resume","message":"已完成: MinerU 解析、AI 校验表格名称、分块、向量化，从「字段提取」阶段继续","completed_stages":["parsing","tableing","chunking","embedding"],"resume_stage":"extracting"}

event: complete
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"complete","message":"文件处理完成"}

```

async 接受响应不另发 task_id/file_id；用请求中的 file_id 轮询 `GET /file/{file_id}/status`，或通过回调 complete/stage_failed 确认终态。sync 执行异常传播为 HTTP 500；SSE 建立后异常为 error 事件；async 异常发生在受理响应之后。完整结果另查 extraction/analysis。

本起点重跑字段提取并继续分析，覆盖两类结果。

### 3.11 `POST /file/{file_id}/retry/analyzing` 快捷重试逻辑分析

清理目标阶段及下游产物后重跑。既可重试失败文件，也可重跑已完成文件，当前没有强制检查失败状态。


| 参数 | 位置 | 类型 | 必填 | 默认 | 约束与说明 |
|---|---|---|:--:|---|---|
| `file_id` | path | string | 是 | 无 | 已存在文件 ID；不存在 404 |
| `mode` | query | string | 否 | async | sync/async/stream；源码只有 sync/stream 显式分支，其余值按 async 处理 |
| `callback_url` | query | string/null | 否 | 无 | sync/async 发送回调，stream 忽略 |
| `callback_mode` | query | string | 否 | full | full/simple，其他值 422；stream 忽略粒度 |
| `model_config` | JSON body | object/null | 否 | 无 | 请求级模型覆盖，字段见 1.7；未知分组/字段或非法值 400 |
| `field_versions` | JSON body | object<string,integer>/null | 否 | 无 | 正整数且非布尔，省略项用最新版本；analyzing 禁止非空映射 |
| `rule_versions` | JSON body | object<string,integer>/null | 否 | 无 | 正整数且非布尔；省略项使用最新版本 |

请求体整体可省略或传 {}。版本 JSON 类型、数值格式不符 schema 为 422；版本不存在、ID 不属于该类型为 400。沿用上传时 input_params，不接受重传类型实参。

通常重试受理时重新选择字段与规则快照，未指定版本使用最新；analyzing 保留文件原字段快照（无原快照才取最新字段），只重选规则。所有起点都会重置本阶段及下游起止时间。

响应字段（sync/async，相对于 data）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `config_versions` | object | 受理时选定的配置快照版本映射，含未启用配置 |
| `config_versions.field_versions` | object<string,integer> | field_id → 正整数版本；无字段为 {} |
| `config_versions.rule_versions` | object<string,integer> | rule_id → 正整数版本；无规则为 {} |

同步请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/analyzing?mode=sync" \
  -H "Content-Type: application/json" \
  -d '{"rule_versions":{}}'
```

同步响应（示例类型只有一个字段且无规则）：

```json
{
  "code": 200,
  "message": "已从 analyzing 阶段重试完成",
  "data": {
    "config_versions": {
      "field_versions": {
        "company_name": 1
      },
      "rule_versions": {}
    }
  }
}
```

异步请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/analyzing?mode=async" \
  -H "Content-Type: application/json" \
  -d '{"rule_versions":{}}'
```

异步响应（示例类型只有一个字段且无规则）：

```json
{
  "code": 200,
  "message": "已从 analyzing 阶段开始重试",
  "data": {
    "config_versions": {
      "field_versions": {
        "company_name": 1
      },
      "rule_versions": {}
    }
  }
}
```

流式请求：

```bash
curl -H "Authorization: Bearer <API_KEY>" -N -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/retry/analyzing?mode=stream" \
  -H "Content-Type: application/json" \
  -d '{"rule_versions":{}}'
```

流式响应（节选）：

```text
event: resume
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"resume","message":"已完成: MinerU 解析、AI 校验表格名称、分块、向量化、字段提取，从「逻辑分析」阶段继续","completed_stages":["parsing","tableing","chunking","embedding","extracting"],"resume_stage":"analyzing"}

event: complete
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"complete","message":"文件处理完成"}

```

async 接受响应不另发 task_id/file_id；用请求中的 file_id 轮询 `GET /file/{file_id}/status`，或通过回调 complete/stage_failed 确认终态。sync 执行异常传播为 HTTP 500；SSE 建立后异常为 error 事件；async 异常发生在受理响应之后。完整结果另查 extraction/analysis。

本起点只重跑分析，不重新抽取字段。field_versions 省略/null/{} 可用，非空映射返回 HTTP 400。

### 3.12 `GET /file/{file_id}/tables` 查询文件表格列表

返回 tableing 阶段从 Markdown 中抽出的所有 HTML 表格，按 `table_index` 升序排列。表名由 LLM 从表格前文识别，失败时使用上下文标题回退规则，并经表名后处理。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/tables` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<FileTableItem[]>` |
| 副作用 | 无 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `file_id` | string | 是 | 目标文件 ID |

响应字段（路径相对于 `data` 的数组元素，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `table_index` | integer | 表格序号，从 1 开始 |
| `total_table` | integer | 该文件总表格数 |
| `table_name` | string | LLM 识别并后处理的表名；失败时使用上下文标题回退规则 |
| `table_content` | string | 完整 HTML table 片段 |
| `page_num` | string | PDF 页码字符串，例如 2 或 2-3；无映射时为空字符串 |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/tables"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
      "table_index": 1,
      "total_table": 2,
      "table_name": "合并资产负债表",
      "table_content": "<table><tr><td>项目</td><td>期末余额</td></tr></table>",
      "page_num": "12"
    }
  ]
}
```

注意事项：

- 文件不存在但没有表格记录时，当前实现返回空数组，不返回 404。
- `table_content` 是 HTML `<table>` 片段，不是 Markdown 表格。
- `page_num` 是字符串，可能为空，也可能是范围如 `3-5`。

### 3.13 `GET /file/{file_id}/chunks` 查询文件分块列表

返回 chunking 阶段生成的文本分块。普通文本按递归分隔符切分；表格会作为独立 chunk 保留，超长表格按行/单元格边界拆分。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/chunks` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<FileChunkItem[]>` |
| 副作用 | 无 |

响应字段（路径相对于 `data` 的数组元素，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `chunk_id` | string | 分块 ID |
| `chunk_index` | integer | 分块序号，从 0 开始 |
| `total_chunks` | integer | 该文件总分块数 |
| `chunk_content` | string | 分块正文 |
| `page_num` | string | PDF 页码字符串，例如 2 或 2-3；无映射时为空字符串 |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/chunks"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
      "chunk_id": "9f86d081884c7d659a2feaa0c55ad015",
      "chunk_index": 0,
      "total_chunks": 15,
      "chunk_content": "# 1 公司简介\n\n示例公司成立于...",
      "page_num": "1"
    }
  ]
}
```

注意事项：文件不存在或尚未分块时返回空数组；不做 404 检查。

### 3.14 `POST /file/{file_id}/recompute_page_mapping` 重算页码映射

用已落库的 Markdown 和 MinerU `middle_json` 重新构建 `page_mapping` 并写回 `file_content`。用于旧文件升级页码/bbox 映射算法后免重新上传刷新定位数据。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/file/{file_id}/recompute_page_mapping` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<object>` |
| 副作用 | 更新 `file_content.page_mapping` |

响应字段（路径相对于 `data`，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 目标文件 ID |
| `anchor_count` | integer | 本次写入映射条数 |
| `page_min` | integer/null | 映射最小页码，无映射 null |
| `page_max` | integer/null | 映射最大页码，无映射 null |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" -X POST "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/recompute_page_mapping"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
    "anchor_count": 128,
    "page_min": 1,
    "page_max": 42
  }
}
```

错误与边界：

- `404`：文件内容不存在或全文为空。
- `middle_json` 缺失时不会报错，会写入空映射，`anchor_count=0`。


只重写 file_content.page_mapping，不级联刷新已存表格/分块页码、提取结果或向量；刷新产物需另从对应阶段重试。

### 3.15 `GET /file/{file_id}/outline` 查询章节大纲

基于 Markdown 正则解析章节列表，口径与抽取阶段 `search_type=section` 一致。每个章节返回自身正文、子树正文、起止位置等信息。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/outline` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<object[]>` |
| 副作用 | 无 |

响应字段（路径相对于 `data` 的数组元素，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `index` | integer | 章节序号，从 0 开始 |
| `number` | string | 章节编号，无编号时可能为空 |
| `title` | string | 标题文字 |
| `level` | integer | 章节层级 |
| `numbered` | boolean | 是否编号标题 |
| `content` | string | 章节自身切片，不含子章节正文 |
| `tree_content` | string | 含子章节的子树正文 |
| `start_pos` | integer | 全文字符起点 |
| `end_pos` | integer | 自身终点，不含该位置 |
| `tree_end_pos` | integer | 子树终点，不含该位置 |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/outline"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "index": 0,
      "number": "1",
      "title": "公司简介",
      "level": 1,
      "numbered": true,
      "content": "# 1 公司简介\n\n示例公司...",
      "tree_content": "# 1 公司简介\n\n示例公司...",
      "start_pos": 0,
      "end_pos": 1200,
      "tree_end_pos": 1800
    }
  ]
}
```

注意事项：文件不存在、内容为空或无法解析章节时返回 `[]`，不返回 404。

### 3.16 `GET /file/{file_id}/content` 按页返回 Markdown 内容

基于 `file_content.page_mapping` 将整篇 Markdown 切成逐页内容，按页码升序返回。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/content` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<{page_num,content}[]>` |
| 副作用 | 无 |

响应字段（路径相对于 `data` 的数组元素，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `page_num` | integer | PDF 页码，从 1 开始 |
| `content` | string | 由全文位置映射切出的此页 Markdown |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/content"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {"page_num": 1, "content": "# 1 公司简介\n\n示例公司..."},
    {"page_num": 2, "content": "## 1.1 基本情况\n\n注册资本..."}
  ]
}
```

注意事项：无内容或无 `page_mapping` 时返回 `[]`。该接口返回的是按页切分后的 Markdown，不包含 `middle_json` 原始布局。

### 3.17 `GET /file/{file_id}/extraction` 查询字段提取结果

返回 `extraction_result` 中该文件的字段提取结果，名称优先使用文件配置快照，再回退当前配置；按快照 priority、field_id 排序。输出会把模型自报页码提升为顶层 `pages`，并派生 `source_pages`。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/extraction` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<ExtractionResultItem[]>` |
| 副作用 | 无 |

响应字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `field_id` | string | 字段 ID |
| `version` | integer | 本结果实际配置版本，历史缺值回退 1 |
| `field_name` | string/null | 字段名；配置被删时可能为 `null` |
| `extracted_value` | string | 抽取值；失败字段通常为空串 |
| `reason` | string/null | 模型理由或异常说明 |
| `pages` | integer[] | 模型自报参考页。VL、`use_llm=0`、模型未返回时为 `[]` |
| `source_pages` | integer[] | 可用页码，优先 `pages`，无则从 `source_refs` 命中页派生；恒为数组 |
| `source_refs` | object/null | 溯源结构，含文本/表格命中、bbox、VL 元数据等 |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/extraction"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
      "field_id": "company_name",
      "version": 1,
      "field_name": "公司名称",
      "extracted_value": "示例科技有限公司",
      "reason": "正文第 1 页公司基本情况处明确写明公司名称。",
      "pages": [1],
      "source_pages": [1],
      "source_refs": {
        "公司名称": [
          {"type": "context", "start_pos": 120, "end_pos": 260, "page_num": "1", "text": "公司名称：示例科技有限公司"}
        ],
        "_texts": {"公司名称": "公司名称：示例科技有限公司"}
      }
    }
  ]
}
```

注意事项：

- 即使文件不存在，当前实现也只是查不到结果并返回 `[]`。
- `source_pages` 是输出时现算，不落库。
- 老数据中若模型页码仍藏在 `source_refs._model_pages`，读取时会兼容并从输出的 `source_refs` 中剔除旧键。

### 3.18 `GET /file/{file_id}/analysis` 查询逻辑分析结果

返回 `analysis_result` 中该文件的分析结果，名称和类型优先使用与结果版本一致的文件快照，否则查历史版本，最后回退当前规则配置；没有显式排序保证。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/analysis` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<AnalysisResultItem[]>` |
| 副作用 | 无 |

响应字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `rule_id` | string | 规则 ID |
| `version` | integer | 本结果实际配置版本，历史缺值回退 1 |
| `rule_name` | string/null | 规则名；配置被删时可能为 `null` |
| `rule_type` | string/null | 规则类型：`judge` / `calc` / `custom`；配置被删时可能为 `null` |
| `result_value` | string | judge/calc/custom 结果 |
| `input_values` | object/null | 分析时依赖字段值快照 |
| `reason` | string/null | 判断/计算/生成理由 |
| `source_refs` | object/null | 依赖字段溯源，启用 web_search 时含 `_web_search` |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/analysis"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
      "rule_id": "profit_positive",
      "version": 1,
      "rule_name": "是否盈利",
      "rule_type": "judge",
      "result_value": "true",
      "input_values": {"net_profit": "5000000"},
      "reason": "净利润大于 0，因此判断为盈利。",
      "source_refs": {"net_profit": {"_texts": {"净利润": "净利润 5000000 元"}}}
    }
  ]
}
```

注意事项：文件不存在或尚未分析完成时返回 `[]`。

### 3.19 `GET /file/{file_id}/detail` 查询完整文件详情

在 /status 基础上返回实参快照、所选版本及六阶段时间。此接口不内嵌内容、表格、分块、抽取或分析结果，需分别查询。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/file/{file_id}/detail` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<FileDetailResponse>` |
| 副作用 | 无 |

路径参数：`file_id`（string，必填）。没有查询参数或请求体。

响应字段（路径相对于 `data`，公共信封见第 1 章）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file_id` | string | 文件 ID |
| `file_name` | string | 上传时的文件名 |
| `file_size` | integer | 原始文件大小，单位字节 |
| `progress` | string | queued、六阶段运行态、*_failed 或 complete，兼容遗留状态 |
| `type_id` | string | 文档类型 ID，历史空值回退 default |
| `input_params` | object<string,string>/null | 上传时默认值与实参合并后的字符串快照；无入参/旧文件可能为 null |
| `config_versions` | object<string,object<string,integer>> | 本文件选定的字段、规则版本映射，含配置快照中的禁用项 |
| `error` | string/null | 文件级错误信息，无错误时通常为 null |
| `create_time` | string(date-time)/null | ISO 8601 创建时间，当前不附加时区偏移 |
| `updated_at` | string(date-time)/null | ISO 8601 最后更新时间 |
| `start_parsing_time` | string(date-time)/null | parsing 阶段开始时间；未执行/重置时 null |
| `end_parsing_time` | string(date-time)/null | parsing 阶段结束时间；未执行/重置时 null |
| `start_tableing_time` | string(date-time)/null | tableing 阶段开始时间；未执行/重置时 null |
| `end_tableing_time` | string(date-time)/null | tableing 阶段结束时间；未执行/重置时 null |
| `start_chunking_time` | string(date-time)/null | chunking 阶段开始时间；未执行/重置时 null |
| `end_chunking_time` | string(date-time)/null | chunking 阶段结束时间；未执行/重置时 null |
| `start_embedding_time` | string(date-time)/null | embedding 阶段开始时间；未执行/重置时 null |
| `end_embedding_time` | string(date-time)/null | embedding 阶段结束时间；未执行/重置时 null |
| `start_extracting_time` | string(date-time)/null | extracting 阶段开始时间；未执行/重置时 null |
| `end_extracting_time` | string(date-time)/null | extracting 阶段结束时间；未执行/重置时 null |
| `start_analyzing_time` | string(date-time)/null | analyzing 阶段开始时间；未执行/重置时 null |
| `end_analyzing_time` | string(date-time)/null | analyzing 阶段结束时间；未执行/重置时 null |
| `config_versions.field_versions` | object<string,integer> | field_id → 正整数版本；无字段为 {} |
| `config_versions.rule_versions` | object<string,integer> | rule_id → 正整数版本；无规则为 {} |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/3f2a7d4b0c2e45a98e0d6a5c1b8f9340/detail"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
    "file_name": "年度报告.pdf",
    "file_size": 2048576,
    "progress": "complete",
    "type_id": "default",
    "input_params": null,
    "config_versions": {"field_versions":{"company_name":1},"rule_versions":{}},
    "error": null,
    "create_time": "2026-08-07T09:30:00",
    "updated_at": "2026-08-07T09:33:30",
    "start_parsing_time": "2026-08-07T09:30:01",
    "end_parsing_time": "2026-08-07T09:31:00",
    "start_tableing_time": "2026-08-07T09:31:00",
    "end_tableing_time": "2026-08-07T09:31:05",
    "start_chunking_time": "2026-08-07T09:31:05",
    "end_chunking_time": "2026-08-07T09:31:06",
    "start_embedding_time": "2026-08-07T09:31:06",
    "end_embedding_time": "2026-08-07T09:31:20",
    "start_extracting_time": "2026-08-07T09:31:20",
    "end_extracting_time": "2026-08-07T09:33:00",
    "start_analyzing_time": "2026-08-07T09:33:00",
    "end_analyzing_time": "2026-08-07T09:33:30"
  }
}
```

错误：`404` 表示文件不存在。

---


### 3.20 `GET /file/stats` 文件处理统计

统计所有文档类型与项目，不接受 type_id/project_id 筛选；所有指标统一按 files.create_time 落入窗口。无请求体，无副作用。

| 参数 | 位置 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|:--:|---|---|
| `range` | query | string | 否 | 30d | all/1h/24h/today/yesterday/3d/7d/30d/90d/365d；其它值 422。d30/d7/d90 均不是有效值 |

使用服务进程本地时间。1h/24h 为滚动窗口，today 从今日零点起，yesterday 为昨日零点（含）至今日零点（不含），Nd 从 N-1 天前零点起，all 无下界。1h/24h/today/yesterday/3d 按小时分桶，其余按天。除 yesterday 外查询不设 create_time 上界，返回 end_time 仍为取样 now。

响应字段（相对于 data）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `overview` | object | 概览对象 |
| `status_distribution` | object[] | 状态分布，按 count 降序 |
| `by_project` | object[] | 项目分布，按 count 降序；未分组 key=__ungrouped__，也计作一个项目组 |
| `by_type` | object[] | 类型分布，按 count 降序 |
| `trend` | object[] | 按时间桶升序，仅返回有数据的桶，空桶由调用方补零 |
| `stage_durations` | object[] | 六阶段耗时，按固定管线顺序 |
| `range` | string | 时间窗口回显 |
| `granularity` | string | hour/day |
| `start_time` | string(date-time)/null | 窗口起点，all 为 null |
| `end_time` | string(date-time)/null | yesterday 为今日零点，其余为采样 now |


| 字段 | 类型 | 说明 |
|---|---|---|
| `overview.total_files` | integer | 窗口内文件总数 |
| `overview.completed` | integer | 窗口中当前 complete 的文件数 |
| `overview.failed` | integer | 窗口中当前六种 *_failed 的文件数 |
| `overview.processing` | integer | 窗口中 queued/运行态/遗留运行态文件数 |
| `overview.total_size` | integer | 窗口文件原始总大小，字节 |
| `overview.success_rate` | number | completed/total_files×100，保留两位小数，无文件为 0 |
| `overview.avg_total_seconds` | number/null | 每文件六阶段时长之和的平均；缺失阶段按 0，全部文件计入分母，不含排队；无文件 null |
| `overview.type_count` | integer | 窗口内出现的类型数量 |
| `overview.project_count` | integer | 窗口内出现的项目组数，包含未分组 |


| 字段 | 类型 | 说明 |
|---|---|---|
| `status_distribution[].key` | string | 分组标识：progress/项目ID/类型ID |
| `status_distribution[].label` | string | 状态为原 progress；项目/类型为名称，无名称则回退 ID |
| `status_distribution[].count` | integer | 该分组或时间桶文件数 |
| `status_distribution[].size` | integer | 该分组原始文件字节数 |


| 字段 | 类型 | 说明 |
|---|---|---|
| `by_project[].key` | string | 分组标识：progress/项目ID/类型ID |
| `by_project[].label` | string | 状态为原 progress；项目/类型为名称，无名称则回退 ID |
| `by_project[].count` | integer | 该分组或时间桶文件数 |
| `by_project[].size` | integer | 该分组原始文件字节数 |


| 字段 | 类型 | 说明 |
|---|---|---|
| `by_type[].key` | string | 分组标识：progress/项目ID/类型ID |
| `by_type[].label` | string | 状态为原 progress；项目/类型为名称，无名称则回退 ID |
| `by_type[].count` | integer | 该分组或时间桶文件数 |
| `by_type[].size` | integer | 该分组原始文件字节数 |


| 字段 | 类型 | 说明 |
|---|---|---|
| `trend[].date` | string | day: YYYY-MM-DD；hour: YYYY-MM-DD HH:00 |
| `trend[].count` | integer | 该分组或时间桶文件数 |
| `trend[].completed` | integer | 在该桶创建的文件中当前已完成数量 |
| `trend[].failed` | integer | 在该桶创建的文件中当前失败数量 |


| 字段 | 类型 | 说明 |
|---|---|---|
| `stage_durations[].stage` | string | 六阶段名称 |
| `stage_durations[].samples` | integer | 本阶段起止时间均非空的样本数 |
| `stage_durations[].avg_seconds` | number | 平均秒数，无样本 0 |
| `stage_durations[].min_seconds` | number | 最短秒数，无样本 0 |
| `stage_durations[].max_seconds` | number | 最长秒数，无样本 0 |
| `stage_durations[].total_seconds` | number | 总秒数，无样本 0 |

请求示例：

```bash
curl -H "Authorization: Bearer <API_KEY>" "http://localhost:5019/file/stats?range=30d"
```

响应示例（窗口无数据，阶段项仍为六项）：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "overview": {
      "total_files": 0,
      "completed": 0,
      "failed": 0,
      "processing": 0,
      "total_size": 0,
      "success_rate": 0,
      "avg_total_seconds": null,
      "type_count": 0,
      "project_count": 0
    },
    "status_distribution": [],
    "by_project": [],
    "by_type": [],
    "trend": [],
    "stage_durations": [
      {
        "stage": "parsing",
        "samples": 0,
        "avg_seconds": 0,
        "min_seconds": 0,
        "max_seconds": 0,
        "total_seconds": 0
      },
      {
        "stage": "tableing",
        "samples": 0,
        "avg_seconds": 0,
        "min_seconds": 0,
        "max_seconds": 0,
        "total_seconds": 0
      },
      {
        "stage": "chunking",
        "samples": 0,
        "avg_seconds": 0,
        "min_seconds": 0,
        "max_seconds": 0,
        "total_seconds": 0
      },
      {
        "stage": "embedding",
        "samples": 0,
        "avg_seconds": 0,
        "min_seconds": 0,
        "max_seconds": 0,
        "total_seconds": 0
      },
      {
        "stage": "extracting",
        "samples": 0,
        "avg_seconds": 0,
        "min_seconds": 0,
        "max_seconds": 0,
        "total_seconds": 0
      },
      {
        "stage": "analyzing",
        "samples": 0,
        "avg_seconds": 0,
        "min_seconds": 0,
        "max_seconds": 0,
        "total_seconds": 0
      }
    ],
    "range": "30d",
    "granularity": "day",
    "start_time": "2026-10-27T00:00:00",
    "end_time": "2026-11-25T12:00:00"
  }
}
```

阶段样本由数据库 TIMESTAMPDIFF(SECOND,start,end) 计算为整秒，聚合结果保留两位小数；起止时间不全的记录不计入该阶段样本。趋势是创建批次的当前状态，不能当成按完成时间统计的吞吐量。

---

## 4. 字段提取接口 `/extraction`

本组接口统一受会话 / Bearer API Key / IP 白名单保护。以下 `<API_KEY>` 是调用方已有密钥占位符，`field.json`、`debug.json` 是本地 UTF-8 JSON 文件。保存字段不会自动重跑旧文件。

### 4.1 `GET /extraction/match-prompt-defaults` 获取提示词模板默认值

无路径参数、查询参数或请求体；返回运行代码的默认模板，不读取用户保存的字段配置。

```bash
curl 'http://localhost:5019/extraction/match-prompt-defaults' \
  -H 'Authorization: Bearer <API_KEY>'
```

`data` 输出参数：

| 字段 | 类型 | 说明 |
|---|---|---|
| `section` | string | 章节 LLM 匹配模板 |
| `table` | string | 表格 LLM 匹配模板 |
| `output_instruction` | string | 匹配序号输出要求；不是字段提取的 JSON 输出约束 |
| `vl_batch` | string | VL 逐批扫描模板 |
| `vl_locate` | string | VL 缩略图定位模板 |

响应示例（字符串为节选）：

```json
{"code":200,"message":"success","data":{"section":"请根据章节列表选择相关章节…","table":"请根据表格列表选择相关表格…","output_instruction":"请只返回匹配序号…","vl_batch":"根据历史摘要继续阅读本批页面…","vl_locate":"根据网格页面定位关键信息…"}}
```

### 4.2 `GET /extraction/fields` 查询字段配置

按 `priority` 升序返回当前最新版本的字段配置，不分页，不过滤禁用字段；同优先级顺序未在该路由中额外保证。

| 参数 | 位置 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|:--:|---|---|
| `type_id` | query | string | 否 | `""` | 非空时精确过滤文档类型；空串返回全部类型 |

```bash
curl 'http://localhost:5019/extraction/fields?type_id=financial_report' \
  -H 'Authorization: Bearer <API_KEY>'
```

`data` 是数组；每个元素包含 4.3 请求字段表中的全部配置字段，并附加：

| 输出字段 | 类型 | 说明 |
|---|---|---|
| `version` | integer | 当前最新版本，至少 1 |
| `available_versions` | integer[] | 可用版本号升序；未迁移的旧记录至少返回当前版本 |
| `default_version` | integer/null | 固定默认版本；null 表示动态跟随最新 |
| `version_names` | object | 版本号到名称的映射，键为字符串版本号，值为版本名称或 null；旧记录无名称时可能为空对象 |
| `created_at`、`updated_at` | string/null | 字段主记录的创建 / 更新时间，ISO 日期时间 |

实际实现边界：列表构造 `ExtractionFieldResponse` 时没有传入 `extra_params`，因此本接口该键返回默认 `null`；要读取保存的完整指标模型参数，请读取 4.8 / 4.9 的 `config.extra_params`。列表不是所有历史配置的快照。

响应示例（仅展示关键字段，其余字段仍按 4.3 返回）：

```json
{"code":200,"message":"success","data":[{"field_id":"company_name","type_id":"financial_report","field_name":"公司名称","source_type":"text","enabled":1,"priority":0,"use_llm":1,"empty_retry_enabled":false,"empty_retry_count":2,"search_type":"context","search_config":{"keywords":["公司名称"]},"text_extract_prompt":"提取公司名称：<search_result>公司名称</search_result>","is_advanced":0,"depend_fields":null,"extra_params":null,"version":2,"available_versions":[1,2],"default_version":null,"version_names":{"1":"初始版","2":"2026 年报正式版"},"created_at":"2026-11-01T09:00:00","updated_at":"2026-11-25T09:00:00"}]}
```

### 4.3 `POST /extraction/fields` 新增字段 / 新版本 / 修改指定版本

请求体为 JSON `ExtractionFieldCreate`。这是完整配置提交，省略的可选字段使用模型默认值，不是 PATCH 合并。`field_id` 全局唯一；同 ID 不能跨类型复用。

通用请求字段：

| 字段 | 类型 | 必填 | 默认 | 约束与说明 |
|---|---|:--:|---|---|
| `field_id` | string | 是 | 无 | `^[a-zA-Z0-9_]+$`，最长 100 |
| `type_id` | string | 否 | `"default"` | `^[a-zA-Z0-9_-]+$`，最长 64 |
| `version` | integer/null | 否 | `null` | 严格正整数，不能传字符串、布尔值；省略 / null：新字段建 V1，已存在字段建最新号 + 1；指定：修改已有版本，不能借此跳号新增 |
| `version_name` | string/null | 否 | `null` | 版本名称，最长 200 字符；创建新版本时随配置保存，修改已有版本时传入则同步修改名称，省略则保留原名称；首尾空白会被去除。名称仅用于识别，版本选择仍使用整数 `version` |
| `field_name` | string | 是 | 无 | 显示名，最长 200；模型未设置最小长度 |
| `source_type` | string | 是 | 无 | `table` / `text` / `vl` |
| `enabled` | integer | 否 | `1` | 运行时启用标记；该模型未声明 0/1 数值范围 |
| `priority` | integer | 否 | `0` | 小值优先；普通字段全部结束后才执行进阶字段 |
| `use_llm` | integer | 否 | `1` | 仅值为 0 时 text/table 跳过最终抽取 LLM，直接返回检索原文；表名 / 章节 LLM 匹配仍可能调用模型；VL 恒调用视觉模型 |
| `empty_retry_enabled` | boolean | 否 | `false` | 开启正常空值重试；模型异常不作为正常空值追加重试 |
| `empty_retry_count` | integer | 否 | `2` | 1–10，追加尝试次数，最多总执行次数为 `1 + count` |
| `is_advanced` | integer | 否 | `0` | 非零表示进阶字段；该模型未限制为 0/1 |
| `depend_fields` | string[]/null | 否 | `null` | 进阶字段由服务端扫描配置重算；普通字段保存传入值但不据此触发进阶解析 |
| `extra_params` | object/null | 否 | `null` | 本指标模型参数浅合并覆盖请求级 / 全局模型参数；禁止键 `model`、`messages`、`stream`；其它扩展键能否生效由模型供应商决定 |

表格来源请求字段（均可为 null）：

| 字段 | 类型 | 默认 | 条件与说明 |
|---|---|---|---|
| `table_name_pattern` | string/null | `null` | 匹配词后备；同时决定检索结果占位符 label，空时 label 为 `表格` |
| `table_match_type` | string/null | `null` | `exact` / `fuzzy` / `contains` / `llm`；运行时空值按 contains |
| `table_match_keywords` | string[]/null | `null` | 非空优先作为匹配词，否则使用 `table_name_pattern`；非 llm 时作为 Python 正则校验 |
| `table_match_max_results` | integer/null | `null` | 表格候选重排后的上限；null / 0 不限；请求模型未声明数值下界，建议正整数 |
| `table_system_prompt` | string/null | `null` | 最终抽取 system prompt |
| `table_match_prompt` | string/null | `null` | llm 匹配自定义模板；非空必须含 `{table_list}`，留空用系统默认 |
| `table_extract_prompt` | string/null | `null` | table 且 `use_llm!=0` 时必填，含至少一个 `<search_result>标签</search_result>`；label 需对应 `table_name_pattern` 或 `表格` |

文本来源请求字段：

| 字段 | 类型 | 默认 | 条件与说明 |
|---|---|---|---|
| `search_type` | string/null | `null` | `context` / `section` / `rule` / `chunk_db` / `bm25` / `vector_db` / `page` / `hybrid`；运行时空值按 context |
| `search_config` | object/null | `null` | 详细键、默认值和配方见附录字段提取配置手册；是自由 JSON 对象，不能将建议值都视作 Pydantic 约束 |
| `text_system_prompt` | string/null | `null` | 最终抽取 system prompt |
| `text_extract_prompt` | string/null | `null` | text 且 `use_llm!=0` 时必填并含搜索占位符；bm25 / vector_db 每条非空 query 均需同名占位符；hybrid 固定包含 `<search_result>混合检索结果</search_result>` |

VL 来源请求字段：

| 字段 | 类型 | 默认 | 条件与说明 |
|---|---|---|---|
| `vl_method` | string/null | `null` | vl 时必填，`vl_model` / `vl_progressive` / `vl_locate` |
| `vl_config` | object/null | `null` | 方法配置；自定义 progressive / locate 模板校验必需占位符，详见附录 |
| `vl_system_prompt` | string/null | `null` | 视觉模型 system prompt |
| `vl_extract_prompt` | string/null | `null` | vl 时必填，必须含 reason 和 value 字样（大小写不敏感）；服务器追加先 reason 后 value 的输出约束 |

版本行为：新增 Vn 更新主表最新配置；修改历史 V1 不会把 V1 升为最新。文件任务使用其选定配置版本，保存新配置不自动执行任务。历史版本可原位修改，因此版本号代表可选配置版本，并不保证内容永远不可变。请求体中的 `version_name` 是该版本的名称；列表接口用 `version_names` 映射返回，历史列表和单版本查询用 `name` 返回。

text 配置 `field.json` 示例：

```json
{"field_id":"company_name","type_id":"financial_report","field_name":"公司名称","version_name":"年报正式版","source_type":"text","search_type":"context","search_config":{"keywords":["公司名称"],"context_before":50,"context_after":200,"max_results":3},"text_extract_prompt":"提取公司名称：<search_result>公司名称</search_result>，输出 reason、value、pages。","empty_retry_enabled":true,"empty_retry_count":2,"extra_params":{"temperature":0.1}}
```

table 配置示例（匹配词与占位符 label 分别设置）：

```json
{"field_id":"total_assets","field_name":"资产总额","source_type":"table","table_name_pattern":"资产负债表","table_match_type":"contains","table_match_keywords":["资产负债表"],"table_match_max_results":2,"table_extract_prompt":"提取资产总额：<search_result>资产负债表</search_result>，输出 reason、value、pages。"}
```

VL 配置示例：

```json
{"field_id":"signature_date","field_name":"签署日期","source_type":"vl","vl_method":"vl_locate","vl_config":{"page_range":"all","field_hints":"签署日期、盖章页","grid_pages":6,"key_pages_limit":3},"vl_extract_prompt":"提取签署日期，只返回 reason 和 value。"}
```

修改指定历史版本时，在完整 `field.json` 对象内增加 `"version":1`。提交：

```bash
curl -X POST 'http://localhost:5019/extraction/fields' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  --data-binary @field.json
```

输出参数与示例：

| `data` 字段 | 类型 | 说明 |
|---|---|---|
| `field_id` | string | 已保存字段 ID |
| `version` | integer | 本次新建 / 修改版本 |
| `latest_version` | integer | 保存后最新版本号；修改历史版时可大于 version |

```json
{"code":200,"message":"指标 公司名称新增版本 V1 成功","data":{"field_id":"company_name","version":1,"latest_version":1}}
```

| HTTP | 条件 |
|---|---|
| `400` | 进阶字段引用同类型中不存在的字段 / 其它进阶字段；被引用普通字段试图改为进阶字段 |
| `404` | 指定版本但字段不存在，或该版本不存在 |
| `409` | ID 被其它类型占用，或并发保存版本发生完整性冲突 |
| `422` | ID、版本号、枚举、提示词占位符、正则、BM25 / hybrid、重试次数、扩展参数校验失败 |

禁用被进阶字段引用的普通字段不拒绝保存，但 `message` 附加警告。进阶依赖反向保护同时检查历史版本。

### 4.4 `DELETE /extraction/fields/{field_id}` 删除字段配置

| 参数 | 位置 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|:--:|---|---|
| `field_id` | path | string | 是 | 无 | 全局字段 ID |
| `force` | query | boolean | 否 | `false` | 同类型进阶字段的当前 / 历史版本引用了该字段时默认 409；true 允许强制删除 |

删除主记录及全部字段配置版本；历史 `extraction_result` 保留，旧结果显示名称可能为 null。强制删除不会自动修复其它字段的悬空引用。

```bash
curl -X DELETE 'http://localhost:5019/extraction/fields/company_name?force=false' \
  -H 'Authorization: Bearer <API_KEY>'
```

`data` 恒为 null；不存在字段返回 HTTP 404。

```json
{"code":200,"message":"字段配置已删除","data":null}
```

### 4.5 `GET /extraction/fields/{field_id}/check` 检查字段 ID 是否存在

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `field_id` | path | string | 是 | 查询全局 ID，不按类型过滤 |

```bash
curl 'http://localhost:5019/extraction/fields/company_name/check' \
  -H 'Authorization: Bearer <API_KEY>'
```

| `data` 字段 | 类型 | 说明 |
|---|---|---|
| `exists` | boolean | 是否存在字段主记录；不存在时正常返回 false |

```json
{"code":200,"message":"success","data":{"exists":true}}
```

### 4.6 `POST /extraction/test` 字段提取同步调试

一次调试一个字段；执行检索和模型调用，但不写 `extraction_result`。输入 JSON；本接口无 `mode` 参数，不提供异步任务。

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | string | 是 | 无 | 必须存在文件；text/table 依赖相应解析产物，VL 依赖物理 PDF |
| `field_id` | string/null | 条件 | `null` | 已保存字段，必须属于文件类型；与 config 均传时实际优先使用 field_id |
| `version` | integer/null | 否 | `null` | 严格正整数；field_id 模式默认最新版本，不读取该文件的旧版本选择；临时 config 模式不能指定 |
| `config` | object/null | 条件 | `null` | 临时配置；只有无非空 field_id 时使用；空对象不算有效配置 |
| `params` | object | 否 | `{}` | 文件类型定义的实参；合并类型默认值，必填缺失 / 未知键 / 对象数组值等按类型入参规则报错 |
| `model_config` | object/null | 否 | `null` | 请求级模型配置，见公共约定；指标 extra_params 在其上按键覆盖 |

临时 config 不是完整 `ExtractionFieldCreate` 校验：仅构造抽取字段，默认 `field_id=__test__`、`field_name=测试字段`、`source_type=text`、`use_llm=1`、`is_advanced=0`；明确校验 `empty_retry_*` 与 `extra_params`。不能根据临时调试成功推断正式保存的全部校验一定通过。

已保存配置请求及响应：

```bash
curl -X POST 'http://localhost:5019/extraction/test' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","field_id":"company_name","version":1,"params":{}}'
```

```json
{"code":200,"message":"success","data":{"version":1,"search_results":[{"keyword":"公司名称","position":120,"context":"公司名称：示例科技有限公司","start_pos":100,"end_pos":260}],"llm_input":"提取公司名称：【第1页】公司名称：示例科技有限公司。请按 reason、value、pages 返回 JSON。","llm_output":"示例科技有限公司","extracted_value":"示例科技有限公司","reason":"原文明示公司全称。","pages":[1],"source_pages":[1],"resolved_refs":null,"hybrid":null,"debug_events":null}}
```

临时配置请求（同样 POST /extraction/test）：

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","config":{"source_type":"text","use_llm":0,"search_type":"context","search_config":{"keywords":["注册资本"],"context_before":0,"context_after":100}},"params":{}}
```

`data` 输出参数：

| 字段 | 类型 | 说明 |
|---|---|---|
| `version` | integer | 已选版本；临时配置通常为 1 |
| `search_results` | object[] | 调试预览；text 常规检索为方法特有结果；table 为该文件全部表格预览（table_name/table_content，内容最多 500 字后加省略号），不等于最终命中表；page 和 VL 同步分支通常为空 |
| `llm_input` | string | 重建的最终用户提示词；不含独立 system message / PDF 图像；无实际请求可能为空 |
| `llm_output` | string | 普通 text/table/VL 分支实际写入提取值，不能当原始模型 JSON；hybrid 捕获流时可为 raw_response |
| `extracted_value` | string | 最终提取值；结构化 value 通常序列化为 JSON 字符串 |
| `reason` | string | 判定依据或无命中 / 失败信息 |
| `pages` | integer[] | 模型自报参考页；VL / use_llm=0 / 未返回时 [] |
| `source_pages` | integer[] | pages 优先，否则从真实命中引用推导；可为空 |
| `resolved_refs` | object/null | 进阶字段引用 / 页码联动溯源；普通字段 null |
| `hybrid` | object/null | hybrid 的 strategy / items / 可选 selected_item；通道项结构见附录 |
| `debug_events` | object[]/null | hybrid 的实际 `{event,data}` 事件序列；普通分支 null |

| HTTP | 条件与边界 |
|---|---|
| `400` | 两种配置均未提供；临时 config 携带顶层 version；类型实参不合法；进阶引用解析失败 |
| `404` | 前置载入阶段文件、同类型字段或版本不存在 |
| `422` | 请求模型、模型覆盖参数、临时重试 / extra_params 校验失败 |
| `500` | 执行 try 块内抛出的异常；该块内自行抛出的“文件内容不存在”404 也会被捕获改为 500 |

底层部分抽取器会将模型异常或无命中转为空值，因此 HTTP 200 不保证抽取成功；同步响应没有 success 字段。

### 4.7 `POST /extraction/test/stream` 字段提取流式调试

请求体字段、配置优先级、版本与 params 语义同 4.6。返回 `text/event-stream`，每帧形如 `event: 名称`、`data: JSON`，空行分隔。每个事件 data 均附带 `version`；成功结束是 `done`，没有 `ok` 字段。

| 请求字段 | 类型 / 默认 | 必填与说明 |
|---|---|---|
| `file_id` | string，无默认 | 必填，目标文件ID |
| `field_id` | string/null，null | 已保存配置；非空时优先于config |
| `version` | integer/null，null | 已保存配置默认最新版本；临时config禁止指定；严格正整数 |
| `config` | object/null，null | 临时配置，与field_id至少一个有效；校验边界见4.6 |
| `params` | object，{} | 类型实参，合并类型默认值 |
| `model_config` | object/null，null | 请求级模型覆盖；指标extra_params按键覆盖其上 |

```bash
curl -N -X POST 'http://localhost:5019/extraction/test/stream' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","field_id":"company_name","version":1}'
```

普通 text / table 且调用最终抽取 LLM 的流示例（片段）：

```text
event: search_results
data: {"source_type":"text","search_type":"context","results":[{"keyword":"公司名称","context":"公司名称：示例科技有限公司","start_pos":100,"end_pos":260}],"matched_tables":[],"results_by_label":{"公司名称":"【第1页】公司名称：示例科技有限公司"},"version":1}

event: prompt
data: {"system_prompt":"","user_prompt":"提取公司名称：【第1页】公司名称：示例科技有限公司。请返回 reason、value、pages。","version":1}

event: llm_delta
data: {"content":"{\"reason\":\"原文明示\",\"value\":\"示例科技有限公司\",\"pages\":[1]}","version":1}

event: llm_response
data: {"raw_response":"{\"reason\":\"原文明示\",\"value\":\"示例科技有限公司\",\"pages\":[1]}","version":1}

event: result
data: {"extracted_value":"示例科技有限公司","reason":"原文明示","pages":[1],"version":1}

event: done
data: {"version":1}
```

事件输出参数：

| event | data 字段（另均含 version） | 触发条件 |
|---|---|---|
| `resolved_refs` | `_resolved_refs?`、`_page_link?` 等 provenance | 进阶字段，在检索前解析引用 |
| `match_llm` | `step=prompt,prompt` / `step=delta或reasoning_delta,content` / `step=response,llm_response,matched_indices` / `step=error,error` | 表格 llm 匹配的提示词、模型增量、匹配序号或异常 |
| `search_results` | `source_type`、`search_type`、`results[]`、`matched_tables[]`、`results_by_label`；hybrid 另有 `hybrid` | 普通检索 / hybrid；不是 search_result 单数 |
| `prompt` | `system_prompt:string`、`user_prompt:string` | 最终实际用户提示词，VL 也有该事件；use_llm=0 通常跳过 |
| `llm_reasoning_delta` | `content:string` | 模型返回 reasoning 增量时；供应商不返回则没有 |
| `llm_delta` | `content:string` | 普通 text/table 或 hybrid 最终 LLM 内容增量 |
| `llm_response` | `raw_response:string` | 完整原始模型内容字符串；VL 路径无该事件 |
| `result` | 普通：`extracted_value:string,reason:string,pages:int[]`；VL：`extracted_value,reason,source_refs`；hybrid：上述值及 `source_refs,pages,source_pages` | 正常终态；各分支字段不完全相同，VL 不保证 pages/source_pages |
| `retry` | `attempt:integer`、`total:integer` | 开启空值重试后追加尝试开始；total 为追加次数预算 |
| `done` | 除 version 外为空对象 | 成功终止；异常通常只发 error 后结束 |
| `error` | `message:string`，部分分支另有 `step` | SSE 建连后的执行失败；HTTP 状态通常仍为 200 |
| `pdf_loaded` | `total_pages`、`vl_method`、`target_pages`、`pages_capped` | VL 原始 PDF 加载后；target_pages 是从 1 开始的候选页数组 |
| `progressive_batch` | `page_label`、`has_info`、`summary_preview`、`batch_index`、`total_batches` | vl_progressive；batch_index 从 0 开始，summary_preview 最多 100 字符 |
| `locate_locate` | `phase="locate"`、`grid_idx`、`total_grids`、`page_labels`、`found_pages` | vl_locate 定位进度；grid_idx 从 1 开始，found_pages 为本组命中的 PDF 页码 |
| `locate_extract` | `phase="extract"`、`key_pages` | vl_locate 将开始对关键页高清提取 |
| `hybrid_start` | `strategy`、`items[]` | hybrid 开始 |
| `hybrid_item_start` / `hybrid_item_done` | 单通道状态对象，含 id/index/source_type/method/status/matched/adopted/hit_count/adopted_count/elapsed_ms/source_pages/preview/message/error | hybrid 顺序执行每个通道；fallback 跳过项仍有 item_done |
| `hybrid_item_progress` | `id`、`event`、`data` | hybrid 内 VL 通道的子进度 |
| `hybrid_done` | `strategy`、`items[]`、`selected_item` | hybrid 通道执行结束；后续可能还有最终抽取模型事件 |

开启空值重试时可重复出现搜索 / prompt / 模型增量事件，只有最终一次 result / done 对外发布。前置参数、文件、配置载入失败仍走 HTTP 400 / 404 / 422，不保证已经建立 SSE。

### 4.8 `GET /extraction/fields/{field_id}/versions` 查询字段全部版本

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `field_id` | path | string | 是 | 全局字段 ID，无 type_id 查询过滤 |

```bash
curl 'http://localhost:5019/extraction/fields/company_name/versions' \
  -H 'Authorization: Bearer <API_KEY>'
```

| `data` 字段 | 类型 | 说明 |
|---|---|---|
| `field_id` | string | 字段 ID |
| `latest_version` | integer | 当前最新版本号 |
| `versions` | object[] | 按 version 降序，不分页 |
| `versions[].version` | integer | 历史版本号 |
| `versions[].name` | string/null | 该版本名称；未命名时为 null |
| `versions[].config` | object | 对应保存的完整字段配置，结构同 4.3；旧记录回退生成的 config 可能另带 version |
| `versions[].created_at`、`updated_at` | string/null | 该版本的时间戳 |

响应示例（config 只展示关键字段）：

```json
{"code":200,"message":"success","data":{"field_id":"company_name","latest_version":2,"versions":[{"version":2,"name":"2026 年报正式版","config":{"field_id":"company_name","type_id":"financial_report","field_name":"公司名称","source_type":"text","search_type":"context","search_config":{"keywords":["公司名称"]},"text_extract_prompt":"提取名称：<search_result>公司名称</search_result>","extra_params":{"temperature":0.1}},"created_at":"2026-11-25T09:00:00","updated_at":"2026-11-25T09:00:00"}]}}
```

不存在字段返回 HTTP 404 `字段配置不存在`。旧主记录没有版本行时，以主记录合成一条当前版本。

### 4.9 `GET /extraction/fields/{field_id}/versions/{version}` 查询指定版本

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `field_id` | path | string | 是 | 字段 ID |
| `version` | path | integer | 是 | 版本号；本路由 path 未声明 ge=1，非整数 422，不存在版本 404 |

```bash
curl 'http://localhost:5019/extraction/fields/company_name/versions/1' \
  -H 'Authorization: Bearer <API_KEY>'
```

| `data` 字段 | 类型 | 说明 |
|---|---|---|
| `field_id` | string | 字段 ID |
| `version` | integer | 所查版本 |
| `name` | string/null | 该版本名称；未命名时为 null |
| `config` | object | 该版本完整配置，字段同 4.3；旧主记录可回退提供当前版本 |

响应示例（config 为节选）：

```json
{"code":200,"message":"success","data":{"field_id":"company_name","version":1,"name":"初始版","config":{"field_id":"company_name","type_id":"financial_report","field_name":"公司名称","source_type":"text","search_type":"context","search_config":{"keywords":["公司名称"]},"text_extract_prompt":"提取名称：<search_result>公司名称</search_result>"}}}
```

### 4.10 `PATCH /extraction/fields/{field_id}/versions/{version}/name` 修改字段版本名称

只修改版本名称，不改动该版本配置。名称通过 JSON 请求体中的 `name` 传入，最长 200 字符；首尾空白会被去除。

```bash
curl -X PATCH 'http://localhost:5019/extraction/fields/company_name/versions/2/name' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"name":"2026 年报正式版"}'
```

成功响应：`data` 包含 `field_id`、`version`、`name`。字段或版本不存在返回 HTTP 404；名称超长或请求体不合法返回 HTTP 422。

```json
{"code":200,"message":"success","data":{"field_id":"company_name","version":2,"name":"2026 年报正式版"}}
```

### 4.11 `PUT /extraction/fields/{field_id}/default-version` 设置字段固定默认版本

固定该字段在未显式指定 `field_versions` 时默认执行的版本号；传 `version: null` 则取消固定，恢复为自动跟随最新版本 `latest_version`。

| 参数 | 位置 | 类型 | 必填 | 约束 | 说明 |
|---|---|---|:--:|---|---|
| `field_id` | path | string | 是 | — | 全局字段 ID |
| `version` | body | integer/null | 是 | `null` 或 ≥1 整数 | 指定固定默认版本；传 `null` 恢复跟随最新版 |

```bash
curl -X PUT 'http://localhost:5019/extraction/fields/company_name/default-version' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"version":1}'
```

```json
{"code":200,"message":"success","data":{"field_id":"company_name","default_version":1}}
```

| `data` 字段 | 类型 | 说明 |
|---|---|---|
| `field_id` | string | 字段 ID |
| `default_version` | integer/null | 更新后的默认版本号；`null` 表示跟随最新版本 |

错误状态码：字段或指定版本不存在返回 HTTP 404；请求体格式或版本号不合法返回 HTTP 422。

### 4.12 `DELETE /extraction/fields/{field_id}/versions/{version}` 删除字段历史版本

删除字段的单个历史版本快照。**禁止删除当前最新版本（`latest_version`）或已固定的默认版本（`default_version`）**；已写入的 `extraction_result` 业务结果不会级联删除。

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `field_id` | path | string | 是 | 全局字段 ID |
| `version` | path | integer | 是 | 要删除的历史版本号 |

```bash
curl -X DELETE 'http://localhost:5019/extraction/fields/company_name/versions/1' \
  -H 'Authorization: Bearer <API_KEY>'
```

```json
{"code":200,"message":"指标 company_name 版本 V1 已删除","data":null}
```

错误状态码：试图删除最新版本或固定默认版本返回 HTTP 409；字段或指定版本不存在返回 HTTP 404；非整数版本号返回 HTTP 422。

---

## 5. 逻辑分析接口 `/analysis`

逻辑分析规则在 analyzing 阶段消费字段提取结果，支持三类规则：`judge` 用 LLM 判断，`calc` 用 `numexpr` 计算，`custom` 用 LLM 自由生成，可选结构化输出。规则配置按 `type_id` 隔离，但 `rule_id` 当前实现全局唯一。

### 5.1 `GET /analysis/rules` 查询分析规则

按 `priority` 升序返回规则。`type_id` 为空返回所有类型规则。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/analysis/rules` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<AnalysisRuleResponse[]>` |
| 副作用 | 无 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `type_id` | string | 否 | `""` | 文档类型精确过滤；空串返回全量 |

请求示例：

```bash
curl "http://localhost:5019/analysis/rules?type_id=financial_report" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "rule_id": "profit_positive",
      "type_id": "financial_report",
      "rule_name": "是否盈利",
      "rule_type": "judge",
      "expression": "净利润为 <field_result>net_profit</field_result>，请判断是否盈利。",
      "system_prompt": "你是财务分析助手。",
      "depend_fields": ["net_profit"],
      "extra_params": null,
      "web_search": null,
      "is_formatted": 0,
      "output_schema": null,
      "enabled": 1,
      "priority": 0,
      "version": 1,
      "available_versions": [1],
      "default_version": null,
      "version_names": {"1": "财报基础版"},
      "created_at": "2026-08-07T09:00:00",
      "updated_at": "2026-08-07T09:00:00"
    }
  ]
}
```

`data[]` 输出字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `rule_id/type_id/rule_name/rule_type/expression` | string | 当前最新配置，含义同 5.2 |
| `system_prompt` | string/null | 系统提示词 |
| `depend_fields` | string[]/null | 显式依赖字段列表 |
| `web_search` | object/null | 网络搜索配置，结构同 5.2 |
| `extra_params` | object/null | 当前列表路由未填充保存值，返回 schema 默认 null；精确读取用版本详情的 config.extra_params |
| `is_formatted` | integer | 格式化开关 |
| `output_schema` | object[]/null | 输出字段树 |
| `enabled/priority` | integer | 启用标志/排序值 |
| `version` | integer | 最新配置版本，至少 1 |
| `available_versions` | integer[] | 已有快照版本升序；无子表行的旧数据回退当前版本 |
| `default_version` | integer/null | 固定默认版本；null 表示动态跟随最新 |
| `version_names` | object | 版本号到名称的映射，键为字符串版本号，值为版本名称或 null；旧记录无名称时可能为空对象 |
| `created_at/updated_at` | datetime string/null | 创建/更新时间 |

列表不分页，不过滤 enabled，也不检查 type_id 是否存在；无匹配时 data=[]。同 priority 项的相对顺序未进一步保证。

### 5.2 `POST /analysis/rules` 新增/更新分析规则

按 `rule_id` 保存完整规则配置。首次创建 V1；已存在且省略 `version` 时新增下一版本；显式指定 `version` 时修改该版本。可通过可选 `version_name` 设置本次写入版本的名称（最长 200 字符，首尾空白会被去除）；指定已有 `version` 修改时，省略 `version_name` 会保留原名称。版本名称只用于识别，任务仍通过整数版本号选择配置。修改历史版本不覆盖最新配置；修改最新版本会同步当前配置。此接口不是局部 PATCH，未传的可选字段使用 schema 默认值。若同 ID 已存在且属于其它 `type_id`，返回 409。修改规则不会自动重跑历史文件；需要调用 `/file/{file_id}/retry/analyzing`。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/analysis/rules` |
| Content-Type | `application/json` |
| 响应 | `ResponseWrapper<{rule_id,version,latest_version}>` |
| 副作用 | 写入/修改 analysis_rule_version，并在需要时同步 analysis_rule 当前配置 |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `rule_id` | string | 是 | 无 | 规则 ID，`^[a-zA-Z0-9_]+$`，最长 100，全局唯一 |
| `type_id` | string | 否 | `default` | 文档类型 ID，`^[a-zA-Z0-9_-]+$`，最长 64 |
| `version` | integer/null | 否 | `null` | 严格正整数，不接受布尔、字符串；缺省新增下一版本，指定则修改已有版本 |
| `version_name` | string/null | 否 | `null` | 版本名称，最长 200 字符；创建新版本时随配置保存，修改已有版本时传入则同步修改名称，省略则保留原名称；首尾空白会被去除。版本选择仍使用整数 `version` |
| `rule_name` | string | 是 | 无 | 规则显示名，最长 200 |
| `rule_type` | string | 是 | 无 | `judge` / `calc` / `custom` |
| `expression` | string | 是 | 无 | 表达式或提示词，非空时必须包含至少一个 `<field_result>字段ID</field_result>` |
| `system_prompt` | string/null | 否 | `null` | `judge` / `custom` 的 system prompt；`calc` 忽略 |
| `depend_fields` | string[]/null | 否 | `null` | 依赖字段 ID 列表，执行时取这些字段值 |
| `extra_params` | object/null | 否 | `null` | 本规则 LLM 扩展参数，按键覆盖全局 extra_params；键须字符串且禁止 model/messages/stream，其它字段交由模型服务接受或拒绝 |
| `web_search` | object/null | 否 | `null` | `judge` / `custom` 可用的联网搜索配置 |
| `is_formatted` | integer | 否 | `0` | `custom` 是否按 `output_schema` 结构化输出 |
| `output_schema` | object[]/null | 否 | `null` | 仅 custom 且 is_formatted=1 时要求非空合法字段树 |
| `enabled` | integer | 否 | `1` | 是否启用 |
| `priority` | integer | 否 | `0` | 配置排序；规则可并发，最终按 priority/rule_id 排列 |

`web_search` 常用参数（裸 object；只在开启时验证规则类型、query 和 expression 占位符，其它细节由搜索服务处理）：

| 字段 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `enabled` | boolean | 否 | 缺省视为不启用；web_search 本身是裸对象，不逐项 Pydantic 类型校验 |
| `query` | string | 启用时必填 | 搜索词，可包含 `<field_result>字段ID</field_result>` |
| `count` | integer | 否 | 返回结果数 |
| `freshness` | string | 否 | 时间范围参数，由底层 web search 服务解释 |

启用 `web_search` 时，`rule_type` 必须是 `judge` 或 `custom`，`query` 非空，且 `expression` 必须含 `<web_search_result/>` 占位符。

judge 示例：

```json
{
  "rule_id": "profit_positive",
  "type_id": "financial_report",
  "rule_name": "是否盈利",
  "rule_type": "judge",
  "expression": "净利润为 <field_result>net_profit</field_result>，请判断公司是否盈利，只返回 true 或 false 并说明理由。",
  "system_prompt": "你是严谨的财务分析助手。",
  "depend_fields": ["net_profit"],
  "extra_params": {"temperature": 0.1},
  "enabled": 1,
  "priority": 0
}
```

calc 示例：

```json
{
  "rule_id": "profit_margin",
  "type_id": "financial_report",
  "rule_name": "净利率",
  "version_name": "年报正式版",
  "rule_type": "calc",
  "expression": "<field_result>net_profit</field_result> / <field_result>revenue</field_result> * 100",
  "depend_fields": ["net_profit", "revenue"],
  "enabled": 1,
  "priority": 1
}
```

custom 结构化输出示例：

```json
{
  "rule_id": "shareholder_summary",
  "type_id": "financial_report",
  "rule_name": "股东结构摘要",
  "rule_type": "custom",
  "expression": "根据以下信息汇总股东结构：<field_result>shareholders</field_result>",
  "depend_fields": ["shareholders"],
  "is_formatted": 1,
  "output_schema": [
    {"key": "总股东数", "type": "number", "example": "3"},
    {"key": "主要股东", "type": "array", "children": [
      {"key": "名称", "type": "string", "example": "张三"},
      {"key": "持股比例", "type": "string", "example": "51%"}
    ]}
  ]
}
```

响应示例：

```json
{"code":200,"message":"规则 是否盈利新增版本 V1 成功","data":{"rule_id":"profit_positive","version":1,"latest_version":1}}
```

错误与校验：

| 状态 | 条件 |
|---|---|
| `404` | 显式修改的规则或版本不存在 |
| `409` | rule_id 已被其它类型占用，或并发提交导致版本冲突 |
| `422` | 非空 `expression` 缺 `<field_result>`、`web_search` 配置非法、`output_schema` 结构非法 |

保存响应 data：`rule_id:string` 为对象 ID、`version:integer` 为本次写入版本、`latest_version:integer` 为当前最新版本；修改历史 V1 时可返回 version=1、latest_version=3。

`depend_fields` 不会从 expression 自动补齐，调用方应保持一致；保存不校验依赖字段或 type_id 是否存在。enabled/priority 为普通整数，常规使用 enabled=0/1；is_formatted 仅 0/1。output_schema 节点的 key 非空且同级唯一；type 为 string/number/boolean/object/array；example 是示例值，desc 是描述；object/array 必须有非空 children，标量不得有非空 children；仅 custom 且 is_formatted=1 时校验字段树。

可执行保存命令（上面的 judge JSON 另示范了 `extra_params`）：

```bash
curl -X POST 'http://localhost:5019/analysis/rules' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json'   -d '{"rule_id":"profit_margin","type_id":"financial_report","rule_name":"净利率","rule_type":"calc","expression":"<field_result>net_profit</field_result> / <field_result>revenue</field_result> * 100","depend_fields":["net_profit","revenue"]}'
```

修改 V1 时在同一完整请求中增加 `"version":1`；省略 version 再次提交会生成 V2。

保存 data 输出参数表：

| 字段 | 类型 | 说明 |
|---|---|---|
| `rule_id` | string | 保存的规则 ID |
| `version` | integer | 本次新建/修改的版本 |
| `latest_version` | integer | 最新版本，可能大于本次修改的历史版本 |

### 5.3 `DELETE /analysis/rules/{rule_id}` 删除分析规则

硬删除分析规则及其全部版本。历史 `analysis_result` 不级联清理；旧结果仍可读，但 `rule_name` 可能为 `null`。

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `rule_id` | path string | 是 | 规则 ID |

请求示例：

```bash
curl -X DELETE "http://localhost:5019/analysis/rules/profit_positive" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{"code": 200, "message": "规则配置已删除", "data": null}
```

错误：`404` 表示规则配置不存在。

输出只有通用信封，成功 `data=null`，没有删除数量。历史结果不删除。

删除输出参数表：

| 字段 | 类型 | 说明 |
|---|---|---|
| `code/message` | integer/string | 通用成功信封 |
| `data` | null | 删除无附加负载 |

### 5.4 `GET /analysis/rules/{rule_id}/check` 检查规则 ID 是否存在

保存前查重接口。查的是全局 `rule_id`。

请求示例：

```bash
curl "http://localhost:5019/analysis/rules/profit_positive/check" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{"code": 200, "message": "success", "data": {"exists": true}}
```

输入：路径 `rule_id:string` 必填，无查询参数和请求体。输出 `data.exists:boolean` 恒存在；不存在返回 false，HTTP 200，不是 404。

输入输出参数表：

| 参数 | 位置 | 类型 | 必填/说明 |
|---|---|---|---|
| `rule_id` | path | string | 必填，查询全局规则 ID |
| `exists` | response data | boolean | 恒存在；不存在返回 false |

### 5.5 `POST /analysis/test` 逻辑分析同步调试

用已保存规则或临时规则配置执行同步分析调试。默认使用文件已落库的 extraction_result；re_extract=true 则临时重新提取依赖及前置字段，临时提取与分析结果均不落库。不接受 mode=async；需要实时过程使用 5.7。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/analysis/test` |
| Content-Type | `application/json` |
| 响应 | `ResponseWrapper<AnalysisTestResponse>` |
| 副作用 | 无；可能调用 LLM / web_search |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | string | 是 | 无 | 目标文件 ID，依赖字段值来自该文件的 `extraction_result` |
| `model_config` | object | 否 | `null` | 本次调试的请求级模型覆盖；按字段覆盖六个模型分组，未传字段沿用服务器设置，并发仍由服务器控制 |
| `rule_id` | string/null | 条件 | `null` | 已保存且属于文件类型的规则；同传 config 时优先使用 rule_id |
| `version` | integer/null | 否 | `null` | 已保存规则的严格正整数版本，不传取最新；临时 config 不能同时传顶层 version |
| `config` | object/null | 条件 | `null` | 无 rule_id 时使用的临时运行配置，必须含 rule_type、expression，建议显式声明 depend_fields |
| `re_extract` | boolean | 否 | `false` | 临时重提取规则依赖字段，不写提取/分析结果或文件状态 |
| `params` | object | 否 | `{}` | 按类型定义校验并补默认值；调试不自动继承上传时 input_params |

请求示例：

```bash
curl -X POST http://localhost:5019/analysis/test -H 'Authorization: Bearer <API_KEY>' \
  -H "Content-Type: application/json" \
  -d '{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","rule_id":"profit_positive"}'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "version": 1,
    "input_values": {"net_profit": "5000000"},
    "expression_resolved": "净利润为 5000000，请判断公司是否盈利，只返回 true 或 false 并说明理由。",
    "result_value": "true",
    "reason": "净利润大于 0，因此公司盈利。"
  }
}
```

错误：

| 状态 | 条件 |
|---|---|
| `400` | 既未传 `rule_id` 也未传 `config` |
| `404` | 文件、规则、版本不存在，或规则不属于文件类型 |
| `400` | 临时 config 指定顶层 version；params 未知或缺必填等业务校验 |
| `422` | schema/model_config/extra_params 非法；执行时服务产生 error（依赖值、计算、模型等） |
| `500` | 未转成服务 error 的异常，例如临时 config 缺少必要运行属性 |

同步调试 data 输出表：

| 字段 | 类型 | 说明 |
|---|---|---|
| `version` | integer | 实际规则版本；临时配置默认 1 |
| `input_values` | object<string,string> | depend_fields 对应输入，缺失值为空字符串 |
| `expression_resolved` | string | 替换 param/field_result 的表达式，取联网结果注入前的事件值 |
| `result_value` | string | judge 通常 true/false 字符串；calc 数值字符串；custom 文本或 JSON 序列化字符串 |
| `reason` | string | 判断依据或计算公式 |

临时配置示例：

```bash
curl -X POST 'http://localhost:5019/analysis/test' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json'   -d '{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","config":{"rule_type":"calc","expression":"<field_result>net_profit</field_result> / 10000","depend_fields":["net_profit"]},"re_extract":false,"params":{}}'
```

假设文件提取净利润为 5000000：

```json
{"code":200,"message":"success","data":{"version":1,"input_values":{"net_profit":"5000000"},"expression_resolved":"5000000 / 10000","result_value":"500","reason":"计算公式: 5000000 / 10000 = 500"}}
```

临时 config 不要求 rule_id/rule_name，但必须提供运行需要的 rule_type/expression；支持 depend_fields/system_prompt/web_search/is_formatted/output_schema/extra_params。它是裸对象，不经过 AnalysisRuleCreate 全量校验，缺必要属性可能 500。rule_id 与 config 同传时前者优先，不是模型强制互斥。

### 5.6 `POST /analysis/run` 独立逻辑分析执行

不依赖文件处理管线，直接对外部传入字段值或某文件已落库提取结果执行规则（默认仅启用规则，显式点名可执行禁用规则）。支持批量 `items`、`sync` / `async` / `stream` 三种模式。

#### `items` 与 `results` 为什么都是列表

该接口同时支持“批量提交多个业务对象”和“每个业务对象执行多条规则”，所以返回结构分两层：

| 层级 | 含义 | 对应关系 |
|---|---|---|
| 请求 `items[]` | 待分析的业务对象列表；每个元素是一组字段值或一个文件 | 一个 item 可代表一份合同、一张订单、一份报表等 |
| 响应 `data.items[]` | 每个业务对象的执行汇总 | `data.items[i]` 对应请求 `items[i]`，顺序不因并发而改变 |
| 响应 `data.items[i].results[]` | 第 `i` 个业务对象实际执行的逐规则结果 | 每个元素对应一条规则，不是另一个业务对象 |

```text
请求 items[0]（业务对象 doc-001）
  -> 响应 data.items[0]（doc-001 的执行汇总）
       -> results[0]（doc-001 的第 1 条规则结果）
       -> results[1]（doc-001 的第 2 条规则结果）

请求 items[1]（业务对象 doc-002）
  -> 响应 data.items[1]（doc-002 的执行汇总）
       -> results[0]（doc-002 的第 1 条规则结果）
       -> results[1]（doc-002 的第 2 条规则结果）
```

即使只提交一个业务对象，请求也必须写成 `items: [{...}]`；即使某个对象只执行一条规则，结果也仍是 `results: [{...}]`。没有规则实际执行时，`results` 为 `[]`。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/analysis/run` |
| Content-Type | `application/json` |
| 响应 | `sync/async` 返回 `ResponseWrapper`；`stream` 返回 SSE |
| 副作用 | `persist=true` 且 `source=file` 时写入 `analysis_result`；不修改 `files.progress` |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `mode` | string | 是 | 无 | `sync` / `async` / `stream` |
| `model_config` | object | 否 | `null` | 同一批次所有 items 共用的请求级模型覆盖；字段与约束见 1.7 |
| `source` | string | 否 | `values` | `values` 使用请求字段值；`file` 从文件 `extraction_result` 读取 |
| `persist` | boolean | 否 | `false` | 是否写入 `analysis_result`；仅 `source=file` 可用 |
| `callback_url` | HTTP(S) URL/null | 否 | `null` | 仅 async 使用，sync/stream 忽略，但均须通过 URL 类型校验 |
| `callback_mode` | string | 否 | `full` | full/simple，仅控制 async 回调；simple 跳过 rule_done，仍有开始和 task_done/task_failed；stream 忽略 |
| `rule_versions` | object | 否 | `{}` | {rule_id:严格正整数版本}，未列出用最新；ID 必须属于本批实际类型且版本存在，否则执行前 HTTP 400；版本选择不替代 rule_ids 筛选 |
| `items` | object[] | 是 | 无 | 待分析的业务对象列表，至少 1 个；一个元素代表一个业务对象，响应按请求顺序逐项对应 |

`items[]` 参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `type_id` | string/null | 条件 | `null` | `^[a-zA-Z0-9_-]+$`，最长 64；`source=values` 必填；`source=file` 可省略，省略时取 `files.type_id` |
| `biz_id` | string | 是 | 无 | 原始长度 1–200 字符，随后去首尾空白且不可全空；回传清理后的值，允许重复，建议唯一 |
| `field_values` | object<string,string> | 否 | `{}` | values 模式可省略为空；值必须字符串。file 模式省略或空对象均可，非空对象被拒绝 |
| `rule_ids` | string[]/null | 否 | `null` | 不传/null 跑全部启用规则；空数组不跑；非空只跑指定规则 |
| `file_id` | string/null | 条件 | `null` | 1–64 字符；source=file 必填，source=values 不得传非空值 |
| `params` | object | 否 | `{}` | item 专属类型参数，值必须是标量（含 null）；对象/数组使整批 422。未知参数/缺必填为 item.error；file 模式先继承上传 input_params 再逐键覆盖 |

`rule_ids` 语义：

| 取值 | 执行范围 | 缺依赖处理 |
|---|---|---|
| 不传 / `null` | 该类型全部启用规则 | `depend_fields` 的每个键须被 field_values 覆盖；缺键静默跳过。键齐但值为空仍会选中，再由执行校验产生失败结果 |
| `[]` | 不执行任何规则 | 返回空 `results` |
| `['a','b']` | 只跑指定规则，无视 `enabled` 开关 | 缺依赖会产出 `success=false` 结果；该类型下不存在的 ID 进入 `unknown_rule_ids` |

`source=values` 同步批量请求示例（2 个业务对象，每个对象点名 2 条规则）：

```json
{
  "mode": "sync",
  "source": "values",
  "items": [
    {
      "type_id": "financial_report",
      "biz_id": "doc-001",
      "field_values": {"net_profit": "5000000", "revenue": "150000000"},
      "rule_ids": ["profit_positive", "profit_margin"]
    },
    {
      "type_id": "financial_report",
      "biz_id": "doc-002",
      "field_values": {"net_profit": "-100000", "revenue": "8000000"},
      "rule_ids": ["profit_positive", "profit_margin"]
    }
  ]
}
```

`source=file` 持久化请求示例：

```json
{
  "mode": "sync",
  "source": "file",
  "persist": true,
  "items": [
    {"biz_id": "doc-001", "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340", "rule_ids": ["profit_margin"]}
  ]
}
```

同步响应的外层字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `total_items` | integer | 本批业务对象总数，等于请求 `items` 长度和响应 `items` 长度 |
| `items` | object[] | 逐业务对象执行汇总；响应 `items[i]` 对应请求 `items[i]` |

响应 `items[]`（单个业务对象汇总）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `item_index` | integer | 对应请求 `items[]` 的零基下标 |
| `biz_id` | string | 回传去首尾空白后的业务 ID，用于关联输入和结果 |
| `type_id` | string | 实际使用的文档类型 ID；文件不存在且请求未传 type_id 的 item 错误中为 `""` |
| `total` | integer | 当前对象实际执行的规则数，等于 `results` 长度 |
| `succeeded` | integer | `results[]` 中 `success=true` 的数量 |
| `failed` | integer | `results[]` 中 `success=false` 的数量；`succeeded + failed = total` |
| `results` | object[] | 当前对象的逐规则结果；一条规则也仍是数组，无规则执行时为 `[]` |
| `unknown_rule_ids` | string[] | 点名但在该类型下不存在的规则 ID；不点名时为 `[]`。显式点名的禁用规则仍会执行 |
| `error` | string/null | item 级错误；正常为 `null`，出错时同批其它 item 仍继续 |

响应 `items[].results[]`（单条规则结果）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `rule_id` / `rule_name` | string | 本条结果对应的规则 ID / 名称 |
| `version` | integer | 实际规则版本，未指定取最新 |
| `rule_type` | string | `judge` / `calc` / `custom` |
| `result` | string | 规则执行结果；执行失败时通常为空字符串 |
| `reason` | string | 规则理由或执行失败原因 |
| `input_values` | object | 本条规则实际使用的依赖字段值 `{field_id: value}` |
| `source_refs` | object/null | values 模式可有 _params/_web_search；file 模式还合并依赖字段提取溯源，键为 field_id |
| `success` | boolean | 本条规则是否执行成功，不等同于 judge 规则的 true/false 业务结论 |
| `index` | integer | 本条规则在当前对象中的执行序号，从 1 开始 |
| `total` | integer | 当前对象实际执行的规则总数，与外层 item 的 `total` 相同 |

同步批量响应示例：

```json
{
  "code": 200,
  "message": "逻辑分析完成",
  "data": {
    "total_items": 2,
    "items": [
      {
        "item_index": 0,
        "biz_id": "doc-001",
        "type_id": "financial_report",
        "total": 2,
        "succeeded": 2,
        "failed": 0,
        "results": [
          {
            "rule_id": "profit_positive",
            "version": 1,
            "rule_name": "是否盈利",
            "rule_type": "judge",
            "result": "true",
            "reason": "净利润大于 0。",
            "input_values": {"net_profit": "5000000"},
            "source_refs": null,
            "success": true,
            "index": 1,
            "total": 2
          },
          {
            "rule_id": "profit_margin",
            "version": 1,
            "rule_name": "净利率",
            "rule_type": "calc",
            "result": "3.33",
            "reason": "计算公式: 5000000 / 150000000 * 100 = 3.33",
            "input_values": {"net_profit": "5000000", "revenue": "150000000"},
            "source_refs": null,
            "success": true,
            "index": 2,
            "total": 2
          }
        ],
        "unknown_rule_ids": [],
        "error": null
      },
      {
        "item_index": 1,
        "biz_id": "doc-002",
        "type_id": "financial_report",
        "total": 2,
        "succeeded": 2,
        "failed": 0,
        "results": [
          {
            "rule_id": "profit_positive",
            "version": 1,
            "rule_name": "是否盈利",
            "rule_type": "judge",
            "result": "false",
            "reason": "净利润小于 0。",
            "input_values": {"net_profit": "-100000"},
            "source_refs": null,
            "success": true,
            "index": 1,
            "total": 2
          },
          {
            "rule_id": "profit_margin",
            "version": 1,
            "rule_name": "净利率",
            "rule_type": "calc",
            "result": "-1.25",
            "reason": "计算公式: -100000 / 8000000 * 100 = -1.25",
            "input_values": {"net_profit": "-100000", "revenue": "8000000"},
            "source_refs": null,
            "success": true,
            "index": 2,
            "total": 2
          }
        ],
        "unknown_rule_ids": [],
        "error": null
      }
    ]
  }
}
```

三种执行模式取得最终结果的位置不同，但最终结构都是上面的 `AnalysisRunResponse{total_items, items[]}`：

| `mode` | 最终结果位置 |
|---|---|
| `sync` | HTTP 响应 `data` |
| `async` | 查询 `GET /analysis/tasks/{task_id}` 的 `data.result`；提供回调时也在 `event=task_done` 的 `data` |
| `stream` | SSE `task_done` 事件负载的 `data` |

异步请求示例：

```bash
curl -X POST http://localhost:5019/analysis/run -H 'Authorization: Bearer <API_KEY>' \
  -H "Content-Type: application/json" \
  -d '{"mode":"async","callback_url":"http://127.0.0.1:9000/callback","items":[{"type_id":"financial_report","biz_id":"doc-001","field_values":{"net_profit":"5000000"}}]}'
```

异步响应示例：

```json
{"code": 200, "message": "分析任务已提交（异步）", "data": {"task_id": "b8d67f3b0d3f4c3d9f6b1c2a4e5f6789"}}
```

错误与边界：

| 状态 | 条件 | 说明 |
|---|---|---|
| `422` | `source=file` 缺 `file_id`；`source=values` 传了 `file_id`；`persist=true` 但 `source!=file` 等（省略 `callback_url` 合法） | 请求体校验失败 |
| HTTP `200` + item `error` | `source=file` 时文件不存在、文件类型不一致、无提取结果 | 单个 item 失败不影响批次其它 item |
| HTTP `500` | 批量执行外层异常 | sync 模式抛出 |

独立分析异步任务另提供 `GET /analysis/tasks/{task_id}`：响应 `data` 包含 `task_id`、`status`、`result`、`error`、`created_at`、`updated_at`；状态为 `queued/analyzing/complete/analysis_failed`，不存在返回 404。所有 async 任务均保存状态及完整结果，与 `callback_url` 和 `persist` 无关。已完成结果在服务重启后保留，中断任务会标记为失败；任务记录暂不自动过期。`sync/stream` 和功能上线前的任务编号不可查询。完整字段及查询例见 5.8。

sync 单对象的完整调用（假设已保存 5.2 中 profit_margin V1，精度 2）：

```bash
curl -X POST 'http://localhost:5019/analysis/run' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json'   -d '{"mode":"sync","items":[{"type_id":"financial_report","biz_id":"doc-001","field_values":{"net_profit":"5000000","revenue":"150000000"},"rule_ids":["profit_margin"]}]}'
```

```json
{"code":200,"message":"逻辑分析完成","data":{"total_items":1,"items":[{"item_index":0,"biz_id":"doc-001","type_id":"financial_report","total":1,"succeeded":1,"failed":0,"results":[{"rule_id":"profit_margin","version":1,"rule_name":"净利率","rule_type":"calc","result":"3.33","reason":"计算公式: 5000000 / 150000000 * 100 = 3.33","input_values":{"net_profit":"5000000","revenue":"150000000"},"source_refs":null,"success":true,"index":1,"total":1}],"unknown_rule_ids":[],"error":null}]}}
```

stream 单对象请求（mode 位于 JSON 请求体）：

```bash
curl -N -X POST 'http://localhost:5019/analysis/run' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json'   -d '{"mode":"stream","items":[{"type_id":"financial_report","biz_id":"doc-001","field_values":{"net_profit":"5000000","revenue":"150000000"},"rule_ids":["profit_margin"]}]}'
```

```text
event: analyzing
data: {"task_id":"b8d67f3b0d3f4c3d9f6b1c2a4e5f6789","status":"analyzing"}

event: rule_done
data: {"task_id":"b8d67f3b0d3f4c3d9f6b1c2a4e5f6789","status":"analyzing","event":"rule_done","data":{"rule_id":"profit_margin","version":1,"rule_name":"净利率","rule_type":"calc","result":"3.33","reason":"计算公式: 5000000 / 150000000 * 100 = 3.33","input_values":{"net_profit":"5000000","revenue":"150000000"},"source_refs":null,"success":true,"index":1,"total":1,"item_index":0,"biz_id":"doc-001"}}

event: task_done
data: {"task_id":"b8d67f3b0d3f4c3d9f6b1c2a4e5f6789","status":"complete","event":"task_done","data":{"total_items":1,"items":[{"item_index":0,"biz_id":"doc-001","type_id":"financial_report","total":1,"succeeded":1,"failed":0,"results":[{"rule_id":"profit_margin","version":1,"rule_name":"净利率","rule_type":"calc","result":"3.33","reason":"计算公式: 5000000 / 150000000 * 100 = 3.33","input_values":{"net_profit":"5000000","revenue":"150000000"},"source_refs":null,"success":true,"index":1,"total":1}],"unknown_rule_ids":[],"error":null}]}}
```

| 模式/事件 | 输出字段 | 说明 |
|---|---|---|
| async 受理 | `code:200,message:string,data.task_id:string` | 不返回最终 items，用 task_id 查询 5.8 |
| SSE/回调开始 | `task_id:string,status:analyzing` | 没有 event/data 键 |
| SSE/回调 rule_done | `task_id,status,event:rule_done,data:object` | data 为逐规则输出表另加 item_index（零基）、biz_id；没有 type_id |
| SSE/回调 task_done | `task_id,status:complete,event:task_done,data:object` | data 是完整批次结果，结构同同步 data |
| SSE/回调 task_failed | `task_id,status:analysis_failed,event:task_failed,data.error:string` | 任务级异常，区别于 success=false 的单规则失败 |

失败流示例：

```text
event: task_failed
data: {"task_id":"b8d67f3b0d3f4c3d9f6b1c2a4e5f6789","status":"analysis_failed","event":"task_failed","data":{"error":"RuntimeError: 规则加载失败"}}
```

item 与 item 内规则均可并发；按 priority/rule_id 分配从 1 起的 index，rule_done 按完成顺序到达，最终 results 按 index 排序，items 保持请求顺序。规则异常变 success=false，不中断其它规则；item.error 和 unknown_rule_ids 不计入 failed，不能仅凭 failed=0 判断批次全部成功。

persist=true upsert 实际执行的规则（包含失败规则的空结果），未执行规则的旧结果保留；不改变 files.progress/阶段时间。stream 断开连接会取消 worker；需要断线后查询结果应使用 async。sync/stream 也创建调用日志，但仅 async 创建任务表记录。

### 5.7 `POST /analysis/test/stream` 逻辑分析流式调试

入参与 `/analysis/test` 相同，SSE 分步返回依赖字段值、表达式解析、网络搜索、提示词、模型响应和结果。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/analysis/test/stream` |
| Content-Type | `application/json` |
| 响应 | `text/event-stream` |
| 副作用 | 无 |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `model_config` | object | 否 | `null` | 本次流式调试的请求级模型覆盖；支持六个模型分组，字段和约束见 [1.7 请求级模型配置](#1-7-请求级模型配置-modelconfig)，未传字段沿用设置，并发仍由服务器控制 |
| `file_id` | string | 是 | 无 | 目标文件 ID；依赖字段值来自该文件的 `extraction_result` |
| `rule_id` | string/null | 条件 | `null` | 已保存且属于文件类型的规则；同传 config 时优先使用 rule_id |
| `version` | integer/null | 否 | `null` | 已保存规则的严格正整数版本，不传取最新；临时 config 不能同时传顶层 version |
| `config` | object/null | 条件 | `null` | 临时运行配置，校验边界同 5.5；不是保存接口的全量 schema 校验 |
| `re_extract` | boolean | 否 | `false` | 是否按规则依赖字段重新执行字段提取 |
| `params` | object | 否 | `{}` | 文档类型参数；按字段配置校验并补默认值 |

请求示例：

```bash
curl -N -X POST http://localhost:5019/analysis/test/stream -H 'Authorization: Bearer <API_KEY>' \
  -H "Content-Type: application/json" \
  -d '{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","rule_id":"profit_positive"}'
```

事件 data 均为对象，路由对每条事件补 `version`（实际分析规则版本）。它不同于 analysis/run：没有 task_id/status/event 外层信封。

| 事件 | 条件 | data 字段（统一 version 之外） |
|---|---|---|
| `extraction_started` | re_extract=true | `total:integer` |
| `extraction_field` | re_extract=true，每字段完成 | 临时提取项，见下说明 |
| `extraction_done` | re_extract=true | `total/succeeded/failed:integer` |
| `input_values` | 取得依赖值 | `input_values:{field_id:string},depend_fields:string[]` |
| `resolved_expression` | 解析表达式 | `original_expression:string,resolved_expression:string` |
| `web_search` | judge/custom 启用搜索 | `query:string,results:object[],error?:string` |
| `prompt` | judge/custom | `system_prompt:string,user_prompt:string` |
| `llm_reasoning_delta` | 模型提供推理片段 | `content:string` |
| `llm_delta` | 模型正文增量 | `content:string`，按到达顺序拼接 |
| `llm_response` | 模型正文完成 | `raw_response:string` |
| `result` | 成功 | `result_value:string,reason:string` |
| `done` | 成功结束 | 无其它键，实际如 {"version":1} |
| `error` | 运行失败 | `message:string`，随后结束，不保证有 done |

extraction_field 包含 field_id、field_name、value、reason、pages、source_pages、source_refs、success、index、total、is_direct_dependency（boolean，是否规则直接依赖，而非自动补齐的前置字段）。该事件的 version 也被路由设为分析规则版本，不能据它推断字段配置版本。

`web_search.results[]` 的每项固定含 `name/url/siteName/datePublished/summary` 五个 string 键；缺信息用空串，summary 兜底远端 snippet。事件和 `_web_search` 溯源保留结构化列表；注入 prompt 的文本才应用字符数和 token 上限。搜索异常时 `results=[]` 且有 `error:string`，仍继续调用模型。`resolved_expression.original_expression` 已经过本次 params 替换，并非保存配置的原始字面量。

calc 流示例（对应 profit_margin V1，精度 2）：

```text
event: input_values
data: {"input_values":{"net_profit":"5000000","revenue":"150000000"},"depend_fields":["net_profit","revenue"],"version":1}

event: resolved_expression
data: {"original_expression":"<field_result>net_profit</field_result> / <field_result>revenue</field_result> * 100","resolved_expression":"5000000 / 150000000 * 100","version":1}

event: result
data: {"result_value":"3.33","reason":"计算公式: 5000000 / 150000000 * 100 = 3.33","version":1}

event: done
data: {"version":1}
```

judge/custom 常见顺序为 input_values → resolved_expression → [web_search] → prompt → [llm_reasoning_delta/llm_delta 多次] → llm_response → result → done。calc 不产生 prompt/llm_*。建流前文件/版本/参数错误仍走 HTTP 400/404/422；建流后服务处理的失败走 HTTP 200 SSE error。

### 5.8 `GET /analysis/tasks/{task_id}` 查询独立分析任务

只查询 analysis/run 的 async 任务，无请求体。任务先提交 queued 再响应；状态提交后才发送对应回调。MySQL 中的任务无自动过期 TTL，已完成结果重启后保留；重启将 queued/analyzing 标记 analysis_failed。sync/stream 的事件任务号没有任务表记录，查询返回 404。

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `task_id` | path | string | 是 | async 受理返回的 32 位十六进制编号；路径不额外校验格式 |

| data 字段 | 类型 | 说明 |
|---|---|---|
| `task_id` | string | 任务号 |
| `status` | string | queued/analyzing/complete/analysis_failed |
| `result` | object/null | complete 时为 5.6 完整 {total_items,items[]}；其它状态 null |
| `error` | string/null | 任务级异常/重启中断；单规则失败在 result 内 |
| `created_at/updated_at` | datetime string | 创建/最后变更时间 |

```bash
curl 'http://localhost:5019/analysis/tasks/b8d67f3b0d3f4c3d9f6b1c2a4e5f6789' -H 'Authorization: Bearer <API_KEY>'
```

进行中：

```json
{"code":200,"message":"success","data":{"task_id":"b8d67f3b0d3f4c3d9f6b1c2a4e5f6789","status":"analyzing","result":null,"error":null,"created_at":"2026-11-25T10:30:00","updated_at":"2026-11-25T10:30:01"}}
```

完成示例（该对象没有匹配规则；有单规则失败时任务也可 complete）：

```json
{"code":200,"message":"success","data":{"task_id":"b8d67f3b0d3f4c3d9f6b1c2a4e5f6789","status":"complete","result":{"total_items":1,"items":[{"item_index":0,"biz_id":"doc-001","type_id":"financial_report","total":0,"succeeded":0,"failed":0,"results":[],"unknown_rule_ids":[],"error":null}]},"error":null,"created_at":"2026-11-25T10:30:00","updated_at":"2026-11-25T10:30:08"}}
```

任务级失败示例：

```json
{"code":200,"message":"success","data":{"task_id":"b8d67f3b0d3f4c3d9f6b1c2a4e5f6789","status":"analysis_failed","result":null,"error":"RuntimeError: 规则加载失败","created_at":"2026-11-25T10:30:00","updated_at":"2026-11-25T10:30:08"}}
```

未知任务 HTTP 404：{"detail":"独立分析任务不存在"}。

### 5.9 `GET /analysis/rules/{rule_id}/versions` 查询规则版本列表

路径 rule_id:string 必填，无查询参数和请求体。规则不存在返回 HTTP 404。按 version 倒序返回；无版本子表行的历史数据回退当前版本。

| data 字段 | 类型 | 说明 |
|---|---|---|
| `rule_id` | string | 规则 ID |
| `latest_version` | integer | 最新版本，至少 1 |
| `versions` | object[] | 倒序版本列表 |
| `versions[].version` | integer | 快照版本 |
| `versions[].name` | string/null | 该版本名称；未命名时为 null |
| `versions[].config` | object | 完整规则配置，字段见 5.2；可能含旧配置值 |
| `versions[].created_at/updated_at` | datetime string/null | 版本创建/最后修改时间 |

```bash
curl 'http://localhost:5019/analysis/rules/profit_margin/versions' -H 'Authorization: Bearer <API_KEY>'
```

版本列表完整响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "rule_id": "profit_margin",
    "latest_version": 1,
    "versions": [
      {
        "version": 1,
        "name": "财报基础版",
        "config": {
          "rule_id": "profit_margin",
          "type_id": "financial_report",
          "rule_name": "净利率",
          "rule_type": "calc",
          "expression": "<field_result>net_profit</field_result> / <field_result>revenue</field_result> * 100",
          "system_prompt": null,
          "depend_fields": [
            "net_profit",
            "revenue"
          ],
          "extra_params": null,
          "web_search": null,
          "is_formatted": 0,
          "output_schema": null,
          "enabled": 1,
          "priority": 1
        },
        "created_at": "2026-11-25T10:00:00",
        "updated_at": "2026-11-25T10:00:00"
      }
    ]
  }
}
```

### 5.10 `GET /analysis/rules/{rule_id}/versions/{version}` 查询规则版本详情

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `rule_id` | path | string | 是 | 规则 ID |
| `version` | path | integer | 是 | 版本号；仅整数路径校验，非整数 422，0/负数若不存在则 404 |

| data 字段 | 类型 | 说明 |
|---|---|---|
| `rule_id` | string | 规则 ID |
| `version` | integer | 所查版本 |
| `name` | string/null | 该版本名称；未命名时为 null |
| `config` | object | 完整规则配置快照，字段同 5.2 |

```bash
curl 'http://localhost:5019/analysis/rules/profit_margin/versions/1' -H 'Authorization: Bearer <API_KEY>'
```

版本详情完整响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "rule_id": "profit_margin",
    "version": 1,
    "name": "财报基础版",
    "config": {
      "rule_id": "profit_margin",
      "type_id": "financial_report",
      "rule_name": "净利率",
      "rule_type": "calc",
      "expression": "<field_result>net_profit</field_result> / <field_result>revenue</field_result> * 100",
      "system_prompt": null,
      "depend_fields": [
        "net_profit",
        "revenue"
      ],
      "extra_params": null,
      "web_search": null,
      "is_formatted": 0,
      "output_schema": null,
      "enabled": 1,
      "priority": 1
    }
  }
}
```

规则或该版本不存在返回 HTTP 404；两个版本查询接口均无副作用。config 通常保存 5.2 中除 version 外的完整配置；旧数据回退生成的 config 可能额外带 version。版本号以外层 version 为准。

### 5.11 `PATCH /analysis/rules/{rule_id}/versions/{version}/name` 修改规则版本名称

只修改版本名称，不改动该版本配置。名称通过 JSON 请求体中的 `name` 传入，最长 200 字符；首尾空白会被去除。

```bash
curl -X PATCH 'http://localhost:5019/analysis/rules/profit_margin/versions/1/name' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"name":"财报基础版"}'
```

成功响应：`data` 包含 `rule_id`、`version`、`name`。规则或版本不存在返回 HTTP 404；名称超长或请求体不合法返回 HTTP 422。

```json
{"code":200,"message":"success","data":{"rule_id":"profit_margin","version":1,"name":"财报基础版"}}
```

### 5.12 `PUT /analysis/rules/{rule_id}/default-version` 设置规则固定默认版本

固定该规则在未显式指定 `rule_versions` 时默认执行的版本号；传 `version: null` 则取消固定，恢复为自动跟随最新版本 `latest_version`。

| 参数 | 位置 | 类型 | 必填 | 约束 | 说明 |
|---|---|---|:--:|---|---|
| `rule_id` | path | string | 是 | — | 全局规则 ID |
| `version` | body | integer/null | 是 | `null` 或 ≥1 整数 | 指定固定默认版本；传 `null` 恢复跟随最新版 |

```bash
curl -X PUT 'http://localhost:5019/analysis/rules/profit_margin/default-version' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"version":1}'
```

```json
{"code":200,"message":"success","data":{"rule_id":"profit_margin","default_version":1}}
```

| `data` 字段 | 类型 | 说明 |
|---|---|---|
| `rule_id` | string | 规则 ID |
| `default_version` | integer/null | 更新后的默认版本号；`null` 表示跟随最新版本 |

错误状态码：规则或指定版本不存在返回 HTTP 404；请求体格式或版本号不合法返回 HTTP 422。

### 5.13 `DELETE /analysis/rules/{rule_id}/versions/{version}` 删除规则历史版本

删除规则的单个历史版本快照。**禁止删除当前最新版本（`latest_version`）或已固定的默认版本（`default_version`）**；已写入的 `analysis_result` 业务结果不会级联删除。

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `rule_id` | path | string | 是 | 全局规则 ID |
| `version` | path | integer | 是 | 要删除的历史版本号 |

```bash
curl -X DELETE 'http://localhost:5019/analysis/rules/profit_margin/versions/1' \
  -H 'Authorization: Bearer <API_KEY>'
```

```json
{"code":200,"message":"规则 profit_margin 版本 V1 已删除","data":null}
```

错误状态码：试图删除最新版本或固定默认版本返回 HTTP 409；规则或指定版本不存在返回 HTTP 404；非整数版本号返回 HTTP 422。

## 6. 文档类型接口 `/doctype`

文档类型用于隔离不同格式文件的字段配置和分析规则。每个文件绑定一个 `type_id`；管线读取该类型下启用配置；独立分析显式点名 rule_ids 时可执行禁用规则。配置不共享，复制和导入都会产生独立副本。

当前源码仍包含项目归类相关接口（`/doctype/projects`、`/doctype/batch_assign_project`），本文档按源码当前状态记录。

### 6.1 `GET /doctype/list` 查询文档类型列表

列出类型并附带文件数、字段数、规则数。支持搜索、模板/副本范围、项目过滤和分页。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/doctype/list` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<object[] | {items,total}>` |
| 副作用 | 无 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `q` | string | 否 | `null` | 模糊搜索 `type_id` / `type_name` |
| `scope` | string | 否 | `all` | `all` 全部；`template` 模板含默认类型；`copy` 非模板且非默认 |
| `project_id` | string | 否 | `null` | 指定项目；`__ungrouped__` 表示未分组 |
| `page` | integer | 否 | `null` | ≥1；与 page_size 同传才分页，单传仍校验范围但不分页 |
| `page_size` | integer | 否 | `null` | 1-500；与 `page` 同传才分页 |
| `sort` | string | 否 | `created_at` | `created_at` 降序或 `type_name` 升序；默认类型恒置顶 |

请求示例：

```bash
curl "http://localhost:5019/doctype/list?q=财务&scope=all&page=1&page_size=20&sort=created_at" -H 'Authorization: Bearer <API_KEY>'
```

分页响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "items": [
      {
        "type_id": "financial_report",
        "type_name": "财务报告",
        "description": "上市公司年报",
        "max_parse_pages": null,
        "enable_embedding": 1,
        "is_default": 0,
        "enabled": 1,
        "is_template": 1,
        "parent_type_id": null,
        "project_id": "finance_project",
        "project_name": "财务项目",
        "created_at": "2026-08-07T09:00:00",
        "updated_at": "2026-08-07T09:00:00",
        "file_count": 12,
        "field_count": 8,
        "rule_count": 3
      }
    ],
    "total": 1
  }
}
```

非分页响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "type_id": "default",
      "type_name": "默认类型",
      "description": null,
      "max_parse_pages": null,
      "enable_embedding": 1,
      "is_default": 1,
      "enabled": 1,
      "is_template": 0,
      "parent_type_id": null,
      "project_id": null,
      "project_name": null,
      "created_at": "2026-11-25T09:00:00",
      "updated_at": "2026-11-25T09:00:00",
      "file_count": 0,
      "field_count": 0,
      "rule_count": 0
    }
  ]
}
```

输出字段（分页时在 data.items[]，非分页时直接在 data[]）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `type_id/type_name` | string | 类型标识和名称 |
| `description` | string/null | 描述 |
| `max_parse_pages` | integer/null | MinerU 解析页数上限 |
| `enable_embedding` | integer | embedding 开关 0/1 |
| `is_default/enabled/is_template` | integer | 默认类型、启用、模板标记 |
| `parent_type_id` | string/null | copy_from 最近一次记录的来源类型 |
| `project_id/project_name` | string/null | 归属项目及其名称 |
| `created_at/updated_at` | datetime string/null | 创建/更新时间 |
| `file_count/field_count/rule_count` | integer | 此类型关联文件、当前字段配置、当前规则配置数量，不是版本数量 |

分页 data 还包含 `total:integer`，为过滤后全部类型数；没有 page/page_size/total_pages 回显。q 是 SQL LIKE 模糊匹配，%/_ 在实现中没有额外转义；空 q/project_id 不过滤，未知项目或无命中返回空列表。sort/scope 非枚举值、分页越界 HTTP 422。列表不按 enabled 过滤。

### 6.2 `POST /doctype` 新增/更新文档类型

按 `type_id` upsert。新建类型时可设置 `project_id`；更新已存在类型时忽略 `project_id`，项目归属由批量归类接口维护。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/doctype` |
| Content-Type | `application/json` |
| 响应 | `ResponseWrapper<{type_id}>` |
| 副作用 | 新增或更新 `doc_type` |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `type_id` | string | 是 | 无 | 类型 ID，`^[a-zA-Z0-9_-]+$`，最长 64 |
| `type_name` | string | 是 | 无 | 类型显示名，最长 200 |
| `description` | string/null | 否 | `null` | 描述 |
| `max_parse_pages` | integer/null | 否 | `null` | 解析页数上限，非空时 ≥1；null 表示不限 |
| `enable_embedding` | integer | 否 | `1` | 是否执行 embedding 阶段，1/0 |
| `enabled` | integer | 否 | `1` | 类型是否启用 |
| `project_id` | string/null | 否 | `null` | 仅新建时生效；`null` 表示未分组 |

请求示例：

```bash
curl -X POST http://localhost:5019/doctype -H 'Authorization: Bearer <API_KEY>' \
  -H "Content-Type: application/json" \
  -d '{"type_id":"financial_report","type_name":"财务报告","description":"上市公司年报","enable_embedding":1}'
```

响应示例：

```json
{"code": 200, "message": "类型已创建", "data": {"type_id": "financial_report"}}
```

错误：`422` 表示 `type_id`、`type_name`、`max_parse_pages` 等字段校验失败。

data 输出只有 `type_id:string`。新建返回“类型已创建”，更新返回“类型已更新”。enabled 是普通整数；enable_embedding 约束 0–1。type_name 仅最长 200，无最短长度校验。新建 project_id 直接写入，当前实现未显式验证项目存在；归类已有类型应使用 6.16。省略可选字段会按默认值覆盖，不是局部更新。

输出参数表：

| data 字段 | 类型 | 说明 |
|---|---|---|
| `type_id` | string | 新建或更新的类型 ID |

### 6.3 `PUT /doctype/{type_id}` 更新文档类型，可改 ID

更新类型基础配置。若请求体 `type_id` 与路径 `type_id` 不同，则执行类型改名，并级联更新 `files`、`extraction_field`、`analysis_rule` 的 `type_id`，以及子类型的 parent_type_id；配置版本行的 type_id 与快照内 type_id 同步更新。

| 项 | 说明 |
|---|---|
| 方法 | `PUT` |
| 路径 | `/doctype/{type_id}` |
| Content-Type | `application/json` |
| 响应 | `ResponseWrapper<object>` |
| 副作用 | 更新类型；改名时级联修改文件、字段、规则和子类型血缘 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `type_id` | string | 是 | 原类型 ID |

请求体同 `POST /doctype`，但 `project_id` 更新时忽略。

请求示例：

```json
{
  "type_id": "annual_report",
  "type_name": "年度报告",
  "description": "由 financial_report 改名",
  "max_parse_pages": 80,
  "enable_embedding": 1,
  "enabled": 1
}
```

响应示例：

```json
{
  "code": 200,
  "message": "类型已更新",
  "data": {
    "old_type_id": "financial_report",
    "type_id": "annual_report",
    "renamed": true,
    "updated_files": 12,
    "updated_fields": 8,
    "updated_rules": 3,
    "updated_children": 2
  }
}
```

错误：

| 状态 | 条件 |
|---|---|
| `400` | 原 `type_id` 为空，或尝试改名默认类型 |
| `404` | 类型不存在 |
| `409` | 新 `type_id` 已存在 |

可执行更新请求：

```bash
curl -X PUT 'http://localhost:5019/doctype/financial_report' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' -d '{"type_id":"annual_report","type_name":"年度报告","max_parse_pages":80,"enable_embedding":1,"enabled":1}'
```

| data 字段 | 类型 | 说明 |
|---|---|---|
| `old_type_id/type_id` | string | 原 ID / 新 ID |
| `renamed` | boolean | ID 是否变化 |
| `updated_files/updated_fields/updated_rules/updated_children` | integer | 各项级联更新数量；ID 未变时均 0，不包含版本行数 |

当前改名实现没有迁移 type_param.type_id，也不改已上传文件 input_params/config_snapshot 的内容；存在入参定义时改名后定义仍绑定旧 ID，新类型上传和独立分析的参数校验可能因此失败。它不修改 field_id/rule_id/file_id。

### 6.4 `DELETE /doctype/{type_id}` 删除文档类型

删除单个类型。默认类型不可删；模板类型当前源码也禁止删除，需先 demote。有关联文件、字段或规则时，默认返回 409；`force=true` 时级联删除。

| 参数 | 位置 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|:--:|---|---|
| `type_id` | path | string | 是 | 无 | 目标类型 ID |
| `force` | query | boolean | 否 | `false` | 是否级联删除类型下文件、配置、结果、Milvus 向量和 PDF |

请求示例：

```bash
curl -X DELETE "http://localhost:5019/doctype/annual_report?force=true" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{
  "code": 200,
  "message": "类型已删除",
  "data": {"type_id": "annual_report", "deleted_files": 12, "deleted_fields": 8, "deleted_rules": 3}
}
```

错误：

| 状态 | 条件 |
|---|---|
| `400` | 默认类型不可删除 |
| `404` | 类型不存在 |
| `409` | 模板禁止删除；或有关联数据但未 `force=true` |

| data 字段 | 类型 | 说明 |
|---|---|---|
| `type_id` | string | 已删除类型 |
| `deleted_files/deleted_fields/deleted_rules` | integer | 级联删除的文件/当前字段/当前规则数；没有这些数据时 0 |

force 删除包括字段/规则版本和 TypeParam；只有入参定义的普通类型无须 force 也可删除。Milvus 与物理 PDF 的清理失败只记日志，不使数据库删除回滚。删除不递归删除子类型，也不清空其它类型的 parent_type_id。

### 6.5 `POST /doctype/batch_delete` 批量删除文档类型

对每个 `type_id` 复用单删逻辑，逐条记录成功/失败，最后统一提交。单条失败不会中断其它类型处理。

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `type_ids` | string[] | 是 | 无 | 待删除类型 ID 列表 |
| `force` | boolean | 否 | `false` | 是否级联删除 |

请求示例：

```bash
curl -X POST http://localhost:5019/doctype/batch_delete -H 'Authorization: Bearer <API_KEY>' \
  -H "Content-Type: application/json" \
  -d '{"type_ids":["annual_report","missing_type"],"force":true}'
```

响应示例：

```json
{
  "code": 200,
  "message": "批量删除完成：成功 1/2",
  "data": {
    "results": [
      {"type_id": "annual_report", "ok": true, "deleted_files": 12, "deleted_fields": 8, "deleted_rules": 3},
      {"type_id": "missing_type", "ok": false, "reason": "类型不存在"}
    ],
    "deleted": 1
  }
}
```

输出字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `data.deleted` | integer | 成功项数量 |
| `data.results` | object[] | 按请求顺序返回逐项结果 |
| `results[].type_id/ok` | string/boolean | 请求 ID / 成功标志 |
| `results[].reason` | string，失败时存在 | 默认类型、模板、缺失、有数据未 force 等原因 |
| `results[].deleted_files/deleted_fields/deleted_rules` | integer，成功时存在 | 各删除数量 |

空 type_ids 合法，返回 results=[]/deleted=0。业务拒绝为 HTTP 200 的 ok=false，不意味着捕获全部数据库异常；未处理的执行/提交错误仍可能使整次请求失败。

### 6.6 `POST /doctype/{type_id}/copy_from` 从源类型复制配置

在同一实例内，把源类型的字段和规则复制到目标类型。复制后是独立配置，后续编辑互不影响。字段/规则 ID 会基于源 ID 生成副本 ID，如 `A -> A_0002 -> A_0003`。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/doctype/{type_id}/copy_from` |
| Content-Type | `application/json` |
| 响应 | `ResponseWrapper<CopyConfigsResponse>` |
| 副作用 | 向目标类型新增字段和规则，更新目标 `parent_type_id` |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `type_id` | string | 是 | 目标类型 ID |

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `source_type_id` | string | 是 | 无 | 源类型 ID，不能等于目标类型 |
| `field_ids` | string[]/null | 否 | `null` | 不传或 `null` 复制全部字段；空数组不复制字段；非空复制指定字段 |
| `rule_ids` | string[]/null | 否 | `null` | 不传或 `null` 复制全部规则；空数组不复制规则；非空复制指定规则 |
| `on_conflict` | string | 否 | `rename` | `rename` 生成新副本 ID；`skip` 跳过已有同源副本 |

请求示例：

```json
{
  "source_type_id": "financial_template",
  "field_ids": ["company_name", "net_profit"],
  "rule_ids": null,
  "on_conflict": "rename"
}
```

响应示例：

```json
{
  "code": 200,
  "message": "配置复制完成",
  "data": {
    "copied_fields": 2,
    "skipped_fields": 0,
    "copied_rules": 3,
    "skipped_rules": 0,
    "copied_params": 1,
    "missing_dependencies": ["净利率::revenue"]
  }
}
```

注意事项：

- 规则表达式中的 `<field_result>旧field_id</field_result>` 会按复制映射改成新字段 ID。
- 进阶字段配置内的字段引用和 `page_source_field` 也会重映射。
- 未一起复制的依赖进入 missing_dependencies，提示词中未映射的引用保持原样；规则 depend_fields 仅保留本次映射成功的 ID，缺失项不会保留在列表。
- 即使 field_ids/rule_ids 为空，源类型的全部入参仍复制；按 param_key 覆盖目标同名定义。
- copy_from 不复制历史版本，只取当前配置建立独立对象。

完整请求：

```bash
curl -X POST 'http://localhost:5019/doctype/annual_report/copy_from' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' -d '{"source_type_id":"financial_template","field_ids":["company_name","net_profit"],"rule_ids":null,"on_conflict":"rename"}'
```

| data 字段 | 类型 | 说明 |
|---|---|---|
| `copied_fields/skipped_fields` | integer | 本次新建/跳过字段数 |
| `copied_rules/skipped_rules` | integer | 本次新建/跳过规则数 |
| `copied_params` | integer | 源参数定义数，含覆盖的同名参数；不受 field_ids/rule_ids 限制 |
| `missing_dependencies` | string[] | “规则名::源字段ID”或“进阶字段名::源字段ID”，调用方应处理 |

source/target 相同 HTTP 400；任一类型不存在 404；on_conflict 非 rename/skip 为 422。选择列表中不存在的字段/规则 ID 会直接没有匹配，不单独报错。skip 以目标中已有“源ID基部_四位数字”副本判断，按 ID 而非名称；跳过字段不会用于本次规则映射。目标非默认类型记录 parent_type_id；目标未分组且源有项目时继承项目，目标已有项目则保留。默认类型不修改血缘/项目。

### 6.7 `GET /doctype/{type_id}/export` 导出类型配置

把某类型的字段和规则导出为 JSON 载荷。规则依赖用字段名列表 `depend_field_names` 表达，便于跨环境导入时按名称映射。

请求示例：

```bash
curl "http://localhost:5019/doctype/financial_report/export" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "type_id": "financial_report",
    "type_name": "财务报告",
    "description": "上市公司年报",
    "max_parse_pages": null,
    "enable_embedding": 1,
    "version": 1,
    "params": [],
    "fields": [
      {
        "field_id": "company_name",
        "field_name": "公司名称",
        "source_type": "text",
        "enabled": 1,
        "priority": 0,
        "use_llm": 1,
        "empty_retry_enabled": false,
        "empty_retry_count": 2,
        "is_advanced": 0,
        "depend_fields": null,
        "extra_params": null,
        "table_name_pattern": null,
        "table_match_type": null,
        "table_match_keywords": null,
        "table_match_max_results": null,
        "table_system_prompt": null,
        "table_match_prompt": null,
        "table_extract_prompt": null,
        "search_type": "context",
        "search_config": {
          "keywords": [
            "公司名称"
          ]
        },
        "text_system_prompt": null,
        "text_extract_prompt": "从 <search_result>公司名称</search_result> 提取公司名称",
        "vl_method": null,
        "vl_config": null,
        "vl_system_prompt": null,
        "vl_extract_prompt": null
      }
    ],
    "rules": [
      {
        "rule_id": "company_present",
        "rule_name": "公司名称是否有效",
        "rule_type": "judge",
        "expression": "公司名称为 <field_result>company_name</field_result>，请判断是否为有效公司名称。",
        "system_prompt": null,
        "web_search": null,
        "extra_params": null,
        "is_formatted": 0,
        "output_schema": null,
        "depend_field_names": [
          "公司名称"
        ],
        "enabled": 1,
        "priority": 0
      }
    ]
  }
}
```

错误：`404` 表示类型不存在。

输入只有 path `type_id:string` 必填，无 query/body。返回是带信封的 JSON，导入时应取 `data`，不能把整份响应直接作为 payload。

导出 data 顶层参数表（也作为 import.payload 的结构）：

| 字段 | 类型 | 导入必填/默认 | 说明 |
|---|---|---|---|
| `type_id/type_name` | string | 必填 | 源 ID/名称；未经过 DocTypeCreate 的正则/长度校验 |
| `description` | string/null | null | 描述 |
| `max_parse_pages` | integer/null | null | 非空须 ≥1 |
| `enable_embedding` | integer | 1 | 0/1 |
| `version` | integer | 1 | 导出格式版本，当前固定 1；不是规则/字段配置版本 |
| `params` | object[] | [] | 入参定义，完整字段同 6.9；导入按 param_key 覆盖 |
| `fields` | object[] | [] | 当前字段配置，不含历史版本，字段见下 |
| `rules` | object[] | [] | 当前规则配置，不含历史版本，字段见下 |

fields[] 参数表（导出始终包含各模型键，不相关值通常 null）：

| 字段 | 类型 | 导入必填/默认 | 说明 |
|---|---|---|---|
| `field_id/field_name/source_type` | string | 必填 | 源字段 ID/名称/来源类型 |
| `enabled/priority/use_llm` | integer | 1/0/1 | 启用、排序、文本/表格二次抽取开关 |
| `empty_retry_enabled/empty_retry_count` | boolean/integer | false/2 | 空值重试，次数 1–10 |
| `is_advanced/depend_fields` | integer/string[]或null | 0/null | 进阶字段及源字段依赖 ID |
| `extra_params` | object/null | null | 模型扩展参数，拒绝 model/messages/stream |
| `table_name_pattern/table_match_type` | string/null | null | 表名及匹配方法 |
| `table_match_keywords` | string[]/null | null | 表名匹配关键词 |
| `table_match_max_results` | integer/null | null | 匹配表数 |
| `table_system_prompt/table_match_prompt/table_extract_prompt` | string/null | null | 表格提示词 |
| `search_type/search_config` | string或null/object或null | null | 文本检索方法及配置，见提取配置附录 |
| `text_system_prompt/text_extract_prompt` | string/null | null | 文本提示词 |
| `vl_method/vl_config` | string或null/object或null | null | VL 方法及配置 |
| `vl_system_prompt/vl_extract_prompt` | string/null | null | VL 提示词 |

rules[] 参数表：

| 字段 | 类型 | 导入必填/默认 | 说明 |
|---|---|---|---|
| `rule_id/rule_name/rule_type/expression` | string | 必填 | 源规则 ID/名称/类型/表达式 |
| `system_prompt` | string/null | null | 系统提示词 |
| `web_search/extra_params` | object/null | null | 网络搜索/模型扩展参数 |
| `is_formatted/output_schema` | integer/对象数组或null | 0/null | 结构化输出开关及字段树 |
| `depend_field_names` | string[] | [] | 以字段名称表达依赖；export 只保留能在源类型找到的依赖名 |
| `enabled/priority` | integer | 1/0 | 启用标志、排序 |

导出不包含项目/模板/血缘标记，也不包含文件和执行结果。历史字段/规则版本不在导出范围；字段搜索配置和规则字段树结构详见对应配置章节。上例列出了该字段和规则的完整导出键。

### 6.8 `POST /doctype/import` 从 JSON 载荷导入配置

把 export 载荷导入目标类型。目标类型不存在时可自动创建。字段默认保留源 `field_id`，若全局冲突则追加 `_copy`、`_copy_2` 等后缀；规则同理。

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `payload` | object | 是 | 无 | `GET /doctype/{type_id}/export` 返回的 `data` |
| `target_type_id` | string/null | 否 | `null` | 目标类型 ID；为空使用 `payload.type_id` |
| `create_type_if_missing` | boolean | 否 | `true` | 目标类型不存在时是否创建 |
| `on_conflict` | string | 否 | `rename` | 同名字段/规则处理：`rename` 或 `skip` |

请求示例：

```json
{
  "target_type_id": "financial_report_copy",
  "create_type_if_missing": true,
  "on_conflict": "rename",
  "payload": {
    "type_id": "financial_report",
    "type_name": "财务报告副本",
    "version": 1,
    "fields": [],
    "rules": []
  }
}
```

响应示例：

```json
{
  "code": 200,
  "message": "配置导入完成",
  "data": {
    "target_type_id": "financial_report_copy",
    "created_type": true,
    "copied_fields": 0,
    "skipped_fields": 0,
    "copied_rules": 0,
    "skipped_rules": 0,
    "missing_dependencies": []
  }
}
```

错误：

| 状态 | 条件 |
|---|---|
| `400` | `target_type_id` 与 `payload.type_id` 都为空；导入字段提示词不合法 |
| `404` | 目标类型不存在且 `create_type_if_missing=false` |
| `422` | 导入载荷结构不符合 Pydantic schema |


可执行导入请求（空配置也合法）：

```bash
curl -X POST 'http://localhost:5019/doctype/import' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' -d '{"target_type_id":"financial_report_copy","create_type_if_missing":true,"on_conflict":"rename","payload":{"type_id":"financial_report","type_name":"财务报告副本","version":1,"params":[],"fields":[],"rules":[]}}'
```

| data 字段 | 类型 | 说明 |
|---|---|---|
| `target_type_id` | string | 最终目标 ID |
| `created_type` | boolean | 是否自动新建类型 |
| `copied_fields/skipped_fields/copied_rules/skipped_rules` | integer | 新建/跳过数量 |
| `missing_dependencies` | string[] | 未能映射的规则依赖名或进阶字段依赖 ID |

import 的 rename/skip 冲突按目标中的字段名/规则名判断；rename 名称追加“ (副本)”“ (副本2)”，ID 仅全局冲突时追加 _copy/_copy_2；copy_from 按源 ID 生成四位数字副本，两者不同。规则 depend_field_names 按名称映射；expression/web_search.query 的源字段 ID 通过源ID→新ID映射重写，跳过的同名字段可回退目标已存字段。参数按 param_key 覆盖，不受 on_conflict 影响，响应不返回 copied_params。

导入仅创建/追加当前配置，不迁移历史版本；目标已存在时不更新类型基础配置。当前实现不记录 parent_type_id、不继承 project_id、不导入模板标记。payload.version 当前未做格式版本分支。ExportFieldItem/ExportRuleItem/TypeParamItem 是较宽松载荷模型，不能假定获得各保存接口的全部配置校验；例如导入参数键不受 TypeParamUpsert 的正则和长度约束；text/table 且 use_llm!=0 时仍在导入业务层校验 search_result 占位符，非法 HTTP 400。

### 6.9 `GET /doctype/{type_id}/params` 查询类型入参定义

查询文档类型的入参定义列表。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/doctype/{type_id}/params` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<TypeParamItem[]>` |
| 副作用 | 无 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `type_id` | string | 是 | 文档类型 ID |

**说明：**

- 入参定义用于在上传文件时传递动态参数
- 字段和规则配置中可使用 `<param>参数标识</param>` 占位符引用参数值
- 按 `priority` 升序、`param_key` 排序返回

请求示例：

```bash
curl "http://localhost:5019/doctype/contract/params" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "param_key": "contract_type",
      "param_name": "合同类型",
      "description": "用于区分采购合同、销售合同等",
      "default_value": "采购",
      "required": 1,
      "priority": 1
    }
  ]
}
```

---

data 为数组，不分页。类型不存在时当前实现不返回 404，而返回 []。

| data[] 字段 | 类型 | 说明 |
|---|---|---|
| `param_key/param_name` | string | 标识/显示名 |
| `description/default_value` | string/null | 描述/默认值 |
| `required` | integer | 必填标志，0/1 |
| `priority` | integer | 排序，先 priority 再 param_key |

上传与执行中的 params 要按本清单传标量实参；未知 key 和缺必填会被拒绝，实参统一规范成字符串（null 变 `""`，布尔变 `"True"`/`"False"`）。required 检查是否提供该键或非空默认值，不强制实参非空；显式空串/null 会覆盖默认值。

### 6.10 `POST /doctype/{type_id}/params` 新增/更新类型入参

按 `param_key` 新增或更新一条入参定义。

| 项 | 说明 |
|---|---|
| 方法 | `POST` |
| 路径 | `/doctype/{type_id}/params` |
| 请求体 | `TypeParamUpsert` |
| 响应 | `ResponseWrapper<{type_id,param_key}>` |
| 副作用 | 插入或更新 `type_param` 表记录 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `type_id` | string | 是 | 文档类型 ID |

请求体字段：

| 字段 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `param_key` | string | 是 | 参数标识，字母数字下划线，1-64字符 |
| `param_name` | string | 是 | 参数显示名称，1–200 字符 |
| `description` | string/null | 否 | 参数说明，默认 null |
| `default_value` | string/null | 否 | 默认 null；缺省且默认值为空才判缺失；显式提供空串或 null 实参仍视作已提供，required 不强制非空 |
| `required` | integer | 否 | 是否必填，0/1，默认0 |
| `priority` | integer | 否 | 排序优先级，默认0 |

**说明：**

- 如果 `param_key` 已存在，则更新；否则新增
- `param_key` 只能包含字母、数字、下划线
- 类型不存在返回 404

请求示例：

```bash
curl -X POST "http://localhost:5019/doctype/contract/params" \
  -H 'Authorization: Bearer <API_KEY>' \
  -H "Content-Type: application/json" \
  -d '{
    "param_key": "supplier_name",
    "param_name": "供应商名称",
    "required": 0,
    "priority": 3
  }'
```

---

响应示例及输出表：

| data 字段 | 类型 | 说明 |
|---|---|---|
| `type_id` | string | 所属类型 |
| `param_key` | string | 保存的稳定参数键 |

```json
{"code":200,"message":"入参已保存","data":{"type_id":"contract","param_key":"supplier_name"}}
```

schema 错误返回 422；未传的可选值按 null/0 覆盖。此接口不提供参数重命名，换 param_key 会新增另一条定义。

### 6.11 `DELETE /doctype/{type_id}/params/{param_key}` 删除类型入参

删除一条入参定义。

| 项 | 说明 |
|---|---|
| 方法 | `DELETE` |
| 路径 | `/doctype/{type_id}/params/{param_key}` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper` |
| 副作用 | 删除 `type_param` 表记录 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `type_id` | string | 是 | 文档类型 ID |
| `param_key` | string | 是 | 参数标识 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `force` | boolean | 否 | `false` | 是否强制删除（即使被引用） |

**说明：**

- 如果参数仍被字段或规则引用，且 `force=false`，返回 409
- `force=true` 强制删除定义；执行时引用的键若不在实际 params 映射中，占位符渲染为空字符串
- 入参不存在返回 404

请求示例：

```bash
curl -X DELETE "http://localhost:5019/doctype/contract/params/supplier_name?force=true" -H 'Authorization: Bearer <API_KEY>'
```

---

| data 字段 | 类型 | 说明 |
|---|---|---|
| `type_id/param_key` | string | 已删除定义的类型和键 |

```json
{"code":200,"message":"入参已删除","data":{"type_id":"contract","param_key":"supplier_name"}}
```

删除不改历史文件 input_params，也不改字段/规则或历史版本里的 param 占位符。新上传和调试不能再传已删除的键；不在实际 params 映射中的引用替换为空串。文件管线重试可能继续使用保留的 input_params；独立分析 source=file 会把该映射重新按当前参数定义校验，保留的旧键反而可能产生 item.error。删除引用检查只扫当前字段/规则，不检查历史版本。

### 6.12 `GET /doctype/{type_id}/config_version` 查询配置版本

查询字段与规则各自的数量及最大更新时间，用于变更探针；它不是字段/规则配置版本号，也不是上传时的配置快照。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/doctype/{type_id}/config_version` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<{type_id,fields:{count,latest},rules:{count,latest}}>` |
| 副作用 | 无 |

路径参数：

| 参数 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `type_id` | string | 是 | 文档类型 ID |

**说明：**

- 每组返回 count + latest（ISO datetime 或 null），不是 Unix 毫秒版本串
- 用于前端比较配置是否变更；类型入参、类型基础配置和项目变更不在探测范围
- 不校验类型是否存在；不存在或没有配置时也 HTTP 200，count=0/latest=null

请求示例：

```bash
curl "http://localhost:5019/doctype/contract/config_version" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "type_id": "contract",
    "fields": {"count": 15, "latest": "2026-11-25T15:32:25"},
    "rules": {"count": 8, "latest": "2026-11-25T15:30:00"}
  }
}
```

---


| data 字段 | 类型 | 说明 |
|---|---|---|
| `type_id` | string | 请求类型 |
| `fields.count/rules.count` | integer | 当前字段/规则数 |
| `fields.latest/rules.latest` | datetime string/null | 各表 MAX(updated_at)，空表为 null |

该探针不是加锁快照，也不保证同一时间戳精度内的所有更新都能区分；精确版本选择应使用字段/规则版本接口。

### 6.13 `GET /doctype/projects` 查询项目列表

列出所有项目，并附带每个项目下的类型数量。

请求示例：

```bash
curl "http://localhost:5019/doctype/projects" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": [
    {
      "project_id": "finance_project",
      "project_name": "财务项目",
      "description": "财务报告模板与副本",
      "type_count": 5,
      "created_at": "2026-08-07T09:00:00",
      "updated_at": "2026-08-07T09:00:00"
    }
  ]
}
```

无请求参数、无请求体，不分页，按项目 created_at 升序。输出 data[]：

| 字段 | 类型 | 说明 |
|---|---|---|
| `project_id/project_name` | string | ID/显示名称 |
| `description` | string/null | 描述 |
| `type_count` | integer | project_id 精确相等的类型数，含模板和副本 |
| `created_at/updated_at` | datetime string/null | 创建/更新时间 |

没有项目时 data=[]。

### 6.14 `POST /doctype/projects` 新增/更新项目

按 `project_id` upsert 项目。更新项目只改名称和描述，不影响成员类型。

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `project_id` | string | 是 | 无 | 项目 ID，`^[a-zA-Z0-9_-]+$`，最长 64 |
| `project_name` | string | 是 | 无 | 项目显示名，最长 200 |
| `description` | string/null | 否 | `null` | 描述 |

请求示例：

```bash
curl -X POST http://localhost:5019/doctype/projects -H 'Authorization: Bearer <API_KEY>' \
  -H "Content-Type: application/json" \
  -d '{"project_id":"finance_project","project_name":"财务项目","description":"财报模板集合"}'
```

响应示例：

```json
{"code": 200, "message": "项目已创建", "data": {"project_id": "finance_project"}}
```

输出 `data.project_id:string`，创建消息“项目已创建”，更新消息“项目已更新”。没有查询参数；project_name 仅最长 200，不校验非空。请求校验失败 HTTP 422。

输出参数表：

| data 字段 | 类型 | 说明 |
|---|---|---|
| `project_id` | string | 新建或更新项目 ID |

### 6.15 `DELETE /doctype/projects/{project_id}` 删除项目

删除项目本身，并把成员类型的 `project_id` 置空。不会删除任何文档类型、文件或配置。

请求示例：

```bash
curl -X DELETE "http://localhost:5019/doctype/projects/finance_project" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{"code": 200, "message": "项目已删除", "data": {"project_id": "finance_project"}}
```

错误：`404` 表示项目不存在。

输入只有必填路径 project_id:string；无 query/body。输出 `data.project_id:string`；未知项目 HTTP 404。仅清空成员 doc_type.project_id，再删除项目，不删除类型、字段、规则、文件。

路径与输出参数表：

| 参数 | 位置 | 类型 | 必填/说明 |
|---|---|---|---|
| `project_id` | path | string | 必填，待删除项目 |
| `project_id` | response data | string | 已删除项目 ID |

### 6.16 `POST /doctype/batch_assign_project` 批量归类类型到项目

把一批类型归入某项目，或传 `project_id=null` 移出项目。归类会沿 `parent_type_id` 级联血缘后代；默认类型会被跳过。

请求体参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `type_ids` | string[] | 是 | 无 | 待归类类型；每个类型的血缘后代会一起归类 |
| `project_id` | string/null | 否 | `null` | 目标项目 ID；`null` 表示移出 |

请求示例：

```json
{"type_ids": ["financial_report"], "project_id": "finance_project"}
```

响应示例：

```json
{
  "code": 200,
  "message": "批量归类完成",
  "data": {"requested": 1, "affected": 3, "project_id": "finance_project"}
}
```

错误：`404` 表示 `project_id` 非空但项目不存在。

| data 字段 | 类型 | 说明 |
|---|---|---|
| `requested` | integer | 请求 type_ids 长度，含重复 |
| `affected` | integer | 血缘闭包排除默认类型后目标集合的大小 |
| `project_id` | string/null | 设置的目标项目，null 表示移出 |

project_id 省略/null 表示未分组；非空值要求项目存在，否则 404；type_ids 可为空。沿 parent_type_id 传递查找全部后代，去重后统一归类，默认类型跳过。当前实现不逐条校验 type_id 是否存在，affected 用目标集合大小计算，并非数据库 rowcount；含未知 ID 时该数可能大于实际更新数量。

```bash
curl -X POST 'http://localhost:5019/doctype/batch_assign_project' -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' -d '{"type_ids":["financial_report"],"project_id":"finance_project"}'
```

### 6.17 `POST /doctype/{type_id}/promote` 标记为模板

把普通类型或副本类型标记为模板，设置 `is_template=1`。保留 `parent_type_id`。

请求示例：

```bash
curl -X POST "http://localhost:5019/doctype/financial_report/promote" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{"code": 200, "message": "已标记为模板", "data": {"type_id": "financial_report"}}
```

错误：

| 状态 | 条件 |
|---|---|
| `400` | 默认类型无需标记 |
| `404` | 类型不存在 |

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.type_id` | string | 已标记的类型；完整信封见上例 |

仅接受路径 type_id，无请求体。标记不复制配置、不改变 parent_type_id/project_id；默认类型 HTTP 400，类型不存在 404。

### 6.18 `POST /doctype/{type_id}/demote` 取消模板标记

把类型的 `is_template` 设置为 0，不影响血缘和配置。

请求示例：

```bash
curl -X POST "http://localhost:5019/doctype/financial_report/demote" -H 'Authorization: Bearer <API_KEY>'
```

响应示例：

```json
{"code": 200, "message": "已取消模板标记", "data": {"type_id": "financial_report"}}
```

错误：

| 状态 | 条件 |
|---|---|
| `400` | 默认类型不可操作 |
| `404` | 类型不存在 |

---


| data 字段 | 类型 | 说明 |
|---|---|---|
| `type_id` | string | 已取消标记的类型 |

两个模板标记接口均只有路径 type_id:string，无 query/body；成功输出 `data.type_id:string`。已处于目标标记仍成功，parent_type_id 和项目归属保持原值。未知类型 404；默认类型 400。模板不能 force 删除，必须先 demote。

## 7. 向量检索接口 `/search`

### 7.1 `POST /search` 向量相似度检索

JSON 请求；调用 embedding 服务生成查询向量后直接调用 Milvus ANN 检索。不写库，仅同步 JSON 响应；本接口不提供 mode、回调或 SSE，也不接受请求级 model_config。它与字段抽取内部 `search_type=vector_db` 的单文件子块全量打分、映射父块、重排流程不同。

| 字段 | 位置 | 类型 | 必填 | 默认 | 实际约束与含义 |
|---|---|---|:--:|---|---|
| `query` | body | string | 是 | 无 | 检索文本；空串 / 全空白直接返回 [] |
| `file_id` | body | string/null | 否 | `null` | 非空时过滤单个文件，未传 / 空串跨全部已入库向量；不按 type_id 自动隔离，路由不先查 MySQL 文件是否存在 |
| `top_k` | body | integer | 否 | `10` | Milvus limit；当前请求模型未声明范围，建议正整数，非法值可能在底层报错 |
| `score_threshold` | body | number/null | 否 | `null` | 直接丢弃 score 小于阈值的命中；请求模型未限制 0–1；默认不做该项过滤 |

请求示例：

```bash
curl -X POST 'http://localhost:5019/search' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"query":"公司注册资本是多少","file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","top_k":5,"score_threshold":0.5}'
```

`data` 是命中数组。路由实际直接返回 Milvus 标量字段，而非以 `SearchResultItem` 裁剪，因此含下列完整键：

| 输出字段 | 类型 | 说明 |
|---|---|---|
| `chunk_id` | string | 当前向量记录的子块 ID |
| `file_id` | string | 文件 ID |
| `parent_chunk_id` | string | MySQL 父分块 ID；外部检索本接口不会把子块合并回父块 |
| `chunk_index` | integer | 继承 MySQL 父分块序号，不是子块的全局连续编号 |
| `total_chunks` | integer | 继承 MySQL 父分块总数，不等于 Milvus 子块记录总数 |
| `chunk_content` | string | 此记录保存的检索文本 |
| `start_pos`、`end_pos` | integer | 继承父块的 Markdown 全文半开区间坐标，未细化为子块边界 |
| `page_num` | string | 单页 / 区间 / 空串 |
| `score` | number | `hit.distance` 原值；默认 COSINE 下越大越相似 |

响应示例：

```json
{"code":200,"message":"success","data":[{"chunk_id":"9f86d081884c7d659a2feaa0c55ad015","file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","parent_chunk_id":"e6d081884c7d659a2feaa0c55ad01500","chunk_index":3,"total_chunks":20,"chunk_content":"注册资本：1000万元。","start_pos":3500,"end_pos":3523,"page_num":"2","score":0.87}]}
```

空文本、查询向量化返回空、向量库无匹配记录均可正常返回：

```json
{"code":200,"message":"success","data":[]}
```

HTTP 422 表示缺少 query 或请求类型不合法；未被客户端内部处理的 embedding / Milvus 异常可导致 HTTP 500。只有实际执行过 embedding 且未被清理的文件有向量；关闭类型 enable_embedding 后新处理文件可能没有可检索向量。

当前阈值过滤固定为 `score >= score_threshold`，未按 metric_type 自动反转；默认 COSINE 适用。若改成 L2，不能把此参数解释为“距离上限”。

---

## 8. 管理员认证与系统设置 `/auth`、`/settings`

所有受保护接口统一接受有效管理员 Cookie、Bearer API Key 或 IP 白名单；设置、删除、日志、访问控制管理接口使用相同准入规则。以下示例中的 `<API_KEY>` 必须替换为创建接口返回的完整 `xj_...` 密钥。登录接口与会话查询的公开仅指不要求已有身份，仍执行来源检查。

### 8.1 `POST /auth/login` 管理员登录（兼容 `POST /settings/login`）

请求为 `application/json`。必须带 `X-Requested-With: XMLHttpRequest`，即使通过命令行登录也一样。`/settings/login` 为已弃用兼容入口，参数、Cookie 与响应和 `/auth/login` 相同。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `username` | body | string | 是 | 长度 1–80 | 与 `settings.username` 精确匹配；不自动去空白 |
| `password` | body | string | 是 | 长度 1–1024 | 管理员密码；未配置凭证时拒绝登录 |
| `X-Requested-With` | header | string | 是 | `XMLHttpRequest` | 缺失或不匹配返回 403 |

```bash
curl -i -c cookies.txt -X POST 'http://localhost:5019/auth/login' \
  -H 'Content-Type: application/json' \
  -H 'X-Requested-With: XMLHttpRequest' \
  -d '{"username":"admin","password":"<ADMIN_PASSWORD>"}'
```

```json
{"code":200,"message":"登录成功","data":{"authenticated":true}}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.authenticated` | boolean | 登录成功固定为 `true` |
| `Set-Cookie: xijuan_session` | 响应头 | 随机会话值，`Path=/; HttpOnly; SameSite=Strict`，`Secure` 由 `settings.secure_cookie` 控制 |
| `Max-Age` | Cookie 属性 | `settings.session_minutes × 60` 秒，模型默认 300 分钟；从登录时固定计时，不滑动续期 |

账号/密码错误返回 401；同一来源 IP 连续失败达到 5 次返回 429 并锁定 5 分钟（失败记录超 5 分钟会重置）；来源不合法或安全头缺失返回 403；格式错误返回 422。重新登录会撤销本请求携带的旧 Cookie 会话；退出、到期、凭证变化和进程重启会使相应旧会话失效。会话保存在当前进程内存中。

兼容调用示例：

```bash
curl -c cookies.txt 'http://localhost:5019/settings/login' \
  -H 'Content-Type: application/json' -H 'X-Requested-With: XMLHttpRequest' \
  -d '{"username":"admin","password":"<ADMIN_PASSWORD>"}'
```

### 8.2 `GET /auth/session` 查询 Cookie 会话（兼容 `GET /settings/session`）

无路径、查询参数或请求体。可选 Cookie `xijuan_session`；无 Cookie 或失效时仍返回 HTTP 200。本接口只检查管理员 Cookie，提供有效 API Key 不会令 `authenticated` 变为 `true`。兼容路径已标记 deprecated。

```bash
curl -b cookies.txt 'http://localhost:5019/auth/session'
curl -b cookies.txt 'http://localhost:5019/settings/session'
```

```json
{"code":200,"message":"success","data":{"authenticated":false}}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.authenticated` | boolean | Cookie 是否对应当前进程中尚未过期且凭证未变化的管理员会话 |

### 8.3 `GET /settings/config` 读取运行时配置

无业务参数、无请求体；需统一鉴权。响应不会返回任何完整 API Key。

```bash
curl 'http://localhost:5019/settings/config' -H 'Authorization: Bearer <API_KEY>'
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.version` | string | 整个 YAML 文档经当前进程密钥计算的 64 位十六进制版本令牌；写配置和访问控制时作为 `base_version` |
| `data.config` | object | 开放分组的完整校验后配置；各字段见附录配置手册 |
| `data.config.<group>.api_key` | object | 仅 `{"configured": true/false}`；兼容密钥别名同样脱敏 |
| `data.readonly.embedding` | string[] | 固定包含 `embedding_dim,batch_size,timeout,retry_count` |
| `data.options.tokenizer.encoding` | object[] | 当前本地 Tokenizer 可选编码；每项 value/label 均为 string，分别为保存值和显示文字 |

开放组为 `mineru, chunking, tokenizer, embedding, extraction, table_name_validation, analysis, agent, agent_helper, rerank, vl_model, web_search, callback, storage, concurrency`。不返回 `server/mysql/milvus/settings/access_control`。旧并发字段 `table_name_validation.max_concurrency`、`analysis.max_concurrency`、`vl_model.global_max_concurrency` 不出现在配置读取结果中；新并发设置见 `concurrency`。

以下为**响应结构节选**；实际 `config` 同时包含上述全部开放组。

```json
{"code":200,"message":"success","data":{"version":"<VERSION>","config":{"embedding":{"base_url":"http://localhost:8000/v1","model":"bge-large-zh","model_name":"bge-large-zh","api_key":{"configured":false},"embedding_dim":1024,"batch_size":32,"timeout":60,"retry_count":3}},"readonly":{"embedding":["embedding_dim","batch_size","timeout","retry_count"]},"options":{"tokenizer":{"encoding":[{"value":"o200k_base","label":"o200k_base"}]}}}}
```

读取或校验磁盘配置失败返回 500。`version` 不是配置历史号，也不是字段/规则版本，进程重启后应重新获取。

### 8.4 `PATCH /settings/config` 更新运行时配置

请求为 JSON，只更新显式提供的字段。根对象和 `secrets` 操作对象禁止未知键。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `base_version` | body | string | 是 | 非空 | 最近读取的 `data.version`，使用乐观锁防止覆盖并发修改 |
| `changes` | body | object | 否 | `{}` | `分组 -> 字段 -> 新值`；只允许上节开放组 |
| `secrets` | body | object | 否 | `{}` | `group.api_key -> 操作对象`；密钥不能放入 `changes` |
| `secrets.<path>.action` | body | string | 是 | `keep/replace/clear` | 保留、替换、清空 |
| `secrets.<path>.value` | body | string/null | 否 | `null` | `replace` 必须提供非空白字符串；其他动作不使用 |

`embedding` 只可写 `base_url/model/api_key`（`model_name` 为 `model` 别名），API Key 仍须放 `secrets`。其他开放组接受各自模型定义中的字段，并对完整配置联合校验。支持 `extraction/table_name_validation` 的 `llm_base_url/llm_model/llm_api_key/llm_timeout/llm_retry_count` 兼容别名；建议只使用规范键。密钥操作可用路径：`analysis.api_key, agent.api_key, agent_helper.api_key, embedding.api_key, extraction.api_key, rerank.api_key, table_name_validation.api_key, vl_model.api_key, web_search.api_key`。

```bash
curl -X PATCH 'http://localhost:5019/settings/config' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"base_version":"<VERSION>","changes":{"analysis":{"temperature":0.1},"mineru":{"queue_width":2},"concurrency":{"global_pipeline":4}},"secrets":{"analysis.api_key":{"action":"replace","value":"<MODEL_API_KEY>"},"extraction.api_key":{"action":"keep"},"rerank.api_key":{"action":"clear"}}}'
```

HTTP 200 时 `message=配置已保存并即时生效`，`data` 的完整输出表与 8.3 相同，携带新 `version`、完整脱敏 `config`、`readonly`、`options`。请用返回的新版本继续下一次修改。下例为成功响应节选（实际 config 包含全部开放组）。

```json
{"code":200,"message":"配置已保存并即时生效","data":{"version":"<NEW_VERSION>","config":{"analysis":{"temperature":0.1,"api_key":{"configured":true}}},"readonly":{"embedding":["embedding_dim","batch_size","timeout","retry_count"]},"options":{"tokenizer":{"encoding":[{"value":"o200k_base","label":"o200k_base"}]}}}}
```

```json
{"detail":"配置已被其他管理员修改，请重新加载"}
```

上例为 HTTP 409 冲突响应。未知组/字段、只读字段、在 `changes` 内写密钥、无效密钥操作、无效配置与 Tokenizer 返回 422；写入失败返回 500。配置保留 YAML 注释和顺序并原子替换，成功后更新当前进程配置及并发限制器；运行中的调用不被强制重启。手工修改 YAML 需重启生效。`access_control` 使用下列专用接口，`trusted_proxies/allowed_origins` 只能通过 YAML 配置。

### 8.5 `POST /auth/logout` 退出登录（兼容 `POST /settings/logout`）

无业务请求体。需统一鉴权；Cookie 写请求带安全头。API Key/IP 调用也能通过鉴权，但只撤销本请求携带的管理员 Cookie，不吊销 Key/IP。两个路径均删除 `xijuan_session`，同时清理旧 `settings_session` Cookie。

```bash
curl -X POST -b cookies.txt -c cookies.txt 'http://localhost:5019/auth/logout' \
  -H 'X-Requested-With: XMLHttpRequest'
curl -X POST 'http://localhost:5019/settings/logout' -H 'Authorization: Bearer <API_KEY>'
```

```json
{"code":200,"message":"已退出登录","data":{"authenticated":false}}
```

| 输出字段 | 类型 | 说明 |
|---|---|---|
| `data.authenticated` | boolean | 固定 false，表示本请求携带的管理员会话已退出 |

注销后再次调用受保护接口需重新登录、有效 Key 或白名单。

### 8.6 `GET /settings/access` 读取访问控制

无业务参数；需统一鉴权。完整 Key 和 Key 哈希均不返回。

```bash
curl 'http://localhost:5019/settings/access' -H 'Authorization: Bearer <API_KEY>'
```

```json
{"code":200,"message":"success","data":{"version":"<VERSION>","api_keys":[{"id":"0123456789abcdef","name":"业务系统","enabled":true,"hint":"xj_…ABcd","created_at":"2026-11-25T08:00:00Z","expires_at":null}],"ip_allowlist":[{"id":"fedcba9876543210","name":"内网","enabled":true,"network":"10.0.0.0/24"}]}}
```

以下结构供全部访问控制接口共用；写入接口返回更新后的完整集合。

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.version` | string | 与设置配置共用整个 YAML 版本锁 |
| `data.api_keys` | object[] | 全部 Key 元数据，包含已禁用和已过期条目 |
| `data.api_keys[].id` | string | 服务端生成的 16 位小写十六进制条目 ID |
| `data.api_keys[].name` | string | 去首尾空白后的名称，非空，最长 80 |
| `data.api_keys[].enabled` | boolean | 是否启用；创建默认为 `true` |
| `data.api_keys[].hint` | string | 仅 `xj_…` 加密钥末 4 位 |
| `data.api_keys[].created_at` | datetime | 带时区，重新生成 Key 时同时刷新 |
| `data.api_keys[].expires_at` | datetime/null | 带时区的到期时间，`null` 表示无固定到期日 |
| `data.ip_allowlist` | object[] | 白名单，含 `id/name/enabled/network` |
| `data.ip_allowlist[].network` | string | 规范 CIDR，如单 IPv4 为 `/32`、单 IPv6 为 `/128` |
| `data.key` | string | **仅创建/重新生成 Key 响应存在**，完整 `xj_...`，只展示一次 |

访问控制版本冲突的 HTTP 409 正文为 `{"detail":"配置已变化，请重新加载后重试"}`，与普通配置更新的冲突文案不同。

所有访问控制写入请求为 JSON 且拒绝未知键，`base_version` 必填、长度 1–128。版本冲突 409；条目不存在、非法网络、过去的到期日、配置校验错误 422；读写失败 500。`api_keys/ip_allowlist` 各最多 200 条。

### 8.7 `POST /settings/access/keys` 创建 API Key

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `base_version` | body | string | 是 | 长度 1–128 | 上次读取版本 |
| `name` | body | string | 是 | 长度 1–80，禁止纯空白 | 创建后响应会去首尾空白 |
| `expires_at` | body | datetime/null | 否 | `null` | 非空时须带时区，且晚于服务器当前时间 |

```bash
curl 'http://localhost:5019/settings/access/keys' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"base_version":"<VERSION>","name":"报表服务","expires_at":null}'
```

```json
{"code":200,"message":"success","data":{"version":"<NEW_VERSION>","api_keys":[{"id":"0123456789abcdef","name":"报表服务","enabled":true,"hint":"xj_…ABcd","created_at":"2026-11-25T08:00:00Z","expires_at":null}],"ip_allowlist":[],"key":"<NEW_FULL_API_KEY>"}}
```

输出表见 8.6；`data.key` 为完整密钥，只在本次响应返回，落盘仅保存 SHA256 哈希。

### 8.8 `POST /settings/access/allowlist` 创建 IP 白名单

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `base_version` | body | string | 是 | 长度 1–128 | 整体配置版本 |
| `name` | body | string | 是 | 长度 1–80，非纯空白 | 名称 |
| `network` | body | string | 是 | 最长 80 | 单 IPv4/IPv6 或规范 CIDR；不支持端口，CIDR 必须对齐网络地址 |

```bash
curl 'http://localhost:5019/settings/access/allowlist' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"base_version":"<VERSION>","name":"集成服务器","network":"192.0.2.8"}'
```

```json
{"code":200,"message":"success","data":{"version":"<NEW_VERSION>","api_keys":[],"ip_allowlist":[{"id":"fedcba9876543210","name":"集成服务器","enabled":true,"network":"192.0.2.8/32"}]}}
```

输出表见 8.6。白名单允许该来源访问全部受保护接口；匹配不区分来源端口。

### 8.9 `PATCH /settings/access/{kind}/{entry_id}` 启用/禁用条目

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `kind` | path | string | 是 | `keys/allowlist` | Key 或白名单 |
| `entry_id` | path | string | 是 | 已有条目 ID | 非完整密钥 |
| `base_version` | body | string | 是 | 长度 1–128 | 当前版本 |
| `enabled` | body | boolean | 是 | 无默认 | 本接口只改启用状态，不支持改名或改到期时间 |

```bash
curl -X PATCH 'http://localhost:5019/settings/access/keys/0123456789abcdef' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"base_version":"<VERSION>","enabled":false}'
```

响应与 8.6 完整集合结构相同（新 `version`，目标条目 `enabled=false`），不返回 `key`。禁用当前调用的凭证会影响后续请求及持续日志流。

```json
{"code":200,"message":"success","data":{"version":"<NEW_VERSION>","api_keys":[{"id":"0123456789abcdef","name":"业务系统","enabled":false,"hint":"xj_…ABcd","created_at":"2026-11-25T08:00:00Z","expires_at":null}],"ip_allowlist":[]}}
```

### 8.10 `DELETE /settings/access/{kind}/{entry_id}` 删除条目

DELETE 在此接口需要 JSON 请求体。

| 参数 | 位置 | 类型 | 必填 | 约束 / 说明 |
|---|---|---|:--:|---|
| `kind` | path | string | 是 | keys 或 allowlist |
| `entry_id` | path | string | 是 | 要删除的条目 ID |
| `base_version` | body | string | 是 | 长度 1–128，当前配置版本 |

```bash
curl -X DELETE 'http://localhost:5019/settings/access/allowlist/fedcba9876543210' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"base_version":"<VERSION>"}'
```

```json
{"code":200,"message":"success","data":{"version":"<NEW_VERSION>","api_keys":[],"ip_allowlist":[]}}
```

输出表见 8.6；目标从集合中移除，不返回 `key`。删除不存在的条目为 422。

### 8.11 `POST /settings/access/keys/{entry_id}/rotate` 重新生成密钥

| 参数 | 位置 | 类型 | 必填 | 约束 / 说明 |
|---|---|---|:--:|---|
| `entry_id` | path | string | 是 | 已有 Key 条目 ID |
| `base_version` | body | string | 是 | 长度 1–128，当前配置版本 |

```bash
curl -X POST 'http://localhost:5019/settings/access/keys/0123456789abcdef/rotate' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"base_version":"<VERSION>"}'
```

响应结构和输出表同 8.7，含新 `data.key`、新 hint/created_at 和新配置版本。保留条目 ID、名称、启用状态、到期时间；旧密钥立即失效。禁用或已过期条目不会因为 rotate 自动恢复可用。

```json
{"code":200,"message":"success","data":{"version":"<NEW_VERSION>","api_keys":[{"id":"0123456789abcdef","name":"业务系统","enabled":true,"hint":"xj_…Wxyz","created_at":"2026-11-25T09:00:00Z","expires_at":null}],"ip_allowlist":[],"key":"<NEW_FULL_API_KEY>"}}
```

### 8.12 `POST /settings/models/list` 获取模型列表

根据设置页当前表单草稿（或已保存配置）向模型服务发送 `GET {base_url}/models`，拉取可用模型 ID 列表供前端下拉选择。需统一鉴权；不修改落盘配置。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `group` | body | string | 是 | 见下 | 允许值：`embedding`、`extraction`、`table_name_validation`、`analysis`、`agent`、`agent_helper`、`rerank`、`vl_model` |
| `base_url` | body | string/null | 否 | `null` | 草稿服务地址；`table_name_validation`/`agent_helper` 留空时自动继承父组 |
| `api_key` | body | object/null | 否 | `{"action":"keep"}` | 密钥草稿操作：`keep`（使用已保存密钥）/ `replace`（附 `value`）/ `clear`（不发鉴权头） |
| `fallback` | body | object/null | 否 | `null` | 继承父组草稿（仅 `table_name_validation -> extraction`、`agent_helper -> agent` 生效），含 `base_url`、`model`、`api_key` |

安全保护：若草稿修改了 `base_url` 的协议、主机或端口，且 `api_key.action` 仍为 `keep`（并存在已保存密钥），服务端拒绝发送并返回 HTTP 400，防止将旧服务密钥外泄到新地址；此时需显式使用 `replace` 提供新密钥或 `clear` 清空。

```bash
curl -X POST 'http://localhost:5019/settings/models/list' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"group":"agent","base_url":"http://localhost:3000/v1","api_key":{"action":"keep"}}'
```

```json
{"code":200,"message":"success","data":{"ok":true,"models":["deepseek-chat","qwen3-max"],"total":2,"status_code":200,"latency_ms":84,"message":"已获取 2 个可用模型","inherited_from":null}}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.ok` | boolean | 请求是否成功 |
| `data.models` | string[] | 去重并按字典序排序的模型 ID 列表 |
| `data.total` | integer | 模型总数 |
| `data.status_code` | integer/null | 上游 HTTP 状态码（网络异常或超时时省略） |
| `data.latency_ms` | integer | 探测耗时（毫秒） |
| `data.message` | string | 面向用户的状态或错误提示（如不支持 `/models` 的 Rerank 网关会提示手动填写） |
| `data.inherited_from` | string/null | 当继承父组地址/密钥时返回父组名称（如 `agent`、`extraction`） |

### 8.13 `POST /settings/models/test` 测试模型连接

根据草稿或已保存配置，按分组协议发送最小探活请求验证连通性与鉴权，不修改落盘配置。需统一鉴权。

- `extraction` / `table_name_validation` / `analysis` / `agent` / `agent_helper`：发送最小 `/chat/completions`（`max_tokens: 16`），支持透传 `extra_params`（如 `reasoning_effort`）。
- `vl_model`：发送携带 16×16 像素内嵌 PNG `image_url` 的多模态 `/chat/completions` 探活。
- `embedding`：发送最小 `/embeddings` 探活，并核对返回向量维度与配置 `embedding_dim` 是否一致（不一致时在 `data.warning` 提示）。
- `rerank`：发送最小 `/rerank` 探活（2 条文档）。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `group` | body | string | 是 | 同 8.12 | 8 个模型分组之一 |
| `base_url` | body | string/null | 否 | `null` | 草稿服务地址；支持继承父组 |
| `model` | body | string/null | 否 | `null` | 待测试的模型名；`table_name_validation`/`agent_helper` 留空时继承父组 |
| `api_key` | body | object/null | 否 | `{"action":"keep"}` | 同 8.12，受同源防泄密校验保护 |
| `extra_params` | body | object/null | 否 | `null` | 附加参数草稿（聊天与 VL 分组测试时浅合并到请求体顶层，禁止覆盖 `model`/`messages`/`stream`） |
| `fallback` | body | object/null | 否 | `null` | 继承父组草稿（同 8.12） |

```bash
curl -X POST 'http://localhost:5019/settings/models/test' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"group":"agent","base_url":"http://localhost:3000/v1","model":"qwen3-max","api_key":{"action":"keep"},"extra_params":{"reasoning_effort":"low"}}'
```

```json
{"code":200,"message":"success","data":{"ok":true,"status_code":200,"latency_ms":412,"model_echo":"qwen3-max","reply_preview":"OK","has_reasoning":false,"warning":null,"message":"模型测试通过（412 ms）：OK","inherited_from":null}}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.ok` | boolean | 探活是否成功 |
| `data.status_code` | integer/null | 上游 HTTP 状态码（网络异常或超时时省略） |
| `data.latency_ms` | integer | 请求耗时（毫秒） |
| `data.message` | string | 结果或错误摘要 |
| `data.inherited_from` | string/null | 继承来源分组名或 `null` |
| `data.model_echo` | string | 仅 Chat/VL 成功时返回：上游回显或请求的模型名 |
| `data.reply_preview` | string | 仅 Chat/VL 成功时返回：回复正文前 80 字预览 |
| `data.has_reasoning` | boolean | 仅 Chat/VL 成功时返回：是否检测到思考链字段 |
| `data.embedding_dim` / `data.configured_dim` | integer | 仅 Embedding 成功时返回：实测向量维度与配置 `embedding_dim` |
| `data.warning` | string/null | 非致命告警（例如 Embedding 维度不匹配，或思考链占满输出导致空正文） |

---

## 9. 运行时监控接口 `/runtime`

### 9.1 `GET /runtime/concurrency` 查询并发池状态

读取**当前 worker / 当前事件循环**的并发池快照和内存压力历史；多进程之间不聚合，重启后清空。无请求体。需要统一鉴权。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `window` | query | string | 否 | `60s` | `60s/5m/30m`；其他字符串回退 `60s`，不返回 422 |

```bash
curl 'http://localhost:5019/runtime/concurrency?window=5m' -H 'Authorization: Bearer <API_KEY>'
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.updated_at` | datetime string | 快照生成时间，含服务器时区偏移 |
| `data.scope` | string | 固定 `single-process` |
| `data.summary.active` | integer | 下列汇总池的活跃令牌数之和，可能同一工作项占多个池 |
| `data.summary.capacity` | integer | 汇总池容量之和 |
| `data.summary.queued` | integer | 汇总池排队数之和 |
| `data.summary.hot_pools` | integer | 状态为 `pressure/saturated` 的汇总池数 |
| `data.summary.total_wait_p95_ms` | number | 汇总池端到端等待 P95 的最大值，不是分位数相加 |
| `data.pools` | object[] | 8 个展示的全局业务/模型池，加 `mineru_parse`、`global_pipeline` |
| `data.pools[].id/label/group` | string | 程序标识、中文名称、显示分组 |
| `data.pools[].scope` | string | `global` |
| `data.pools[].limit/active/queued/completed` | integer | 容量、当前持有量、等待数、累计释放令牌数（含执行失败后正常释放） |
| `data.pools[].gate_wait_p95_ms` | number | 最近最多 256 次取得令牌的当前闸门等待 P95，毫秒 |
| `data.pools[].total_wait_p95_ms` | number | 从工作项起点至取得当前闸门令牌的总等待 P95 |
| `data.pools[].status` | string | `idle/normal/pressure/saturated/offline` |
| `data.pools[].constraints` | string[] | 该池还依赖的其他池 ID |
| `data.pools[].tasks` | object[] | 正在持有令牌的工作项元数据；可有 `file_id/file_name/stage/field_id/rule_id/task_id/model/index`，各键按上下文存在 |
| `data.pools[].connected` | boolean | 仅管线和 MinerU 展示池输出，当前为 `true`；不是外部服务连通性探测 |
| `data.pools[].note` | string | 仅管线和 MinerU 池的调度说明 |
| `data.events` | object[] | 最近最多 20 个展示池事件，按新到旧排序；单文件池事件已过滤 |
| `data.events[].pool_id/type/at/context` | string/string/number/object | 池标识、事件类型（`queued/acquired/complete`）、Unix 秒、同 `tasks` 的上下文 |
| `data.events[].wait_ms` | number | 仅等待后取得令牌的 `acquired` 事件存在，为当前闸门等待毫秒数 |
| `data.history.window/window_seconds/bucket_seconds` | string/integer/integer | 实际窗口及其秒数、桶宽：`60s=1秒`、`5m=5秒`、`30m=30秒` |
| `data.history.interval_ms` | integer | 1000，后台每秒采样 |
| `data.history.retention_seconds` | integer | 1800，最多保留 30 分钟 |
| `data.history.windows` | string[] | `["60s","5m","30m"]` |
| `data.history.points` | (object/null)[] | 恒 60 桶，从旧到新；缺失采样左侧补 `null` |
| `data.history.points[].at/overall/pools` | number/integer/object | 该桶末次采样 Unix 时间、总压力百分比、池 ID 到百分比的映射；桶内取峰值 |

汇总池为 `global_llm/global_embedding/global_vl/global_rerank/global_table_validation/global_extraction/global_analysis/independent_analysis/mineru_parse`；`global_pipeline` 单独展示，不计入 summary。`task_table_validation/task_extraction/task_file_analysis/task_embedding` 仍限流，但不作为独立池卡片输出。状态顺序：未连接 `offline`；`active>=limit 且 queued>0` 为 `saturated`；`active=0` 为 `idle`；利用率至少 75% 或排队至少 2 为 `pressure`；其余 `normal`。

历史利用率按 `round(active / limit × 100)` 计算并限制在 0–100；overall 使用 summary 的活跃量/容量。历史按最近 60/300/1800 个采样点分桶，采样循环目标间隔为 1 秒，调度延迟时不应视为严格按墙钟每秒补点。三个 P95 字段不是请求耗时。

以下示例仅节选一个池和一个历史桶；实际 `pools` 包含上述 10 个池，`history.points` 恒 60 项。

```json
{"code":200,"message":"success","data":{"updated_at":"2026-11-25T16:00:00+08:00","scope":"single-process","summary":{"active":1,"capacity":66,"queued":0,"hot_pools":0,"total_wait_p95_ms":2.1},"pools":[{"id":"global_llm","label":"文本 LLM","group":"模型通道","scope":"global","limit":16,"active":1,"queued":0,"completed":4,"gate_wait_p95_ms":0.1,"total_wait_p95_ms":2.1,"status":"normal","constraints":[],"tasks":[{"file_id":"<FILE_ID>","stage":"extracting"}]}],"events":[],"history":{"window":"5m","window_seconds":300,"bucket_seconds":5,"interval_ms":1000,"retention_seconds":1800,"windows":["60s","5m","30m"],"points":[{"at":1795593600.0,"overall":2,"pools":{"global_llm":6}}]}}}
```

---

## 10. 业务调用日志接口 `/invocations`

记录正式上传、指定阶段重试和独立分析的**业务调用**，调试接口不记入此表。它与 `/log` 文本日志分开保存。模型逐次 token 计费、底层请求消息和 VL 图片不属于本接口保证返回的结构。所有接口需统一鉴权。

### 10.1 `GET /invocations` 分页查询调用日志

无请求体。按 `created_at DESC, log_id DESC` 排序。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `page` | query | integer | 否 | 1，≥1 | 页码 |
| `page_size` | query | integer | 否 | 20，1–100 | 每页条数 |
| `kind` | query | string | 否 | 空 | 精确过滤，当前业务写入 `file_parse/file_retry/independent_analysis` |
| `status` | query | string | 否 | 空 | 精确过滤，当前状态 `queued/running/complete/partial_failed/failed` |
| `q` | query | string | 否 | 空，最长 512 | 去首尾空白后，模糊匹配 file_name/file_id/task_id/log_id；`%/_` 作为普通文本 |
| `type_id` | query | string | 否 | 空 | 精确过滤文档类型 |

`kind/status` 是字符串过滤器，未知值通常查得空列表，不是枚举 422。没有 `file_id/model_type/start_time/end_time` 查询参数；查文件请用 `q`。

```bash
curl 'http://localhost:5019/invocations?page=1&page_size=20&kind=file_parse&status=complete&type_id=default' \
  -H 'Authorization: Bearer <API_KEY>'
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.items` | object[] | 业务调用摘要，字段见下表 |
| `data.total/page/page_size` | integer | 总条数、请求页码、页大小；没有 `total_pages` |

摘要结构同时用于详情接口：

| 摘要字段 | 类型 | 说明 |
|---|---|---|
| `log_id` | string | 调用日志 ID，当前生成 UUID 十六进制 32 位 |
| `kind/status` | string | 调用种类、业务执行状态 |
| `file_id/task_id/type_id` | string/null | 关联文件、独立分析调用编号、类型；不适用时可空。独立分析三种模式都会生成 task_id 且等于 log_id，只有 async 模式会创建可轮询的分析任务 |
| `file_name/file_size` | string/null、integer/null | 上传文件名称和字节数 |
| `mode/stage/source` | string/null | 来自保存参数的运行模式、重试阶段、独立分析来源 |
| `item_count` | integer | 保存参数中的 items 长度，文件调用通常为 0 |
| `biz_ids` | (string/null)[] | 各 item 的业务标识 |
| `created_at/updated_at` | datetime | 创建、最近更新时间 |
| `started_at/finished_at` | datetime/null | 业务执行开始、结束；在途时可为空 |
| `duration_ms` | integer | 从创建到结束的毫秒数，未结束则到当前时间；包含等待排队时间 |
| `error` | string/null | 本次调用错误摘要 |

```json
{"code":200,"message":"success","data":{"items":[{"log_id":"0123456789abcdef0123456789abcdef","kind":"file_parse","status":"complete","file_id":"<FILE_ID>","task_id":null,"type_id":"default","file_name":"report.pdf","file_size":1024,"mode":"async","stage":null,"source":null,"item_count":0,"biz_ids":[],"created_at":"2026-11-25T16:00:00","started_at":"2026-11-25T16:00:01","finished_at":"2026-11-25T16:00:04","updated_at":"2026-11-25T16:00:04","duration_ms":4000,"error":null}],"total":1,"page":1,"page_size":20}}
```

### 10.2 `GET /invocations/{log_id}` 查询调用详情

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `log_id` | path | string | 是 | 上述调用 ID；不存在返回 404 |

无查询参数和请求体。

```bash
curl 'http://localhost:5019/invocations/0123456789abcdef0123456789abcdef' -H 'Authorization: Bearer <API_KEY>'
```

`data` 包含 10.1 全部摘要字段，并增加：

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.request_input` | object/null | 按调用种类保存的原始业务输入，结构见下文；请求级模型密钥替换为 `***` |
| `data.parameters` | object/null | 本次调用参数（mode/stage/source/items 等，按调用种类变化） |
| `data.stage_times` | object | 文件调用的六阶段时间；无数据为 `{}` |
| `data.stage_times.<stage>.start/end` | datetime/null | 阶段起止时间；stage 为六阶段名 |
| `data.stage_times.<stage>.duration_ms` | integer/null | 文件调用结束后的快照包含此键；在途实时覆盖的阶段对象只含 start/end |
| `data.result` | object/null | 业务结果快照，可能含 extraction/analysis；尚未保存为 null |
| `data.progress` | string | 仅 queued/running 且关联文件仍存在时附加，文件实时进度 |

`request_input` 按调用种类区分：正式上传为 `{file:"xxx",query:[[键,值],...],form:[[键,值],...]}`，文件字节不写入日志；重试为 `{path:{file_id,stage},query:[[键,值],...]}`；独立分析为 `{body:原始JSON对象,raw_body:原始JSON字符串,query:[[键,值],...]}`。`parameters` 保存服务器解析后的参数；独立分析会包含请求模型的默认字段，和未补默认值的 `request_input.body` 不一定相同。

下例为**详情新增字段节选**，实际响应还含 10.1 的摘要字段。

```json
{"code":200,"message":"success","data":{"log_id":"0123456789abcdef0123456789abcdef","task_id":"0123456789abcdef0123456789abcdef","kind":"independent_analysis","status":"complete","request_input":{"body":{"mode":"sync","items":[{"type_id":"default","biz_id":"order-1","field_values":{"income":"100"}}]},"raw_body":"{\"mode\":\"sync\",\"items\":[{\"type_id\":\"default\",\"biz_id\":\"order-1\",\"field_values\":{\"income\":\"100\"}}]}","query":[]},"parameters":{"mode":"sync","source":"values","persist":false,"callback_url":null,"callback_mode":"full","rule_versions":{},"model_config":null,"items":[{"type_id":"default","biz_id":"order-1","file_id":null,"field_values":{"income":"100"},"rule_ids":null,"params":{}}]},"stage_times":{},"result":{"analysis":{"total_items":1,"items":[{"item_index":0,"biz_id":"order-1","type_id":"default","total":0,"succeeded":0,"failed":0,"results":[],"unknown_rule_ids":[],"error":null}]}}}}
```

上例假设 default 类型没有可执行规则，故 items 为 1 项而该项 total 为 0。

文件在途时阶段时间读 files 表，执行完成后读当次调用的稳定快照；后续文件删除或重试不应被当作覆盖原调用快照。独立分析含失败项/规则时日志可能为 `partial_failed`，需结合结果判断。

### 10.3 `GET /invocations/{log_id}/result.json` 下载结果快照

路径参数 `log_id`（string，必填），无查询参数和请求体。返回 `application/json` 原始 JSON，**不包 ResponseWrapper**。`Content-Disposition` 文件名为 `invocation-{log_id}.json`。

```bash
curl 'http://localhost:5019/invocations/0123456789abcdef0123456789abcdef/result.json' \
  -H 'Authorization: Bearer <API_KEY>' -o invocation-result.json
```

| 输出字段 | 类型 | 说明 |
|---|---|---|
| `extraction` | object[] | 仅当存储 result 含此键时输出，文件字段结果快照 |
| `analysis` | object[]/object | 仅当存储 result 含此键时输出，文件分析列表或独立分析批次结果 |

```json
{"extraction":[],"analysis":[]}
```

仅导出保存结果中的 `extraction/analysis` 两个键，不含调用摘要、原始输入、解析内容或阶段时间。没有日志返回 404；`result=null` 返回 409 `当前调用尚无可下载的结果`。

---

## 11. 日志接口 `/log`

日志接口读取 `logs/app_*.log` 文件，供前端日志页和运维排障。全部为只读接口。

日志等级合法值：`TRACE`、`DEBUG`、`INFO`、`SUCCESS`、`WARNING`、`ERROR`、`CRITICAL`。

### 11.1 `GET /log/files` 查询日志文件列表

列出 `logs/` 目录下的 `app_*.log` 文件，按修改时间倒序。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/log/files` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<object>` |
| 副作用 | 无 |

请求示例：

```bash
curl -H 'Authorization: Bearer <API_KEY>' "http://localhost:5019/log/files"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "current": "app_2026-08-07.log",
    "items": [
      {"name": "app_2026-08-07.log", "size": 20480, "modified_at": 1786087200.0}
    ]
  }
}
```

注意事项：无日志文件时 `current=null`、`items=[]`。

输出参数：

| 字段 | 类型 | 说明 |
|---|---|---|
| `data.current` | string/null | 最新文件名；无日志为 null |
| `data.items` | object[] | 按修改时间倒序 |
| `data.items[].name/size/modified_at` | string/integer/number | 文件名、字节数、修改时间 Unix 秒 |

### 11.2 `GET /log/recent` 查询最近日志

先取文件末尾 lines 行再按等级精确过滤，不向前补足。等级去空白并转大写；不是大于等于该等级。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/log/recent` |
| 请求体 | 无 |
| 响应 | `ResponseWrapper<{file,lines}>` |
| 副作用 | 无 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `file` | string | 否 | 最新日志 | 指定日志文件名，只允许 `logs` 目录下 `app_*.log` |
| `lines` | integer | 否 | `200` | 读取末尾行数，0-2000 |
| `level` | string | 否 | 空 | 指定日志等级；空不过滤 |

请求示例：

```bash
curl -H 'Authorization: Bearer <API_KEY>' "http://localhost:5019/log/recent?lines=100&level=ERROR"
```

响应示例：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "file": "app_2026-08-07.log",
    "lines": [
      {
        "file": "app_2026-08-07.log",
        "level": "ERROR",
        "line": "2026-08-07 09:33:00 | ERROR | default | 3f2a... | Pipeline 失败",
        "timestamp": "2026-08-07 09:33:00",
        "type_id": "default",
        "file_id": "3f2a...",
        "message": "Pipeline 失败",
        "offset": null
      }
    ]
  }
}
```

错误：

| 状态 | 条件 |
|---|---|
| `400` | 文件名不合法、日志等级不合法 |
| `404` | 指定日志文件不存在 |

输出参数（日志行也用于 stream）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `data.file` | string/null | 实际文件名；无日志为 null |
| `data.lines` | object[] | 过滤后的日志行；无日志或 lines=0 时为空 |
| `data.lines[].file/level/line` | string | 文件名、等级、无换行的完整原始行 |
| `data.lines[].timestamp` | string | 日志时间；无法解析旧格式时可能为空 |
| `data.lines[].type_id/file_id/message` | string | 类型、文件、消息；缺失上下文为 - |
| `data.lines[].offset` | integer/null | recent 和 stream 尾部回放为 null，stream 追加行是文件读取位置 |

### 11.3 `GET /log/stream` 实时日志流

以 SSE 实时推送日志。连接建立后先回放末尾 `tail` 行，然后持续读取追加内容。未指定 `file` 时会跟随最新日志文件，日志轮转时自动切换。

| 项 | 说明 |
|---|---|
| 方法 | `GET` |
| 路径 | `/log/stream` |
| 请求体 | 无 |
| 响应 | `text/event-stream` |
| 副作用 | 无 |

查询参数：

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|:--:|---|---|
| `file` | string | 否 | 最新日志 | 指定日志文件；不传则跟随最新 |
| `tail` | integer | 否 | `200` | 建连时回放末尾行数，0-2000 |
| `level` | string | 否 | 空 | 日志等级过滤 |

请求示例：

```bash
curl -H 'Authorization: Bearer <API_KEY>' -N "http://localhost:5019/log/stream?tail=50&level=INFO"
```

事件示例：

```text
event: ready
data: {"file":"app_2026-08-07.log","message":"日志连接已建立"}

event: line
data: {"file":"app_2026-08-07.log","level":"INFO","line":"...","timestamp":"...","type_id":"default","file_id":"-","message":"...","offset":1234}

event: heartbeat
data: {"file":"app_2026-08-07.log","ts":12345.123}
```

事件类型：

| 事件 | 说明 |
|---|---|
| `ready` | 连接建立；无日志文件时也会返回 ready |
| `line` | 一行日志 |
| `rotated` | 未指定 `file` 时检测到最新日志文件变化并切换 |
| `heartbeat` | 心跳，默认约 15 秒一次 |

---


SSE 输出参数：

| 事件 | data 字段 | 类型 / 说明 |
|---|---|---|
| `ready` | `file,message` | string/null、string；无日志时 file=null，仍保持连接 |
| `line` | `file,level,line,timestamp,type_id,file_id,message,offset` | 与 11.2 日志行相同 |
| `rotated` | `file,message` | string，新文件名和提示；仅未指定 file 时跟随最新文件 |
| `heartbeat` | `file,ts` | string/null、number；ts 为 time.monotonic() 单调秒数，不能转换成日期 |
| `auth_required` | `message` | string，当前为“登录已过期”；Cookie、Key 或 IP 身份失效时发出并结束 |

```text
event: auth_required
data: {"message":"登录已过期"}
```

约每 0.8 秒检查新增日志、约每 15 秒心跳。指定文件截短后从头读取；无业务 done 事件、同步/异步执行模式或断点重放保证。tail/lines 超出 0–2000 返回 422，非法等级/文件名 400，指定文件不存在 404。

## 12. 异步回调契约

### 12.1 适用接口、投递与时序

| 接口 | callback_url 位置 | 生效模式 | 身份标识 |
|---|---|---|---|
| POST /file/parse | query | async、sync | file_id |
| POST /file/{file_id}/retry/{stage}，含 extracting/analyzing 快捷入口 | query | async、sync | file_id |
| POST /analysis/run | JSON body | 仅 async | task_id |

stream 模式不发 HTTP 回调；文件模式的 sync 也会等待已配置的回调发送后继续，因此回调不限于异步任务。callback_mode 在文件接口是 query，在独立分析是 JSON body，枚举 full（默认）/simple。

| 项 | 当前实现 |
|---|---|
| 请求 | 后端向 callback_url 逐次发 HTTP POST，Content-Type 为 application/json |
| 超时 | 每次读取当前配置快照 callback.timeout，模型默认 2.5 秒；这是 httpx 客户端超时设置 |
| 网络异常 | 捕获并记 warning，不改变主任务结果 |
| 接收端 4xx/5xx | 当前不调用 raise_for_status，只记录响应状态码，不重试 |
| 可靠性 | 无持久投递队列、补发、签名、重试或必达承诺；接收端应以文件/任务查询接口补齐结果 |
| 等待方式 | 每次 POST 被 await；接收端慢会累积任务耗时，异常被吞并不代表零延迟 |
| full | 推送入口、逐项、阶段/任务汇总及终态 |
| simple | 跳过 field_done/rule_done，保留所有入口、阶段/任务汇总与失败终态 |

仅在管线实际开始后才发 parsing 等入口；等待全局并发槽期间可能只有数据库 queued 状态而没有回调。进程停止、请求取消或后台调度前失败不保证产生 stage_failed。普通执行异常由管线记录 *_failed 再尝试发送 stage_failed。

### 12.2 文件管线回调信封

| 字段 | 类型 | 是否出现 | 说明 |
|---|---|---|---|
| file_id | string | 恒有 | 文件 ID |
| status | string | 恒有 | 六阶段名、complete 或当前阶段的 *_failed |
| event | string | 事件型才有 | field_done、rule_done、stage_done、stage_failed；入口与 complete 省略 |
| data | object | event 非空且实际传入数据时 | 不统一补 null；embedding 的 stage_done 没有此键 |

入口与成功终态示例：

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","status":"extracting"}
```

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","status":"complete"}
```

field_done.data 字段表（simple 跳过此事件，stage_done.results 中仍有同形项）：

| 字段 | 类型 | 说明 |
|---|---|---|
| field_id | string | 字段 ID |
| version | integer | 本次所选字段配置版本 |
| field_name | string | 本次配置中的字段名 |
| value | string | 抽取值；此处名为 value，查询接口名为 extracted_value |
| reason | string | 抽取理由或失败原因 |
| pages | integer[] | 模型自报页码；无则 [] |
| source_pages | integer[] | 可用页码；模型页优先、程序页兜底，恒存在可为 [] |
| source_refs | object/null | 该字段的溯源结构，见附录 |
| success | boolean | 此项是否成功；false 不一定使整个文件失败 |
| index | integer | 字段配置序号，从 1 开始；先普通字段组、后进阶字段组 |
| total | integer | 本文件启用字段总数 |

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","status":"extracting","event":"field_done","data":{"field_id":"company_name","version":2,"field_name":"公司名称","value":"示例公司","reason":"正文第一页列示","pages":[1],"source_pages":[1],"source_refs":null,"success":true,"index":1,"total":2}}
```

rule_done.data 字段表：

| 字段 | 类型 | 说明 |
|---|---|---|
| rule_id | string | 规则 ID |
| version | integer | 本次所选规则配置版本 |
| rule_name | string | 规则名 |
| rule_type | string | judge/calc/custom |
| result | string | 规则结果；此处名为 result，文件查询中名为 result_value |
| reason | string | 判断/计算/生成理由或失败原因 |
| input_values | object<string,string> | 规则实际使用的依赖字段值 |
| source_refs | object/null | 依赖字段及网络搜索等溯源 |
| success | boolean | 单项成功标志 |
| index | integer | 按 priority、rule_id 排序的规则序号，从 1 开始 |
| total | integer | 本文件启用规则总数 |

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","status":"analyzing","event":"rule_done","data":{"rule_id":"profit_positive","version":1,"rule_name":"是否盈利","rule_type":"judge","result":"true","reason":"净利润大于零","input_values":{"net_profit":"5000000"},"source_refs":null,"success":true,"index":1,"total":1}}
```

字段组内并发，field_done 按完成顺序推送，因此 index 不保证单调；stage_done.results 按配置序排列。文件规则并发计算后按配置序逐项保存与推送，rule_done 的 index 顺序固定。每个正常字段结果在保存 commit 后推送；规则有落库失败降级路径，success=false 的失败项不应被理解为已经可靠保存了所有业务内容。

### 12.3 stage_done 完整负载

| status | data 字段 | 类型与说明 | 提交时序 |
|---|---|---|---|
| parsing | content | string，完整 Markdown 全文；不是 GET /file/{id}/content 的按页数组 | 解析结果保存 commit 后 |
| parsing | middle_json | string，MinerU 原始布局 JSON 的字符串形式，可为空 | 同上 |
| parsing | page_mapping | object[]，全文位置到 PDF 页码/bbox 映射；无映射 [] | 同上 |
| tableing | total、tables | integer、object[]，本次全部表格 | 表格及本阶段结束时间提交后 |
| chunking | total、chunks | integer、object[]，本次全部分块 | 分块及本阶段结束时间提交后 |
| embedding | 无 data 键 | 只表示完成；类型关闭 embedding 时也发送相同信号 | 本阶段结束时间提交后 |
| extracting | total、succeeded、failed、results | integer、integer、integer、field_done.data[] | 字段结果保存后；此回调早于管线写 end_extracting_time |
| analyzing | total、succeeded、failed、results | integer、integer、integer、rule_done.data[] | 结果提交并将 progress 置 complete 后；早于管线写 end_analyzing_time |

parsing.page_mapping[] 结构：

| 字段 | 类型 | 说明 |
|---|---|---|
| start_pos | integer | Markdown 字符起点，从 0 开始 |
| end_pos | integer | 探针终点，不含；不是整页结尾 |
| page_num | integer | PDF 页码，从 1 开始 |
| bbox | number[4]，可省略 | [x0,y0,x1,y1] 原始页坐标；人工分界锚可能无框 |
| page_size | number[2]，可省略 | [width,height]，用于线性缩放 |

tableing.tables[] 比 GET /file/{id}/tables 额外带位置字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| file_id | string | 文件 ID |
| table_index | integer | 表格序号，从 1 开始 |
| total_table | integer | 表格总数 |
| table_name | string | 表名 |
| table_content | string | HTML 表格 |
| start_pos | integer | 表格在原 Markdown 中的字符起点 |
| end_pos | integer | 字符终点，不含该位置 |
| page_num | string | 页码字符串，可为空/跨页范围 |

chunking.chunks[] 比 GET /file/{id}/chunks 额外带位置字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| file_id | string | 文件 ID |
| chunk_id | string | 分块 ID |
| chunk_index | integer | 分块序号，从 0 开始 |
| total_chunks | integer | 总分块数 |
| chunk_content | string | 分块正文，表格可能前缀表名 |
| start_pos | integer | 原 Markdown 字符起点，不包含程序添加的表名前缀 |
| end_pos | integer | 原 Markdown 字符终点，不含该位置 |
| page_num | string | 页码字符串，可为空/跨页范围 |

汇总和无数据事件示例：

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","status":"extracting","event":"stage_done","data":{"total":1,"succeeded":1,"failed":0,"results":[{"field_id":"company_name","version":1,"field_name":"公司名称","value":"示例公司","reason":"第一页列示","pages":[1],"source_pages":[1],"source_refs":null,"success":true,"index":1,"total":1}]}}
```

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","status":"embedding","event":"stage_done"}
```

stage_failed.data 只有 stage、error 两个 string 字段。失败后不继续后续阶段，也不发成功终态 complete；若服务已发 stage_done，随后管线提交阶段结束时间等操作又失败，可能先收到 stage_done 再收到 stage_failed，应以终态查询为准：

```json
{"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","status":"extracting_failed","event":"stage_failed","data":{"stage":"extracting","error":"TimeoutError: 处理超时"}}
```

完整顺序是每阶段入口 → 对应 stage_done，extracting/analyzing 中间 full 才有逐项事件，最后 complete。simple 的 results 仍完整；没有字段或规则时汇总 total/succeeded/failed 均为 0，results=[]。

### 12.4 独立分析任务回调

独立分析仅 mode=async 且给出 callback_url 时 POST；sync 不发回调。身份为 task_id，而不是文件管线的 file_id。外层为 {task_id,status,event?,data?}。

| event | status | data |
|---|---|---|
| 省略 | analyzing | 省略，表示后台任务开始 |
| rule_done | analyzing | 规则结果、index/total，加 item_index/biz_id；simple 跳过 |
| task_done | complete | 等同 sync 的业务 data，即 {total_items,items}，不再套 code/message/data |
| task_failed | analysis_failed | {error:string}，任务级执行异常 |

rule_done.data 在上方规则表基础上额外有 item_index（integer，从 0 开始，原请求 items 下标）和 biz_id（string，调用方标识）。同一 item 的 index 从 1 开始；items/规则均可并发，逐项回调可以交错，聚合 items 按请求序、results 按配置序排列。未知规则 ID 记入 items[].unknown_rule_ids；单项校验失败写 items[].error；单规则执行失败写 results[].success=false。上述情况仍可走 task_done，不能只看任务终态判断所有业务项成功；只有任务级异常才走 task_failed。

```json
{"task_id":"f1c84dc5a2be4c1faf76041691b108ff","status":"analyzing","event":"rule_done","data":{"item_index":0,"biz_id":"ORDER-001","rule_id":"profit_positive","version":1,"rule_name":"是否盈利","rule_type":"judge","result":"true","reason":"净利润大于零","input_values":{"net_profit":"5000000"},"source_refs":null,"success":true,"index":1,"total":1}}
```

```json
{"task_id":"f1c84dc5a2be4c1faf76041691b108ff","status":"complete","event":"task_done","data":{"total_items":1,"items":[{"item_index":0,"biz_id":"ORDER-001","type_id":"default","total":0,"succeeded":0,"failed":0,"results":[],"unknown_rule_ids":[],"error":null}]}}
```

上例 task_done 单独展示“该 item 无匹配规则”的情况，不是前一个 rule_done 的后续。回调缺失时用 GET /analysis/tasks/{task_id} 轮询；任务存储的保留期限、字段与清理边界见该接口。source=file 与 persist=true 可写文件分析结果，但仍用 task_id 回调，且不修改文件管线 progress。

---

## 13. SSE 流式事件契约

### 13.1 传输格式与流分类

命名 SSE 的一条消息以空行结束，data 是单行 JSON，不能按网络 TCP 分包直接调用 JSON.parse：

```text
event: complete
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"complete","message":"文件处理完成"}

```

| 接口 | 触发方式 | 事件协议 |
|---|---|---|
| POST /file/parse | multipart，query mode=stream | 本章 13.2 文件管线事件 |
| POST /file/{file_id}/retry/{stage}，含 extracting/analyzing | 可选 JSON，query mode=stream | 本章 13.2，先 resume 后选定阶段及下游 |
| POST /extraction/test/stream | JSON | 调试事件，详见 4.7 |
| POST /analysis/test/stream | JSON | 调试事件，详见 5.7 |
| POST /analysis/run | JSON mode=stream | 本章 13.3 的 task_id 信封 |
| GET /log/stream | query | 日志事件，详见第 11 章 |
| POST /agent/stream | JSON | data 中 type 字段表示消息类型，不采用上述命名 event 作为分类；见智能配置助手接口 |

使用 curl -N 关闭客户端缓冲。POST 流需要 fetch/支持 POST 的 SSE 客户端；浏览器原生 EventSource 只能 GET。文件与调试流设置 Cache-Control:no-cache、Connection:keep-alive、X-Accel-Buffering:no。建立响应前的鉴权/校验失败仍是 HTTP JSON 错误；HTTP 200 建流后须读 error/task_failed 等事件判断失败。

没有通用的 SSE id、Last-Event-ID 补发或自动恢复约定；断线后查询文件/任务接口判断已落库状态，不能把关闭连接当成 complete。文件/独立分析流不是无限心跳流，长阶段可能暂时无事件，排队等待也可能无事件。

### 13.2 文件管线事件与字段

适用于上传流与所有阶段重试流。每个事件 data 都有 file_id（string）、stage（string，与事件名一致）、message（string，人类可读文本）；下表只列其余字段。完整流程按表序执行，embedding_skipped 与正常 embedding/Milvus 子步骤二选一；重试从 resume 跳到所选阶段。

| event | 额外字段 | 语义 |
|---|---|---|
| resume | completed_stages:string[]、resume_stage:string | 只在重试流出现；列出起点之前的阶段，不代表重新校验过其产物完整性 |
| parsing_start | 无 | 开始 MinerU 解析 |
| parsing | content_length:integer | MinerU 返回并完成映射构建；长度为 Markdown 字符数 |
| content_saved | 无 | 解析内容已保存 |
| md_content | content:string | 完整 Markdown 文本；不携带 middle_json/page_mapping |
| tableing_start | 无 | 表名识别开始 |
| tableing | table_count:integer | 表格保存与本阶段时间提交后 |
| chunking_start | 无 | 分块开始 |
| chunking | chunk_count:integer | 分块计算完成，尚未执行 save_chunks |
| chunks_saving | 无 | 开始保存分块 |
| chunks_saved | 无 | save_chunks 已完成；管线随后更新 end_chunking_time |
| embedding_start | 无 | 进入向量化阶段 |
| embedding_skipped | 无 | 类型配置 enable_embedding=0；仍继续 extracting |
| embedding | embedding_count:integer | 向量计算完成，尚未提交 Milvus |
| milvus_submitting | 无 | 开始向量写入 |
| milvus_submitted | 无 | 向量写入结束；管线随后更新结束时间 |
| tasks_loading | 无 | 准备抽取/分析任务 |
| tasks_loaded | 无 | 进入抽取阶段；事件不含任务配置数组 |
| extraction_start | 无 | 字段提取开始 |
| field_extracted | 见下表 | 单字段完成，按字段完成顺序推送 |
| extraction | 无 | 字段服务返回；管线随后更新 end_extracting_time |
| analysis_start | 无 | 逻辑分析开始 |
| rule_analyzed | 见下表 | 单规则完成，按 priority、rule_id 配置序推送 |
| analysis | 无 | 规则服务返回；管线随后更新 complete/结束时间 |
| complete | 无 | 成功走到管线末尾，完成状态已提交 |
| error | 无 | message 为格式化异常；文件按当前阶段写为 *_failed，之后结束流 |

真实规则事件名是 rule_analyzed，当前源码不发送 rule_evaluated；也没有名为 extracting/analyzing 的管线 SSE 事件。不要把 progress 数据库状态直接当作 event 名。

field_extracted 的附加字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| field_id | string | 字段 ID |
| field_name | string | 字段名称 |
| extracted_value | string | 抽取值；回调里对应 value |
| reason | string | 理由或失败原因 |
| success | boolean | 单字段执行成功标志 |
| current | integer | 配置序号，从 1 开始；并发完成时不保证递增 |
| total | integer | 启用字段数 |

rule_analyzed 的附加字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| rule_id | string | 规则 ID |
| rule_name | string | 规则名称 |
| rule_type | string | judge/calc/custom |
| result_value | string | 规则结果；回调里对应 result |
| input_values | object<string,string> | 实际依赖字段值 |
| reason | string | 理由或失败原因 |
| success | boolean | 单规则执行成功标志 |
| current | integer | 按配置序的序号，从 1 开始 |
| total | integer | 启用规则数 |

当前管线包装层不转发字段服务中的 version/pages/source_pages/source_refs，也不转发规则 version/source_refs；如需这些字段，在事件完成后查询 GET /file/{file_id}/extraction、/analysis，版本映射查询 /detail。不能把底层服务结果的所有键都写成管线 SSE 契约。

典型顺序（其中 *N、*M 为可出现零次或多次）：

```text
parsing_start → parsing → content_saved → md_content
tableing_start → tableing
chunking_start → chunking → chunks_saving → chunks_saved
embedding_start → embedding → milvus_submitting → milvus_submitted
  或 embedding_start → embedding_skipped
tasks_loading → tasks_loaded → extraction_start → field_extracted*N → extraction
analysis_start → rule_analyzed*M → analysis → complete
```

请求与字段/规则事件示例：

```bash
curl -N -X POST "http://localhost:5019/file/parse?mode=stream&type_id=default" -H "Authorization: Bearer <API_KEY>" -F "file=@report.pdf"
```

```text
event: field_extracted
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"field_extracted","message":"字段提取完成: 净利润","field_id":"net_profit","field_name":"净利润","extracted_value":"5000000","reason":"利润表列示","success":true,"current":1,"total":1}

event: rule_analyzed
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"rule_analyzed","message":"规则分析完成: 是否盈利","rule_id":"profit_positive","rule_name":"是否盈利","rule_type":"judge","result_value":"true","input_values":{"net_profit":"5000000"},"reason":"净利润大于零","success":true,"current":1,"total":1}

```

失败示例：

```text
event: error
data: {"file_id":"3f2a7d4b0c2e45a98e0d6a5c1b8f9340","stage":"error","message":"ValueError: 缺少分块数据，无法从 embedding 阶段开始"}

```

单项 success=false 仍可能继续并最终 complete；这是文件级管线完成与单项成功两个不同层次。

### 13.3 独立分析流

与独立分析回调共用 {task_id,status,event?,data?}，外层 SSE event 再重复一次事件名。start 的 analyzing 不含内层 event/data；其余在内层也有 event。

| SSE event | status | data 结构 |
|---|---|---|
| analyzing | analyzing | 无内层 data，表示任务开始 |
| rule_done | analyzing | 与第 12.4 节 rule_done 相同，含版本、index/total、item_index/biz_id |
| task_done | complete | {total_items,items}；业务结果结构同 sync 的 data |
| task_failed | analysis_failed | {error:string}；此后终止流 |

```text
event: analyzing
data: {"task_id":"f1c84dc5a2be4c1faf76041691b108ff","status":"analyzing"}

event: task_done
data: {"task_id":"f1c84dc5a2be4c1faf76041691b108ff","status":"complete","event":"task_done","data":{"total_items":1,"items":[{"item_index":0,"biz_id":"ORDER-001","type_id":"default","total":0,"succeeded":0,"failed":0,"results":[],"unknown_rule_ids":[],"error":null}]}}

```

callback_mode=simple 对 stream 不生效：独立分析流仍会发送 rule_done。此流生成的 task_id 用于该流及调用日志关联；任务轮询接口主要服务 async 模式，不保证能查询 sync/stream 的任务 ID，详见 5.8。

### 13.4 调试、日志与助手流

字段调试依配置分支可能产生：resolved_refs、search_results（复数）、match_llm、hybrid_start/hybrid_item_start/hybrid_item_progress/hybrid_item_done/hybrid_done、prompt、llm_reasoning_delta、llm_delta、llm_response、result、retry、done、error；VL 分支另有 pdf_loaded、progressive_batch、locate_locate/locate_extract 等定位进度。普通检索/LLM、混合通道、VL 的事件负载不同，不能要求每次都产生同样序列。字段调试包装器在每个 data 中增加 version。详细字段表及分支示例见 4.7。

分析调试可能产生：extraction_started/extraction_field/extraction_done（临时重抽依赖）、input_values、resolved_expression、web_search、prompt、llm_reasoning_delta、llm_delta、llm_response、result、done、error；每个 data 中同样补规则 version。calc 无 LLM 增量，详细负载见 5.7。

日志流使用 ready、line、rotated、heartbeat、auth_required。会话失效、Key 撤销/过期或 IP 白名单撤销可发送 auth_required 后结束；日志流无文件管线 complete。助手流按每行 data 中的 type 分派，格式与命名 SSE 不同；其输入、工具动作与终态见助手接口章节。

---

## 14. 枚举与关键结构速查

### 14.1 枚举

| 枚举 / 配置键 | 取值 | 使用位置 |
|---|---|---|
| `SourceType` | `table` / `text` / `vl` | 字段 source_type |
| `TableMatchType` | `exact` / `fuzzy` / `contains` / `llm` | 表格匹配；章节匹配复用这些字符串 |
| `SearchType` | `context` / `section` / `rule` / `chunk_db` / `bm25` / `vector_db` / `page` / `hybrid` | 字段 search_type |
| `VLMethod` | `vl_model` / `vl_progressive` / `vl_locate` | VL 方法 |
| `RuleType` | `judge` / `calc` / `custom` | 分析规则 |
| `AnalysisRunMode` | `sync` / `async` / `stream` | 独立分析运行方式；文件接口支持相同三种字符串 |
| `AnalysisRunSource` | `values` / `file` | 独立分析数据来源 |
| `CallbackMode` | `full` / `simple` | simple 跳过 field_done / rule_done，保留阶段 / 任务终态 |
| `hybrid.strategy` | `union` / `fallback` | 顺序执行各检索通道并合并证据 / 采用首个命中通道 |
| `hybrid.items[].status` | `pending` / `running` / `matched` / `empty` / `error` / `skipped` | 混合检索调试通道状态 |

### 14.2 `source_refs` 结构要点

来源布局可以并存：普通 text 是 label → ref[]；table 用 `_tables`；VL 用 `_vl`；hybrid 可同时含文本 label、`_tables` 和 `_hybrid`。不要因发现 `_tables` 就提前停止遍历其它文本引用。

```json
{"公司名称":[{"type":"context","start_pos":120,"end_pos":260,"page_num":"1","text":"公司名称：示例科技有限公司","bboxes":[{"page_num":1,"bbox":[88,72,507,96],"page_size":[595,842]}]}],"_texts":{"公司名称":"【第1页】公司名称：示例科技有限公司"}}
```

```json
{"_tables":[{"type":"table","table_index":1,"table_name":"资产负债表","start_pos":5120,"end_pos":6890,"page_num":"12","text":"表格名称: 资产负债表\n<table>...</table>"}],"_texts":{"资产负债表":"【第12页】表格名称: 资产负债表\n<table>...</table>"}}
```

```json
{"_vl":{"method":"vl_locate","total_pages":48,"target_pages":[12,13,14,15],"pages_capped":false,"key_pages":[12,13],"vl_total_tokens":8421}}
```

| 键 | 类型 | 说明 |
|---|---|---|
| `label` | ref[] | 检索命中；page label 固定 page_content；union 的文本 ref label 可带通道 id 前缀 |
| `_tables` | ref[] | 表格命中，虽然有下划线前缀仍属于真实引用 |
| `_texts` | object | 真正注入占位符的各路文本；可能受字符 / Token 预算裁剪 |
| `_vl` | object | 视觉来源，真实已查看页用 key_pages；target_pages 是候选扫描范围 |
| `_hybrid` | object | strategy/items/可选 selected_item，含每路命中与采用情况 |
| `_resolved_refs`、`_page_link`、`_hybrid_page_links`、`_empty_refs` | object/array 等 | 进阶字段解析与页码联动溯源；不要当作 ref 数组 |
| `_params` | object | 实参渲染溯源 |
| `_web_search` | object | 分析规则外部网页来源，不是 PDF 页码 |

分析 source_refs 通常再包一层 `field_id → 字段source_refs`，联网时另有 `_web_search`。来源与页码的完整结构见附录溯源手册。

### 14.3 `pages` 与 `source_pages`

| 字段 | 类型 | 来源 | 是否落库 |
|---|---|---|:--:|
| `pages` | integer[] | 模型自报参考页；text/table 的 LLM 可返回；VL、use_llm=0、未返回时 [] | 是，列名 model_pages |
| `source_pages` | integer[] | 有有效 pages 优先采用，否则遍历真实 ref；均无页码时 [] | 否，输出时派生 |

二者是从 1 开始的已展开整数数组。模型自报的单区间最多完整展开 50 页，超限只取起始页；旧 ref.page_num 范围字符串最多取前 5 页，真实逐页 bboxes / page_nums 不受该限制。普通 text/table 的单字段调试 SSE result 只含 pages，VL 调试 result 可能不含二者，不能把结果查询接口的完整结构直接套到所有调试事件。

### 14.4 占位符规则

| 占位符 | 使用位置 | 说明 |
|---|---|---|
| `<search_result>标签</search_result>` | text/table 最终提取 prompt | use_llm!=0 时必需；label 必须与对应检索结果匹配 |
| `<search_result>page_content</search_result>` | 文本 page 检索 | 固定 label；文本 page_range 仅支持单页或连续区间 |
| `<search_result>混合检索结果</search_result>` | hybrid 提取 prompt | 固定 label，已保存字段会校验 |
| `<field_result>field_id</field_result>` | 分析表达式、进阶字段配置 | 用普通字段抽取值替换 |
| `<param>param_key</param>` | 字段 / 规则配置中的字符串 | 文档类型实参替换，先于字段引用解析 |
| `<web_search_result/>` | 启用 web_search 的 judge/custom | 注入联网结果 |
| `{table_list}` / `{section_list}` | 自定义 LLM 匹配模板 | 分别为表格 / 章节候选列表，非空自定义模板必须含对应占位符 |

---

## 15. 附录

本节补充规则配法、全局配置、提取检索配置、溯源、数据库结构、枚举和 MinerU 集成。接口调用请结合第 3–11、16–17 章；异步回调与流式事件见第 12–13 章。

### 15.1 附录导航

| 小节 | 内容 |
|---|---|
| 15.2 | 逻辑分析规则、依赖、网络搜索与场景示例 |
| 15.3 | config.yaml 全部分组、内置默认值和约束 |
| 15.4 | table/text/vl 字段提取配置与示例 |
| 15.5 | source_refs、模型页码、可用页码与定位 |
| 15.6 | 当前 16 张 MySQL 表、JSON 字段、Milvus 与 SQL |
| 15.7 | 枚举和处理状态机 |
| 15.8 | MinerU 请求协议、解析结果和页码映射 |


### 15.2 逻辑分析配置手册

> 对应服务版本 0.3.0

逻辑分析是六阶段管线的最后一环（`analyzing`），在字段提取（`extracting`）之后运行：它读取该文件已提取的字段值，按规则做**二次判断或计算**，把结论写入 `analysis_result`。本手册讲「怎么配规则」——按任务组织的配方、可直接套用的 JSON、以及排查清单。

- 接口签名、请求/响应字段、状态码：见第 5 节。
- `source_refs` 溯源结构（含 `_web_search`）：见第 15.5 节。
- 全局参数（`analysis` / `web_search` 节）：见第 15.3 节。
- 字段提取怎么配（judge/calc 依赖的字段从哪来）：见第 15.4 节。

---

#### 1. 概览：三类规则与心智模型

一条分析规则（`analysis_rule`）= 一个 `expression` 表达式 + 若干依赖字段（`depend_fields`）。表达式里用 `<field_result>字段ID</field_result>` 占位符引用提取结果，执行前会被替换成真实值，再交给对应引擎处理。

| 规则类型 | 引擎 | 产出 | 典型用途 |
|---|---|---|---|
| `judge` | LLM 判断 | 通常为 `"true"` / `"false"` 字符串 + 理由；非标准模型输出也可能原样归一化后返回 | 是否达标、是否盈利、是否存在风险等条件判断 |
| `calc` | `numexpr` 数学计算 | 数值字符串（默认保留 2 位小数）+ 计算式 | 利润率、负债率、净资产等比率/差值 |
| `custom` | LLM 自由生成 | 先输出 `reason` 再输出 `value`，返回 `{reason, value}`；格式化时 `value` 为结构化 JSON 字符串 | 摘要、要素归纳、结构化抽取等开放式产出 |

数据流：

```
extraction_field  →  extraction_result   （提取值，本手册的输入）
                          ↓ 被 <field_result> 引用
analysis_rule     →  analysis_result     （判断/计算结论，本手册的产出）
```

规则按 type_id 隔离；管线读取同类型启用规则并发计算，再按配置顺序落库/发送回调；独立分析显式 rule_ids 可执行禁用规则。priority 是排序依据，不是规则间依赖关系。不同类型的规则互不共享（跨类型复制参见本文内 [第 11 节](#11-跨类型复制的占位符重映射)）。

---

#### 2. 占位符与依赖（核心机制）

##### 2.1 `<field_result>` 字段占位符

**格式**：`<field_result>字段ID</field_result>`，`字段ID` 即某条 `extraction_field` 的 `field_id`。

**渲染规则**：执行前逐个替换——

- 命中且提取值非空 → 替换为该字段的提取值；
- 未命中或提取值为空 → 替换为提示文本 `（未找到字段 '字段ID' 的提取结果）`。

> 替换使用运行时的完整字段映射，不限于 `depend_fields`：管线、`source=file` 和默认调试使用文件全部已落库提取结果；`source=values` 使用本 item 全部 field_values；`re_extract=true` 调试使用本次临时提取计划产出的字段。遗漏在 depend_fields 外的字段通常不会被临时重提取，因此建议把 expression/web_search.query 引用的每个字段都列进 depend_fields（原因参见本文内 2.2）。

**校验**：expression 非空时必须含至少一个 field_result 占位符，否则保存返回 422；当前校验器放过空字符串，但空表达式通常没有有效执行意义。

##### 2.2 `depend_fields` 的作用

`depend_fields` 是一个字段 ID 列表，声明本规则依赖哪些提取字段。它不参与占位符替换，但决定四件事：

1. **取值与留痕**：结果里的 `input_values` 只记录 `depend_fields` 列出的字段值，便于回溯规则「吃进了什么」。
2. **依赖校验**（参见本文内 2.3）：只对 `depend_fields` 里的字段做「是否为空 / 是否为数字」检查。
3. **溯源收集**：把这些字段的 `source_refs`（命中页码、bbox 等）挂进分析结果，供前端定位。
4. **独立分析的门控**：`/analysis/run` 独立执行时，未点名 `rule_ids` 的情况下，只有 `depend_fields` 被外部输入的键**完整覆盖**的规则才会跑（参见本文内 [7.2](#7-2-独立分析-/analysis/run)）。

**结论**：把 `expression`（以及 `web_search.query`）中引用到的每一个 `<field_result>` 字段都写进 `depend_fields`，否则校验、留痕、溯源、独立执行会漏掉它。

##### 2.3 依赖值校验：规则何时被「跳过」

保存规则不校验依赖值，但**执行时**会对 `depend_fields` 逐个检查，决定是否跳过：

| 场景 | judge / custom | calc |
|---|---|---|
| `depend_fields` 为空 | 直接通过 | 直接通过 |
| 所有依赖字段都为空 | **跳过**，理由「所有依赖字段均为空: …」 | **跳过**，同左 |
| 至少一个非空 | 通过 | 还需**至少一个是有效数字**，否则跳过（理由列出空字段/非数字字段） |

已被选中但依赖值校验失败的规则仍产出一条空结果（`result_value/result=""`，`reason` 为失败原因，`success=false`）；管线和 persist=true 会写库，full 回调会推送逐项结果，simple 跳过逐项回调。未点名 rule_ids 而因缺键未通过独立分析门控的规则则完全不进入结果。校验较宽松：judge/custom 只要有一个依赖非空就会执行，calc 还需至少一个依赖匹配数字规则；这不保证公式里的其它引用都可用。

---

#### 3. judge 判断规则

用 LLM 对表达式描述的条件做真/假判断，产出 `"true"` / `"false"` 及理由。

##### 基础结构

```json
{
  "rule_id": "revenue_qualified",
  "type_id": "financial_report",
  "rule_name": "营收达标判断",
  "rule_type": "judge",
  "expression": "公司营业总收入为 <field_result>total_revenue</field_result> 元。\n\n请判断：该公司营业总收入是否超过 1000 万元（10000000 元）？",
  "depend_fields": ["total_revenue"],
  "priority": 0
}
```

| 字段 | 必填 | 说明 |
|---|:--:|---|
| `rule_id` | 是 | 唯一标识，`^[a-zA-Z0-9_]+$`，最长 100，**全局唯一** |
| `type_id` | 否 | 归属文档类型，默认 `default` |
| `rule_name` | 是 | 显示名，最长 200 |
| `rule_type` | 是 | 固定 `"judge"` |
| `expression` | 是 | 判断提示词，**须含至少一个 `<field_result>`** |
| `system_prompt` | 否 | 作为 system message 调控 LLM 口径（judge / custom 用）；calc 忽略 |
| `depend_fields` | 否 | 依赖字段 ID 列表（参见本文内 2.2） |
| `web_search` | 否 | 联网检索（judge / custom 可用，参见本文内 [第 6 节](#6-websearch-网络搜索-judge-与-custom)） |
| `enabled` | 否 | 1 启用 / 0 停用，默认 1 |
| `priority` | 否 | 配置顺序，默认 0；规则可并发计算 |

##### 工作原理（重要）

你只需在 `expression` 里用**自然语言**把「已知条件 + 要判断什么」写清楚。系统会在发给 LLM 前**自动追加**一段固定的 JSON 输出指令，要求模型返回：

```json
{"reason": "判断理由/依据", "result": "true 或 false"}
```

因此：

- **不要**自己在 `expression` 里再写「请返回 JSON」之类的格式要求，交给系统即可。
- 返回值使用子串规则归一化：先匹配 `true` 或「是」，再匹配 `false` 或「否」，均不命中则保留转小写后的文本；它不是严格布尔校验，`success=true` 也不保证结果只含 true/false。集成方应校验 result 是否恰为 `"true"` 或 `"false"`；「不是」等自然语言否定可能因含「是」被当前实现误判。
- `reason` 取模型给的理由；JSON 解析失败时尝试按字段名抢救，再退回文本识别，不能保证模型输出一定可解析。
- 用 `system_prompt` 固化裁判口径（如「你是严谨的财务审计助手，只依据给定数据判断，信息不足时判 false」）。

##### 配方

**单字段阈值判断**（上方基础结构即是）。

**多字段综合判断**：

```json
{
  "rule_id": "profit_positive",
  "type_id": "financial_report",
  "rule_name": "盈利状态判断",
  "rule_type": "judge",
  "expression": "公司财务数据如下：\n- 营业总收入：<field_result>total_revenue</field_result> 元\n- 净利润：<field_result>net_profit</field_result> 元\n\n请判断：该公司是否处于盈利状态（净利润大于 0）？",
  "depend_fields": ["total_revenue", "net_profit"],
  "priority": 1
}
```

**文本内容判断**（依赖文本类提取字段）：

```json
{
  "rule_id": "has_risk_warning",
  "type_id": "financial_report",
  "rule_name": "是否有风险警示",
  "rule_type": "judge",
  "expression": "公司名称：<field_result>company_name</field_result>\n风险因素描述：<field_result>risk_factors</field_result>\n\n请判断：该公司是否存在重大风险警示？",
  "depend_fields": ["company_name", "risk_factors"],
  "priority": 2
}
```

---

#### 4. calc 计算规则

对提取到的**数值**字段做数学运算，用 `numexpr` 安全求值。

##### 基础结构

```json
{
  "rule_id": "profit_margin",
  "type_id": "financial_report",
  "rule_name": "净利润率(%)",
  "rule_type": "calc",
  "expression": "<field_result>net_profit</field_result> / <field_result>total_revenue</field_result> * 100",
  "depend_fields": ["net_profit", "total_revenue"],
  "priority": 0
}
```

##### 支持的运算与精度

| 运算符 | 说明 | 示例 |
|---|---|---|
| `+` `-` `*` `/` | 四则运算 | `A - B`、`A / B * 100` |
| `**` | 幂运算，字符过滤会保留两个连续星号 | `A ** 2` |
| `( )` | 括号分组 | `(A + B) * C` |

- 结果为整数则去掉小数位，否则按 `analysis.calc_precision`（默认 **2** 位）四舍五入。
- `reason` 自动生成，形如 `计算公式: 12.5/100*100 = 12.50`。

##### 重要：calc 只做算术，不做比较

执行前系统会**只保留** `0-9 + - * / ( ) . e E` 和空格这些字符，其余一律剥离。这意味着：

- 字符过滤不识别单位或数值格式：逗号、货币符号和大部分文字会直接被剥离，`1,200` 因此可变成 `1200`，但 `1万元` 会变成 `1` 而不会换算成 `10000`；「未找到…」里的字段 ID 若含数字或 e/E 也会污染公式。请在提取阶段要求纯数值并统一单位（支持如 `1.2e8` 的科学计数法）。
- **比较与布尔（`>` `<` `>=` `==` 等）不被支持**：这些符号会被剥离掉。要「是否大于阈值」这类真/假结论，请用 **judge** 规则，不要用 calc。

##### 配方

**资产负债率**：

```json
{
  "rule_id": "debt_ratio",
  "type_id": "financial_report",
  "rule_name": "资产负债率(%)",
  "rule_type": "calc",
  "expression": "<field_result>total_liabilities</field_result> / <field_result>total_assets</field_result> * 100",
  "depend_fields": ["total_liabilities", "total_assets"],
  "priority": 1
}
```

**净资产（差值）**：

```json
{
  "rule_id": "net_assets",
  "type_id": "financial_report",
  "rule_name": "净资产",
  "rule_type": "calc",
  "expression": "<field_result>total_assets</field_result> - <field_result>total_liabilities</field_result>",
  "depend_fields": ["total_assets", "total_liabilities"],
  "priority": 2
}
```

---

#### 5. custom 自定义规则

用 LLM 按 `expression` 提示词**自由生成**结果，要求先输出 `reason` 再输出 `value`，返回 `{reason, value}`。适合判断 / 计算之外的开放式产出：摘要、要素归纳、把多个字段整合成一段结构化 JSON 等。

##### 基础结构（非格式化）

`is_formatted=0`（默认）时，模型直接返回纯文本 `value`：

```json
{
  "rule_id": "risk_summary",
  "type_id": "financial_report",
  "rule_name": "风险点摘要",
  "rule_type": "custom",
  "expression": "根据以下风险描述，用一句话概括核心风险：<field_result>risk_factors</field_result>",
  "depend_fields": ["risk_factors"],
  "priority": 0
}
```

| 字段 | 必填 | 说明 |
|---|:--:|---|
| `rule_type` | 是 | 固定 `"custom"` |
| `expression` | 是 | 生成提示词，**须含至少一个 `<field_result>`** |
| `system_prompt` | 否 | 作为 system message 调控生成口径；用法同 judge |
| `is_formatted` | 否 | `0`（默认）返回纯文本 `value`；`1` 按 `output_schema` 返回结构化 JSON |
| `output_schema` | `is_formatted=1` 时必填 | 输出字段树（见下） |
| `web_search` | 否 | 联网检索，**custom 同样支持**（参见本文内 [第 6 节](#6-websearch-网络搜索-judge-与-custom)） |
| `depend_fields` | 否 | 依赖字段 ID 列表（参见本文内 2.2） |

##### 工作原理

与 judge 一样，系统会在 `expression` 后**自动追加**一段 JSON 输出指令，要求模型先完成分析并返回 `{"reason": …, "value": …}`——你**不用**自己在提示词里写格式要求。`value` 是主结果，`reason` 是模型给出的依据。

##### 格式化输出（`is_formatted=1` + `output_schema`）

想让模型产出**结构化 JSON**（而非一段纯文本）时，打开格式化开关并给出字段树。系统会把 `output_schema` 渲染成「结构说明 + 示例 JSON」拼进提示词，模型据此产出，`value` 即一段结构化 JSON 字符串。

```json
{
  "rule_id": "shareholder_summary",
  "type_id": "financial_report",
  "rule_name": "股东结构摘要",
  "rule_type": "custom",
  "expression": "根据以下信息汇总股东结构：<field_result>shareholders</field_result>",
  "depend_fields": ["shareholders"],
  "is_formatted": 1,
  "output_schema": [
    { "key": "总股东数", "type": "number", "example": "3" },
    { "key": "主要股东", "type": "array", "children": [
      { "key": "名称", "type": "string", "example": "张三" },
      { "key": "持股比例", "type": "string", "example": "51%" }
    ]}
  ]
}
```

**output_schema 节点结构**：

| 键 | 必填 | 说明 |
|---|:--:|---|
| `key` | 是 | 字段名，**同级不可重名** |
| `type` | 是 | `string` / `number` / `boolean` / `object` / `array` |
| `example` | 否 | 标量节点示例值，仅用于拼接示例 JSON（不做类型强转） |
| `desc` | 否 | 字段说明，注入结构说明帮助模型理解 |
| `children` | object/array 必填 | 子字段列表；`object`/`array` 须**非空**，标量节点不得有非空 children |

**校验（`is_formatted=1` 时，否则 422）**：`output_schema` 不能为空；每个节点 `key` 非空、同级不重名；`object`/`array` 必须有非空 `children`。结构校验见本节节点表及 5.2。

---

#### 6. web_search 网络搜索（judge 与 custom）

judge / custom 规则可在执行前先联网检索（博查 Bocha AI），把检索到的公开信息一并喂给 LLM，适合「文档内查不到、需要外部事实佐证」的场景（如「该公司当前是否为 A 股上市公司」）。**judge / custom 支持，calc 无效。**

##### 规则级配置

在规则上加一个 `web_search` 对象：

```json
{"web_search":{"enabled":true,"query":"<field_result>company_name</field_result> 是否A股上市公司 股票代码","count":5,"freshness":"oneYear"}}
```

| 键 | 类型 | 必填 | 说明 |
|---|---|:--:|---|
| `enabled` | bool | 否 | 规范传 true/false；代码按真值判断，false/缺省时不启用，裸对象不逐项做 Pydantic 类型约束 |
| `query` | string | 启用时必填 | 搜索词，**支持 `<field_result>字段ID</field_result>` 占位符**，会先用提取值拼接再检索 |
| `count` | int | 否 | 返回条数，缺省走全局 `web_search.count`（默认 5） |
| `freshness` | string | 否 | 时间范围 `noLimit`/`oneDay`/`oneWeek`/`oneMonth`/`oneYear`，缺省走全局配置 |

##### 两个占位符协作

启用网络搜索后，一条 judge 规则里会同时出现两种占位符：

- `<field_result>…</field_result>`：字段值占位符，`expression` 和 `web_search.query` 里都能用。
- `<web_search_result/>`：**搜索结果占位符**（自闭合、无标签），只出现在 `expression` 里，执行时被替换为格式化后的检索文本（按条编号，含标题/来源/日期/摘要）。

##### 校验规则（启用时，否则 422）

保存规则时，若 `web_search.enabled=true`：

1. `rule_type` 必须是 `judge` / `custom` —— 否则「仅 judge / custom 类型规则支持网络搜索」。
2. `query` 去空格后非空 —— 否则「启用网络搜索时 query 不能为空」。
3. `expression` **必须包含 `<web_search_result/>`** —— 否则「启用网络搜索时 expression 必须包含 `<web_search_result/>` 占位符」。

##### 失败不致命 + 溯源

- 检索失败（网络/鉴权/超时）**不会**让整条规则失败：`<web_search_result/>` 会被替换为 `（网络搜索失败: …）`，判断照常进行。
- 检索留痕写入 `source_refs._web_search`：`{query, results: [{name,url,siteName,datePublished,summary}], error?}`，通过 `GET /file/{id}/analysis` 与 `rule_done` 回调透出；调试流会多推一个 `web_search` 事件。结构见第 15.5 节。

##### 完整示例

```json
{
  "rule_id": "listing_status",
  "type_id": "financial_report",
  "rule_name": "是否A股上市公司",
  "rule_type": "judge",
  "expression": "公司名称：<field_result>company_name</field_result>\n\n以下是联网检索到的公开信息：\n<web_search_result/>\n\n请依据以上信息判断：该公司当前是否为 A 股上市公司？信息不足时判 false。",
  "system_prompt": "你是严谨的信息核查助手，只依据给定资料判断，不臆测。",
  "depend_fields": ["company_name"],
  "web_search": {
    "enabled": true,
    "query": "<field_result>company_name</field_result> A股 上市 股票代码",
    "count": 5,
    "freshness": "oneYear"
  },
  "priority": 5
}
```

##### 全局参数（`configs/config.yaml` 的 `web_search` 节）

规则里没写的部分走全局默认：

| 参数 | 默认 | 说明 |
|---|---|---|
| `base_url` / `api_key` | — | 博查 Web Search API 地址与密钥 |
| `count` | 5 | 默认返回条数 |
| `summary` | true | 返回长摘要 |
| `freshness` | `noLimit` | 默认时间范围 |
| `timeout` | 10 | 请求超时（秒） |
| `retry_count` | 2 | 总尝试次数，0 仍尝试 1 次；4xx 除 429 不重试 |
| `max_result_length` | 4000 | 注入 prompt 的搜索文本字符上限（末尾截断） |
| `max_result_tokens` | 4000 | 注入文本还受此 token 上限约束，按全局 tokenizer.encoding 计数 |

---

#### 7. 两条执行路径：随管线 vs 独立分析

同一批规则有两种触发方式，取值来源与副作用**完全不同**：

| 维度 | 随管线执行（`analyzing` 阶段） | 独立分析 `POST /analysis/run` |
|---|---|---|
| 字段值来源 | 该文件的 `extraction_result`（库里已提取的） | `source=values`（默认）用请求里的 `field_values`；`source=file` 也读该文件的 `extraction_result` |
| 规则筛选 | `type_id` 匹配 + `enabled=1` | 不传 rule_ids 时启用规则；显式点名时忽略 enabled，再按 rule_ids 收窄 |
| 规则是否执行 | 无依赖直接通过；judge/custom 至少一个依赖非空，calc 还要求至少一个依赖通过数字检查（见 2.3） | 未点名时**先按 `depend_fields` 的键做覆盖门控**，再走同一套依赖校验；点名的规则跳过门控 |
| 写库 | upsert `analysis_result` | 默认**不写库**；`persist=true`（仅 `source=file`）才 upsert |
| 读提取结果 | 是 | `source=values` 否 / `source=file` 是 |
| `files.progress` | 走状态机（跑完置 `complete`） | **从不修改**，即便 `persist=true` |
| 批量 | 单文件 | `items` 多组并发 |

##### 7.1 随管线执行

`extracting` 完成后自动进入 `analyzing`：按本次执行配置快照中的类型与启用规则，并发计算后按配置顺序逐条 upsert 到 analysis_result（键为 `file_id + rule_id`）。**单条规则失败只写空结果并跳过，不影响其它规则**；全部跑完把 `files.progress` 置 `complete`。full 回调在计算完成后的落库阶段按配置顺序推 rule_done，阶段末推 stage_done（simple 跳过逐项事件）（回调契约见第 12 节）。失败的单文件可用 `POST /file/{file_id}/retry/analyzing` 重跑本阶段。

##### 7.2 独立分析（`/analysis/run`）

按需触发的规则执行入口，默认不落库、**从不修改 `files.progress`**。适合「已有字段值、只想要分析结论」的外部集成，也适合「只想重跑某个文件的某几条规则」。

```jsonc
{
  "mode": "sync",                    // sync | async | stream
  "items": [
    { "type_id": "financial_report", "biz_id": "doc-001",
      "field_values": { "net_profit": "1200000", "total_revenue": "8000000" } },
    // 只跑点名的两条规则
    { "type_id": "financial_report", "biz_id": "doc-002",
      "field_values": { "net_profit": "1200000", "total_revenue": "8000000" },
      "rule_ids": ["profit_margin", "is_profitable"] }
  ]
}
```

**取值来源（`source`）**

| `source` | 字段值来源 | `field_values` | `file_id` | `persist` |
|---|---|:--:|:--:|:--:|
| `values`（默认） | 请求里的 field_values | 默认空对象；值须字符串 | 不得传非空值 | 不可用 |
| `file` | file_id 已落库 extraction_result | 省略或空对象 | 必填 | 可用 |

```jsonc
{
  "mode": "sync",
  "source": "file",
  "persist": true,                   // 仅 source=file 可用
  "items": [
    { "biz_id": "doc-001", "file_id": "3f2a...",
      "rule_ids": ["profit_margin"] }   // 只重跑这一条
  ]
}
```

`source=file` 与 `POST /file/{file_id}/retry/analyzing` 的分工：

| | `/analysis/run` + `source=file` | `retry/analyzing` |
|---|---|---|
| 规则范围 | 可用 `rule_ids` 点名少数几条 | 该类型全部启用规则 |
| 落库 | 默认不落，`persist=true` 才落 | 必落 |
| `files.progress` | 不动 | 走状态机（`analyzing` → `complete`） |
| 适用 | 改了某条规则想单独验证 / 外部按需取结论 | 该阶段失败了要整体重跑 |

`source=file` 的其它语义：`type_id` 省略时取 `files.type_id`（传了且不一致 → 该 item 报错）；结果的 `source_refs` 会并入各依赖字段的提取溯源（键为 `field_id`，与 `_web_search` 同级，与管线版一致）。

**item 级 `error`**：文件不存在 / `type_id` 与文件不一致 / 该文件无提取结果，这三类查库才知道的问题不返回 422，而是把该 item 的 `error` 置为原因、`total` 记 0，**同批其它 item 照常执行**，整个请求仍是 200。能从请求体直接判断的问题（缺 `file_id`、`source=file` 还传了 `field_values`、`persist` 配 `source=values` 等）才是 422。

关键语义：

- **规则范围由 `rule_ids` 决定**：

  | `rule_ids` | 执行范围 | 依赖字段没盖全时 |
  |---|---|---|
  | 不传 / `null` | 该类型全部启用规则 | **静默跳过**——不在结果中、不计入 `total` |
  | `[]` | 不执行任何规则 | — |
  | `["a","b"]` | 只跑点名的 | 产出 `success=false` 结果（`reason` 列出缺失字段），计入 `total` / `failed` |

- **覆盖门控（不点名时最易踩坑）**：不传 `rule_ids` 时，某条规则只有当它的 `depend_fields` **每个键**都出现在该 item 的 `field_values` 里才会被执行，否则静默跳过。门控只看**键是否存在**，值可以为空（空值会在后续依赖校验里被判无效）。**显式点名的规则不受此门控**——缺键会得到一条失败结果而不是消失，便于调用方发现自己漏传了字段。
- **点名了不存在 / 不属于该 `type_id` 的规则不报错**，这些 ID 收进该 item 结果的 `unknown_rule_ids` 数组回传，需调用方自行检查（配错 ID 不会让请求失败）。显式点名时无视 `enabled` 开关，禁用规则也会执行。
- `items` 与 item 内规则均可并发；逐条事件按完成顺序，最终 results 按 priority/rule_id 对应的 index 排序。
- judge / custom 的 `web_search` 在这里**同样生效**。
- `async` 模式可选传入 `callback_url`，提供时用 `task_id` 推送 `rule_done` / `task_done` / `task_failed`；`stream` 走 SSE。字段签名与状态码见第 5 节。

---

#### 8. 调试规则

保存到管线前，用调试接口对**指定文件**试跑单条规则（依赖值取自该 `file_id` 已有的 `extraction_result`）：

- **同步** `POST /analysis/test`：传 `file_id` + rule_id（已存规则）或 config（临时配置），同传时 rule_id 优先；返回 version、input_values、expression_resolved、result_value、reason。
- **流式** `POST /analysis/test/stream`（SSE）：分步观察每个环节。

judge / custom 的事件序列（便于定位是哪一步出问题）：

```
[extraction_started → extraction_field×N → extraction_done] → input_values → resolved_expression → [web_search] → prompt → [llm_reasoning_delta/llm_delta×N] → llm_response → result → done
```

calc 更短：`input_values → resolved_expression → result → done`。事件字段见 5.7。

排查建议：

- 看 `resolved_expression`：占位符是否都替换成了真实值？出现「未找到字段 '…' 的提取结果」说明该字段没提取到或没写进依赖。
- judge 看 `prompt` / `llm_response`：确认喂给模型的内容和模型原始回复。
- 启用了 web_search 就看 `web_search` 事件的 `query` 与 `results` 是否符合预期。

---

#### 9. 端到端配方：财务报表场景

目标：从年报提取关键财务指标，再计算比率、判断盈利与上市状态。全部规则挂在 `type_id = financial_report`。

**前置——字段提取**（见第 15.4 节），需先配好这些 `field_id`：`company_name`、`total_revenue`、`net_profit`、`total_assets`、`total_liabilities`。

**分析规则**（`POST /analysis/rules` 逐条 upsert）：

```json
[
  {
    "rule_id": "profit_margin",
    "type_id": "financial_report",
    "rule_name": "净利润率(%)",
    "rule_type": "calc",
    "expression": "<field_result>net_profit</field_result> / <field_result>total_revenue</field_result> * 100",
    "depend_fields": ["net_profit", "total_revenue"],
    "priority": 0
  },
  {
    "rule_id": "debt_ratio",
    "type_id": "financial_report",
    "rule_name": "资产负债率(%)",
    "rule_type": "calc",
    "expression": "<field_result>total_liabilities</field_result> / <field_result>total_assets</field_result> * 100",
    "depend_fields": ["total_liabilities", "total_assets"],
    "priority": 1
  },
  {
    "rule_id": "is_profitable",
    "type_id": "financial_report",
    "rule_name": "是否盈利",
    "rule_type": "judge",
    "expression": "公司「<field_result>company_name</field_result>」净利润为 <field_result>net_profit</field_result> 元。\n\n请判断该公司是否处于盈利状态（净利润大于 0）？",
    "depend_fields": ["company_name", "net_profit"],
    "priority": 2
  },
  {
    "rule_id": "debt_risk",
    "type_id": "financial_report",
    "rule_name": "高负债风险判断",
    "rule_type": "judge",
    "expression": "公司「<field_result>company_name</field_result>」财务数据：\n- 资产总计：<field_result>total_assets</field_result> 元\n- 负债合计：<field_result>total_liabilities</field_result> 元\n\n请判断该公司资产负债率是否超过 70%（高负债风险）？",
    "depend_fields": ["company_name", "total_assets", "total_liabilities"],
    "priority": 3
  },
  {
    "rule_id": "listing_status",
    "type_id": "financial_report",
    "rule_name": "是否A股上市公司",
    "rule_type": "judge",
    "expression": "公司名称：<field_result>company_name</field_result>\n\n联网检索信息：\n<web_search_result/>\n\n请依据以上信息判断该公司当前是否为 A 股上市公司？信息不足判 false。",
    "depend_fields": ["company_name"],
    "web_search": {
      "enabled": true,
      "query": "<field_result>company_name</field_result> A股 上市 股票代码",
      "freshness": "oneYear"
    },
    "priority": 4
  }
]
```

后续受理且配置快照包含上述启用规则的文件会在 analyzing 执行它们；已受理文件继续使用原快照，需要 retry/analyzing 重新选择规则版本。也可用 `/analysis/run` 传外部 `field_values` 直接得结论。

---

#### 10. 常见错误与排查

| 现象 | 常见原因 | 处理 |
|---|---|---|
| 保存返回 **422**：缺 `<field_result>` | 非空 expression 一个字段占位符都没有；空字符串当前被校验器放过 | 为有效表达式至少放一个 `<field_result>字段ID</field_result>` |
| 保存返回 **422**：web_search 相关 | 非 judge/custom 却启用了搜索 / `query` 为空 / `expression` 缺 `<web_search_result/>` | 参见本文内 [6. 校验规则](#校验规则-启用时-否则-422) 逐条对照 |
| 保存返回 **422**：output_schema | custom 开了 `is_formatted` 但 `output_schema` 为空 / 结构非法（空 children、缺 key、同级重名） | 补齐字段树；`object`/`array` 至少一个子字段 |
| 保存返回 **409** | `rule_id` 已被别的 `type_id` 占用（全局唯一） | 换一个 `rule_id` |
| 结果为空，理由「所有依赖字段均为空」 | 依赖字段在该文件没提取到值 | 先用 `/extraction/test` 确认字段能提出值；核对 `depend_fields` 的 `field_id` 拼写 |
| calc 结果错误或报「计算失败」 | 单位未统一、缺失字段提示污染公式，或使用被剥离的比较符；逗号/货币符直接删除，不做单位换算 | 提取时要求「仅返回数值」；比较判断改用 judge |
| judge 结果不稳定/不准 | 表达式描述不清、缺少判据 | 把已知条件和判断标准写明确；用 `system_prompt` 固化口径；必要时补 `web_search` |
| web_search 无结果或走了失败提示 | `api_key`/网络问题、`query` 拼接后为空、`freshness` 过窄 | 看调试流 `web_search` 事件的 `query`/`error`；核对全局 `web_search` 配置 |
| 独立分析 `/analysis/run` 某规则「没跑」 | 未点名 `rule_ids` 时，该规则 `depend_fields` 的键未被 item 的 `field_values` **完整覆盖**，被静默跳过 | 在 `field_values` 里补齐该规则依赖的全部键；或用 `rule_ids` 点名该规则，缺键会变成带 `reason` 的失败结果而非消失（参见本文内 [7.2](#7-2-独立分析-/analysis/run)） |
| 独立分析点名的规则没出现在结果里 | 该 `rule_id` 在该 `type_id` 下不存在 | 查该 item 结果的 `unknown_rule_ids`，核对 `rule_id` 拼写与所属 `type_id`；显式点名不受 `enabled` 影响 |
| 独立分析 file 模式返回 `error: 该文件无提取结果` | 该文件还没跑完 `extracting`（或提取结果已被清理） | 先查 `GET /file/{id}/status` 的 `progress` 是否已过 `extracting`；必要时 `POST /file/{id}/retry/extracting` |
| 独立分析 file 模式返回 `error: type_id 与文件不一致` | 请求里显式传的 `type_id` 与 `files.type_id` 不同 | 省略 `type_id` 让服务端取库里的值，或改成与文件一致 |
| 规则改了不生效 | 任务仍使用受理时快照、`enabled=0` 或类型不一致 | 确认启用与类型，再用 retry/analyzing 选择所需版本；仅改当前配置不会改写已受理任务快照 |

通用调试顺序：`/analysis/test/stream` 看 `resolved_expression`（占位符替换对不对）→ judge 看 `prompt`/`llm_response`，calc 看 `result` 里的清洗后公式。

---

#### 11. 跨类型复制的占位符重映射

用 `POST /doctype/{type_id}/copy_from` 复制配置时，新 field_id 为源 ID 加四位数字副本后缀；import 默认保留源 ID，只有全局冲突时追加 _copy/_copy_2。两条路径都会据实际字段映射重写 expression 与 web_search.query 中的 field_result 占位符，并重建 depend_fields。copy_from 未一起复制的依赖以“规则名::源字段ID”回报，缺失项从新 depend_fields 移除，未映射的提示词引用保留原文；skip 跳过的旧副本不进入本次映射。import 按 depend_field_names 匹配，找不到的名称回报 missing_dependencies，跳过的同名字段可回退目标已有字段。完成后配置独立，均不迁移历史版本。copy_from 对非默认目标记录 parent_type_id，并在目标未分组时继承源项目；当前 import 不写血缘和项目归属。

---

##### 附录：字段速查

| 用途 | 字段 | 适用类型 |
|---|---|---|
| 引用提取值 | `expression` 内 `<field_result>字段ID</field_result>` | judge / calc / custom |
| 注入搜索结果 | `expression` 内 `<web_search_result/>` | judge / custom（启用 web_search 时必填） |
| 声明依赖/门控 | `depend_fields` | judge / calc / custom |
| 裁判口径 | `system_prompt` | judge / custom |
| 联网检索 | `web_search.{enabled,query,count,freshness}` | judge / custom |
| 格式化输出 | `is_formatted` + `output_schema` | 仅 custom |
| 计算精度 | 全局 `analysis.calc_precision`（默认 2） | 仅 calc |

**相关文档**：analysis 接口参考 · source-refs 指南 · configuration 指南 · extraction-config 指南 · callbacks 参考 · sse 参考


##### 配置版本、临时重提取和类型实参

保存规则默认新增下一版本，显式 version 修改对应版本；调试可指定 version，独立分析用顶层 rule_versions。文件管线使用上传/重试时的配置快照。返回结果 version 表示实际使用的规则版本。

调试 re_extract=true 临时提取 depend_fields 及其前置普通字段，不写提取/分析结果。调试 params 按类型定义补默认；独立分析 values 用 item.params，file 先继承 input_params 后逐键覆盖。expression、system_prompt、web_search.query 支持 <param>key</param>，先参数替换再字段替换；正式管线与独立分析在 source_refs._params 记录实参使用情况，调试结果没有 source_refs 输出。

output_schema 是生成提示词的字段树，不是对模型最终结果逐项强制校验的 JSON Schema。custom 对象/数组结果会序列化为字符串，通过 result/result_value 返回。

### 15.3 `config.yaml` 配置手册

> 对应服务版本 0.3.0；以下默认值逐项来自当前 Pydantic 模型，不是部署 YAML 的实际值。

默认路径 configs/config.yaml，APP_CONFIG_PATH 可覆盖。get_config() 持有加锁的进程快照；设置 API 成功保存后开放组即时生效，直接改 YAML 需重启。设置 API 的开放分组、版本锁及密钥操作见第 8 章。

范围列只列模型明确实施的校验；未写上下界的数字不代表外部服务一定接受任意值。所有组均有内置默认，YAML 不存在时也会构造默认配置，但数据库/模型连接和管理员凭证仍需正确配置。

范围列显示字段级校验；chunk_overlap 必须小于 chunk_size，chunk_size 不得超过 max_chunk_size；Agent 压缩阈值不得大于上下文上限。extra_params 按键浅合并，不深合并嵌套对象。

#### server — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `host` | string | `"0.0.0.0"` | 监听地址，`0.0.0.0` = 所有网卡 |
| `port` | integer | `8080` | 监听端口 |

#### mineru — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `"http://localhost:8888"` | MinerU 服务根地址，客户端追加 /file_parse；当前为一次 multipart POST 返回结果 |
| `backend` | string | `"vllm-async-engine"` | MinerU 解析后端引擎 |
| `queue_width` | integer | `1` | ≥1；当前进程同时请求 MinerU 的解析并发上限，独立于管线总闸，设置页保存后即时生效 |
| `parse_timeout` | integer | `300` | ≥1；单次 POST /file_parse HTTP 超时，当前不是异步轮询协议 |
| `max_file_size` | integer | `104857600` | ≥1；上传 PDF 大小上限（字节），超限直接拒收 |

#### chunking — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `chunk_size` | integer | `512` | ≥1；目标分块大小，单位由 `length_unit` 决定 |
| `chunk_overlap` | integer | `50` | ≥0；相邻分块的重叠大小，单位由 `length_unit` 决定 |
| `max_chunk_size` | integer | `2048` | ≥1；当前仅用于验证 chunk_size ≤ max_chunk_size；分块服务未读取此键，不能用它单独设置运行时硬上限 |
| `length_unit` | string | `"characters"` | 枚举 ["characters", "tokens"]；`characters` 保持旧行为；`tokens` 按当前本地 Token 编码分块 |
| `separators` | string[] | `["\n\n", "\n", "。", " "]` | 递归切分时按优先级依次尝试的分隔符 |

#### tokenizer — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `encoding` | string | `"o200k_base"` | 最短1；最长64；设置页从 `tokenizers/tiktoken/` 中可加载的编码动态生成选项；保存后新请求即时生效 |

#### embedding — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `"http://localhost:8000/v1"` | OpenAI-compatible 向量服务根地址，客户端追加 /embeddings |
| `model` | string | `"bge-large-zh"` | 向量模型名称，仅本组兼容旧键 model_name |
| `api_key` | string | `""` | 模型服务密钥；设置读取只返回 configured |
| `embedding_dim` | integer | `1024` | ≥1；向量维度，**必须与模型输出及 Milvus 集合维度一致** |
| `batch_size` | integer | `32` | ≥1；每批向量化的文本条数 |
| `timeout` | integer | `60` | ≥1；单次外部调用超时秒数 |
| `retry_count` | integer | `3` | ≥1；包含首次请求的最大尝试次数；1 不重试，非 429 的 4xx 不重试 |

#### milvus — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `host` | string | `"localhost"` | Milvus 地址 |
| `port` | integer | `19530` | 端口 |
| `user` | string | `""` | Milvus 连接用户名，非后台管理员账号；非空时传入连接客户端 |
| `password` | string | `""` | Milvus 连接密码，直接传入 Milvus 客户端；不会迁移为管理员密码哈希 |
| `collection_name` | string | `"file_chunks"` | 集合名，启动时不存在则自动创建 |
| `index_type` | string | `"IVF_FLAT"` | 创建新集合时的索引类型，不会自动重建已存在集合的索引 |
| `metric_type` | string | `"COSINE"` | 集合索引及 ANN 查询距离类型；单文件全量召回按 COSINE 实现，建议保持 COSINE 以保证分数口径一致 |
| `nlist` | integer | `1024` | 创建新集合索引时传入 params.nlist；查询的 nprobe 当前固定为 16 |
| `search_topk` | integer | `10` | 历史保留配置，当前业务代码未读取；公开检索的默认 top_k 由请求模型定义，抽取召回使用 search_config.top_k / milvus.max_results |
| `max_bruteforce_subchunks` | integer | `20000` | 抽取检索允许单文件全量打分的子块数上限，超出回落 ANN |
| `score_ratio` | number | `0.85` | 抽取向量召回相对分差：保留 score >= max_score × score_ratio；正值启用，0 关闭；当前配置模型未限定范围 |
| `max_results` | integer | `20` | 抽取向量召回未指定 top_k 的安全数量上限 |
| `max_insert_bytes` | integer | `33554432` | ≥1；单次 Milvus insert 估算报文预算，UTF-8 文本和向量等按字节分批 |

#### mysql — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `host` | string | `"localhost"` | MySQL 地址 |
| `port` | integer | `3306` | 端口 |
| `database` | string | `"file_parser"` | 库名 |
| `username` | string | `"root"` | MySQL 数据库连接用户名，非后台管理员账号 |
| `password` | string | `""` | MySQL 数据库连接密码，参与 mysql+aiomysql 连接 URL；不会迁移或删除 |
| `pool_size` | integer | `50` | SQLAlchemy 连接池基础容量，原样传入 create_async_engine |
| `max_overflow` | integer | `10` | SQLAlchemy 连接池超出 pool_size 的额外连接数量 |
| `pool_timeout` | integer | `10` | 从 SQLAlchemy 连接池获取连接的等待超时（秒） |

#### extraction — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `"http://localhost:8000/v1"` | 文本/表格抽取根地址，客户端追加 /chat/completions；本组兼容 llm_base_url |
| `model` | string | `"qwen-7b"` | 文本/表格抽取模型名称，本组兼容旧键 llm_model |
| `api_key` | string | `""` | 模型服务密钥；设置读取只返回 configured |
| `timeout` | integer | `60` | ≥1；单次外部调用超时秒数 |
| `retry_count` | integer | `3` | ≥1；包含首次请求的最大尝试次数；1 不重试，非 429 的 4xx 不重试 |
| `max_context_length` | integer | `4096` | ≥1；注入 prompt 的检索证据字符硬上限 |
| `max_context_tokens` | integer | `4096` | ≥1；最终抽取提示词的本地 Token 估算上限，按当前编码计数并裁剪证据 |
| `temperature` | number | `0.1` | ≥0；采样温度，非负；供应商可能另有限制 |
| `top_p` | number/null | `null` | ≥0；≤1；采样概率 0–1，null 时不发送 |
| `extra_params` | object | `{}` | 对象按键浅合并到模型请求顶层，禁止 model/messages/stream；允许供应商嵌套 extra_body，也支持 `reasoning_effort`（`none`/`low`/`medium`/`high`） |

#### table_name_validation — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string/null | `null` | null 或空字符串继承 extraction.base_url |
| `model` | string/null | `null` | null 或空字符串继承 extraction.model |
| `api_key` | string/null | `null` | 仅 null 继承 extraction.api_key，空字符串明确不发鉴权 |
| `timeout` | integer/null | `null` | ≥1；单次表名识别 HTTP 超时秒数；null 继承 extraction.timeout |
| `retry_count` | integer/null | `null` | ≥1；包含首次请求的最大尝试次数；1 不重试，非 429 的 4xx 不重试；null 继承 extraction.retry_count |
| `max_context_length` | integer/null | `null` | ≥1；表名前文字符上限；null 继承 extraction.max_context_length |
| `max_context_tokens` | integer/null | `null` | ≥1；完整表名提示词预算（含固定指令/表格头）；null 继承 extraction.max_context_tokens；超限裁剪，固定内容仍超限则规则回退 |
| `max_context_lines` | integer/null | `null` | ≥1；null 使用 3 行上文，不继承 extraction |
| `max_concurrency` | integer/null | `null` | ≥1；旧输入，在未设置 concurrency.task_table_validation 时迁移；设置读取不返回此键 |
| `temperature` | number/null | `null` | ≥0；表名识别采样温度；null 继承 extraction.temperature |
| `top_p` | number/null | `null` | ≥0；≤1；null 继承 extraction.top_p；继承后仍为 null 才不发 top_p |
| `extra_params` | object/null | `null` | 仅本组未设置思考参数（`enable_thinking`/`reasoning_effort`/`thinking`）时继承 extraction 的 `enable_thinking`/`reasoning_effort`，其他附加参数不继承 |

#### analysis — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `""` | 分析模型地址，空值不回退 extraction |
| `model` | string | `""` | judge/custom 模型名，不回退 extraction |
| `api_key` | string | `""` | 模型服务密钥；设置读取只返回 configured |
| `retry_count` | integer | `3` | ≥1；包含首次请求的最大尝试次数；1 不重试，非 429 的 4xx 不重试 |
| `temperature` | number | `0.1` | ≥0；采样温度，非负；供应商可能另有限制 |
| `top_p` | number/null | `null` | ≥0；≤1；采样概率 0–1，null 时不发送 |
| `extra_params` | object | `{}` | 对象按键浅合并到模型请求顶层，禁止 model/messages/stream；允许供应商嵌套 extra_body，也支持 `reasoning_effort`（`none`/`low`/`medium`/`high`） |
| `max_context_tokens` | integer | `20000` | ≥1；judge/custom 最终提示词的本地 Token 估算上限；超限时停止请求，不截断依赖字段证据 |
| `calc_precision` | integer | `2` | ≥0；`calc` 规则 numexpr 计算结果保留的小数位 |
| `judge_timeout` | integer | `60` | ≥1；分析阶段单次 LLM 请求超时（秒）。覆盖 `judge` 与 `custom` 两种规则，正式与调试路径共用；`calc` 走 numexpr 不调模型，不受影响 |

#### agent — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `""` | Agent 的 OpenAI-compatible 根地址，追加 /chat/completions；空地址/模型会使 /agent/stream 返回 503 |
| `model` | string | `""` | Agent 工具调用、回答及 PDF 页图共用的模型名；本组不支持 llm_model 或 model_name 别名 |
| `api_key` | string | `""` | 模型服务密钥；设置读取只返回 configured |
| `timeout` | integer | `180` | ≥1；单次外部调用超时秒数 |
| `retry_count` | integer | `2` | ≥1；包含首次请求的最大尝试次数；1 不重试，非 429 的 4xx 不重试 |
| `temperature` | number | `0.1` | ≥0；采样温度，非负；供应商可能另有限制 |
| `max_tokens` | integer | `4096` | ≥1；单次模型最大输出 Token |
| `max_rounds` | integer | `25` | ≥1；≤100；Agent 工具调用轮数上限，达到后尝试禁用工具整理回答 |
| `context_max_tokens` | integer | `24000` | ≥4000；≤1000000；Agent 预计请求 Token 总预算，包括工具定义与输出开销 |
| `context_compress_threshold` | integer | `20000` | ≥1000；≤1000000；后台增量证据台账摘要触发阈值，不得大于 `context_max_tokens`；建议设为 `context_max_tokens` 的 80%-85%（触发前会先自动卸载已消费 PDF 页图并按滞回水位折叠旧工具正文） |
| `context_recent_tool_rounds` | integer | `4` | ≥1；≤50；历史摘要时优先保留的最近完整工具轮数 |
| `tool_result_max_chars` | integer | `20000` | ≥1000；≤200000；单次工具文本字符上限 |
| `tool_result_max_tokens` | integer | `10000` | ≥500；≤200000；单次工具文本 Token 上限，同时受字符上限约束 |
| `extra_params` | object | `{}` | 对象按键浅合并到模型请求顶层，禁止 model/messages/stream；允许供应商嵌套 extra_body，也支持 `reasoning_effort`（`none`/`low`/`medium`/`high`） |

#### agent_helper — 配置参数

智能体辅助模型分组，专用于后台证据台账摘要、会话自动标题与推荐追问。所有字段均允许为 `null`（留空自动继承 `agent` 主模型对应字段；若 `base_url` 换了不同源则不继承主模型 `api_key`）。当完全继承主模型（未配置独立 `model` 且未自定义 `extra_params`）时，系统自动关闭思考链以降低后台任务延迟与开销；配置了独立 `model` 或 `extra_params` 时严格尊重辅助模型自身设置。

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string/null | `null` | 辅助模型 OpenAI-compatible 根地址；留空继承 `agent.base_url` |
| `model` | string/null | `null` | 辅助模型名（推荐轻量快速模型）；留空继承 `agent.model` |
| `api_key` | string/null | `null` | 辅助模型密钥；留空且与主模型同源时继承 `agent.api_key`；设置读取只返回 `configured` |
| `timeout` | integer/null | `null` | ≥1；请求超时秒数，留空继承 `agent.timeout` |
| `retry_count` | integer/null | `null` | ≥1；连接重试次数，留空继承 `agent.retry_count` |
| `temperature` | number/null | `null` | ≥0；采样温度，留空继承 `agent.temperature` |
| `max_tokens` | integer/null | `null` | ≥1；单次最大输出 Token，留空继承 `agent.max_tokens` |
| `extra_params` | object/null | `null` | 附加参数浅合并到请求顶层，禁止 `model`/`messages`/`stream`；留空时仅在完全回退主模型场景自动注入关思考覆写 |

#### rerank — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `""` | Cohere-compatible 重排服务根地址，客户端追加 /rerank；启用时须配置地址与模型 |
| `model` | string | `""` | 重排模型名称；本组不支持 llm_model 或 model_name 别名 |
| `api_key` | string | `""` | 模型服务密钥；设置读取只返回 configured |
| `timeout` | integer | `30` | ≥1；单次外部调用超时秒数 |
| `retry_count` | integer | `2` | ≥1；包含首次请求的最大尝试次数；1 不重试，非 429 的 4xx 不重试 |

#### concurrency — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `global_llm` | integer | `16` | ≥1；全进程文本模型调用共享池 |
| `global_embedding` | integer | `8` | ≥1；全进程 Embedding 调用池 |
| `global_vl` | integer | `8` | ≥1；全进程 VL 调用池，替代旧 global_max_concurrency |
| `global_rerank` | integer | `8` | ≥1；全进程重排调用池 |
| `global_table_validation` | integer | `10` | ≥1；全进程表名识别工作池 |
| `global_extraction` | integer | `8` | ≥1；全进程字段抽取工作池 |
| `global_analysis` | integer | `8` | ≥1；文件与独立分析规则共用工作池 |
| `task_table_validation` | integer | `4` | ≥1；单文件表名校验上限 |
| `task_extraction` | integer | `4` | ≥1；单文件字段抽取上限 |
| `task_file_analysis` | integer | `4` | ≥1；单文件分析规则上限 |
| `task_embedding` | integer | `4` | ≥1；单任务向量化上限 |
| `independent_analysis` | integer | `4` | ≥1；独立分析 item 并发上限，规则还受 global_analysis 约束 |
| `global_pipeline` | integer | `4` | ≥1；同时持有完整管线令牌的文件数，超限 queued 排队 |

#### vl_model — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `"https://dashscope.aliyuncs.com/compatible-mode/v1"` | VL 抽取根地址，客户端追加 /chat/completions；与 Agent 模型连接独立 |
| `api_key` | string | `""` | 模型服务密钥；设置读取只返回 configured |
| `model` | string | `"qwen-vl-max"` | VL 视觉抽取模型名称；本组不支持 llm_model 或 model_name 别名 |
| `temperature` | number | `0.1` | ≥0；采样温度，非负；供应商可能另有限制 |
| `max_tokens` | integer | `4096` | ≥1；单次模型最大输出 Token |
| `timeout` | integer | `180` | ≥1；单次外部调用超时秒数 |
| `extra_params` | object | `{}` | 对象按键浅合并到模型请求顶层，禁止 model/messages/stream；允许供应商嵌套 extra_body，也支持 `reasoning_effort`（`none`/`low`/`medium`/`high`） |
| `global_max_concurrency` | integer | `8` | ≥1；旧输入，在未设置 concurrency.global_vl 时迁移；设置读取不返回此键 |
| `default_max_pixels` | integer | `4000000` | ≥1；单图默认像素上限，可被字段 `vl_config.max_pixels` 覆盖 |
| `pdf_storage_dir` | string | `"uploads"` | 原始 PDF 目录，相对路径以项目根目录为基准；上传/预览/VL/Agent 页图/保留清理共用。改路径不迁移旧文件 |

#### web_search — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `base_url` | string | `"https://api.bochaai.com/v1/web-search"` | 博查 Web Search 完整 POST URL，客户端不追加路径 |
| `api_key` | string | `""` | 博查搜索服务密钥；设置读取仅返回 configured；调用发送 Authorization: Bearer <key> |
| `count` | integer | `5` | ≥1；默认搜索条数，规则或 Agent 工具参数可覆盖；全局配置仅校验正整数，不强加供应商数量上限 |
| `summary` | boolean | `true` | 是否返回长摘要 |
| `freshness` | string | `"noLimit"` | 客户端原样传给博查的时间范围字符串；常用 noLimit/oneDay/oneWeek/oneMonth/oneYear，全局配置模型不做枚举校验 |
| `timeout` | integer | `10` | ≥1；单次外部调用超时秒数 |
| `retry_count` | integer | `2` | ≥1；包含首次请求的最大尝试次数；1 不重试，非 429 的 4xx 不重试 |
| `max_result_length` | integer | `4000` | ≥1；注入 prompt 的搜索文本字符上限，超长从末尾截断 |
| `max_result_tokens` | integer | `4000` | ≥1；注入 prompt 的搜索文本 Token 上限，按当前 `tokenizer.encoding` 截断 |

#### callback — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `timeout` | number | `2.5` | >0；单次回调 HTTP POST 超时秒数，每次调用现读；失败只记日志，不重试、不影响主任务 |

#### storage — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `max_total_bytes` | integer | `0` | ≥0；PDF 总大小上限（字节），`0` = 不限；超限按最旧 `create_time` 优先淘汰 |
| `max_retention_minutes` | integer | `0` | ≥0；PDF 最长保留时长（分钟），`0` = 不限；下一次清理时删除超过时长的文件 |
| `cleanup_interval_minutes` | integer | `10` | ≥1；后台清理扫描周期（分钟） |

#### settings — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `username` | string | `"admin"` | 最短1；最长80；管理员账号 |
| `password_hash` | string | `""` | Argon2id 密码哈希，仅 YAML 配置 |
| `password` | string | `""` | 旧明文密码兼容输入，启动迁移为哈希并移除此键 |
| `session_minutes` | integer | `300` | ≥1；Cookie 从登录起固定有效分钟数，不滑动续期 |
| `secure_cookie` | boolean | `false` | 是否给 Cookie 设置 Secure |

#### access_control — 配置参数

| 配置项 | 类型 | 内置默认 | 范围 / 含义 |
|---|---|---|---|
| `api_keys` | object[] | `[]` | 最多项数200；Key 元数据对象数组，最多 200 条，嵌套字段见下表；完整 Key 不落盘 |
| `ip_allowlist` | object[] | `[]` | 最多项数200；IP/CIDR 白名单对象数组，最多 200 条，嵌套字段见下表 |
| `trusted_proxies` | string[] | `[]` | 最多项数50；可信 IP/CIDR 字符串数组，最多 50 项，仅 YAML 可配；逐跳剥离 X-Forwarded-For，不授予接口权限 |
| `allowed_origins` | string[] | `[]` | 最多项数50；精确 HTTP(S) 来源字符串数组，最多 50 项，仅 YAML 可配；只通过来源检查，不授予身份或 CORS 通配放行 |

server/mysql/milvus/settings 通过 YAML 配置，不在普通设置 API 开放组中。access_control.api_keys/ip_allowlist 可经专用访问控制 API 管理，trusted_proxies/allowed_origins 仅 YAML 可配。embedding 只开放 base_url/model/api_key，密钥须走 secrets。旧 table_name_validation.max_concurrency、vl_model.global_max_concurrency 仅在新的对应 concurrency 键缺失时迁移为 task_table_validation/global_vl；analysis.max_concurrency 与 concurrency.task_analysis 已移除，不再迁移。

table_name_validation 的 null 继承有逐字段例外，见上表与 1.7。web_search 用于 judge/custom 和 Agent 联网工具。callback.timeout 每次调用现读，回调失败只记日志、不重试、不影响主流程；stream 不发 HTTP 回调。

storage 只删登记文件的物理 PDF，不删数据库结果，启动/周期/上传后触发。预览在 PDF 缺失时 404；VL 错误的外层 HTTP/流事件取决于调用入口，同步调试可能 200 空值，不能一概写成 HTTP 404。

#### 访问控制条目字段

api_keys/ip_allowlist 条目禁止未知字段，各集合内部要求 id 唯一。以下无默认的必填字段由创建 API 自动生成，手工 YAML 则须完整提供。

| 字段 | 类型 | 默认 / 约束 | 含义 |
|---|---|---|---|
| api_keys[].id / ip_allowlist[].id | string | 必填；正则 ^[a-f0-9]{16}$ | 条目 ID |
| api_keys[].name / ip_allowlist[].name | string | 必填；长度 1–80，非纯空白 | 保存/响应去首尾空白 |
| api_keys[].enabled / ip_allowlist[].enabled | boolean | true | 启用开关 |
| api_keys[].key_hash | string | 必填；正则 ^[a-f0-9]{64}$ | 完整 Key 的 SHA256，不保存明文 |
| api_keys[].hint | string | 必填；正则 ^xj_…[A-Za-z0-9_-]{4}$ | 密钥末 4 位提示 |
| api_keys[].created_at | datetime string | 必填，含时区 | 创建/重生成时间 |
| api_keys[].expires_at | datetime string/null | null；非空须含时区 | API 创建须晚于当前时间；YAML 可保存已过期条目，但不能通过鉴权 |
| ip_allowlist[].network | string | 必填 | IPv4/IPv6 单地址或规范 CIDR；禁止端口，CIDR 地址必须对齐网段起始地址；单地址归一为 /32 或 /128 |

trusted_proxies[] 与 network 使用相同的严格 IP/CIDR 归一化；适用前缀下的 IPv4 映射 IPv6 地址归一为 IPv4。allowed_origins[] 仅接受 http(s)://主机[:端口]（可带末尾 /），拒绝用户信息、通配符、查询、片段和其它路径；域名小写/IDNA 规范化，默认端口省略并去重。allowed_origins 不信任转发头，仅直连对端命中 trusted_proxies 时才解析代理链。

#### 配置优先级与客户端差异

请求 model_config 只覆盖六个允许的模型组，范围见 1.7；不覆盖 Agent、web_search、concurrency，也不写回 YAML。extra_params 的常见优先级为：服务器分组 → 请求分组 → 字段/规则 → 单次调用参数，后一层按键覆盖。VL 也读取抽取字段的附加参数。extra_params 键必须为字符串，除 model/messages/stream 外不设固定供应商白名单；可嵌套 extra_body。合并不递归，后层同名键替换整个值；请求传空对象不会清空服务器已有键。

table_name_validation 仅在本组未设置思考参数（`enable_thinking`/`reasoning_effort`/`thinking`）时继承 extraction 的 `enable_thinking` 与 `reasoning_effort`，不继承 extraction.extra_body 等其它参数。旧 extraction.enable_thinking/extra_body/llm_extra_body、table_name_validation.extra_body/llm_extra_body、analysis.enable_thinking/extra_body、vl_model.extra_body 不再生效，需手工迁移到 extra_params。兼容别名仅限 embedding.model_name 和 extraction/table_name_validation 的 llm_base_url/llm_model/llm_api_key/llm_timeout/llm_retry_count。YAML 同时提供规范键与旧键时规范键优先；请求级两者冲突会拒绝。

抽取/表名/分析/Agent/VL 追加 /chat/completions，Embedding 追加 /embeddings，Rerank 追加 /rerank，web_search 使用完整 URL。密钥为空时行为有差异：请求级 api_key 显式空字符串不发模型鉴权头；文本客户端未覆盖且服务器密钥为空时保留 Bearer EMPTY 兼容逻辑。正式向量化显式传密钥，空值不发头；其它直接调用 Embedding 客户端的空配置可能使用 EMPTY。Agent/VL/Rerank 空密钥不发头；博查仍组装 Bearer 头。

retry_count 为包含首次请求的最大尝试次数。Agent 已输出任何文字/思考/工具增量后不再自动重试该轮，避免重复输出。VL 没有 retry_count 配置字段，vl_chat 默认最大尝试 3 次。模型/搜索/Rerank 的非 429 HTTP 4xx 通常直接失败；MinerU 不提供这些重试配置。字段空值补充重试是另一层机制。

#### YAML 示例：模型与并发

以下是可合并到配置文件的示例；地址/模型/密钥占位符须替换，省略字段沿用表中默认。内置 server.port 为 8080，手册请求示例采用部署常用的 5019。

```yaml
server:
  host: 0.0.0.0
  port: 5019
mineru:
  base_url: http://localhost:8888
  queue_width: 2
  parse_timeout: 300
extraction:
  base_url: http://localhost:8000/v1
  model: extract-model
  api_key: <EXTRACTION_API_KEY>
  max_context_length: 12000
  max_context_tokens: 16000
  top_p: null
  extra_params:
    enable_thinking: false
analysis:
  base_url: http://localhost:8000/v1
  model: analysis-model
  api_key: <ANALYSIS_API_KEY>
  judge_timeout: 120
table_name_validation:
  base_url: null
  model: null
  api_key: null
  max_context_lines: 5
  top_p: 0.8
embedding:
  base_url: http://localhost:8000/v1
  model: embedding-model
  api_key: <EMBEDDING_API_KEY>
  embedding_dim: 1024
rerank:
  base_url: http://localhost:8000/v1
  model: rerank-model
  api_key: <RERANK_API_KEY>
concurrency:
  global_pipeline: 4
  global_llm: 16
  global_extraction: 8
  task_extraction: 4
  global_analysis: 8
  task_file_analysis: 4
  global_vl: 8
  independent_analysis: 4
```

#### YAML 示例：Agent、分块、回调与保留策略

```yaml
chunking:
  chunk_size: 512
  chunk_overlap: 50
  max_chunk_size: 2048
  length_unit: tokens
  separators: ["\n\n", "\n", "。", " "]
tokenizer:
  encoding: o200k_base
agent:
  base_url: http://localhost:8000/v1
  model: vision-tool-model
  api_key: <AGENT_API_KEY>
  max_rounds: 25
  max_tokens: 4096
  context_max_tokens: 24000
  context_compress_threshold: 20000
  tool_result_max_chars: 20000
  tool_result_max_tokens: 10000
agent_helper:
  base_url: null
  model: null
  api_key: null
  timeout: null
  retry_count: null
  temperature: null
  max_tokens: null
  extra_params: null
vl_model:
  base_url: http://localhost:8000/v1
  model: vl-model
  api_key: <VL_API_KEY>
  default_max_pixels: 4000000
  pdf_storage_dir: uploads
callback:
  timeout: 2.5
storage:
  max_total_bytes: 10737418240
  max_retention_minutes: 10080
  cleanup_interval_minutes: 10
web_search:
  base_url: https://api.bochaai.com/v1/web-search
  api_key: <BOCHA_API_KEY>
  count: 5
  freshness: noLimit
```

#### YAML 示例：数据库与访问控制

Key 应通过第 8 章管理接口创建，自动生成哈希与元数据。settings.password 是首次启动的兼容输入，启动后转为 Argon2id 的 password_hash 并移除 password；MySQL/Milvus 的 password 仍用于数据库连接。

```yaml
mysql:
  host: localhost
  port: 3306
  database: file_parser
  username: app_user
  password: <MYSQL_PASSWORD>
  pool_size: 50
milvus:
  host: localhost
  port: 19530
  user: root
  password: <MILVUS_PASSWORD>
  collection_name: file_chunks
  index_type: IVF_FLAT
  metric_type: COSINE
  nlist: 1024
settings:
  username: admin
  password: <INITIAL_ADMIN_PASSWORD>
  session_minutes: 300
  secure_cookie: true
access_control:
  api_keys: []
  ip_allowlist:
    - id: 0123456789abcdef
      name: 集成服务器
      enabled: true
      network: 192.0.2.8/32
    - id: fedcba9876543210
      name: IPv6 内网
      enabled: false
      network: 2001:db8::/64
  trusted_proxies:
    - 10.0.0.10/32
  allowed_origins:
    - https://parser.example.com
```

secure_cookie: true 用于 HTTPS；本地普通 HTTP 调试设 false。trusted_proxies 只列真实直连反向代理；Uvicorn 仍需 --no-proxy-headers。task_* 小于对应 global_* 才能形成有效单任务限额；mineru.queue_width 大于 global_pipeline 时实际先受管线总闸约束，这两种关系只告警不拒绝。

### 15.4 字段提取配置手册

> 对应服务版本 0.3.0。完整保存请求字段见 4.3；此处列出各 JSON 配置键及实际执行语义。

#### 1. 选择来源、配置版本与实参

| 来源 | 方法 | 前置数据 | 最终模型 |
|---|---|---|---|
| table | 表名 exact/fuzzy/contains/llm 匹配 | 已完成 tableing 的 HTML 表格 | extraction LLM；use_llm=0 可返回原文 |
| text | context/section/rule/chunk_db/bm25/vector_db/page | Markdown；分块方法需 file_chunk；vector_db 还需子块向量 | extraction LLM；use_llm=0 可返回原文 |
| text（推荐） | hybrid，组合文本 / 表格 / 可选视觉通道 | 各通道对应数据 | 合并证据后一次最终抽取；fallback 采用 VL 时直接用 VL 结果 |
| vl | vl_model/vl_progressive/vl_locate | 原始 PDF，无需依赖 Markdown 的文字内容 | vl_model 配置的视觉模型 |

普通字段先运行、进阶字段后运行，各组内部受字段并发治理。priority 越小配置顺序越前，回调 / SSE 的完成顺序可不同于配置顺序。不要用 priority 实现普通字段之间的结果依赖。

`POST /extraction/fields` 省略 version 会新增下一版本，指定 version 修改该版本完整配置；并非部分更新。上传 / 重试通过 field_versions 选择版本，调试通过顶层 version 选择。字段配置改动不自动重跑旧文件。

类型实参使用 `<param>year</param>` 等占位符。先在 `/doctype/{type_id}/params` 定义，调用上传 / 重试 / 调试时提供 params；服务器合并默认值并检查未知键、必填缺失和标量类型。实参先渲染，再解析进阶字段引用。

```json
{"field_id":"year_revenue","field_name":"指定年度收入","source_type":"text","search_type":"context","search_config":{"keywords":["<param>year</param>年营业收入"]},"text_extract_prompt":"提取<param>year</param>年的营业收入：<search_result><param>year</param>年营业收入</search_result>"}
```

#### 2. 表格配置与匹配词

| 键 | 默认 / 条件 | 含义 |
|---|---|---|
| table_match_type | contains（运行时兜底） | exact 使用正则 fullmatch；contains 使用正则 search；fuzzy 对普通词用 SequenceMatcher，相似度阈值 0.8，对含正则元字符的词执行正则搜索；llm 按候选表名列表判断 |
| table_match_keywords | null | 匹配词数组；有值则优先于 table_name_pattern；非 llm 时为 Python 正则，不是全部按字面字符串查找 |
| table_name_pattern | null | 匹配词后备，同时作为最终搜索占位符 label；空时 label 为“表格” |
| table_match_max_results | null / 0 不限 | 匹配候选经可选 rerank 后截取的表数 |
| table_match_prompt | null | llm 自定义匹配模板，非空须含 {table_list}；另可使用 {query}、{quantity_hint} |
| search_config.ignore_whitespace | false | 匹配时容忍横向排版空格，不去掉换行 / 段落边界；必须为 boolean |
| table_system_prompt | null | 最终抽取 system prompt |
| table_extract_prompt | use_llm!=0 时必填 | 含与 table_name_pattern 对应的搜索占位符；系统追加 reason/value/pages 输出约束 |

exact/fuzzy/contains 不存在对任意表名都成立的严格“从严到宽”顺序。例如普通词“利润表”与“合并利润表”的 SequenceMatcher 相似度为 0.75，默认 fuzzy 阈值 0.8 时不会命中；要匹配前缀表名可使用 contains。

```json
{"field_id":"total_revenue","field_name":"营业总收入","source_type":"table","table_name_pattern":"利润表","table_match_type":"contains","table_match_keywords":["利润表"],"table_match_max_results":2,"table_extract_prompt":"提取营业总收入，金额单位为元：<search_result>利润表</search_result>"}
```

LLM 匹配模板示例（完整可保存配置）：

```json
{"field_id":"revenue_llm","field_name":"合并口径营业收入","source_type":"table","table_name_pattern":"收入报表","table_match_type":"llm","table_match_keywords":["利润表","营业收入"],"table_match_max_results":2,"table_match_prompt":"候选表格：\n{table_list}\n选择与{query}最相关的合并口径表格。{quantity_hint}","table_extract_prompt":"仅从合并口径提取营业收入：<search_result>收入报表</search_result>"}
```

表格 / 章节匹配模板以字符串替换渲染，未知占位符保留，字面 JSON 花括号不需转义；系统追加只输出序号的要求。它不同于 VL 的 str.format 模板。

#### 3. 文本检索配置

search_config 是自由 JSON；下表是实现实际读取的参数及兜底，不意味着所有参数都被模型强制校验。非 LLM 关键词 / 章节匹配支持 Python 正则，错误表达式保存时报 422。建议先用流式调试查看真正的候选、提示词和最终值。

| search_type | 配置键、默认值 | 占位符 label / 行为 |
|---|---|---|
| context | keywords=[]；context_before=200；context_after=200；max_results=5；max_total_results 默认每关键词上限×关键词数；sort_order=relevance；ignore_whitespace=false | 各关键词一个 label；合并重叠窗口并补齐跨窗口表格，按相关度 / 原文 asc / desc 取候选 |
| section | section_pattern=""；section_match_type 或 match_type=contains；threshold=0.8；max_results=3；sort_order=asc；ignore_whitespace=false；section_match_prompt=null | section_pattern 非空时用它作 label；否则回退章节标题；匹配章节包含其子章节，目录命中尝试映射正文；llm 模板非空须含 {section_list} |
| rule | keywords=[]；stop_words=["#","##","###","\n\n","\n","。",".","；",";"]；direction=forward；min_length=2；max_length=200；max_results=5；max_total_results 默认每关键词上限×关键词数；sort_order=relevance；ignore_whitespace=false | 各关键词一个 label；forward 向后扩展，backward 向前，both 双向；stop_words 按字面边界；max_length 是每一方向扩展窗口，最终片段不一定恰为该长度 |
| chunk_db | keywords=[]；兼容 keyword_filter 逗号 / 中文逗号分隔串；max_results 或 top_k=10；max_total_results 默认每关键词上限×关键词数；sort_order=relevance；ignore_whitespace=false | 按各关键词检索父分块；无关键词时取全体分块候选，截断后可能没有可注入的非空 label，推荐明确配置关键词 |
| bm25 | query_text 字符串或数组；top_k（兼容 max_results）=10；k1=1.5；b=0.75 | 各非空 query 一个 label；按分块快照 BM25 排序，中文连续串切双字词，英文数字按词切分，无需 embedding；top_k 必须正整数，k1 有限且>0，b 在0–1 |
| vector_db | query_text 字符串或数组；top_k 可选；score_threshold=null；score_ratio 默认 milvus.score_ratio=0.85；未指定上限时由 milvus.max_results=20 兜底 | 各非空 query 一个 label；默认对单文件全部子块向量打分后映射父块，超 max_bruteforce_subchunks=20000 降级 ANN；无子块向量返回空 |
| page | page_range 需单页“2”或连续区间“2-5”；max_length=30000；进阶联动另支持 page_source_field/max_pages | 固定 page_content；优先读 middle_json 原生逐页投影，旧记录回退 page_mapping，超长末尾截断 |
| hybrid | strategy=union 或 fallback（保存时必填）；items 非空数组；max_length（兼容 max_total_length）=100000 | 固定“混合检索结果”；详见本节“4. 混合检索 hybrid” |

context/rule/chunk_db 的 max_results 是每关键词数量，不是全请求总数；max_total_results 显式 0 表示不限制全局总数。实际抽取先取候选，再依据服务器 rerank 配置重排 / 截断，所以开启重排时最终顺序可与 sort_order 不同。表格重排使用表名、章节重排使用标题、其它文本重排使用片段正文；重排异常降级原候选顺序。

vector_db 使用默认 COSINE 相似度，越大越相似，score_threshold 是下限，不是 L2 距离上限。它不等价于 `POST /search`：后者直接返回 Milvus 子块命中，字段内部检索返回父分块。旧文件若无当前子块向量，可从 chunking 重试建立索引。

bm25 / vector_db 的 query_text 会去首尾空白、去重并剔除空串；use_llm!=0 时每个非空 query 均须在 text_extract_prompt 中有同名搜索占位符，否则保存 422。示例：

```json
{"field_id":"risk_bm25","field_name":"风险因素","source_type":"text","search_type":"bm25","search_config":{"query_text":["经营风险","重大不确定性"],"top_k":5,"k1":1.5,"b":0.75},"text_extract_prompt":"汇总风险：<search_result>经营风险</search_result>\n<search_result>重大不确定性</search_result>"}
```

```json
{"field_id":"advantage","field_name":"核心竞争力","source_type":"text","search_type":"vector_db","search_config":{"query_text":"公司的竞争优势","top_k":3,"score_threshold":0.5,"score_ratio":0.85},"text_extract_prompt":"归纳核心竞争力：<search_result>公司的竞争优势</search_result>"}
```

文本 page 不支持 all 或逗号列表；这类写法只适用于 VL。配置非法不一定在保存时拦截，运行时可得到空值及 page_range 非法原因。示例：

```json
{"field_id":"cover_title","field_name":"封面标题","source_type":"text","search_type":"page","search_config":{"page_range":"1-2","max_length":5000},"text_extract_prompt":"提取封面标题：<search_result>page_content</search_result>"}
```

context、section、rule、chunk_db 的保存配方：

```json
[
 {"field_id":"company_name","field_name":"公司名称","source_type":"text","search_type":"context","search_config":{"keywords":["公司名称","企业名称"],"context_before":20,"context_after":100,"max_results":3,"max_total_results":6,"ignore_whitespace":true},"text_extract_prompt":"提取全称：<search_result>公司名称</search_result>\n<search_result>企业名称</search_result>"},
 {"field_id":"business_scope","field_name":"经营范围","source_type":"text","search_type":"section","search_config":{"section_pattern":"经营范围","section_match_type":"contains","max_results":1},"text_extract_prompt":"完整提取经营范围：<search_result>经营范围</search_result>"},
 {"field_id":"registration_date","field_name":"注册日期","source_type":"text","search_type":"rule","search_config":{"keywords":["成立日期"],"direction":"forward","stop_words":["\n","。","；"],"max_length":50},"text_extract_prompt":"返回YYYY-MM-DD日期：<search_result>成立日期</search_result>"},
 {"field_id":"risk_chunks","field_name":"风险分块","source_type":"text","search_type":"chunk_db","search_config":{"keywords":["风险"],"max_results":5},"text_extract_prompt":"总结风险：<search_result>风险</search_result>"}
]
```

该数组是多个配置配方；保存时逐个对象 POST /extraction/fields，不支持直接提交数组。

#### 4. 混合检索 hybrid

所有通道按 items 顺序执行；union 汇总多路证据，按 chunk_id、table_index、坐标 / 文本去重，再做一次统一提取。fallback 采用第一个有检索证据 / 值的通道，其后标记 skipped；它不是在最终 LLM 抽取失败后再换路重试。

| 键 | 类型 / 默认 | 约束与说明 |
|---|---|---|
| strategy | string，必填 | union / fallback |
| max_length | integer，100000 | 合并证据字符预算；兼容 max_total_length，运行时至少1 |
| items | object[]，必填 | 非空；每项执行摘要写入 _hybrid.items |
| items[].id | string，必填 | 非空，数组内唯一 |
| items[].source_type | string，必填 | text / table / vl |
| items[].method | string，必填 | text：前述七种非 hybrid 方法；table：table_match（兼容 table）；vl：三种 VL 方法 |
| items[].config | object，默认{} | text 对应 search_config；table 对应表格配置键（兼容 keywords/match_type/max_results）；VL 可直接用视觉方法配置，也可嵌套 vl_config 并提供 vl_extract_prompt/vl_system_prompt |

union 不允许 VL；fallback 最多一个 VL 通道。最终 use_llm!=0 的 prompt 必须包含固定占位符 `<search_result>混合检索结果</search_result>`。文本和表格通道只返回原始证据；VL 通道自身已经产出最终抽取值，采用它后不再经过文本 LLM 二次抽取。某路异常会记为 error 并继续；所有通道无证据得到空结果，最终模型调用失败按字段失败处理。

union 配方：

```json
{"field_id":"revenue_union","field_name":"营业收入多源合并","source_type":"text","search_type":"hybrid","search_config":{"strategy":"union","max_length":20000,"items":[{"id":"正文","source_type":"text","method":"context","config":{"keywords":["营业收入"],"max_results":3}},{"id":"报表","source_type":"table","method":"table_match","config":{"table_name_pattern":"利润表","table_match_type":"contains","table_match_keywords":["利润表"]}}]},"text_extract_prompt":"核对正文和报表后提取营业收入：<search_result>混合检索结果</search_result>"}
```

fallback 配方：

```json
{"field_id":"signature_fallback","field_name":"签署日期兜底抽取","source_type":"text","search_type":"hybrid","search_config":{"strategy":"fallback","items":[{"id":"正文","source_type":"text","method":"context","config":{"keywords":["签署日期"]}},{"id":"视觉","source_type":"vl","method":"vl_locate","config":{"page_range":"all","field_hints":"签署日期、盖章页","key_pages_limit":3,"vl_extract_prompt":"提取签署日期，返回reason和value。"}}]},"text_extract_prompt":"提取签署日期：<search_result>混合检索结果</search_result>"}
```

调试新增 hybrid_start / hybrid_item_start / hybrid_item_progress / hybrid_item_done / hybrid_done；通道状态见 4.7。summary 内 hit_count 是命中证据数，adopted_count 是真正加入合并证据的条数，二者可因去重 / 字符预算不同。source_refs 允许文本 ref 和 _tables 同时存在。

#### 5. VL 三种方法配置

三种方法直接读取原始 PDF，vl_extract_prompt 必须含 reason 与 value 关键字。page_range 支持 all、单页、区间、逗号组合（例如“1-3,5”），超出文档的页过滤，重复页去重。max_pages 限制候选扫描页数；三个方法均使用该范围。

| 配置键 | 默认 | 方法与含义 |
|---|---|---|
| page_range | all | 三种方法，候选页范围 |
| max_pages | null | 三种方法，候选页上限，按已排序候选前 N 页 |
| max_pixels | 取运行时 vl_model.default_max_pixels，模型默认4000000 | 三种方法，单张图像像素上限 |
| field_hints | 空串 | progressive / locate，描述要找什么；强烈建议提供，当前保存模型未强制必填 |
| batch_size | 2 | progressive，每批扫描页数 |
| batch_prompt_template | null | progressive，自定义模板须含 {history}/{field_hints}/{page_label}/{total_pages}；另可用 {scan_scope} |
| grid_pages | 6 | locate，每张缩略图网格页数 |
| grid_cols | 3 | locate，网格列数 |
| max_concurrent | 20 | locate，定位并发上限，另受服务器 VL 全局并发池限制 |
| thumb_scale | 0.75 | locate，缩略图渲染缩放倍率 |
| key_pages_limit | 6 | locate，定位结果进入高清提取的关键页上限 |
| fallback_pages | 3 | locate，无定位命中时采用候选范围前 N 页 |
| locate_prompt_template | null | locate，自定义模板须含 {field_hints}/{page_labels}/{position_map}/{grid_rows}/{grid_cols} |
| page_source_field | null | 进阶字段，按普通字段的可用页码派生离散候选页 |

上述 vl_config 自由 JSON 参数并非全部有保存时范围校验，请使用正整数页数、合理缩放等有效值。自定义 VL 模板通过 str.format 渲染，字面 JSON 花括号须写成 {{ 与 }}；total_pages 始终是原 PDF 总页数。

三法完整配方（数组逐项保存）：

```json
[
 {"field_id":"company_vl","field_name":"视觉企业名称","source_type":"vl","vl_method":"vl_model","vl_config":{"page_range":"1-2","max_pixels":4000000},"vl_extract_prompt":"提取企业全称，先reason后value，只返回JSON。"},
 {"field_id":"contract_summary","field_name":"合同关键信息","source_type":"vl","vl_method":"vl_progressive","vl_config":{"page_range":"all","field_hints":"签署日期、签约方、合同金额","batch_size":2},"vl_extract_prompt":"结合逐批摘要总结合同要素，先reason后value，只返回JSON。"},
 {"field_id":"seal_date","field_name":"盖章签署日期","source_type":"vl","vl_method":"vl_locate","vl_config":{"page_range":"1-3,10-15","field_hints":"签署日期、印章","grid_pages":6,"grid_cols":3,"key_pages_limit":3,"fallback_pages":2},"vl_extract_prompt":"提取签署日期，先reason后value，只返回JSON。"}
]
```

VL 的 pages 为 []；source_pages 从 _vl.key_pages 推导。progressive 的 key_pages=null，不能把 target_pages 或全篇页数虚构为确定的引用页；target_pages 只说明扫描范围。无相关批次时 progressive 可能不执行最终聚合调用。

PDF 物理文件被清理后，PDF下载接口为404；字段抽取本身通常产出失败值 / 原因，VL调试流发error，不保证HTTP404。

#### 6. use_llm、空值重试与模型参数

use_llm=0 对 text/table 跳过最终提取提示词校验和最终抽取模型，保留检索及溯源；若使用 llm 匹配 / rerank 仍可能调外部模型。value 是按 label 拼接的原文，reason 固定为“未启用 LLM，直接返回检索原文”，pages=[]。

empty_retry_enabled=true 时，正常结果 value 为 null、空串或全空白会重新执行整个字段；empty_retry_count 是追加次数，默认2、范围1–10。数值0、布尔false不属于空值。模型异常不按空值追加；hybrid 内部通道不会叠加多层预算。追加尝试温度在原有效温度上固定 +0.1，上限1，并不逐次累加。

```json
{"field_id":"capital_retry","field_name":"注册资本","source_type":"text","search_type":"context","search_config":{"keywords":["注册资本"]},"text_extract_prompt":"提取金额：<search_result>注册资本</search_result>","empty_retry_enabled":true,"empty_retry_count":2,"extra_params":{"temperature":0.1,"top_p":0.8}}
```

模型参数优先级：服务器模型配置 < 本请求 model_config 分组 < 指标 extra_params（按键浅合并）。指标配置不能覆盖 model/messages/stream 这些请求结构键。流式重试会保留各次搜索 / prompt / 模型增量并发 retry 事件，只发布最终 result/done，调用方不要把每次模型增量都当最终抽取值。

#### 7. 进阶引用与页码联动

is_advanced=1 才解析 `<field_result>field_id</field_result>`，只能引用同类型普通字段。服务端扫描实际配置计算 depend_fields；删除或改变被引用普通字段类别时同时检查当前与历史版本引用。禁用依赖字段放行但消息带警告。

```json
{"field_id":"capital_by_company","field_name":"甲方注册资本","source_type":"text","is_advanced":1,"search_type":"context","search_config":{"keywords":["<field_result>party_a</field_result>"],"context_after":100},"text_extract_prompt":"从<search_result><field_result>party_a</field_result></search_result>提取注册资本。"}
```

text page 联动将 source_pages 的最小到最大值转为连续区间，max_pages 限制跨度；VL 联动只取离散页，max_pages 限制页数。均以模型页优先、命中页兜底，覆盖手工 page_range；无任何可用页时失败。保存前请先创建同类型普通 party_a 字段。

```json
{"field_id":"capital_by_page","field_name":"甲方所在页注册资本","source_type":"text","is_advanced":1,"search_type":"page","search_config":{"page_source_field":"party_a","max_pages":3,"max_length":30000},"text_extract_prompt":"提取注册资本：<search_result>page_content</search_result>"}
```

```json
{"field_id":"seal_by_page","field_name":"甲方所在页印章","source_type":"vl","is_advanced":1,"vl_method":"vl_locate","vl_config":{"page_source_field":"party_a","max_pages":3,"field_hints":"印章、签署日期"},"vl_extract_prompt":"判断是否盖章，先reason后value，只返回JSON。"}
```

hybrid 中 text/page 或 VL 通道也可配置 page_source_field，分别派生连续 / 离散页，按通道 id 写 _hybrid_page_links。普通进阶溯源写 _resolved_refs、_page_link（source_field/source_pages/pages_from/mode/derived_range或derived_pages/capped），缺值引用另写 _empty_refs。

上游引用为空时列表里因引用变空的关键词会剔除；如果该字段仍从其它有效关键词取得证据或值，不应笼统判断必然失败。最终成功判定结合实际值与真实命中引用，不以来源元数据对象非空作为成功依据。

#### 8. 输出、占位符与排错

服务器为 text/table 追加外层单对象 reason/value/pages 输出约束，不应在 prompt 要求多个并列外层对象；value 内部可以是数组 / 对象，API 通常序列化为字符串。模型自报 pages 归一后存 model_pages；source_pages 读取时推导，见溯源手册。

所有关键词 / query 的 label 必须与 prompt 对应。表格 label 为 table_name_pattern 或“表格”，page 固定 page_content，hybrid 固定“混合检索结果”。全部无命中时生产抽取一般直接空结果；有其它路命中而某个占位符缺失时，该占位符替换成“未找到”文字；调试流可展示其实际请求。

排查顺序：先确认文件产物与 PDF 存在，再检查已选版本和类型实参，查看流式 search_results / prompt.user_prompt / llm_response.raw_response；hybrid 先看每路状态与 adopted_count。不要把同步 llm_output 当作原始模型JSON，也不要把同步 table 的全部表格预览误认为最终命中集。

### 15.5 `source_refs` 溯源结构与页码定位

> 对应服务版本 0.3.0。

#### 1. 先读顶层页码，再查看具体证据

字段结果查询、文件完整详情、field_done 与 extracting 阶段汇总中的字段结果均提供 pages 与 source_pages；只想跳页时优先读 source_pages，不必遍历溯源。调试 SSE 各分支 result 结构不同，不能笼统保证具有 source_pages，见4.7。

| 字段 | 类型 | 含义 | 存储与边界 |
|---|---|---|---|
| pages | integer[] | text/table 模型自报的实际参考页，1起始、去重升序 | 落库 model_pages；VL、use_llm=0、未返回时[]；模型范围串最多展开50页，跨度超过50时回退起始页 |
| source_pages | integer[] | 有效 pages 优先；无则从真实 source_refs 推导命中页 | 输出时现算，不落库；键恒存在于完整字段结果，但可以为[] |
| source_refs | object/null | 原文证据、坐标、高亮框、提示词注入文本、视觉 / 混合 / 进阶来源 | 无引用或失败可为null；有元数据不代表有真实命中 |

```json
{"field_id":"company_name","value":"示例科技有限公司","reason":"第3页明确写出公司全称。","pages":[3],"source_pages":[3],"source_refs":{"公司名称":[{"type":"context","start_pos":1000,"end_pos":1040,"page_num":"3","text":"公司名称：示例科技有限公司"}],"_texts":{"公司名称":"【第3页】公司名称：示例科技有限公司"}}}
```

旧记录的模型页码可能在 source_refs._model_pages，读取经 read_model_pages 兼容提升到 pages；对外source_refs剔除该旧键。直接查库仍可能看到。

#### 2. 来源布局及特殊键

不同来源允许同时出现，尤其 hybrid union 可能既含文本 ref 又含 _tables。应遍历全部真实 ref，不要遇到 _tables 就提前返回。

| 键 | 值类型 | 来源与含义 |
|---|---|---|
| 任意检索 label | ref[] | text：关键词 / 章节模式 / query_text；page固定page_content；union 的文本label可加通道id前缀 |
| _tables | ref[] | 表格真实证据；虽然以_开头，仍必须参与证据与页码汇总 |
| _texts | {label:string} | 各路实际注入提示词的文本，含页码标记并可能被字符 / Token预算裁剪；与未裁剪的ref.text不必逐字相同 |
| _vl | object | 视觉模型 method / total_pages / key_pages / target_pages / pages_capped / vl_total_tokens 等 |
| _hybrid | object | strategy / items / 可选selected_item；记录通道执行与采用状态 |
| _resolved_refs | {field_id:string} | 进阶字段引用实际填入值 |
| _page_link | object | 单一路径页码联动 source_field/source_pages/pages_from/mode/derived_range或derived_pages/capped |
| _hybrid_page_links | {item_id:object} | 混合通道各自页码联动，与_page_link结构相同 |
| _empty_refs | string[] | 进阶字段中未取得值的依赖ID |
| _params | object | 已渲染的类型实参 |
| _web_search | object | judge/custom外部网页来源，不含PDF页码 |
| _model_pages | integer[] | 旧数据兼容键，新API输出剔除 |

特殊元数据都不能当 ref 数组；_tables 是例外，属于真实引用。兼容存量数据时，应允许缺少 text、bboxes、page_nums、mapping_quality、target_pages 等可选键。

#### 3. text 与 table 的单条 ref

| 单条ref键 | 类型 | 条件与说明 |
|---|---|---|
| type | string | context/section/rule/chunk_db/bm25/vector_db/page/table |
| start_pos、end_pos | integer/null | Markdown原文半开区间坐标；page原生投影不保证具有该坐标 |
| text | string | 该条裸原文；table含“表格名称: …”前缀 |
| page_num | string/integer | 常规文本与表格多为字符串“3”/“3-5”/空；page逐页ref为整数 |
| page_nums | integer[]，可选 | 常规文本跨页时精确逐页集合，优先于宽泛范围串 |
| chunk_id、chunk_index | string、integer，可选 | chunk_db/bm25/vector_db分块来源 |
| table_index、table_name | integer、string，可选 | table来源 |
| bboxes | object[]，可选 | 命中的PDF块级高亮框，真实逐页，未必精确到每个字符 |
| bboxes[].page_num | integer | PDF真实页码，从1开始 |
| bboxes[].bbox | number[4] | [x0,y0,x1,y1]，与page_size使用同一坐标体系 |
| bboxes[].page_size | number[2] | 原PDF页宽、高，用于按显示尺寸缩放高亮框 |

text常规布局：

```json
{"注册资本":[{"type":"context","start_pos":5120,"end_pos":5680,"page_num":"3-4","page_nums":[3,4],"text":"注册资本：1000万元。","bboxes":[{"page_num":3,"bbox":[88,120.5,507.3,150.2],"page_size":[595,842]},{"page_num":4,"bbox":[88,72,507,95],"page_size":[595,842]}]}],"_texts":{"注册资本":"【第3页】注册资本：\n【第4页】1000万元。"}}
```

table布局：

```json
{"_tables":[{"type":"table","table_index":1,"table_name":"资产负债表","start_pos":5120,"end_pos":6890,"page_num":"12","text":"表格名称: 资产负债表\n<table>...</table>","bboxes":[{"page_num":12,"bbox":[88,120,507,680],"page_size":[595,842]}]}],"_texts":{"资产负债表":"【第12页】表格名称: 资产负债表\n<table>...</table>"}}
```

chunk_db/bm25/vector_db通常使用分块自带page_num；context/section/rule通过原文坐标查page_mapping；table读file_table.page_num。page_mapping使用有界锚点，不应将任意空白区间无条件归属上一个锚点的页面；未知时页码可为空。

#### 4. page 检索的三种ref形态

文本page_range仅单页或连续区间；“all”与“1,3,5”不是文本page方法的合法输入。优先使用middle_json原生页面投影，再回退旧page_mapping。

| 路径 | 关键字段 | 说明 |
|---|---|---|
| middle_json投影 | page_num为int；source_pages:int[]；mapping_quality="middle_json"；text/length/bboxes | 每页一条，不保证start_pos/end_pos；具备原生PDF页及块框 |
| page_mapping逐页切片 | page_num为int；start_pos/end_pos/length/text；可选bboxes | 每页一条，与原文坐标对应 |
| 旧映射低置信整段回退 | page_num为原page_range字符串；start_pos/end_pos/length/truncated/text；可能leading_unmapped=true | 无法给未知前导文本断言单页归属时保留范围ref |

```json
{"page_content":[{"type":"page","page_range":"3-4","length":8,"page_num":3,"source_pages":[3],"text":"第3页业务概况。","bboxes":[],"mapping_quality":"middle_json"},{"type":"page","page_range":"3-4","length":8,"page_num":4,"source_pages":[4],"text":"第4页业务范围。","bboxes":[],"mapping_quality":"middle_json"}],"_texts":{"page_content":"【第3页】第3页业务概况。\n---\n【第4页】第4页业务范围。"}}
```

ref.text可能保存完整页原文，_texts才是实际受max_length / 模型预算限制后注入的内容；不能根据ref.text推断全部文字均已发给模型。page并非必然没有bboxes。

#### 5. VL溯源与扫描范围

```json
{"_vl":{"method":"vl_locate","total_pages":48,"target_pages":[11,12,13,14,15],"pages_capped":false,"key_pages":[12,13,15],"vl_total_tokens":8421}}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| method | string | vl_model/vl_progressive/vl_locate |
| total_pages | integer | PDF总页数，不是本次扫描数量 |
| target_pages | integer[] | 纳入候选范围的页，1起始，受page_range/max_pages限制 |
| pages_capped | boolean | 是否因max_pages限制截断候选页 |
| key_pages | integer[]/null | model为实际送入视觉模型的页；locate为最终高清提取页；progressive为null |
| vl_total_tokens | integer | 视觉请求累积token用量，取决于供应商返回usage |
| batches_with_info | integer | 仅progressive，产生有效摘要的批次数 |

VL不带文字ref/page_num/bboxes，模型pages=[]。progressive.key_pages=null意味着无法确定具体引用页，source_pages=[]；可单独展示target_pages作为“已扫描范围”，不能用total_pages自动补成全部“证据页”。

#### 6. 混合检索溯源

_hybrid.strategy为union或fallback，items按配置顺序记录下表字段，fallback采用某路时另有selected_item。

| 通道字段 | 类型 | 说明 |
|---|---|---|
| id、source_type、method | string | 通道标识、来源及方法 |
| index | integer | 通道配置序号，1开始 |
| status | string | pending/running/matched/empty/error/skipped |
| matched、adopted | boolean | 是否命中 / 是否真正采用 |
| hit_count、adopted_count | integer | 原始命中数 / 去重与字符预算后采用数 |
| elapsed_ms | number | 通道耗时，毫秒 |
| source_pages | integer[] | 本路可用页码 |
| preview | string | 结果预览，最多1000字符 |
| message | string | 空值原因、采用说明等 |
| error | string/null | 该通道错误；通道失败不一定导致整个字段失败 |

union的文本引用可能成为“通道id:label”，表格统一保留在_tables，_texts固定“混合检索结果”。fallback保留被选通道原始布局，并附加_hybrid。

```json
{"正文:营业收入":[{"type":"context","start_pos":100,"end_pos":160,"page_num":"2","text":"营业收入100万元。"}],"_tables":[{"type":"table","table_index":1,"table_name":"利润表","page_num":"3","text":"表格名称: 利润表\n<table>...</table>"}],"_texts":{"混合检索结果":"【第2页】营业收入100万元。\n---\n【第3页】利润表…"},"_hybrid":{"strategy":"union","items":[{"id":"正文","index":1,"source_type":"text","method":"context","status":"matched","matched":true,"adopted":true,"hit_count":1,"adopted_count":1,"elapsed_ms":3.2,"source_pages":[2],"preview":"营业收入100万元。","message":"已加入组合证据","error":null},{"id":"报表","index":2,"source_type":"table","method":"table_match","status":"matched","matched":true,"adopted":true,"hit_count":1,"adopted_count":1,"elapsed_ms":2.1,"source_pages":[3],"preview":"利润表…","message":"已加入组合证据","error":null}]}}
```

#### 7. 分析规则的嵌套溯源

分析结果通常以field_id为key嵌套对应字段的source_refs；联网judge/custom另有_web_search。独立values模式没有PDF字段来源，一般没有依赖字段的文档引用。分析结果没有统一顶层pages/source_pages，要汇总PDF页需逐字段下钻。

```json
{"total_assets":{"_tables":[{"type":"table","table_index":1,"table_name":"资产负债表","page_num":"12","text":"资产总计1000万元"}]},"_web_search":{"query":"行业负债率","results":[{"name":"行业统计","url":"https://example.org/report","siteName":"示例站点","datePublished":"2026-01-01","summary":"行业统计信息"}]}}
```

_web_search是外部网页，URL不是PDF来源页。分析中嵌套字段缺少引用时应跳过，input_values只保存参与分析的值，不能拿它当作来源定位。

#### 8. 与后端相同的页码汇总规则

优先级：顶层有效pages > source_refs的真实引用页。每条ref依次采用非空bboxes[].page_num、非空page_nums、page_num；VL另加key_pages。结果去重升序。旧page_num单个区间串最多展开前5页（1-200→1,2,3,4,5），逐页bboxes/page_nums不受此限制；模型输出范围串的50页限制是另一套规则。

下面参考代码同时支持text/table/VL/hybrid，未将未知引用页虚构成全篇：

```python
from typing import Any

NON_REF_KEYS = {
    "_texts", "_vl", "_web_search", "_model_pages", "_resolved_refs",
    "_page_link", "_empty_refs", "_params", "_hybrid", "_hybrid_page_links",
}

def positive_int(value: Any):
    if isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, int) else int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 1 else None

def parse_page_num(value: Any) -> list[int]:
    direct = positive_int(value)
    if direct is not None:
        return [direct]
    if not isinstance(value, str):
        return []
    pages = set()
    for part in value.replace("，", ",").split(","):
        part = part.strip()
        if "-" in part:
            left, _, right = part.partition("-")
            start, end = positive_int(left), positive_int(right)
            if start is not None and end is not None and start <= end:
                pages.update(range(start, min(end, start + 4) + 1))
        else:
            number = positive_int(part)
            if number is not None:
                pages.add(number)
    return sorted(pages)

def pages_of_extraction(refs: Any) -> list[int]:
    if not isinstance(refs, dict):
        return []
    pages = set()
    vl = refs.get("_vl")
    if isinstance(vl, dict):
        for value in vl.get("key_pages") or []:
            number = positive_int(value)
            if number is not None:
                pages.add(number)
    for key, rows in refs.items():
        if key in NON_REF_KEYS or not isinstance(rows, list):
            continue
        for ref in rows:
            if not isinstance(ref, dict):
                continue
            boxes = ref.get("bboxes")
            if isinstance(boxes, list) and boxes:
                values = [box.get("page_num") for box in boxes if isinstance(box, dict)]
            elif isinstance(ref.get("page_nums"), list) and ref["page_nums"]:
                values = ref["page_nums"]
            else:
                pages.update(parse_page_num(ref.get("page_num")))
                continue
            pages.update(number for value in values if (number := positive_int(value)) is not None)
    return sorted(pages)

def pages_of_rule(refs: Any) -> list[int]:
    if not isinstance(refs, dict):
        return []
    pages = set()
    for key, field_refs in refs.items():
        if key.startswith("_"):
            continue
        pages.update(pages_of_extraction(field_refs))
    return sorted(pages)
```

消费方不要直接int(ref.page_num)，不要只读第一条ref，不要把所有下划线键一概丢弃（_tables是引用），也不要把候选扫描范围当已确认来源页。高亮需同时存在bbox与page_size；未知页、空数组、null均需容错。

### 15.6 库表结构

> 对应服务版本 0.3.0

当前共有 16 张关系表；下方 ORM 逐列表与 SQL 为当前定义。ORM= 是 SQLAlchemy 插入默认，DB= 是数据库服务端默认；两者不同。

数据库表结构、JSON 子结构（`page_mapping` / `search_config` / `vl_config` / `source_refs` / `web_search`）、Milvus 集合与建表 SQL 的**完整说明**。本文接口章节中的响应字段与 `source_refs` 结构均已在本节展开。

> **数据库**: MySQL 8.0+
> **字符集**: utf8mb4
> **排序规则**: utf8mb4_unicode_ci

---

#### 1. 表关系总览

##### 1.1 表关联

下图是业务关联，不代表每条边都有数据库外键。两个版本子表对主配置表声明了 ON DELETE CASCADE 外键；其余按业务 ID 查询和清理。

```text
project ── doc_type ─┬─ type_param
                    ├─ files ─┬─ file_content
                    │         ├─ file_table
                    │         ├─ file_chunk ── Milvus 子块
                    │         ├─ extraction_result
                    │         └─ analysis_result
                    ├─ extraction_field ── extraction_field_version
                    └─ analysis_rule ── analysis_rule_version

analysis_task：保存独立分析 async 任务状态与批次结果
invocation_log：按 log_id 保存三类正式调用，file_id/task_id 为可空关联标识
agent_conversation：保存文档智能体会话标题、可见问答与引用文件，不建文件外键
```

##### 1.2 表清单

| 序号 | 表名 | 说明 | 主键 |
|------|------|------|------|
| 1 | `doc_type` | 文档类型定义（配置作用域 + 模板/血缘标记） | `type_id` |
| 2 | `files` | 文件主表，记录文件基本信息和处理状态 | `file_id` |
| 3 | `file_content` | 文件解析后的全文内容 + middle_json + 页码映射 | `file_id` |
| 4 | `file_table` | 文件中提取的表格数据（含原文位置/页码） | `file_id` + `table_index` |
| 5 | `file_chunk` | 文件文本分块（含原文位置/页码） | `file_id` + `chunk_id` |
| 6 | `extraction_field` | 字段提取配置（按 type_id 隔离） | `field_id` |
| 7 | `analysis_rule` | 逻辑分析规则配置（按 type_id 隔离） | `rule_id` |
| 8 | `extraction_result` | 字段提取结果 | `file_id` + `field_id` |
| 9 | `analysis_result` | 逻辑分析结果 | `file_id` + `rule_id` |
| 10 | `analysis_task` | 独立分析异步任务状态和结果 | `task_id` |
| 11 | `invocation_log` | 文件上传、重试、独立分析的调用记录 | `log_id` |
| 12 | `project` | 文档类型的项目归类 | `project_id` |
| 13 | `type_param` | 类型入参定义 | `type_id` + `param_key` |
| 14 | `extraction_field_version` | 字段各版本完整配置 | `field_id` + `version` |
| 15 | `analysis_rule_version` | 规则各版本完整配置 | `rule_id` + `version` |
| 16 | `agent_conversation` | 文档智能体会话标题、问答和引用文件 | `conversation_id` |

> 表结构来自 `model/tables.py` ORM 定义；启动时 `service/init_service.py:run_init` 会自动建库建表并对旧库做增量 ALTER 迁移。本文已内联当前表结构说明。

---

#### 2. 文件处理相关表

##### 2.1 doc_type - 文档类型表

文档类型定义。每个文件、字段配置、规则配置都绑定一个 `type_id`，实现多类型配置隔离（配置不跨类型共享，共享靠 `POST /doctype/{id}/copy_from` 显式复制）。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `type_id` | `VARCHAR(64)` | 否 | PK | 类型唯一标识（默认类型固定为 `default`） |
| `type_name` | `VARCHAR(200)` | 否 | — | 类型显示名称 |
| `description` | `TEXT` | 是 | — | 类型描述 |
| `max_parse_pages` | `INTEGER` | 是 | — | 解析页数上限（NULL=不限制） |
| `enable_embedding` | `TINYINT` | 否 | ORM=1 | 是否执行 embedding 阶段（0=跳过向量化） |
| `is_default` | `TINYINT` | 否 | ORM=0 | 默认类型标记（默认类型不可删除） |
| `is_template` | `TINYINT` | 否 | ORM=0 | 模板标记；promote/demote 接口切换，0=普通类型、1=模板 |
| `parent_type_id` | `VARCHAR(64)` | 是 | — | copy_from 来源；import 当前不自动记录来源 |
| `project_id` | `VARCHAR(64)` | 是 | — | 项目归类，当前源码保留此维度 |
| `enabled` | `TINYINT` | 否 | ORM=1 | 是否启用 |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

###### 说明

- 与 `files` / `extraction_field` / `analysis_rule` 均为 **1:N**（通过各表 `type_id` 列关联，无外键约束）
- 删除非默认类型且其下有文件/配置时需 `force=true`（级联清理文件内容 + Milvus 向量 + 配置）

---

##### 2.2 files - 文件主表

记录上传文件的基本信息和处理进度状态。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | `VARCHAR(64)` | 否 | PK | 文件唯一标识；上传按类型、文件名、纳秒时间和随机盐计算 SHA256 前32位 |
| `type_id` | `VARCHAR(64)` | 否 | ORM=default | 类型唯一标识（默认类型固定为 `default`） |
| `file_name` | `VARCHAR(512)` | 否 | — | 原始文件名 |
| `file_size` | `BIGINT` | 否 | ORM=0 | 文件大小（字节） |
| `input_params` | `JSON` | 是 | — | 调用参数与类型默认值合并后的快照，重试沿用 |
| `config_snapshot` | `JSON` | 是 | — | 本次执行实际配置快照 |
| `create_time` | `DATETIME` | 否 | DB=now() | 文件上传时间 |
| `start_parsing_time` | `DATETIME` | 是 | — | 开始解析时间 |
| `end_parsing_time` | `DATETIME` | 是 | — | 解析完成时间 |
| `start_tableing_time` | `DATETIME` | 是 | — | 开始表格名识别时间 |
| `end_tableing_time` | `DATETIME` | 是 | — | 表格名识别完成时间 |
| `start_chunking_time` | `DATETIME` | 是 | — | 开始分块时间 |
| `end_chunking_time` | `DATETIME` | 是 | — | 分块完成时间 |
| `start_embedding_time` | `DATETIME` | 是 | — | 开始向量化时间 |
| `end_embedding_time` | `DATETIME` | 是 | — | 向量化完成时间 |
| `start_extracting_time` | `DATETIME` | 是 | — | 开始字段提取时间 |
| `end_extracting_time` | `DATETIME` | 是 | — | 字段提取完成时间 |
| `start_analyzing_time` | `DATETIME` | 是 | — | 开始逻辑分析时间 |
| `end_analyzing_time` | `DATETIME` | 是 | — | 逻辑分析完成时间 |
| `progress` | `VARCHAR(32)` | 否 | ORM=parsing | 当前处理进度状态 |
| `error` | `TEXT` | 是 | — | 错误摘要 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

###### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_files_type_id` | `type_id` | 普通索引 |

###### progress 字段枚举值

| 值 | 说明 | 下一状态 |
|----|------|----------|
| `queued` | 等待全进程管线令牌 | `parsing` 或重试目标阶段 |
| `parsing` | 正在解析文件 | `tableing` / `parsing_failed` |
| `parsing_failed` | 文件解析失败 | - |
| `tableing` | 正在识别表格名称（LLM） | `chunking` / `tableing_failed` |
| `tableing_failed` | 表格名称识别失败 | - |
| `chunking` | 正在分块 | `embedding` / `chunking_failed` |
| `chunking_failed` | 分块失败 | - |
| `embedding` | 正在向量化 | `extracting` / `embedding_failed` |
| `embedding_failed` | 向量化失败 | - |
| `extracting` | 正在提取字段 | `analyzing` / `extracting_failed` |
| `extracting_failed` | 字段提取失败 | - |
| `analyzing` | 正在逻辑分析 | `complete` / `analyzing_failed` |
| `analyzing_failed` | 逻辑分析失败 | - |
| `complete` | 处理完成 | - |

###### 状态流转图

```
queued ──▶ parsing ──▶ tableing ──▶ chunking ──▶ embedding ──▶ extracting ──▶ analyzing ──▶ complete
    │           │            │            │              │              │
    ▼           ▼            ▼            ▼              ▼              ▼
parsing_   tableing_    chunking_   embedding_    extracting_    analyzing_
 failed     failed       failed       failed        failed         failed
```

###### 示例数据

```json
{
  "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
  "type_id": "default",
  "file_name": "2024年度财务报告.pdf",
  "file_size": 2048576,
  "create_time": "2025-01-15 10:30:00",
  "start_parsing_time": "2025-01-15 10:30:01",
  "end_parsing_time": "2025-01-15 10:31:15",
  "start_tableing_time": "2025-01-15 10:31:15",
  "end_tableing_time": "2025-01-15 10:31:18",
  "start_chunking_time": "2025-01-15 10:31:18",
  "end_chunking_time": "2025-01-15 10:31:20",
  "start_embedding_time": "2025-01-15 10:31:20",
  "end_embedding_time": "2025-01-15 10:32:00",
  "start_extracting_time": "2025-01-15 10:32:00",
  "end_extracting_time": "2025-01-15 10:33:00",
  "start_analyzing_time": "2025-01-15 10:33:00",
  "end_analyzing_time": "2025-01-15 10:33:30",
  "progress": "complete",
  "error": null,
  "updated_at": "2025-01-15 10:33:30"
}
```

---

##### 2.3 file_content - 文件内容表

存储文件解析后的完整 Markdown 格式文本内容、MinerU 原始布局 JSON 以及位置→页码/bbox 映射。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | `VARCHAR(64)` | 否 | PK | 文件唯一标识；上传按类型、文件名、纳秒时间和随机盐计算 SHA256 前32位 |
| `file_content` | `LONGTEXT` | 否 | — | 解析后的全文内容（Markdown 格式） |
| `middle_json` | `LONGTEXT` | 是 | — | MinerU 原始布局 JSON（`pdf_info[].para_blocks` 结构，page_mapping 的构建来源） |
| `page_mapping` | `JSON` | 是 | — | Markdown 位置 → PDF 页码/bbox 映射（parsing 阶段由 `utils/page_mapping.py:build_page_mapping` 构建） |

###### 说明

- 与 `files` 表是 **1:1** 关系
- 内容为 Markdown 格式，章节使用 `# 编号 标题` 格式
- 存储上限约 4GB（LONGTEXT）

###### 示例数据

```json
{
  "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
  "file_content": "# 1 公司简介\n\n某某科技有限公司成立于2010年...\n\n# 2 财务报表\n\n## 2.1 资产负债表\n\n..."
}
```

###### page_mapping 结构

按 `start_pos` 排序的数组，每项把 markdown 中一个锚点位置映射到 PDF 页码与块级框：

```json
[
  {"start_pos": 0,    "end_pos": 50,   "page_num": 1, "bbox": [88.0, 72.5, 507.3, 96.1],   "page_size": [595.0, 842.0]},
  {"start_pos": 1208, "end_pos": 1214, "page_num": 2, "bbox": [90.2, 110.0, 505.8, 396.4], "page_size": [595.0, 842.0]}
]
```

- **构建方式**：parsing 阶段由 `build_page_mapping(md_content, middle_json)` 根据文字 / 表格块建立有界映射；匹配投影、锚点范围与歧义降级规则统一见第15.8节 MinerU / 页码映射说明。
- **坐标系**：`page_num` 为 1-indexed 页码；`bbox = [x0, y0, x1, y1]` 为左上原点坐标，与 `page_size = [w, h]` 同一单位（MinerU 输出）；前端按 `canvas尺寸 / page_size` 线性缩放画框。
- **容错**：`bbox` / `page_size` 在 middle_json 缺失时不带该键（存量老数据全部不带 bbox）；`middle_json` 为空时 `page_mapping` 为 `[]`，下游页码/高亮功能降级。
- page_mapping 用于按 Markdown 位置反查表格、分块及一般文本命中的页码 / 坐标；文本 page 检索还可直接从 middle_json 构建原生逐页投影及 bbox，并不依赖此映射。查询入口：`lookup_page_num(mapping, start, end)` 返回页码字符串（`"3"` 或跨页 `"3-5"`）；`lookup_bboxes(mapping, start, end)` 返回命中范围内 `[{page_num, bbox, page_size}]`（无 bbox 条目跳过）。

---

##### 2.4 file_table - 文件表格表

存储从文件中提取的表格数据（tableing 阶段写入，表名由 LLM 从表格前文识别）。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | `VARCHAR(64)` | 否 | PK | 文件唯一标识；上传按类型、文件名、纳秒时间和随机盐计算 SHA256 前32位 |
| `table_index` | `INTEGER` | 否 | PK | 表格序号（从 1 开始） |
| `total_table` | `INTEGER` | 否 | ORM=0 | 该文件的表格总数 |
| `table_name` | `VARCHAR(500)` | 否 | ORM=空字符串 | 表格名称（LLM 从前文识别，截断至 30 字符；失败回退表格前最后一行） |
| `table_content` | `LONGTEXT` | 否 | — | 表格内容（`<table>...</table>` HTML，MinerU 原样输出） |
| `start_pos` | `INTEGER` | 否 | ORM=0 | 表格 HTML 在 markdown 全文中的起始位置 |
| `end_pos` | `INTEGER` | 否 | ORM=0 | 表格 HTML 在 markdown 全文中的结束位置 |
| `page_num` | `VARCHAR(20)` | 是 | ORM=空字符串 | 所在 PDF 页码（`"3"` 或跨页 `"3-5"`，经 page_mapping 查得） |

###### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_file_table_file_id` | `file_id` | 普通索引 |

###### 说明

- 与 `files` 表是 **1:N** 关系（一个文件可有多个表格）
- 复合主键：`file_id` + `table_index`
- `table_content` 为 **HTML `<table>` 片段**（非 Markdown 表格）；`start_pos`/`end_pos` 是 table 类字段抽取时 `source_refs.bboxes` 定位的坐标来源

###### 示例数据

```json
{
  "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
  "table_index": 1,
  "total_table": 3,
  "table_name": "合并资产负债表",
  "table_content": "<table><tr><td>项目</td><td>期末余额</td><td>期初余额</td></tr><tr><td>货币资金</td><td>1,234,567</td><td>987,654</td></tr></table>",
  "start_pos": 5120,
  "end_pos": 6890,
  "page_num": "12"
}
```

---

##### 2.5 file_chunk - 文件分块表

存储文件文本分块，用于检索和向量化。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | `VARCHAR(64)` | 否 | PK | 文件唯一标识；上传按类型、文件名、纳秒时间和随机盐计算 SHA256 前32位 |
| `chunk_id` | `VARCHAR(64)` | 否 | PK | 分块唯一 ID（`SHA256(file_id + chunk_index)[:32]`，确定性可重算） |
| `chunk_index` | `INTEGER` | 否 | ORM=0 | 分块序号（从 0 开始） |
| `total_chunks` | `INTEGER` | 否 | ORM=0 | 该文件的分块总数 |
| `chunk_content` | `TEXT` | 否 | — | 分块文本内容 |
| `start_pos` | `INTEGER` | 否 | ORM=0 | 表格 HTML 在 markdown 全文中的起始位置 |
| `end_pos` | `INTEGER` | 否 | ORM=0 | 表格 HTML 在 markdown 全文中的结束位置 |
| `page_num` | `VARCHAR(20)` | 是 | ORM=空字符串 | 所在 PDF 页码（`"3"` 或跨页 `"3-5"`，经 page_mapping 查得） |

###### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_file_chunk_file_id` | `file_id` | 普通索引 |

###### 说明

- 与 `files` 表是 **1:N** 关系
- 复合主键：`file_id` + `chunk_id`
- 分块参数由 `configs/config.yaml` 的 `chunking` 节决定（默认 `chunk_size: 512`、`chunk_overlap: 50`，递归分隔符 `["\n\n", "\n", "。", " "]`）
- **表格作为独立 chunk 保留**（不参与递归切分），`chunk_content` 含 `table_name\n<table>...` 前缀；按当前 tokenizer.encoding 估算超过 8192 Token 的超长表格按 `</tr>` / `</td>` / `\n` 边界拆分
- `start_pos`/`end_pos` 是 `chunk_db`/`vector_db` 检索结果做 bbox 定位的坐标来源

###### 示例数据

```json
{
  "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
  "chunk_id": "9f86d081884c7d659a2feaa0c55ad015",
  "chunk_index": 0,
  "total_chunks": 15,
  "chunk_content": "# 1 公司简介\n\n某某科技有限公司（以下简称\"公司\"）成立于2010年，是一家专注于人工智能技术研发的高新技术企业...",
  "start_pos": 0,
  "end_pos": 512,
  "page_num": "1"
}
```

---

#### 3. 配置相关表

##### 3.1 extraction_field - 字段提取配置表

定义需要从文档中提取的字段及其提取方式。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `field_id` | `VARCHAR(100)` | 否 | PK | 字段唯一标识 |
| `type_id` | `VARCHAR(64)` | 否 | ORM=default | 类型唯一标识（默认类型固定为 `default`） |
| `latest_version` | `INTEGER` | 否 | ORM=1 | 当前最新配置版本 |
| `field_name` | `VARCHAR(200)` | 否 | — | 字段显示名称 |
| `source_type` | `ENUM('table','text','vl')` | 否 | — | 数据源类型 |
| `enabled` | `TINYINT` | 否 | ORM=1 | 是否启用 |
| `priority` | `INTEGER` | 否 | ORM=0 | 优先级 |
| `is_advanced` | `TINYINT` | 否 | ORM=0 | 是否进阶字段（1=依赖前序普通字段，在普通字段全部抽完后执行；NULL/0=普通字段） |
| `depend_fields` | `JSON` | 是 | — | 进阶字段引用的普通字段 ID 数组（保存时由服务端扫描配置算出，非调用方指定） |
| `extra_params` | `JSON` | 是 | — | 指标级模型附加参数 |
| `use_llm` | `TINYINT` | 否 | ORM=1 | 是否走 LLM 二次抽取（0=直接返回检索原文；仅 text / table 生效，vl 恒需模型） |
| `empty_retry_enabled` | `TINYINT` | 否 | ORM=False | 空值追加重试开关 |
| `empty_retry_count` | `INTEGER` | 否 | ORM=2 | 首次之外追加重试次数 |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |
| `table_name_pattern` | `VARCHAR(500)` | 是 | — | 【表格类】表格名称匹配模式（兼容旧配置；也作为占位符 label） |
| `table_match_type` | `ENUM('exact','fuzzy','contains','llm')` | 是 | — | 【表格类】表格匹配方式 |
| `table_match_keywords` | `JSON` | 是 | — | 【表格类】匹配关键词数组（优先于 table_name_pattern） |
| `table_match_max_results` | `INTEGER` | 是 | — | 【表格类】最多匹配的表格数（0/NULL=不限） |
| `table_system_prompt` | `TEXT` | 是 | — | 【表格类】LLM system 提示词（可选） |
| `table_match_prompt` | `TEXT` | 是 | — | 表名 LLM 匹配自定义模板；非空须包含 {table_list} |
| `table_extract_prompt` | `TEXT` | 是 | — | 【表格类】LLM 提取提示词 |
| `search_type` | `ENUM('context','section','rule','chunk_db','bm25','vector_db','page','hybrid')` | 是 | — | 【文本类】检索方式 |
| `search_config` | `JSON` | 是 | — | 【文本类】检索配置参数 |
| `text_system_prompt` | `TEXT` | 是 | — | 【文本类】LLM system 提示词（可选） |
| `text_extract_prompt` | `TEXT` | 是 | — | 【文本类】LLM 提取提示词 |
| `vl_method` | `ENUM('vl_model','vl_progressive','vl_locate')` | 是 | — | 【VL 类】VL 抽取方法 |
| `vl_config` | `JSON` | 是 | — | 【VL 类】VL 方法参数（按 vl_method 不同） |
| `vl_system_prompt` | `TEXT` | 是 | — | 【VL 类】VL 系统提示词（可选） |
| `vl_extract_prompt` | `TEXT` | 是 | — | 【VL 类】VL 最终提取提示词（vl 类必填，含 `reason`/`value` 关键字；实际发送时固定要求先 reason 后 value） |

###### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_extraction_field_type_id` | `type_id` | 普通索引 |

> 上述 4 列与 `source_type` ENUM 加入 `'vl'` 的扩展由 `service/init_service.py` 启动时自动 ALTER TABLE 迁移（ADD COLUMN + MODIFY COLUMN），不需要手工迁移脚本。

###### 枚举值说明

**source_type（数据源类型）**

| 值 | 说明 |
|----|------|
| `table` | 从 file_table 表中匹配表格后送 LLM 抽取；use_llm=0 返回命中的表格原文 |
| `text` | 从 file_content / file_chunk / Milvus 检索后送 LLM 抽取；支持 hybrid 组合来源，use_llm=0 可返回检索原文 |
| `vl` | 直接读原始 PDF（由 `vl_model.pdf_storage_dir` 定目录，默认 `uploads/{file_id}.pdf`），由 VL 视觉模型先输出 reason 再输出 value，直出 `{reason, value}` JSON，**不**走文本 LLM 二次抽取 |

**table_match_type（表格匹配方式）**

| 值 | 说明 |
|----|------|
| `exact` | Python 正则 fullmatch |
| `fuzzy` | 普通词用 SequenceMatcher，相似度≥80%；含正则元字符的词用正则 search |
| `contains` | Python 正则 search |
| `llm` | LLM 语义匹配 |

**search_type（文本检索方式）**

| 值 | 说明 |
|----|------|
| `context` | 上下文检索（关键词 + 前后文窗口） |
| `section` | 章节检索，支持 Markdown # 标题及编号标题，匹配章节包含子章节 |
| `rule` | 规则检索（关键词 + 停止词边界） |
| `chunk_db` | 对 file_chunk 父分块按关键词检索 |
| `bm25` | 对分块快照做 BM25 词法排序，无需 embedding |
| `vector_db` | 单文件子块向量打分后回填父块；超规模时降级 Milvus ANN |
| `page` | 按单页 / 连续区间取原生逐页文本；旧数据回退 Markdown 位置映射，占位符固定 `page_content` |
| `hybrid` | 按 items 顺序组合多路文本 / 表格；union 合并证据，fallback 采用首个命中通道并可用 VL 兜底 |

**vl_method（VL 抽取方法）**

| 值 | 说明 |
|----|------|
| `vl_model` | 全量模式：把 `page_range` 指定页一次性塞 VL，1 次调用产 JSON |
| `vl_progressive` | 逐批扫描：按 `batch_size` 分批，让 VL 自判相关性 + 摘要，最后一次文本聚合 |
| `vl_locate` | 两轮：第一轮缩略图网格并行让 VL 定位关键页，第二轮把关键页高清重渲染塞给 VL |

###### search_config JSON 结构

根据 `search_type` 不同，结构有所差异。下列是配置示例值；逐键默认值、边界及完整保存请求见附录“字段提取配置手册”，不要把示例中的 top_k 当服务器默认值：

**context 模式**
```json
{
  "keywords": ["关键词1", "关键词2"],
  "context_before": 200,
  "context_after": 200,
  "max_results": 5,
  "sort_order": "asc"
}
```

**section 模式**
```json
{
  "section_pattern": "章节标题",
  "section_match_type": "contains",
  "threshold": 0.8,
  "max_results": 3,
  "section_match_prompt": null
}
```

**rule 模式**
```json
{
  "keywords": ["关键词"],
  "stop_words": ["\n", "。"],
  "direction": "forward",
  "min_length": 2,
  "max_length": 200,
  "max_results": 5
}
```

**chunk_db 模式**
```json
{
  "keywords": ["关键词"],
  "max_results": 10,
  "sort_order": "asc"
}
```

**vector_db 模式**
```json
{
  "query_text": "查询文本",
  "top_k": 5,
  "score_threshold": 0.5,
  "score_ratio": 0.85
}
```

top_k 可省略；未指定上限时由 milvus.max_results（模型默认20）兜底。默认 COSINE 分数越大越相似，score_threshold 为下限；内部检索与直接返回 Milvus 子块的 POST /search 不同。

**bm25 模式**
```json
{"query_text":["营业收入","主营业务收入"],"top_k":10,"k1":1.5,"b":0.75}
```

query_text 支持字符串 / 字符串数组，每个非空查询独立作为搜索占位符 label。top_k 为正整数，k1 有限且大于0，b 在0–1。

**hybrid 模式**
```json
{"strategy":"union","max_length":20000,"items":[{"id":"正文","source_type":"text","method":"context","config":{"keywords":["营业收入"]}},{"id":"报表","source_type":"table","method":"table_match","config":{"table_name_pattern":"利润表","table_match_type":"contains"}}]}
```

strategy 必填为 union / fallback，items 为非空数组、id 唯一。union 禁止 VL；fallback 最多一个 VL 通道。最终文本抽取占位符固定为 `<search_result>混合检索结果</search_result>`。source_refs 可同时包含文本引用、_tables 和 _hybrid。

**page 模式**
```json
{
  "page_range": "3-5",
  "max_length": 30000
}
```
- `page_range`：仅 `"3"` / `"3-5"`，不支持 all 或逗号列表。优先从 middle_json 构建逐页投影；不可用时回退 page_mapping 切 Markdown。原生投影 ref 可带逐页 bbox / source_pages / mapping_quality，且不保证有 Markdown start_pos/end_pos。
- `max_length`：注入 prompt 的最大字符数，超出从末尾截断（默认 30000）
- `page_source_field`（仅 `is_advanced=1`）：来源普通字段的 `field_id`。抽取时取该字段的
  **`source_pages`（可用页码：模型自报优先、程序命中页兜底）** 派生 `page_range = [min, max]`，
  **覆盖**手填的 `page_range`；来源字段**无任何可用页码**时该进阶字段才失败
- `max_pages`（仅 `is_advanced=1`）：派生区间的最大跨度，超出时从最小页起收敛为该页数

###### vl_config JSON 结构

根据 `vl_method` 不同，结构差异较大：

**vl_model 模式**
```json
{
  "page_range": "all",
  "max_pixels": 4000000
}
```
- `page_range`：`"all"` 或 `"1-3"` / `"1-3,5"`；超出文档页数的页过滤，重复页去重并排序，不会把越界页改成末页。三种 VL 方法均支持；max_pages 可限制排序后的前 N 个候选页。
- `max_pixels`：单图像素上限，超出按比例缩

**vl_progressive 模式**
```json
{
  "field_hints": "投资金额、签署日期",
  "batch_size": 2,
  "max_pixels": 4000000,
  "batch_prompt_template": null
}
```
- `field_hints`：人类语言提示要找的字段
- `batch_size`：每批塞 VL 的页数
- `batch_prompt_template`：可选自定义模板，留 `null` 时使用 `service/vl_service/_defaults.py:DEFAULT_BATCH_PROMPT`；必须含占位符 `{field_hints} {page_label} {total_pages} {history}`

**vl_locate 模式**
```json
{
  "field_hints": "资产总额、负债总额",
  "grid_pages": 6,
  "grid_cols": 3,
  "max_concurrent": 20,
  "thumb_scale": 0.75,
  "key_pages_limit": 6,
  "fallback_pages": 3,
  "max_pixels": 4000000,
  "locate_prompt_template": null
}
```
- `grid_pages` / `grid_cols`：每张缩略图网格的页数与列数，如 grid_pages=6、grid_cols=3 时为2行
- `max_concurrent`：第一轮多网格并行上限，模型请求还受全局 `concurrency.global_vl` 并发池限制；旧 vl_model.global_max_concurrency 只作兼容迁移来源
- `thumb_scale`：缩略图缩放系数
- `key_pages_limit`：第一轮命中的关键页上限（去重排序后截断）
- `fallback_pages`：第一轮一页未命中时回退取前 N 页
- `locate_prompt_template`：可选自定义模板，留 `null` 时用 `_defaults.py:DEFAULT_LOCATE_PROMPT`；必须含占位符 `{field_hints} {page_labels} {position_map} {grid_rows} {grid_cols}`

> VL 模板里字面 `{ }` 必须写成 `{{ }}` 转义（后端用 `str.format()` 渲染）。

###### 示例数据

**表格类字段**
```json
{
  "field_id": "total_revenue",
  "type_id": "default",
  "field_name": "营业总收入",
  "source_type": "table",
  "enabled": 1,
  "priority": 1,
  "table_name_pattern": "利润表",
  "table_match_type": "fuzzy",
  "table_extract_prompt": "以下是利润表：\n<search_result>利润表</search_result>\n\n请提取营业总收入金额。",
  "search_type": null,
  "search_config": null,
  "text_extract_prompt": null
}
```

**文本类字段**
```json
{
  "field_id": "company_name",
  "type_id": "default",
  "field_name": "公司名称",
  "source_type": "text",
  "enabled": 1,
  "priority": 0,
  "table_name_pattern": null,
  "table_match_type": null,
  "table_extract_prompt": null,
  "search_type": "context",
  "search_config": {
    "keywords": ["公司名称", "企业名称"],
    "context_before": 50,
    "context_after": 100
  },
  "text_extract_prompt": "从以下内容提取公司全称：\n<search_result>公司名称</search_result>\n<search_result>企业名称</search_result>"
}
```

**VL 类字段（vl_locate）**
```json
{
  "field_id": "total_assets",
  "type_id": "default",
  "field_name": "资产总额",
  "source_type": "vl",
  "enabled": 1,
  "priority": 2,
  "table_name_pattern": null,
  "table_match_type": null,
  "table_extract_prompt": null,
  "search_type": null,
  "search_config": null,
  "text_extract_prompt": null,
  "vl_method": "vl_locate",
  "vl_config": {
    "field_hints": "资产总额、负债总额",
    "grid_pages": 6,
    "grid_cols": 3,
    "max_concurrent": 20,
    "thumb_scale": 0.75,
    "key_pages_limit": 6,
    "fallback_pages": 3,
    "max_pixels": 4000000
  },
  "vl_system_prompt": null,
  "vl_extract_prompt": "请基于以上图片提取「资产总额」。\n请务必先输出 reason，再输出 value；请只返回 JSON：{\"reason\": \"看到的页码与位置\", \"value\": \"数值（含单位）\"}\n未找到返回：{\"reason\": \"未找到\", \"value\": \"\"}"
}
```

---

##### 3.2 analysis_rule - 逻辑分析规则表

定义基于提取字段进行二次计算或判断的规则。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `rule_id` | `VARCHAR(100)` | 否 | PK | 规则唯一标识 |
| `type_id` | `VARCHAR(64)` | 否 | ORM=default | 类型唯一标识（默认类型固定为 `default`） |
| `latest_version` | `INTEGER` | 否 | ORM=1 | 当前最新配置版本 |
| `rule_name` | `VARCHAR(200)` | 否 | — | 规则显示名称 |
| `rule_type` | `ENUM('judge','calc','custom')` | 否 | — | 规则类型 |
| `expression` | `TEXT` | 否 | — | 表达式/提示词 |
| `system_prompt` | `TEXT` | 是 | — | LLM system 提示词（judge / custom 类可选） |
| `depend_fields` | `JSON` | 是 | — | 调用方显式声明的规则依赖字段 ID 数组；不从 expression 自动补齐，用于输入留痕、值校验、溯源及独立分析覆盖门控 |
| `extra_params` | `JSON` | 是 | — | 指标级模型附加参数 |
| `web_search` | `JSON` | 是 | — | 网络搜索配置（judge / custom 类可选，见下） |
| `is_formatted` | `TINYINT` | 否 | ORM=0 | 格式化输出开关（custom 类，1=按 `output_schema` 返回结构化 JSON） |
| `output_schema` | `JSON` | 是 | — | 格式化输出的字段树（custom 且 `is_formatted=1` 时必填，见下） |
| `enabled` | `TINYINT` | 否 | ORM=1 | 是否启用 |
| `priority` | `INTEGER` | 否 | ORM=0 | 优先级 |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

###### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_analysis_rule_type_id` | `type_id` | 普通索引 |

###### 枚举值说明

**rule_type（规则类型）**

| 值 | 说明 | expression 用途 |
|----|------|-----------------|
| `judge` | 判断类 | 发送给 LLM 进行判断的完整提示词 |
| `calc` | 计算类 | 数学表达式（支持 +、-、*、/、()） |
| `custom` | 自定义类 | 发送给 LLM 自由生成的完整提示词（先输出 reason 再输出 value，返回 `{reason, value}`；`is_formatted=1` 时按 `output_schema` 产出结构化 JSON） |

###### depend_fields JSON 结构

字符串数组，列出该规则依赖的所有 `field_id`：

```json
["total_revenue", "net_profit", "total_assets"]
```

###### web_search JSON 结构

judge / custom 类规则可选的联网检索增强（`service/analysis_service.py:apply_web_search`，博查 API）：

```json
{
  "enabled": true,
  "query": "<field_result>company_name</field_result> 最新行政处罚",
  "count": 5,
  "freshness": "oneYear"
}
```

- `query` 支持 `<field_result>field_id</field_result>` 占位符，先用提取结果解析再搜索
- 搜索结果替换 `expression` 中的 `<web_search_result/>` 占位符后送 LLM
- 溯源数据写入 `analysis_result.source_refs` 的 `_web_search` 键

###### output_schema JSON 结构

custom 类规则 `is_formatted=1` 时的输出字段树（`utils/output_schema.py` 校验并渲染成结构说明 + 示例 JSON 注入提示词）：

```json
[
  { "key": "总股东数", "type": "number", "example": "3" },
  { "key": "主要股东", "type": "array", "children": [
    { "key": "名称", "type": "string", "example": "张三" },
    { "key": "持股比例", "type": "string", "example": "51%" }
  ]}
]
```

- `key`（必填）：字段名，同级不可重名；`type` ∈ `string`/`number`/`boolean`/`object`/`array`
- `example` / `desc`（可选）：标量节点的示例值与说明，仅用于拼接示例 JSON
- `object` / `array` 必须含非空 `children`；标量节点不得有 `children`
- 校验失败（空 `children`、缺 `key`、同级重名等）保存时返回 **422**

###### 示例数据

**判断类规则**
```json
{
  "rule_id": "is_profitable",
  "type_id": "default",
  "rule_name": "是否盈利",
  "rule_type": "judge",
  "expression": "公司净利润为 <field_result>net_profit</field_result> 元。\n\n请判断该公司是否处于盈利状态？",
  "depend_fields": ["net_profit"],
  "enabled": 1,
  "priority": 0
}
```

**计算类规则**
```json
{
  "rule_id": "profit_margin",
  "type_id": "default",
  "rule_name": "净利润率",
  "rule_type": "calc",
  "expression": "<field_result>net_profit</field_result> / <field_result>total_revenue</field_result> * 100",
  "depend_fields": ["net_profit", "total_revenue"],
  "enabled": 1,
  "priority": 1
}
```

---

#### 4. 结果相关表

##### 4.1 extraction_result - 提取结果表

存储每个文件的字段提取结果。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | `VARCHAR(64)` | 否 | PK | 文件 ID，与 field_id 共同标识单文件单字段结果 |
| `field_id` | `VARCHAR(100)` | 否 | PK | 字段唯一标识 |
| `field_version` | `INTEGER` | 是 | — | 执行字段版本，API 对外名 version |
| `extracted_value` | `LONGTEXT` | 否 | ORM=空字符串 | 提取的值 |
| `reason` | `TEXT` | 是 | — | 提取理由/依据（LLM 返回） |
| `source_refs` | `JSON` | 是 | — | 参考块（检索来源/页码/检索原文/bboxes/VL 元数据），提取失败时为 NULL |
| `model_pages` | `JSON` | 是 | — | 模型自报页码，对外 pages；source_pages 读取派生 |

###### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_extraction_result_file_id` | `file_id` | 普通索引 |

###### 说明

- 复合主键：`file_id` + `field_id`
- 每个文件的每个字段只有一条记录
- 提取失败时 `extracted_value` 为空字符串，`source_refs` 与 `model_pages` 均为 NULL
- `model_pages` 是 2026-08 新增列。**存量行为 NULL**，它们的模型自报页码在
  `source_refs["_model_pages"]` 里；读取一律走 `extraction_service.read_model_pages()`
  兼容两处，不要直读本列。对外 API 把该值提升为顶层 `pages` 字段，并另算一个
  `source_pages`（模型自报优先、程序命中页兜底，恒为已展开的 `int[]`）——
  `source_pages` **不落库**，是 `model_pages` + `source_refs` 的纯派生值，
  每次输出时由 `derive_source_pages()` 现算，避免与 `source_refs` 脱节。
  模型自报范围串最多完整展开50页，超限只取起始页；程序引用 ref.page_num 的范围串只取前5页。这两种上限不同，逐页 bboxes / page_nums 不受范围串上限限制。
  见第 15.5 节第 7 小节。
- `extracted_value` 用 **LONGTEXT** 而非 TEXT：TEXT 上限 65535 **字节**，utf8mb4 下中文只能存约
  21845 字；而 `search_type=page` + `use_llm=0` 会把整段原文直接当字段值落库，`max_length`
  默认 30000 **字符**（≈90000 字节）即已超 TEXT 上限。字符与字节的单位错配可能导致数据库
  `DataError 1406`。`analysis_result.result_value` 同理 —— 规则通过
  `<field_result>` 引用超长字段时结果也会超限。旧库由 `service/init_service.py` 的
  `longtext_migrations` 自动 `MODIFY COLUMN` 扩容，幂等。

###### source_refs JSON 结构

JSON 对象。普通文本按占位符 label 分组，表格使用 _tables，视觉使用 _vl；hybrid 可同时包含文本 label、_tables 和 _hybrid。不能把这些形态视为互斥分支；完整字段表及页码汇总代码见附录“source_refs 溯源数据”。

**table 类**（固定 `_tables` 键）：

```json
{
  "_tables": [
    {
      "type": "table",
      "table_index": 1,
      "table_name": "投资估算表",
      "start_pos": 5120,
      "end_pos": 6890,
      "page_num": "12",
      "text": "表格名称: 投资估算表\n<table>...</table>",
      "bboxes": [{"page_num": 12, "bbox": [88.0, 120.5, 507.3, 680.2], "page_size": [595.0, 842.0]}]
    }
  ],
  "_texts": {"投资估算表": "表格名称: 投资估算表\n<table>...</table>"}
}
```

**text 类**（按检索关键词分组；section 检索无 keyword 时用 section_title 兜底，page 检索固定用 `page_content`）：

```json
{
  "公司名称": [
    {
      "type": "context",
      "start_pos": 120,
      "end_pos": 420,
      "page_num": "1",
      "text": "……公司名称：某某科技有限公司……",
      "bboxes": [{"page_num": 1, "bbox": [88.0, 72.5, 507.3, 96.1], "page_size": [595.0, 842.0]}]
    }
  ],
  "_texts": {"公司名称": "……拼接后实际注入占位符的完整文本……"}
}
```

**vl 类**（主要引用元数据位于 `_vl`；进阶联动 / 实参来源等元数据可并存）：

```json
{"_vl":{"method":"vl_locate","total_pages":48,"target_pages":[12,13,14,15],"pages_capped":false,"key_pages":[12,13,15],"vl_total_tokens":8421}}
```

字段说明：

- 真实 ref 常含 `type`、`text`、`page_num`；page_num 可以是整数或字符串（包括 `"3-5"`）。start_pos / end_pos 是可选 Markdown 位置，不能假设所有方法均有。
- `chunk_db` / `bm25` / `vector_db` 检索 ref 可带 `chunk_id` / `chunk_index`；调试检索候选的 score 不会自动保存在通用 ref。table ref 另带从1开始的 `table_index` / `table_name`。
- page 检索优先使用原生逐页投影，ref 可含 `page_range`、`length`、整数 `page_num`、`source_pages`、`bboxes` 及 `mapping_quality="middle_json"`，不保证 Markdown 位置；旧映射路径可能带 start_pos/end_pos，前导无映射内容还可能带 leading_unmapped。truncated 是旧整段回退路径的布尔标记，原生 / 逐页路径不保证带该键。
- 顶层 `_texts` 键 = `{label: 拼接后实际注入 <search_result> 占位符的完整文本}`（多条命中以 `\n---\n` 拼接）。
- `bboxes` = `[{page_num(int), bbox, page_size}]`，一般来自 page_mapping 反查；page 原生投影还可直接从 middle_json 提取。缺失布局时可无该键。VL 是图像推理元数据，不提供这一套 bbox。
- _vl.key_pages 是明确查看的关键页：vl_model 为选中页，vl_locate 为定位 / 回退后高清查看页；vl_progressive 为 null，表示不知道精确来源页。total_pages / target_pages 是文档总页数 / 候选扫描范围，不能据此虚构所有页为来源。
- `_hybrid` 记录 strategy、items、可选 selected_item；items 含每路 status / hit_count / adopted_count / source_pages 等诊断，真实引用仍在文本 label / _tables / _vl。消费方应合并这些实际来源。
- **容错**：提取失败时整个 `source_refs` 为 NULL；存量老数据无 `text` / `_texts` / `bboxes` 键（老文件 page_mapping 无 bbox，重新解析后才有），消费方读取时需容错。
- **进阶字段元数据**：`_resolved_refs` 为引用字段及替换值；`_page_link` 为顶层 page / VL 页码联动，text page 使用连续 derived_range，VL 使用离散 derived_pages；hybrid 各通道的页联动记录于 _hybrid_page_links。另可能有 _empty_refs / _params；均不作为真实 ref 列表遍历。
- 程序命中页按每条 ref 的非空 bboxes[].page_num → 非空 page_nums → page_num 的优先级汇总，并加 _vl.key_pages。有效顶层 pages 优先于程序命中页；均无时 source_pages=[]。

###### 示例数据

```json
{
  "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
  "field_id": "total_revenue",
  "extracted_value": "150000000",
  "reason": "从合并利润表第3行「营业总收入」列提取，金额为1.5亿元"
}
```

---

##### 4.2 analysis_result - 分析结果表

存储每个文件的逻辑分析结果。

###### 表结构

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `file_id` | `VARCHAR(64)` | 否 | PK | 文件唯一标识；上传按类型、文件名、纳秒时间和随机盐计算 SHA256 前32位 |
| `rule_id` | `VARCHAR(100)` | 否 | PK | 规则唯一标识 |
| `rule_version` | `INTEGER` | 是 | — | 执行规则版本，API 对外名 version |
| `result_value` | `LONGTEXT` | 否 | ORM=空字符串 | 分析结果值 |
| `input_values` | `JSON` | 是 | — | 输入字段值快照 |
| `reason` | `TEXT` | 是 | — | 分析理由或程序生成的计算依据 |
| `source_refs` | `JSON` | 是 | — | 按依赖字段 ID 嵌套的提取溯源，可含 _web_search/_params 等分析元数据；无来源时可空 |

###### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_analysis_result_file_id` | `file_id` | 普通索引 |

###### 说明

- 复合主键：`file_id` + `rule_id`
- `result_value` 对于 judge 通常为字符串 `"true"` / `"false"`；当前实现也可保留非标准文本，且按子串归一化有误判边界，详见 15.2 的 judge 小节
- `result_value` 对于 calc 为计算结果字符串；整数不带小数，非整数按 analysis.calc_precision 格式化（内置默认2位）
- `result_value` 对于 custom 类型为模型自由生成的 `value`（`is_formatted=1` 时提示模型按 `output_schema` 组织结构化 JSON 字符串；服务端不逐字段校验模型结果类型）
- `input_values` 记录分析时使用的字段值，便于追溯

###### input_values JSON 结构

```json
{
  "net_profit": "5000000",
  "total_revenue": "150000000"
}
```

###### 示例数据

**判断类结果**
```json
{
  "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
  "rule_id": "is_profitable",
  "result_value": "true",
  "input_values": {
    "net_profit": "5000000"
  },
  "reason": "净利润5000000元大于0，公司处于盈利状态"
}
```

**计算类结果**
```json
{
  "file_id": "3f2a7d4b0c2e45a98e0d6a5c1b8f9340",
  "rule_id": "profit_margin",
  "result_value": "3.33",
  "input_values": {
    "net_profit": "5000000",
    "total_revenue": "150000000"
  },
  "reason": "计算公式: 5000000 / 150000000 * 100 = 3.33"
}
```

---

#### 4.3 新增任务、日志、项目、入参与版本表

##### `analysis_task`

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `task_id` | `VARCHAR(64)` | 否 | PK | 独立分析异步任务标识 |
| `status` | `VARCHAR(32)` | 否 | — | 对应任务/调用状态 |
| `result` | `JSON` | 是 | — | 保存的完整业务结果 |
| `error` | `TEXT` | 是 | — | 错误摘要 |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

##### `invocation_log`

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `log_id` | `VARCHAR(64)` | 否 | PK | 正式业务调用标识 |
| `kind` | `VARCHAR(32)` | 否 | — | file_parse/file_retry/independent_analysis |
| `status` | `VARCHAR(32)` | 否 | — | 对应任务/调用状态 |
| `file_id` | `VARCHAR(64)` | 是 | — | 文件唯一标识；上传按类型、文件名、纳秒时间和随机盐计算 SHA256 前32位 |
| `task_id` | `VARCHAR(64)` | 是 | — | 独立分析三种模式的关联标识；只有 async 额外有 analysis_task 可轮询 |
| `type_id` | `VARCHAR(64)` | 是 | — | 类型唯一标识（默认类型固定为 `default`） |
| `file_name` | `VARCHAR(512)` | 是 | — | 原始文件名 |
| `file_size` | `BIGINT` | 是 | — | 文件大小（字节） |
| `request_input` | `JSON` | 是 | — | 脱敏业务输入 |
| `parameters` | `JSON` | 是 | — | 业务参数摘要 |
| `stage_times` | `JSON` | 是 | — | 本次调用六阶段时间快照 |
| `result` | `JSON` | 是 | — | 保存的完整业务结果 |
| `error` | `TEXT` | 是 | — | 错误摘要 |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `started_at` | `DATETIME` | 是 | — | 执行开始时间 |
| `finished_at` | `DATETIME` | 是 | — | 执行结束时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

##### `agent_conversation`

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `conversation_id` | `VARCHAR(36)` | 否 | PK | 智能体会话 UUID |
| `title` | `VARCHAR(200)` | 否 | — | 规则初始标题、AI 标题或用户编辑标题 |
| `title_edited` | `BOOLEAN` | 否 | ORM=false | 用户手动编辑后永久跳过自动标题 |
| `title_generation_count` | `INTEGER` | 否 | ORM=0 | 当前有效标题生成问题序号，防止旧请求覆盖新标题 |
| `question_count` | `INTEGER` | 否 | ORM=0 | 会话已提交的用户问题总数 |
| `questions` | `JSON` | 否 | ORM=[] | 前 5 个用户问题，仅用于第 1/3/5 轮 AI 标题总结 |
| `messages` | `JSON` | 否 | ORM=[] | 工作台可见问答文本与可选 outcome 状态 |
| `file_ids` | `JSON` | 否 | ORM=[] | 当前引用文件 ID 列表，不建外键 |
| `created_at` | `DATETIME` | 否 | ORM=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | ORM=now() | 最近问答或标题修改时间；列表按此倒序 |

##### `project`

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `project_id` | `VARCHAR(64)` | 否 | PK | 项目归类，当前源码保留此维度 |
| `project_name` | `VARCHAR(200)` | 否 | — | 项目显示名称 |
| `description` | `TEXT` | 是 | — | 类型描述 |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

##### `type_param`

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `type_id` | `VARCHAR(64)` | 否 | PK | 类型唯一标识（默认类型固定为 `default`） |
| `param_key` | `VARCHAR(64)` | 否 | PK | 类型入参键，与 type_id 为复合主键 |
| `param_name` | `VARCHAR(200)` | 否 | — | 入参显示名称 |
| `description` | `TEXT` | 是 | — | 类型描述 |
| `default_value` | `TEXT` | 是 | — | 调用未传时兜底值 |
| `required` | `TINYINT` | 否 | ORM=0 | 是否必需 |
| `priority` | `INTEGER` | 否 | ORM=0 | 优先级 |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

##### `analysis_rule_version`

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `rule_id` | `VARCHAR(100)` | 否 | PK; FK analysis_rule.rule_id ON DELETE CASCADE | 规则唯一标识 |
| `version` | `INTEGER` | 否 | PK | 历史版本号 |
| `type_id` | `VARCHAR(64)` | 否 | ORM=default | 类型唯一标识（默认类型固定为 `default`） |
| `config` | `JSON` | 否 | — | 该历史版本的完整配置 JSON |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

##### `extraction_field_version`

| 字段名 | MySQL 类型 | 可空 | 约束 / 默认 | 说明 |
|---|---|:--:|---|---|
| `field_id` | `VARCHAR(100)` | 否 | PK; FK extraction_field.field_id ON DELETE CASCADE | 字段唯一标识 |
| `version` | `INTEGER` | 否 | PK | 历史版本号 |
| `type_id` | `VARCHAR(64)` | 否 | ORM=default | 类型唯一标识（默认类型固定为 `default`） |
| `config` | `JSON` | 否 | — | 该历史版本的完整配置 JSON |
| `created_at` | `DATETIME` | 否 | DB=now() | 创建时间 |
| `updated_at` | `DATETIME` | 否 | DB=now() | 更新时间（自动更新） |

#### 5. 向量数据库 (Milvus)

Milvus 保存子块，MySQL file_chunk 保存父块；不能假定 chunk_id 与记录数一一对应。普通父块按128个当前长度单位（characters/tokens）目标再切子块，表格一般不细分；内部 vector_db 提取以 parent_chunk_id 回填父块文本。POST /search 直接返回 Milvus 子块及 parent_chunk_id，不执行该回填。子块位置、页码、序号继承父块。

| 字段 | 类型 / 约束 | 说明 |
|---|---|---|
| `chunk_id` | VARCHAR(64)，主键 | 子块 ID，形如父块 ID_s序号 |
| `file_id` | VARCHAR(64) | 所属文件 |
| `parent_chunk_id` | VARCHAR(64) | 对应 MySQL 父块 |
| `chunk_index/total_chunks` | INT64 | 继承父块序号与数量 |
| `chunk_content` | VARCHAR(65535) | 子块文本 |
| `start_pos/end_pos` | INT64 | 父块原文范围 |
| `page_num` | VARCHAR(20) | 继承父块页码 |
| `embedding` | FLOAT_VECTOR | dim=embedding.embedding_dim |

Embedding 客户端把每段输入按当前本地编码截至8192 Token；这不是供应商模型实际可接受长度的保证。模型默认集合名 file_chunks，索引 IVF_FLAT、COSINE、nlist=1024，部署配置可覆盖。写入按字段固定顺序并按 max_insert_bytes 预算分批；已有集合缺 parent_chunk_id、顺序不一致或可读取向量维度不符时会报 schema 不匹配。

#### 6. 当前 ORM 建表 SQL

以下为 MySQL 方言编译结果，不含建库/字符集/存量 ALTER，Python 侧默认不自动转数据库 DEFAULT。部署以 run_init 的建表与迁移为准。

```sql
CREATE TABLE analysis_result (
	file_id VARCHAR(64) NOT NULL,
	rule_id VARCHAR(100) NOT NULL,
	rule_version INTEGER,
	result_value LONGTEXT NOT NULL,
	input_values JSON,
	reason TEXT,
	source_refs JSON,
	PRIMARY KEY (file_id, rule_id)
);
CREATE INDEX ix_analysis_result_file_id ON analysis_result (file_id);

CREATE TABLE analysis_rule (
	rule_id VARCHAR(100) NOT NULL,
	type_id VARCHAR(64) NOT NULL,
	latest_version INTEGER NOT NULL,
	rule_name VARCHAR(200) NOT NULL,
	rule_type ENUM('judge','calc','custom') NOT NULL,
	expression TEXT NOT NULL,
	system_prompt TEXT,
	depend_fields JSON,
	extra_params JSON,
	web_search JSON,
	is_formatted TINYINT NOT NULL,
	output_schema JSON,
	enabled TINYINT NOT NULL,
	priority INTEGER NOT NULL,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (rule_id)
);
CREATE INDEX ix_analysis_rule_type_id ON analysis_rule (type_id);

CREATE TABLE analysis_task (
	task_id VARCHAR(64) NOT NULL,
	status VARCHAR(32) NOT NULL,
	result JSON,
	error TEXT,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (task_id)
);
CREATE INDEX ix_analysis_task_status ON analysis_task (status);

CREATE TABLE doc_type (
	type_id VARCHAR(64) NOT NULL,
	type_name VARCHAR(200) NOT NULL,
	description TEXT,
	max_parse_pages INTEGER,
	enable_embedding TINYINT NOT NULL,
	is_default TINYINT NOT NULL,
	is_template TINYINT NOT NULL,
	parent_type_id VARCHAR(64),
	project_id VARCHAR(64),
	enabled TINYINT NOT NULL,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (type_id)
);

CREATE TABLE extraction_field (
	field_id VARCHAR(100) NOT NULL,
	type_id VARCHAR(64) NOT NULL,
	latest_version INTEGER NOT NULL,
	field_name VARCHAR(200) NOT NULL,
	source_type ENUM('table','text','vl') NOT NULL,
	enabled TINYINT NOT NULL,
	priority INTEGER NOT NULL,
	is_advanced TINYINT NOT NULL,
	depend_fields JSON,
	extra_params JSON,
	use_llm TINYINT NOT NULL,
	empty_retry_enabled TINYINT NOT NULL,
	empty_retry_count INTEGER NOT NULL,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	table_name_pattern VARCHAR(500),
	table_match_type ENUM('exact','fuzzy','contains','llm'),
	table_match_keywords JSON,
	table_match_max_results INTEGER,
	table_system_prompt TEXT,
	table_match_prompt TEXT,
	table_extract_prompt TEXT,
	search_type ENUM('context','section','rule','chunk_db','bm25','vector_db','page','hybrid'),
	search_config JSON,
	text_system_prompt TEXT,
	text_extract_prompt TEXT,
	vl_method ENUM('vl_model','vl_progressive','vl_locate'),
	vl_config JSON,
	vl_system_prompt TEXT,
	vl_extract_prompt TEXT,
	PRIMARY KEY (field_id)
);
CREATE INDEX ix_extraction_field_type_id ON extraction_field (type_id);

CREATE TABLE extraction_result (
	file_id VARCHAR(64) NOT NULL,
	field_id VARCHAR(100) NOT NULL,
	field_version INTEGER,
	extracted_value LONGTEXT NOT NULL,
	reason TEXT,
	source_refs JSON,
	model_pages JSON,
	PRIMARY KEY (file_id, field_id)
);
CREATE INDEX ix_extraction_result_file_id ON extraction_result (file_id);

CREATE TABLE file_chunk (
	file_id VARCHAR(64) NOT NULL,
	chunk_id VARCHAR(64) NOT NULL,
	chunk_index INTEGER NOT NULL,
	total_chunks INTEGER NOT NULL,
	chunk_content TEXT NOT NULL,
	start_pos INTEGER NOT NULL,
	end_pos INTEGER NOT NULL,
	page_num VARCHAR(20),
	PRIMARY KEY (file_id, chunk_id)
);
CREATE INDEX ix_file_chunk_file_id ON file_chunk (file_id);

CREATE TABLE file_content (
	file_id VARCHAR(64) NOT NULL,
	file_content LONGTEXT NOT NULL,
	middle_json LONGTEXT,
	page_mapping JSON,
	PRIMARY KEY (file_id)
);

CREATE TABLE file_table (
	file_id VARCHAR(64) NOT NULL,
	table_index INTEGER NOT NULL,
	total_table INTEGER NOT NULL,
	table_name VARCHAR(500) NOT NULL,
	table_content LONGTEXT NOT NULL,
	start_pos INTEGER NOT NULL,
	end_pos INTEGER NOT NULL,
	page_num VARCHAR(20),
	PRIMARY KEY (file_id, table_index)
);
CREATE INDEX ix_file_table_file_id ON file_table (file_id);

CREATE TABLE files (
	file_id VARCHAR(64) NOT NULL,
	type_id VARCHAR(64) NOT NULL,
	file_name VARCHAR(512) NOT NULL,
	file_size BIGINT NOT NULL,
	input_params JSON,
	config_snapshot JSON,
	create_time DATETIME NOT NULL DEFAULT now(),
	start_parsing_time DATETIME,
	end_parsing_time DATETIME,
	start_tableing_time DATETIME,
	end_tableing_time DATETIME,
	start_chunking_time DATETIME,
	end_chunking_time DATETIME,
	start_embedding_time DATETIME,
	end_embedding_time DATETIME,
	start_extracting_time DATETIME,
	end_extracting_time DATETIME,
	start_analyzing_time DATETIME,
	end_analyzing_time DATETIME,
	progress VARCHAR(32) NOT NULL,
	error TEXT,
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (file_id)
);
CREATE INDEX ix_files_type_id ON files (type_id);

CREATE TABLE invocation_log (
	log_id VARCHAR(64) NOT NULL,
	kind VARCHAR(32) NOT NULL,
	status VARCHAR(32) NOT NULL,
	file_id VARCHAR(64),
	task_id VARCHAR(64),
	type_id VARCHAR(64),
	file_name VARCHAR(512),
	file_size BIGINT,
	request_input JSON,
	parameters JSON,
	stage_times JSON,
	result JSON,
	error TEXT,
	created_at DATETIME NOT NULL DEFAULT now(),
	started_at DATETIME,
	finished_at DATETIME,
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (log_id)
);
CREATE INDEX ix_invocation_log_created_at ON invocation_log (created_at);
CREATE INDEX ix_invocation_log_file_id ON invocation_log (file_id);
CREATE INDEX ix_invocation_log_kind ON invocation_log (kind);
CREATE INDEX ix_invocation_log_status ON invocation_log (status);
CREATE INDEX ix_invocation_log_task_id ON invocation_log (task_id);
CREATE INDEX ix_invocation_log_type_id ON invocation_log (type_id);

CREATE TABLE agent_conversation (
	conversation_id VARCHAR(36) NOT NULL,
	title VARCHAR(200) NOT NULL,
	title_edited BOOLEAN NOT NULL,
	title_generation_count INTEGER NOT NULL,
	question_count INTEGER NOT NULL,
	questions JSON NOT NULL,
	messages JSON NOT NULL,
	file_ids JSON NOT NULL,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (conversation_id)
);
CREATE INDEX ix_agent_conversation_updated_at ON agent_conversation (updated_at);

CREATE TABLE project (
	project_id VARCHAR(64) NOT NULL,
	project_name VARCHAR(200) NOT NULL,
	description TEXT,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (project_id)
);

CREATE TABLE type_param (
	type_id VARCHAR(64) NOT NULL,
	param_key VARCHAR(64) NOT NULL,
	param_name VARCHAR(200) NOT NULL,
	description TEXT,
	default_value TEXT,
	required TINYINT NOT NULL,
	priority INTEGER NOT NULL,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (type_id, param_key)
);

CREATE TABLE analysis_rule_version (
	rule_id VARCHAR(100) NOT NULL,
	version INTEGER NOT NULL,
	type_id VARCHAR(64) NOT NULL,
	config JSON NOT NULL,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (rule_id, version),
	FOREIGN KEY(rule_id) REFERENCES analysis_rule (rule_id) ON DELETE CASCADE
);
CREATE INDEX ix_analysis_rule_version_type_id ON analysis_rule_version (type_id);

CREATE TABLE extraction_field_version (
	field_id VARCHAR(100) NOT NULL,
	version INTEGER NOT NULL,
	type_id VARCHAR(64) NOT NULL,
	config JSON NOT NULL,
	created_at DATETIME NOT NULL DEFAULT now(),
	updated_at DATETIME NOT NULL DEFAULT now(),
	PRIMARY KEY (field_id, version),
	FOREIGN KEY(field_id) REFERENCES extraction_field (field_id) ON DELETE CASCADE
);
CREATE INDEX ix_extraction_field_version_type_id ON extraction_field_version (type_id);

```

### 15.7 枚举值与状态机

> 对应服务版本 0.3.0

本页是「析卷 AI」全部枚举值与文件处理状态机的**完整说明**。本文接口参考与配置指南章节均使用本节列出的枚举值，避免同一枚举散落多处漂移。

约定：下列枚举值均为**小写精确字符串**，直接出现在 API 请求/响应与数据库列中，匹配时大小写敏感。每个枚举给出「取值 + 含义 + 配置位置」。

#### 枚举速览

| 枚举 | 配置位置 | 取值 |
|---|---|---|
| [SourceType](#sourcetype-字段来源类型) | `extraction_field.source_type` | `table` · `text` · `vl` |
| [TableMatchType](#tablematchtype-表格匹配方式) | `table` 来源的 `table_match_type` | `exact` · `fuzzy` · `contains` · `llm` |
| [SearchType](#searchtype-文本检索方式) | `text` 来源的 `search_type` | `context` · `section` · `rule` · `chunk_db` · `bm25` · `vector_db` · `page` · `hybrid` |
| [VLMethod](#vlmethod-vl-抽取方法) | `vl` 来源的 `vl_method` | `vl_model` · `vl_progressive` · `vl_locate` |
| [RuleType](#ruletype-分析规则类型) | `analysis_rule.rule_type` | `judge` · `calc` · `custom` |
| 运行方式 | 文件上传 / 重试、独立分析的 mode | `sync` · `async` · `stream`；字段 / 规则调试仅支持 sync、stream |
| 分析来源 | 独立分析 source | `values` · `file` |
| 回调粒度 | callback_mode | `full` · `simple` |
| 混合策略 | search_config.strategy | `union` · `fallback` |
| 混合通道状态 | _hybrid.items[].status | `pending` · `running` · `matched` · `empty` · `error` · `skipped` |
| [progress](#progress-状态机) | `files.progress` | 参见本文内 [progress 状态机](#progress-状态机) |

---

<a id="sourcetype"></a>

#### SourceType — 字段来源类型

配置位置：`extraction_field.source_type`。决定该字段走哪条抽取链路。

| 值 | 说明 |
|----|------|
| `table` | 从已提取的表格中匹配并 LLM 抽取；use_llm=0 返回检索原文 |
| `text` | 从文本 / 分块检索后 LLM 抽取，或 hybrid 多源检索；use_llm=0 可返回检索原文 |
| `vl` | 直接对原 PDF 走 VL 视觉模型抽取 |

<a id="tablematchtype"></a>

#### TableMatchType — 表格匹配方式

配置位置：`table` 来源字段的 `table_match_type`。决定按表名定位目标表格的方式。

| 值 | 说明 |
|----|------|
| `exact` | Python 正则 fullmatch |
| `fuzzy` | 普通词按 SequenceMatcher 相似度≥0.8；含正则元字符时用正则 search |
| `contains` | Python 正则 search |
| `llm` | LLM 语义匹配（可携带 `table_match_keywords`） |

<a id="searchtype"></a>

#### SearchType — 文本检索方式

配置位置：`text` 来源字段的 `search_type`。决定从 Markdown 中召回喂给 LLM 的上下文的方式。

| 值 | 说明 |
|----|------|
| `context` | 关键词命中 + 前后上下文 |
| `section` | 章节标题匹配 |
| `rule` | 关键词起点 + 停止词边界 |
| `chunk_db` | MySQL 内分块检索 |
| `bm25` | 分块快照 BM25 词法检索，无需 embedding |
| `vector_db` | 单文件子块向量评分并回填父块；超规模降级 Milvus ANN |
| `page` | page_range 仅单页 / 连续区间；优先 middle_json 原生逐页文本，回退 Markdown 映射；固定 page_content 占位符，可用 max_length 截断 |
| `hybrid` | 按 items 顺序组合多路文本 / 表格；union 合并证据，fallback 采用首个命中通道并允许 VL 兜底 |

<a id="vlmethod"></a>

#### VLMethod — VL 抽取方法

配置位置：`vl` 来源字段的 `vl_method`。决定视觉模型端到端抽取的策略。

| 值 | 说明 |
|----|------|
| `vl_model` | 指定页全部塞 VL 一次出 JSON |
| `vl_progressive` | 分批扫描 + 伪历史累积 + 最后文本聚合 |
| `vl_locate` | 缩略图网格并行定位 + 关键页高清提取 |

<a id="ruletype"></a>

#### RuleType — 分析规则类型

配置位置：`analysis_rule.rule_type`。决定逻辑分析阶段该规则如何求值。

| 值 | 说明 |
|----|------|
| `judge` | LLM 判断，返回 `true`/`false`（也可能是 LLM 自由文本判断结果） |
| `calc` | `numexpr` 计算表达式，按 `analysis.calc_precision`（默认 2 位）保留小数 |
| `custom` | LLM 自由生成，先输出 reason 再输出 value，返回 `{reason, value}`；`is_formatted=1` 时 `value` 为按 `output_schema` 组织的结构化 JSON 字符串 |

---

<a id="progress"></a>

#### progress 状态机

配置位置：`files.progress`。跟踪单个文件在六阶段管线中的处理进度。

**成功路径：** `parsing` → `tableing` → `chunking` → `embedding` → `extracting` → `analyzing` → `complete`

新上传文件先进入 `queued`，等待全局管线并发池后进入 parsing。queued 也属于处理中状态；尚未进入 parsing 时没有相应阶段开始时间。

每个 `*ing` 状态都有对应的 `*_failed` 失败态；阶段失败时 `progress` 置为 `<stage>_failed` 并把错误写入 `files.error`。

```
parsing ──► tableing ──► chunking ──► embedding ──► extracting ──► analyzing ──► complete
   │           │            │             │             │             │
   ▼           ▼            ▼             ▼             ▼             ▼
 parsing_    tableing_    chunking_    embedding_    extracting_   analyzing_
  failed      failed       failed        failed        failed        failed
   │           │            │             │             │             │
   └───────────┴────────────┴─────┬───────┴─────────────┴─────────────┘
                                  │
                POST /file/{id}/retry/{stage}
        （清理该阶段及下游数据后，从对应 *ing 阶段重新进入管线）
```

**状态取值：**

| 值 | 说明 |
|----|------|
| `queued` | 已受理，等待全局管线令牌 |
| `parsing` / `parsing_failed` | 解析（MinerU） |
| `tableing` / `tableing_failed` | 表格识别（LLM 命名） |
| `chunking` / `chunking_failed` | 分块 |
| `embedding` / `embedding_failed` | 向量化 + Milvus 写入 |
| `extracting` / `extracting_failed` | 字段提取 |
| `analyzing` / `analyzing_failed` | 逻辑分析 |
| `complete` | 处理完成 |

> 启动时 `init_service` 会把所有残留的 `*ing` 状态强制改为 `*_failed`，queued 改为 parsing_failed，并清理对应的孤儿数据。兼容旧值 `table_name_validating` → `tableing`。

> 重试（`POST /file/{id}/retry/{stage}`）会重置目标阶段及所有下游阶段的开始/结束时间戳，清理下游数据后从该阶段重跑。阶段与接口细节已在本文 `/file` 章节列出。

### 15.8 MinerU 解析集成

> 对应服务版本 0.3.0

本节描述本仓库对外部 MinerU 的调用实现，不将外部服务接口计入本系统业务路由数量。依据 service/mineru_client.py、service/parse_service.py、service/pipeline_service.py 和 utils/page_mapping.py。

#### 1. 调用链与完成边界

```text
POST /file/parse 创建 files（初态 queued）并尝试保存原始 PDF
  → 等待 global_pipeline 并发槽
  → parse_service.parse_file：progress=parsing，写 start_parsing_time 并提交
  → 读取文件所属类型 max_parse_pages，释放只读数据库事务
  → 等待 mineru_parse 独立并发槽
  → 单次 POST {mineru.base_url}/file_parse，同一 HTTP 响应返回结果，无轮询
  → 释放 mineru_parse 槽，写 end_parsing_time 并提交
  → 管线构建 page_mapping
  → save_file_content 保存 Markdown、middle_json、page_mapping
  → 回调 parsing/stage_done 或 SSE content_saved，再进入 tableing
```

end_parsing_time 在 MinerU 返回后记录，未包含后续映射构建和大字段保存耗时；而 start_parsing_time 在等待 mineru_parse 槽之前记录，因此包含该独立队列的等待。上传侧 global_pipeline 的排队等待不计入解析耗时。出现“解析已完成”日志也不代表 file_content 已可靠落库。

#### 2. 配置与限制

下表为 Pydantic 模型默认值，不把某个部署 YAML 的私有地址或覆盖值当作统一默认值：

| 配置 | 类型 | 模型默认 | 约束与说明 |
|---|---|---|---|
| mineru.base_url | string | http://localhost:8888 | 去除末尾 / 后拼 /file_parse |
| mineru.backend | string | vllm-async-engine | 原样传给 MinerU backend 表单字段 |
| mineru.queue_width | integer | 1 | >=1；当前进程独立的 MinerU 请求并发上限，仍受 global_pipeline 总闸限制 |
| mineru.parse_timeout | integer | 300 | >=1，单位秒；传给 httpx.AsyncClient(timeout=...)，不应理解为整个处理管线的总超时 |
| mineru.max_file_size | integer | 104857600 | >=1，单位字节；上传路由读取完整文件后检查，超限 HTTP 200 + code=400 |
| doc_type.max_parse_pages | integer/null | null | 文档类型配置，只解析前 N 页；请求实际用所属类型运行时配置 |

不要混淆 doc_type 的 max_parse_pages 与 /file/parse 表单参数：上传没有同名参数；应先配置类型。客户端函数若收到 <=0 会视为不限页数，但类型请求模型本身要求设置时 >=1。

示例（非真实部署配置）：

```yaml
mineru:
  base_url: "http://localhost:8888"
  backend: "vllm-async-engine"
  queue_width: 1
  parse_timeout: 300
  max_file_size: 104857600
```

#### 3. 外部请求逐项契约

一次只上传一个文件，接口为 POST /file_parse，Content-Type 为 multipart/form-data。文件 part 的字段名是 files（复数），不是本系统入口的 file。

| 部分 | 字段 | 类型 | 本系统发送值 | 说明 |
|---|---|---|---|---|
| 文件 | files | 二进制 | (file_name, file_content, application/pdf) | 文件名为上传原名 |
| 表单 | return_middle_json | string | true | 请求布局 JSON |
| 表单 | return_model_output | string | false | 不取模型原始输出 |
| 表单 | return_md | string | true | 请求 Markdown |
| 表单 | return_images | string | false | 不取图片字节 |
| 表单 | start_page_id | string | 0 | 0-indexed 起页 |
| 表单 | end_page_id | string | N-1 或 99999 | 有 N 页限制时为闭区间末页，否则使用大值 |
| 表单 | parse_method | string | auto | 透传固定解析方法 |
| 表单 | lang_list | string | ch | 语言设置 |
| 表单 | output_dir | string | ./{file_id}；未给 ID 时 . | MinerU 侧输出路径，不是本系统 uploads 路径 |
| 表单 | backend | string | mineru.backend 配置值 | 外部服务后端名称 |

不经过本系统入口的外部 MinerU 请求示例（这里只演示对接，不要求提供本系统 API Key）：

```bash
curl -X POST "http://localhost:8888/file_parse" \
  -F "files=@report.pdf;type=application/pdf" \
  -F "return_middle_json=true" -F "return_model_output=false" \
  -F "return_md=true" -F "return_images=false" \
  -F "start_page_id=0" -F "end_page_id=2" \
  -F "parse_method=auto" -F "lang_list=ch" \
  -F "output_dir=./example-file-id" -F "backend=vllm-async-engine"
```

#### 4. 返回解析与内部规范化

外部响应示例：

```json
{
  "results": {
    "report": {
      "md_content": "# 示例报告\n\n公司名称：示例公司。",
      "middle_json": {
        "pdf_info": [
          {
            "page_idx": 0,
            "page_size": [595, 842],
            "para_blocks": [
              {"type":"text","bbox":[50,80,500,110],"lines":[{"spans":[{"content":"公司名称：示例公司。"}]}]}
            ]
          }
        ]
      }
    }
  }
}
```

| 读取字段 | 预期类型 | 实现行为 |
|---|---|---|
| results | object | 使用第一个 value，不按文件名 key 精确查找；空/缺失时返回空内容 |
| results[first].md_content | string | 缺失时默认空字符串 |
| results[first].middle_json | string/object/null | 非空且不是字符串则 JSON 序列化；空值归一空字符串 |

内部返回固定为 {md_content:string,middle_json:string}。middle_json 已是 JSON 字符串时保持原串，之后映射构建再解析；错误的 JSON 字符串不会在客户端阶段自动修复。MinerU 非 2xx 由 raise_for_status 抛异常；响应不是可解析 JSON、结构不符等也会使当前阶段失败。

#### 5. 解析结果保存与恢复

save_file_content 以 file_id 为主键幂等更新或插入 file_content 的 file_content/middle_json/page_mapping 三项并提交。MySQL 连接断开（包括 2006/2013/2055 或连接失效标志）会先回滚/使原连接失效，再以独立新会话按 1、2、4 秒延迟重试，最多共 4 次写入尝试；不属于连接断开的数据错误不重试。重试是按主键 upsert 语义，防止“服务端已提交、客户端未收到确认”造成重复记录。

parsing 回调 stage_done 只在保存完成后发送；文件流中的 parsing 事件更早，content_saved 才表示保存完成。保存出错会由管线记录 parsing_failed。阶段重试接口不支持重新 parsing；需重新上传原始文件，会创建新的 file_id。

#### 6. page_mapping 当前算法与输出

page_mapping 由本系统构建，不是 MinerU 直接提供。输入是完整 Markdown 与 middle_json.pdf_info[].para_blocks。每个块递归收集 content/html 探针，优先整块拼接文本，再尝试各片段；PDF 页码由 page_idx+1 得到。

1. 每个候选探针先试完整文本，再按 160/80/40/25 字符长到短试前缀，长度不足 8 跳过；只接受范围内唯一匹配，重叠出现也算歧义。
2. 跨页表格组与 Markdown table 的数量/顺序一致时，可在整表结束处补末页分界锚；人工锚不附整表 bbox，避免后续正文被画成表格高亮。
3. 先按位置排序并用最长非降子序列清理页码逆序锚。
4. 在两个保留的固定原始块锚之间补遗漏块：两边必须完整匹配整块探针，原始块序及 Markdown 位置相容；只用窗口内唯一的完整探针，冲突/重叠双方放弃。没有双侧可靠边界的文首文尾不做猜测，也不以新补锚递推窗口。
5. 再排序并作一次页码非降清洗，保持输出 schema 与历史版本兼容。

| 映射项字段 | 类型 | 说明 |
|---|---|---|
| start_pos | integer | Markdown 字符起点，从 0 开始 |
| end_pos | integer | 该探针终点，半开区间；不是整页结尾 |
| page_num | integer | PDF 页码，从 1 开始 |
| bbox | number[4]，可省略 | [x0,y0,x1,y1]，来自 MinerU 块原始页坐标 |
| page_size | number[2]，可省略 | [width,height]，与 bbox 同单位 |

```json
[{"start_pos":8,"end_pos":19,"page_num":1,"bbox":[50,80,500,110],"page_size":[595,842]}]
```

lookup_page_num 依据区间两端之前最近的锚返回页码字符串，如 1 或 1-3；空映射为空字符串。lookup_bboxes 返回区间内带框锚的 {page_num,bbox,page_size?} 列表。表格跨页缺行级数据时不能保证在整表内部精确映射每一行的真实页码；bbox 也是块级框。

另有 build_page_projection 按 middle_json 文本块/表格块生成页面内容投影，供 page 检索等路径使用；它与 GET /file/{id}/content 通过 page_mapping 切原 Markdown 的读取口径不同，不应混写为同一条实现。

存量文件不会自动重算映射。POST /file/{file_id}/recompute_page_mapping 仅重写映射；已存表格/分块页码、抽取结果不会随之自动变化。

#### 7. 错误与边界

| 情况 | 当前行为 |
|---|---|
| 上传超过 max_file_size | HTTP 200，业务 code=400；不进入 MinerU |
| 请求等待/读写超时 | 抛 httpx 异常，文件 parsing_failed |
| MinerU 非 2xx/非法 JSON | 抛异常，文件 parsing_failed |
| results 为空 | 空 Markdown 与空 middle_json，不直接报错，下游可能没有内容 |
| middle_json 缺失/空 | 映射 []，页码/bbox 功能降级 |
| middle_json 非法 JSON 字符串 | 映射构建可能抛异常，由管线记录 parsing_failed |
| 原 PDF 写盘失败 | 上传只记录 warning，MinerU 仍可用内存字节解析；后续 VL/PDF 预览可能 404 |
| 单次解析结束后保存失败 | parsing_failed；不得仅凭 end_parsing_time 非空判断成功 |

## 16. 文档智能体接口 `/agent`

智能体基于已处理完成的文件检索、读取证据并回答问题，使用独立的 `agent` 模型组。工作台页面 `GET /agent` 返回 HTML（需统一鉴权，不出现在 OpenAPI）；业务接口如下。完整有序事件和模型续聊状态保存在服务端，页图以会话附件保存；对话自最后活动起保留 30 天，过期后连同事件与附件一并清理。

### 16.1 `GET /agent/files` 搜索可引用文件

只返回 `progress=complete` 的文件，按 `create_time DESC` 排序；无请求体，响应是**裸 JSON 对象**，不包 `code/message/data`。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `q` | query | string | 否 | 空，最长 200 | 去首尾空白后按文件名或文件 ID 模糊查询，转义 `%/_` |
| `page` | query | integer | 否 | 1，≥1 | 页码 |
| `page_size` | query | integer | 否 | 20，1–50 | 页大小 |

```bash
curl 'http://localhost:5019/agent/files?page=1&page_size=20' -H 'Authorization: Bearer <API_KEY>'
```

```json
{"items":[{"file_id":"<FILE_ID>","file_name":"report.pdf","create_time":"2026-11-25T16:00:00","type_id":"default"}],"total":1,"page":1,"page_size":20}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `items` | object[] | 当前页已完成文件 |
| `items[].file_id/file_name/type_id` | string | 文件 ID、名称、类型（空类型回退 `default`） |
| `items[].create_time` | datetime string/null | ISO 格式创建时间 |
| `total/page/page_size` | integer | 匹配总数、页码、页大小 |

### 16.2 `GET /agent/conversations` 会话列表

按 `updated_at DESC, created_at DESC, conversation_id DESC` 分页返回最近活跃的智能体会话；响应为**裸 JSON 对象**，不包统一信封。仅返回列表展示所需的会话元数据，不加载问答与事件正文。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `page` | query | integer | 否 | 1，≥1 | 页码 |
| `page_size` | query | integer | 否 | 30，1–100 | 每页条数 |

```bash
curl 'http://localhost:5019/agent/conversations?page=1&page_size=30' \
  -H 'Authorization: Bearer <API_KEY>'
```

```json
{"items":[{"conversation_id":"<CONVERSATION_ID>","title":"付款期限核对","created_at":"2026-11-25T16:00:00","updated_at":"2026-11-25T16:04:00"}],"total":1,"page":1,"page_size":30}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `items` | object[] | 当前页会话列表 |
| `items[].conversation_id` | string | 会话 UUID |
| `items[].title` | string | 会话标题（首问规则前缀、AI 总结或用户手动标题） |
| `items[].created_at` / `updated_at` | datetime string/null | ISO 格式创建与最后活动时间（保留期 30 天按 `updated_at` 滚动计算） |
| `total` / `page` / `page_size` | integer | 会话总数、当前页码、每页条数 |

### 16.3 `GET /agent/conversations/{conversation_id}` 会话详情

读取单条会话完整详情；响应为**裸 JSON 对象**，会话不存在时返回 HTTP 404。详情包含标题与编辑状态、该会话聚合出的引用文件清单，以及按 `event_id` 升序排列的完整无损事件时间线。

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `conversation_id` | path | string | 是 | 目标会话 ID |

```bash
curl 'http://localhost:5019/agent/conversations/<CONVERSATION_ID>' \
  -H 'Authorization: Bearer <API_KEY>'
```

```json
{"conversation_id":"<CONVERSATION_ID>","title":"付款期限核对","title_edited":false,"created_at":"2026-11-25T16:00:00","updated_at":"2026-11-25T16:04:00","history":[{"event_id":1,"turn_id":"turn-1","type":"message","created_at":"2026-11-25T16:00:01","payload":{"role":"user","text":"合同的付款期限是多少？","files":[{"file_id":"<FILE_ID>","file_name":"contract.pdf"}]}},{"event_id":2,"turn_id":"turn-1","type":"done","created_at":"2026-11-25T16:00:20","payload":{"rounds":1,"turn_id":"turn-1","duration_ms":3420,"token_usage":{"kind":"agent_run","actual":{"prompt_tokens":7000,"completion_tokens":100,"total_tokens":7100}}}},{"event_id":3,"turn_id":"turn-1","type":"suggested_questions","created_at":"2026-11-25T16:00:22","payload":{"questions":["违约金是否存在上限约定？","验收周期与付款节点如何衔接？"]}},{"event_id":4,"turn_id":"turn-1","type":"model_state","created_at":"2026-11-25T16:00:20","payload":{"messages":[...],"enabled_skills":[...]}}],"files":[{"file_id":"<FILE_ID>","file_name":"contract.pdf"}]}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `conversation_id` | string | 会话 ID |
| `title` | string | 当前标题 |
| `title_edited` | boolean | 是否已被用户手动编辑（为 `true` 时不再自动改名） |
| `created_at` / `updated_at` | datetime string/null | 创建与最后更新时间 |
| `files` | object[] | 会话所有轮次聚合去重后的引用文件列表（`file_id`、`file_name`） |
| `history` | object[] | 按 `event_id` 升序排列的完整时间线事件数组 |
| `history[].event_id` | integer | 单调递增事件序号 |
| `history[].turn_id` | string | 所属研究轮次 ID（历史迁移数据为 `legacy-*`） |
| `history[].type` | string | 事件类型：可见流事件（`message`/`status`/`context_ready`/`context_window`/`context_compact`/`round_start`/`thinking`/`token`/`tool_call_delta`/`tool_call`/`skill_activated`/`tool_result`/`retry`/`synthesis_start`/`done`/`error`/`cancelled`/`suggested_questions`）及内部事件 `model_state` |
| `history[].payload` | object | 事件载荷；`model_state` 保存服务端续聊所需的 `messages` 与 `enabled_skills`，工作台不渲染也不回传 |
| `history[].created_at` | datetime string/null | 事件写入时间 |

页图二进制不内嵌在详情 JSON 中，`tool_result.images[]` 仅返回受会话鉴权的附件 ID 与读取 URL。

### 16.4 `PATCH /agent/conversations/{conversation_id}` 更新会话

仅用于手动修改会话标题，拒绝额外未知字段（`extra="forbid"`）。响应为**裸 JSON 对象**；会话不存在返回 HTTP 404，标题为空或超长返回 HTTP 422。

| 参数 | 位置 | 类型 | 必填 | 约束 | 说明 |
|---|---|---|:--:|---|---|
| `conversation_id` | path | string | 是 | — | 目标会话 ID |
| `title` | body | string | 是 | 1–200 字符，去首尾空白后非空 | 折叠多余空白后保存，并置 `title_edited=true`；此后不再触发 AI 自动改名 |

```bash
curl -X PATCH 'http://localhost:5019/agent/conversations/<CONVERSATION_ID>' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"title":"采购合同付款与违约核对"}'
```

```json
{"conversation_id":"<CONVERSATION_ID>","title":"采购合同付款与违约核对","title_edited":true,"created_at":"2026-11-25T16:00:00","updated_at":"2026-11-25T16:05:10"}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `conversation_id` | string | 会话 ID |
| `title` | string | 规范化后的新标题 |
| `title_edited` | boolean | 固定更新为 `true` |
| `created_at` / `updated_at` | datetime string/null | 创建时间与本次更新后的最后活动时间 |

问答、研究事件和文件引用由服务端在 `/agent/stream` 执行期间自动持久化，不经此接口写入。

### 16.5 `POST /agent/stream` 流式问答

请求为 JSON，需要统一鉴权。每条消息最多引用 20 个已处理完成的文件。新会话可省略 `conversation_id`；服务端创建会话并恢复已有模型状态，SSE 首事件返回会话 ID 与标题。浏览器不提交模型 history。引用文件尚未处理完成，或同一会话已有研究轮次运行时返回 HTTP 409；同一会话不会并行读取或覆盖续聊快照。

| 参数 | 位置 | 类型 | 必填 | 默认 / 约束 | 说明 |
|---|---|---|:--:|---|---|
| `file_ids` | body | string[] | 是 | 1–20 项 | 去空白/空项并按首次出现去重，文件必须已处理完成 |
| `question` | body | string | 是 | 长度 1–12000 | 去首尾空白后不得为空 |
| `conversation_id` | body | string/null | 否 | `null`，最长 36 | 省略或 null 时创建新会话；否则追加到已存在会话 |
| `reasoning_effort` | body | string/null | 否 | `null` | 可选请求级思考强度覆盖：`none`/`low`/`medium`/`high`；省略或 `null` 时不注入参数、完全遵循系统设置 `agent.extra_params`。仅作用于主模型，不影响 `agent_helper` 辅助模型 |

续聊状态由服务端从会话事件恢复。模型连接、上下文预算和并发由服务端设置决定；请求体不接受 `history`、单文件 `file_id` 或请求级模型地址/密钥配置。

```bash
curl -N 'http://localhost:5019/agent/stream' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"file_ids":["<FILE_ID>"],"question":"请总结营业收入，并给出证据页码"}'
```

**SSE 使用 `data: {"type":...}`，不带命名 `event:` 行**。每个 data 是一个 JSON 对象，由其 `type` 区分事件；不是六阶段管线事件。

```text
data: {"type":"conversation","conversation_id":"<CONVERSATION_ID>","title":"请梳理合同的付款期限","title_generation_due":true}

data: {"type":"status","message":"正在读取文档检索上下文"}

data: {"type":"context_ready","files":[{"file_id":"<FILE_ID>","file_name":"report.pdf","chunk_count":12,"table_count":3,"section_count":5}]}

data: {"type":"context_window","estimated_tokens":2200,"estimated_request_tokens":7000,"max_tokens":24000,"calibration_ratio":1.0}

data: {"type":"round_start","round":1,"max_rounds":25}

data: {"type":"token","round":1,"text":"根据报告，营业收入为……"}

data: {"type":"conversation_title","conversation_id":"<CONVERSATION_ID>","title":"合同付款期限核对"}

data: {"type":"done","rounds":0,"usage":{"prompt_tokens":7000,"completion_tokens":100,"total_tokens":7100},"turn_id":"<TURN_ID>","token_usage":{"kind":"agent_run","actual":{"prompt_tokens":7000,"completion_tokens":100,"total_tokens":7100},"estimated":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0},"actual_calls":1,"estimated_calls":0,"actual_total_known_calls":1,"estimated_total_known_calls":0,"by_category":{"agent":{"actual":{"prompt_tokens":7000,"completion_tokens":100,"total_tokens":7100},"estimated":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0},"actual_calls":1,"estimated_calls":0,"actual_total_known_calls":1,"estimated_total_known_calls":0}}},"duration_ms":2180}
```

上例为无需工具调用的简化成功序列；是否输出思考、工具及 usage 取决于模型。`rounds` 统计工具调用轮次数，直接回答时为 0；它与 `round_start.round` 的模型轮号口径不同。

| `type` | 输出字段（除 type 外） | 类型 / 说明 |
|---|---|---|
| `conversation` | `conversation_id,title,title_generation_due` | string/string/bool；会话创建或追加后首先发送。标题生成前使用首问前缀作为临时标题 |
| `conversation_title` | `conversation_id,title` | string/string；第 1、3、5 个用户问题的 AI 标题生成完成后发送；手动编辑后不再生成 |
| `status` | `message` | string，处理状态 |
| `context_ready` | `files[]` | 各文件 file_id/file_name:string，chunk_count/table_count/section_count:integer |
| `context_window` | `estimated_tokens,estimated_request_tokens,max_tokens,calibration_ratio` | integer/integer/integer/number；经校准的当前历史估算、含工具定义与输出预留的请求估算、上下文上限，以及根据上游真实 `prompt_tokens` 动态平滑计算的校准系数（默认 `1.0`，范围 `0.75–1.50`） |
| `context_compact` | `state,task_id,estimated_tokens?` | state:string，为 started/waiting/completed/skipped/cancelled；task_id:integer，是本次后台台账压缩序号；仅 completed/skipped 含 estimated_tokens:integer；不对应 /analysis/tasks 任务 |
| `round_start` | `round,max_rounds` | integer，模型轮号与配置的工具迭代上限 |
| `thinking` / `token` | `round,text` | integer/string，推理增量或回答文本增量 |
| `tool_call_delta` | `round,index,id,name_delta,arguments_delta` | integer/integer/string/string/string，按 index 聚合；name_delta/arguments_delta 为追加增量，id 已是当前累计 ID，应以最新值覆盖 |
| `tool_call` | `round,index,tool_call_id,name,arguments` | integer/integer/string/string/object，一次完整工具调用 |
| `skill_activated` | `skill` | object，已启用 Skill 的名称、描述和工具快照 |
| `tool_result` | `round,tool_call_id,name,content,images` | integer/string/string/string/object[]；页图只返回附件 ID 和会话内 URL，不含 Base64 |
| `retry` | `round,attempt,message` | integer/integer/string，模型连接重试 |
| `synthesis_start` | `round` | integer，达到工具迭代上限后整理证据 |
| `done` | `rounds,usage,turn_id,token_usage,duration_ms` | integer/object或null/string/object/integer，正常结束；`usage` 为最后可用模型轮的供应商用量，`turn_id` 为本轮 ID（可用于请求推荐追问），`token_usage` 为本轮整次运行的累计 Token 快照（区分 `actual`/`estimated` 与 `by_category`），`duration_ms` 为整轮耗时毫秒数 |
| `error` | `message,turn_id,token_usage,duration_ms` | string/string/object/integer，流内错误并结束；同样附带本轮 `turn_id`、`token_usage` 与 `duration_ms`；不能假定随后一定有 `done` |
| `persistence_error` | `message` | string，事件无法完整保存时停止本轮；不能将其视为成功完成 |

`history_state` 是服务端内部保存续聊状态用的事件，不通过 SSE 下发。`tool_result.images[]` 当前由 `pdf_reader` 生成，结构如下；客户端应使用会话附件 URL 读取页图。

客户端停止或断开 SSE 时，服务端保存最近一次安全模型状态；如果本轮尚未生成安全快照，则以此前状态加上当前问题作为续聊基线，并追加 `cancelled` 历史终态（payload 含 `message`）。该终态写入会话详情历史，不会发送到已经断开的 SSE 连接。

| 图片字段 | 类型 | 说明 |
|---|---|---|
| `file_id/file_name` | string | 来源文件 ID 和名称 |
| `page` | integer | 从 1 开始的原始 PDF 页码 |
| `mime_type` | string | 当前为 `image/jpeg` |
| `attachment_id` | string | 当前会话内保存的页图附件 ID |
| `url` | string | `/agent/conversations/{conversation_id}/attachments/{attachment_id}` |

以下为一次工具读取的事件片段（前置 status/context_ready、后续 history_state/done 与上例相同；图片 Base64 省略）：

```text
data: {"type":"tool_call_delta","round":1,"index":0,"id":"call_pdf_1","name_delta":"pdf_reader","arguments_delta":"{\"file_id\":\"<FILE_ID>\",\"start_page\":1,\"end_page\":1}"}

data: {"type":"tool_call","round":1,"index":0,"tool_call_id":"call_pdf_1","name":"pdf_reader","arguments":{"file_id":"<FILE_ID>","start_page":1,"end_page":1}}

data: {"type":"tool_result","round":1,"tool_call_id":"call_pdf_1","name":"pdf_reader","content":"已读取文件 report.pdf（file_id=<FILE_ID>）PDF 第 1-1 页（共 10 页）。页图已附加给视觉模型分析。","images":[{"file_id":"<FILE_ID>","file_name":"report.pdf","page":1,"mime_type":"image/jpeg","attachment_id":"42","url":"/agent/conversations/<CONVERSATION_ID>/attachments/42"}]}

data: {"type":"round_start","round":2,"max_rounds":25}

data: {"type":"token","round":2,"text":"第一页显示营业收入为……"}
```

上下文整理采用三级渐进策略（不删除数据库可回放事件，仅作用于模型工作内存与 `model_state`）：
1. **视觉页图即时卸载**：已被视觉模型消费过的 `pdf_reader` 页图在下一轮前自动卸载为带 `file_id` 与页码的可回查文本占位，尚未被消费的末尾页图保留；
2. **零成本确定性观察遮蔽**：采用滞回分批机制（高水位触发一次压回低水位，保护前缀缓存），将较早且已消费的大体积工具结果原地折叠为保留原生定位坐标的精简 JSON 信封（豁免 `activate_skill`、`calculator`、报错及短输出）；`read_table` 对无合并单元格的常规 HTML 表格自动转为紧凑 Markdown，合并表剥离冗余属性；跨轮追问自动折叠已完成旧回合的中间工具正文；
3. **后台锚定增量证据台账**：前两级减负后预计请求仍达到 `agent.context_compress_threshold`（建议设为上限的 80%-85%）时，由 `agent_helper` 辅助模型（未单独配置时自动继承主模型并关闭思考链）在后台将新增滑出段增量合并进 4 分区结构化台账；`waiting` 仅在预计请求超出上限、需要等待摘要时产生（超限时批量计算最小切分组数一次腾出余量），结束时仍有未完成摘要可能发 `cancelled`，`skipped` 表示摘要完成但未修改当前历史。运行中激活的 Skill 通过工具结果尾部追加而不改写头部稳定前缀，SSE `tool_result.content` 仍返回简洁 `{"activated": "<name>"}`。

```text
data: {"type":"context_compact","state":"started","task_id":1}

data: {"type":"context_compact","state":"waiting","task_id":1}

data: {"type":"context_compact","state":"completed","task_id":1,"estimated_tokens":6000}
```

模型请求失败在尚未输出可见内容、错误可重试且未耗尽次数时可发 retry；工具自身失败通常写入 tool_result.content 的错误 JSON，让模型继续处理，工具参数不是合法对象时可能只有 tool_result 而没有 tool_call。内部的 turn_complete/turn_error 不直接对外输出。

```text
data: {"type":"retry","round":1,"attempt":1,"message":"模型连接失败，正在重试"}

data: {"type":"error","message":"Agent 模型返回了无法解析的流式数据"}
```

建流前：`agent.base_url/model` 未配置返回 HTTP 503；任一文件不存在 404；任一文件不是 complete，或同一对话已有研究轮次运行，返回 409；结构不合法 422。开始推送后发生异常使用 `type=error`，HTTP 状态已是 200。

### 16.6 `GET /agent/skills` 查询 Skill

动态扫描 `xijuan_agent/skills/<skill-name>/SKILL.md` 并返回当前有效 Skill 的元数据数组（**裸 JSON 数组**），不返回 Skill 正文。模型初始仅收到名称和描述，调用 `activate_skill` 后才读取正文并启用其 `allowed-tools`（多 Skill 可叠加启用，工具取并集）。

当前内置 2 个标准 Skill 与 3 个无需激活的共享工具：
- **`document-research`**：文档多工具证据检索与精读；`allowed-tools` 为 `search_context search_rule search_chunk_db search_bm25 search_vector_db search_page list_sections read_section list_tables read_table`（章节与表格均采用“先列目录、再按索引精读”，不含 `search_section` 或 `search_table`）。
- **`workflow-config-advisor`**：基于现场实测为同类文档推荐可落地的字段抽取与逻辑分析工作流配置；共用上述 10 个文档工具。
- **共享工具**（无需激活 Skill 即可直接调用）：`web_search`（博查联网搜索）、`pdf_reader`（原页视觉阅读，单次最多 8 页）、`calculator`（高精度十进制数学与统计计算）。

```bash
curl 'http://localhost:5019/agent/skills' -H 'Authorization: Bearer <API_KEY>'
```

```json
[
  {"name":"document-research","description":"根据证据需求选择检索工具，搜索、比较、核验并读取引用 PDF 的正文、章节和表格证据。"},
  {"name":"workflow-config-advisor","description":"基于对当前引用 PDF 的现场检索测试，为同类文档推荐可落地的字段抽取与逻辑分析工作流配置（包含来源类型、检索/匹配方式、关键词与正则、上下文字数/停用词/阈值等参数、占位符、提示词及多文档泛化建议）。当用户希望设计、推荐、优化或排查文档抽取配置、分析规则或整套同类文件工作流时使用。"}
]
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `[].name` | string | Skill 标识（与目录名一致，小写字母/数字/连字符） |
| `[].description` | string | Skill 适用场景与能力说明 |

### 16.7 `GET /agent/conversations/{conversation_id}/attachments/{attachment_id}` 读取页图

返回指定会话拥有的 PDF 页图原始二进制字节；需统一鉴权，且严格校验附件归属 `conversation_id`，附件不存在或不属于该会话时返回 HTTP 404。页图不以内嵌 Base64 形式放入事件历史或会话详情 JSON。

| 参数 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|:--:|---|
| `conversation_id` | path | string | 是 | 所属会话 ID |
| `attachment_id` | path | string | 是 | 页图附件整数 ID（来源于 `tool_result.images[].attachment_id`） |

```bash
curl 'http://localhost:5019/agent/conversations/<CONVERSATION_ID>/attachments/42' \
  -H 'Authorization: Bearer <API_KEY>' --output page-1.jpg
```

| 响应头 | 示例值 | 说明 |
|---|---|---|
| `Content-Type` | `image/jpeg` / `image/png` / `image/webp` | 原始图片 MIME 类型 |
| `Cache-Control` | `private, max-age=3600` | 仅限私有客户端缓存 1 小时 |
| `X-Content-Type-Options` | `nosniff` | 禁止浏览器 MIME 嗅探 |

### 16.8 `POST /agent/conversations/{conversation_id}/suggestions` 生成推荐追问

基于指定已完成轮次（`done`）的用户问题、智能体最终回答、引用文件名与已激活 Skill，调用 `agent` 模型（自动关闭思考开关）生成至多 3 条具体中文追问，并作为 `suggested_questions` 事件持久化到该轮历史；**同一轮次重复请求直接返回已保存结果，不重复调用模型**。响应为**裸 JSON 对象**。

| 参数 | 位置 | 类型 | 必填 | 约束 | 说明 |
|---|---|---|:--:|---|---|
| `conversation_id` | path | string | 是 | — | 目标会话 ID |
| `turn_id` | body | string/null | 否 | 可省略整个请求体；非空时长度 1–100 | 指定轮次 ID；省略时默认取该会话最新一个已完成（`done`）的轮次 |

请求体拒绝多余字段（`extra="forbid"`）。

```bash
curl -X POST 'http://localhost:5019/agent/conversations/<CONVERSATION_ID>/suggestions' \
  -H 'Authorization: Bearer <API_KEY>' -H 'Content-Type: application/json' \
  -d '{"turn_id":"<TURN_ID>"}'
```

```json
{"turn_id":"<TURN_ID>","questions":["违约金是否存在最高比例上限？","验收周期与付款节点是如何衔接的？","核对付款条款所在的原始 PDF 页图"]}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `turn_id` | string/null | 命中的目标轮次 ID；会话中尚无任何已完成轮次时为 `null` |
| `questions` | string[] | 最多 3 条推荐追问；目标轮次尚未 `done`、无有效最终回答、未配置 `agent` 模型或模型生成失败时优雅降级返回空数组 `[]` |

错误状态码：会话不存在返回 HTTP 404；请求体格式或字段不合法返回 HTTP 422。

---

## 17. 健康检查、手册读取与服务页面

### 17.1 `GET /health` 存活检查

无路径/查询/请求体参数，不要求登录。返回 HTTP 200 裸 JSON：

```bash
curl 'http://localhost:5019/health'
```

```json
{"status":"ok"}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `status` | string | 固定 ok，仅表示应用能响应；不验证 MySQL/Milvus/MinerU/模型是否可用 |

中间件来源检查及代理配置冲突检查仍适用；此接口不在 OpenAPI 中。

### 17.2 `GET /api-reference` 读取总手册

无业务参数和请求体，需要统一鉴权，不在 OpenAPI 中。每次读取当前磁盘的 `docs/API_FULL_REFERENCE.md`；文件不存在返回 404。

```bash
curl 'http://localhost:5019/api-reference' -H 'Authorization: Bearer <API_KEY>'
```

```json
{"code":200,"message":"success","data":{"file_name":"API_FULL_REFERENCE.md","content":"# 析卷 AI 全量接口手册\n……","size":400000,"updated_at":"2026-11-25T16:00:00"}}
```

| 输出 | 类型 | 说明 |
|---|---|---|
| `data.file_name` | string | 固定 API_FULL_REFERENCE.md |
| `data.content` | string | 完整 UTF-8 Markdown，上例截短正文仅用于展示 |
| `data.size` | integer | 磁盘文件字节大小，不是字符数 |
| `data.updated_at` | datetime string | 文件 mtime 按服务器本地时间转 ISO，无时区后缀 |

### 17.3 HTML、静态资源与跳转

以下为页面/框架入口，除说明外无业务参数和 JSON 输出：

| 方法与路径 | 身份 | 输出 / 行为 | 示例 |
|---|---|---|---|
| `GET /` | 统一鉴权 | 307 跳转 `/ui/`；未鉴权由中间件 303 到 `/ui/login` | `curl -I -X GET http://localhost:5019/` |
| `GET /ui/` | 统一鉴权 | 静态后台首页 HTML | `curl -H 'Authorization: Bearer <API_KEY>' http://localhost:5019/ui/` |
| `GET /agent` | 统一鉴权 | 智能体工作台 HTML；业务接口见第 16 章 | `curl -H 'Authorization: Bearer <API_KEY>' http://localhost:5019/agent` |
| `GET/HEAD /ui/login` | 公开 | 登录 HTML | `curl http://localhost:5019/ui/login` |
| `GET/HEAD /ui/login/`、`/ui/login.html` | 公开 | 303 跳转规范 `/ui/login` | `curl -I http://localhost:5019/ui/login.html` |
| `GET /favicon.ico` | 公开 | 307 跳转 `/ui/favicon.svg` | `curl -I -X GET http://localhost:5019/favicon.ico` |
| `GET /docs`、`/redoc`、`/openapi.json` | 统一鉴权 | Swagger/ReDoc HTML，或当前富化 OpenAPI JSON | `curl -H 'Authorization: Bearer <API_KEY>' http://localhost:5019/openapi.json` |

`/ui/css/`、`/ui/js/`、`/ui/vendor/` 及 favicon 的 GET/HEAD 静态资源公开，仍受来源和路径检查；静态文件挂载路径不逐文件计作业务接口。
