"""OpenAPI schema 富化层（唯一 schema 权威的来源）。

`enrich(schema)` 对 FastAPI 原生 openapi schema 做就地增强，供两处共用：
    - `app.py`：覆盖 `app.openapi`，让活的 `/docs` 展示富化谱；
    - `scripts/gen_openapi.py`：导出 `docs/openapi.json`。
两者用同一份 `enrich` + `get_version()`，从根上消除「活 /docs vs 导出 json vs 版本」三方漂移。

四层富化信息：
    - ENRICHMENTS：每个 (path, method) 的 summary / description
    - GLOBAL_PARAM_DOCS + PARAM_OVERRIDES：query/path 参数的 description / enum / example
    - SCHEMA_DOCS：component schema 的整体说明、逐属性 description、请求示例
    - 顶层 info.description / servers / tags

设计说明：所有响应包在 `ResponseWrapper{code,message,data}`，`data` 为 `Any` → FastAPI 不为响应
生成 schema。响应形态原由 operation description 散文承载；后续 RESPONSE_DATA 注入会把响应模型补进
components + responses（供 gen_doc_tables 生成响应字段表）。
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any, Dict

from utils.model_config import MODEL_CONFIG_DESCRIPTION


MODEL_CONFIG_LINK = "[请求级模型配置](../API_FULL_REFERENCE.md#17-请求级模型配置-model_config)"
MODEL_CONFIG_ENDPOINT_NOTE = (
    "**`model_config`（可选）**：按模型分组对本次请求部分覆盖服务器设置；"
    "完整字段、类型、约束和继承规则见 " + MODEL_CONFIG_LINK + "。"
    "未传字段沿用设置，并发参数不能覆盖，仍使用服务器并发限制。"
)


def get_version() -> str:
    """版本单源：读 pyproject.toml 的 [project].version。"""
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]


# ─── 顶层元信息 ──────────────────────────────────────────────

API_INFO_DESCRIPTION = """
析卷 AI 的 HTTP API —— 基于 **FastAPI + MinerU + LLM**，把 PDF 经过
六阶段管线沉淀为结构化的「字段提取结果」与「逻辑分析结论」。

## 处理管线

```
parsing → tableing → chunking → embedding → extracting → analyzing → complete
```

| 阶段 | 动作 | 产物表 |
|---|---|---|
| `parsing` | MinerU 解析 PDF 为 Markdown + middle_json + 页码映射 | `file_content` |
| `tableing` | LLM 从表前文识别每张表的名称（截断 30 字） | `file_table` |
| `chunking` | 递归文本切分（表格作为独立块不拆分） | `file_chunk` |
| `embedding` | 向量化写入 Milvus（向量数据不随回调下发） | Milvus |
| `extracting` | 按字段配置用 LLM/VL 抽取 `{reason, value}` | `extraction_result` |
| `analyzing` | judge（LLM 真假判断）/ calc（numexpr 计算） | `analysis_result` |

每个阶段失败会把 `files.progress` 置为 `<stage>_failed` 并写入 `error`；进程崩溃后
启动时 `init_service` 会把残留的 `*ing` 态归一为 `*_failed` 并清理孤儿数据。

## 关键概念

- **文档类型 (`type_id`)** —— 隔离不同格式文件的字段/规则配置。每个文件归属唯一
  `type_id`（默认 `default`，不可删除）。抽取字段 `extraction_field`、逻辑规则
  `analysis_rule` 均按 `type_id` 隔离，**不跨类型共享**；共享靠显式复制 / 导入。
- **类型的血缘维度**：`is_template`（模板标记，`promote` / `demote` 切换）+ `parent_type_id`
  （复制来源，`copy_from` / `import` 自动记录）。
- **类型的项目维度**：`project_id`（可空=未分组）对「模板 + 其血缘下游」分类，一个类型属 ≤1 个
  项目；`batch_assign_project` 归类会**级联血缘后代**，`copy_from`/派生的新类型继承源项目，
  `default` 恒未分组。
- **`file_id`** —— 由 `(type_id, file_name, time.time_ns(), secrets.token_hex(8))`
  取 `SHA256[:32]` 生成；**每次上传都是新 ID，不做去重**。
- **`field_id` / `rule_id`** —— **全局唯一**（不只是类型内唯一）。upsert 时若 ID 已被
  其它 `type_id` 占用，返回 **409**。
- **重试** —— 失败后用 `POST /file/{file_id}/retry/{stage}`（会清理该阶段及下游数据后
  重跑），**不要**重新上传（上传必产生新 `file_id` 与新记录）。
- **回调 (`callback_url`)** —— `POST /file/parse` / `retry`（`async` / `sync` 模式）携带时，
  管线在「每阶段开始」「每条 `field_done` / `rule_done`」「每阶段 `stage_done`」都会向该
  地址 POST 通知（超时默认 **2.5s**，可用 `callback.timeout` 配置；失败仅 warning，绝不阻断主流程）。完整 payload 形态见
  `docs/api/callbacks.md`。
- **SSE 流** —— `mode=stream` 与 `/extraction/test/stream` / `/analysis/test/stream`
  返回 `text/event-stream`，逐阶段/逐步推送事件。
- **VL 抽取** —— `source_type=vl` 字段绕过 MinerU Markdown，直接读 `uploads/{file_id}.pdf`，
  由视觉模型先输出 reason 再输出 value，产出 `{reason, value}` JSON，**不再走文本 LLM 二次抽取**。

## 占位符体系

- 抽取 prompt：`<search_result>标签</search_result>` —— 渲染时替换为对应检索片段。
- 分析表达式：`<field_result>字段ID</field_result>` —— 渲染时替换为该字段的提取值。

## 响应约定

除 SSE 与 `multipart` 上传外，所有接口统一返回
`ResponseWrapper{code:int=200, message:str, data:any}`。**业务负载在 `data` 里**；因为
`data` 是动态类型，其具体形态写在每个接口的描述中，而非组件 schema。

`/doctype/list` 的分页是唯一的形态切换：**传齐 `page` + `page_size` 返回
`{items, total}`，否则原样返回数组**（向后兼容旧调用方）。
""".strip()


TAGS = [
    {
        "name": "doctype",
        "description": (
            "文档类型管理：CRUD、跨类型复制、导出/导入、模板血缘（promote/demote）、"
            "项目分类（projects CRUD + 级联归类）、批量删除。"
        ),
    },
    {"name": "file", "description": "文件解析（async/sync/stream）、进度查询、删除、按阶段重试、各阶段结果获取。"},
    {"name": "extraction", "description": "字段提取配置（table / text / vl 三类源）CRUD 与同步/流式调试。"},
    {"name": "analysis", "description": "逻辑分析规则（judge / calc 两类）CRUD 与同步/流式调试。"},
    {"name": "search", "description": "Milvus 向量相似度检索（COSINE 相似度）。"},
]


# ─── 每个 (path, method) 的丰富信息 ──────────────────────────
# summary 简短；description 详细，覆盖参数语义、默认值、副作用、错误码、data 形态。

ENRICHMENTS: Dict[str, Dict[str, Dict[str, Any]]] = {
    # ─── doctype ───────────────────────────────────────────
    "/doctype/list": {
        "get": {
            "summary": "列出文档类型（可搜索/过滤/分页）",
            "description": (
                "列出文档类型，每项附 `file_count` / `field_count` / `rule_count` 计数。\n\n"
                "**返回形态（重要）**\n"
                "- 传齐 `page` + `page_size` → `data = {items: [...], total: <int>}`（分页）\n"
                "- 否则 → `data = [...]`（数组，向后兼容；不传任何参数即旧的全量行为）\n\n"
                "**过滤**\n"
                "- `q`：对 `type_id` / `type_name` 做 `LIKE %q%` 模糊匹配\n"
                "- `scope`：`all`（全部）/ `template`（`is_template=1` 或默认类型）/ "
                "`copy`（既非模板也非默认的副本）\n"
                "- `project_id`：具体项目只返成员；`__ungrouped__` 只返未分组（含默认类型）\n\n"
                "**排序**：默认类型恒置顶（`is_default DESC` 优先），其后按 `sort` —— "
                "`created_at`（降序，默认）或 `type_name`（升序）。\n\n"
                "**性能**：计数对当前结果集的 `type_id` 用 3 条 `GROUP BY` 聚合，避免 N+1。\n\n"
                "**每项字段**：`type_id` / `type_name` / `description` / `is_default` / `enabled` / "
                "`is_template` / `parent_type_id` / `project_id` / `project_name` / `created_at` / "
                "`updated_at` / `file_count` / `field_count` / `rule_count`。\n\n"
                "> 顶部导航两级：先选项目，类型下拉只显示该项目的类型；副本的搜索/管理在「管理」弹窗里用本接口完成。"
            ),
        }
    },
    "/doctype": {
        "post": {
            "summary": "新增/更新文档类型（upsert）",
            "description": (
                "按 `type_id` upsert。\n\n"
                "- **新建**（`type_id` 不存在）：`is_default` 固定写为 0\n"
                "- **更新**（`type_id` 已存在）：只更新 `type_name` / `description` / `enabled`；"
                "**`is_default` 保留原值**（默认类型可改名但不会变成非默认，反之亦然）\n\n"
                "**不经由本接口设置**的字段：`is_template`（用 `promote`/`demote`）、"
                "`parent_type_id`（由 `copy_from`/`import` 自动记录）。\n\n"
                "`type_id` 必须匹配 `^[a-zA-Z0-9_-]+$`（最长 64）。返回 `data={type_id}`。"
            ),
        }
    },
    "/doctype/{type_id}": {
        "put": {
            "summary": "更新文档类型（可改 type_id）",
            "description": (
                "更新类型基础配置（`type_name` / `description` / `max_parse_pages` / "
                "`enable_embedding` / `enabled`）。**`project_id` 更新时忽略**（仅建档时生效），"
                "`is_template` / `parent_type_id` 也不经本接口修改。\n\n"
                "当请求体 `type_id` 与路径 `type_id` 不同时，视为**改名并级联**：把该类型下的"
                "`files` / `extraction_field` / `analysis_rule` 的 `type_id`、以及子类型的 "
                "`parent_type_id` 全部改到新值。\n\n"
                "**错误码**：400（原 type_id 为空 / 默认类型改名）/ 404（类型不存在）/ "
                "409（新 type_id 已存在）。\n\n"
                "返回 `data={old_type_id, type_id, renamed, updated_files, updated_fields, "
                "updated_rules, updated_children}`（后四个计数仅改名时非零）。"
            ),
        },
        "delete": {
            "summary": "删除文档类型（单个）",
            "description": (
                "**默认类型不可删除**（返回 400）。非默认类型若有关联数据：\n"
                "- 不传 `force` → 返回 **409** + 数量提示（文件 N、字段 N、规则 N）\n"
                "- `force=true` → 级联删除该类型下所有文件、`file_content/table/chunk`、"
                "`extraction_result/analysis_result`、Milvus 向量、`uploads/{file_id}.pdf`、字段、规则\n\n"
                "**错误码**：400（默认类型）/ 404（类型不存在）/ 409（有数据未 force）。\n\n"
                "返回 `data={type_id, deleted_files, deleted_fields, deleted_rules}`，"
                "三个计数仅在 `force=true` 时非零。"
            ),
        }
    },
    "/doctype/batch_delete": {
        "post": {
            "summary": "批量删除文档类型",
            "description": (
                "对 `type_ids` 逐条复用单删逻辑，**单条失败不中断**整批，最后一次性提交。\n\n"
                "每条会被**跳过**（`ok=false` + `reason`）的情况：类型不存在 / 默认类型 / "
                "有关联数据但未传 `force`。其余执行删除；`force=true` 时级联文件 + Milvus + PDF + 字段 + 规则。\n\n"
                "返回 `data={results:[{type_id, ok, reason?, deleted_files, deleted_fields, deleted_rules}], deleted:<成功条数>}`。"
            ),
        }
    },
    "/doctype/{type_id}/copy_from": {
        "post": {
            "summary": "同实例跨类型复制配置",
            "description": (
                "把源类型（`source_type_id`）的字段+规则复制到当前 `type_id`，生成全新 ID 的**独立副本**"
                "（复制后两份互不影响）。\n\n"
                "- `field_ids` / `rule_ids` 不传或为 `null` 表示该类目全部复制；空数组 `[]` 表示不复制\n"
                "- 字段名 / 规则名保持不变；新的 `field_id` / `rule_id` 基于源 ID 自动编号，"
                "例如 `amount` → `amount_0002`，再次复制为 `amount_0003`\n"
                "- `on_conflict=skip`：目标类型已有同源 `field_id` / `rule_id` 副本时跳过\n"
                "- `on_conflict=rename`（默认）：自动取下一个可用 `_000N` 副本 ID\n"
                "- 规则的 `depend_fields` 按源 `field_id` 精确重映射到本次复制生成的新 `field_id`；"
                "依赖字段未随本次复制一起复制时记入 `missing_dependencies`（格式 `规则名::源field_id`），"
                "规则仍照常创建（仅丢失该依赖）\n\n"
                "**血缘副作用**（目标非默认类型时）：把目标 `parent_type_id` 记为 `source_type_id`。\n\n"
                "**错误码**：400（源=目标）/ 404（源或目标不存在）。\n\n"
                "返回 `data=CopyConfigsResponse{copied_fields, skipped_fields, copied_rules, "
                "skipped_rules, missing_dependencies}`。"
            ),
        }
    },
    "/doctype/{type_id}/export": {
        "get": {
            "summary": "导出配置为 JSON 载荷",
            "description": (
                "把目标类型的字段+规则序列化为可跨实例迁移的 JSON（字段按 `priority` 升序）。\n\n"
                "规则依赖以 **field_name** 列表（`depend_field_names`）序列化，避免依赖原 `field_id`，"
                "便于在 `POST /doctype/import` 时按名重映射。\n\n"
                "前端「只读查看配置」也复用本接口。返回 `data=ExportPayload`（见组件 schema）。"
            ),
        }
    },
    "/doctype/{type_id}/config_version": {
        "get": {
            "summary": "配置版本探针",
            "description": (
                "返回该类型下提取字段与分析规则的 `count` + `MAX(updated_at)`，"
                "供前端轮询判断配置是否被他人改动（多人协作时免手动刷新）。\n\n"
                "只查两个聚合值，比拉全量配置轻两个数量级，适合被高频轮询。\n\n"
                "`count` 与 `latest` 需**一起**比对：只看 `latest` 探测不到删除"
                "（删掉最新那条 `MAX` 反而变小或不变），只看 `count` 探测不到原地修改。"
                "两者组合可覆盖增/删/改，连「同时删一条加一条」也能抓到。\n\n"
                "`latest` 为秒级精度（源列是 `datetime`），同一秒内的多次修改只体现为一个值。\n\n"
                "类型不存在或该类型下无任何配置时返回 `count=0` / `latest=null`，不报 404。"
            ),
        }
    },
    "/doctype/import": {
        "post": {
            "summary": "从 JSON 载荷导入配置",
            "description": (
                "把 `GET /doctype/{type_id}/export` 产生的载荷导入到目标类型。\n\n"
                "- `target_type_id` 为空时使用 `payload.type_id`（都为空 → 400）\n"
                "- 目标类型不存在且 `create_type_if_missing=true` → 自动创建；为 false → 404\n"
                "- 字段始终生成**新 `field_id`**，避免与全局唯一约束冲突\n"
                "- `on_conflict` 是导入时的同名策略：`rename`（默认，加 ` (副本)` 后缀）或 `skip`\n"
                "- 规则按 `depend_field_names` 在目标类型按字段名重映射；缺失依赖进 `missing_dependencies`\n\n"
                "返回 `data=ImportConfigsResponse{target_type_id, created_type, copied_fields, "
                "skipped_fields, copied_rules, skipped_rules, missing_dependencies}`。"
            ),
        }
    },
    "/doctype/{type_id}/promote": {
        "post": {
            "summary": "标记为模板",
            "description": (
                "把副本/普通类型标记为模板（`is_template=1`），保留 `parent_type_id` 作血缘。\n\n"
                "模板会进入顶部选择器，并可用 `GET /doctype/list?scope=template` 过滤出来。\n\n"
                "**错误码**：400（默认类型无需标记）/ 404（类型不存在）。返回 `data={type_id}`。"
            ),
        }
    },
    "/doctype/{type_id}/demote": {
        "post": {
            "summary": "取消模板标记",
            "description": (
                "取消模板标记（`is_template=0`），不影响 `parent_type_id` 血缘。\n\n"
                "**错误码**：400（默认类型不可操作）/ 404（类型不存在）。返回 `data={type_id}`。"
            ),
        }
    },
    "/doctype/{type_id}/params": {
        "get": {
            "summary": "查询文档类型入参定义",
            "description": (
                "按 `priority ASC, param_key ASC` 列出目标文档类型下已定义的全部外部入参"
                "（用于字段配置和规则配置中的 `<param>param_key</param>` 占位符）。\n\n"
                "类型不存在返回 **404**；返回 `data=[TypeParamItem]`。"
            ),
        },
        "post": {
            "summary": "新增或更新文档类型入参（upsert）",
            "description": (
                "按 `(type_id, param_key)` 新增或覆盖一条入参定义（含显示名、说明、默认值、是否必填与排序优先级）。\n\n"
                "`param_key` 须匹配 `^[a-zA-Z0-9_]+$`。类型不存在返回 **404**；成功返回 `data={type_id, param_key}`。"
            ),
        },
    },
    "/doctype/{type_id}/params/{param_key}": {
        "delete": {
            "summary": "删除文档类型入参定义",
            "description": (
                "删除指定的类型入参定义。\n\n"
                "若该入参仍被同类型下的字段或分析规则以 `<param>param_key</param>` 引用，默认返回 **409** 冲突；"
                "确认强制删除时传 `force=true`。入参不存在返回 **404**。"
            ),
        },
    },
    "/doctype/projects": {
        "get": {
            "summary": "列出项目",
            "description": (
                "列出所有项目，每项附 `type_count`（该项目下类型数）。\n\n"
                "返回 `data=[ProjectResponse{project_id, project_name, description, type_count, "
                "created_at, updated_at}]`。"
            ),
        },
        "post": {
            "summary": "新增/改名项目（upsert）",
            "description": (
                "按 `project_id` upsert。已存在则更新 `project_name` / `description`；不存在则创建。\n\n"
                "`project_id` 必须匹配 `^[a-zA-Z0-9_-]+$`（最长 64）。返回 `data={project_id}`。"
            ),
        },
    },
    "/doctype/projects/{project_id}": {
        "delete": {
            "summary": "删除项目",
            "description": (
                "删除项目：先把成员类型的 `project_id` 置空（变未分组），再删项目本身——"
                "**不删除任何类型**。\n\n"
                "**错误码**：404（项目不存在）。返回 `data={project_id}`。"
            ),
        }
    },
    "/doctype/batch_assign_project": {
        "post": {
            "summary": "批量归类到项目（级联血缘）",
            "description": (
                "把 `type_ids` 归入 `project_id`（传 `null` 表示移出、变未分组）。\n\n"
                "**归类级联血缘**：入参每个类型的所有 `parent_type_id` 传递后代一并归入同一项目"
                "（抓模板即整条血缘进组）；**默认类型跳过**（恒未分组）。\n\n"
                "**错误码**：404（`project_id` 非空但项目不存在）。\n\n"
                "返回 `data={requested:<入参数>, affected:<实际写入数，含级联带入>, project_id}`。"
            ),
        }
    },

    # ─── file ──────────────────────────────────────────────
    "/file/parse": {
        "post": {
            "summary": "提交文件解析",
            "description": (
                "上传文件并启动 6 阶段处理管线（parsing → tableing → chunking → embedding → "
                "extracting → analyzing → complete）。`Content-Type` 必须为 `multipart/form-data`。\n\n"
                "**`mode` 行为差异**\n"
                "- `async`（默认）：后台任务，立即返回 `data={file_id}`，`message=\"文件已提交处理（异步）\"`\n"
                "- `sync`：阻塞直到全部完成或失败，再返回 `data={file_id}`\n"
                "- `stream`：返回 `text/event-stream`，逐阶段推送事件（事件序列见 `docs/api/sse.md`）\n"
                "- 其它任意值按 `sync` 处理（代码 fallback 分支）\n\n"
                + MODEL_CONFIG_ENDPOINT_NOTE + " multipart 表单字段名为 `model_config`，值为 JSON 对象字符串。\n\n"
                "**`callback_url`** 在 `async` 与 `sync` 模式下都会被使用（每阶段开始、每条 "
                "`field_done`/`rule_done`、每阶段 `stage_done` 都 POST 通知；超时默认 2.5s（`callback.timeout` 可配），失败仅 warning，"
                "不阻断主流程）。`stream` 模式忽略 `callback_url`，事件改走 SSE。\n\n"
                "**`callback_mode`**：回调粒度。`full`（默认）保留 `field_done`/`rule_done`；"
                "`simple` 跳过逐条事件，抽取/分析阶段只发一次 `stage_done`（results 仍完整）。\n\n"
                "**`params` 文档类型入参**：可选的 multipart form 字段，内容必须是 JSON 对象字符串。"
                "对象值仅支持字符串、数字、布尔值或 `null`（统一转成字符串，`null` 转为空字符串）；"
                "字段与规则配置中的 `<param>参数标识</param>` 会使用合并后的值渲染。\n\n"
                "服务端按 `type_id` 的参数定义执行 `默认值 <- 传入值覆盖`，并把完整快照写入 "
                "`files.input_params`，因此后续 retry 沿用上传时的值。非法 JSON、顶层非对象、对象/数组值、"
                "未知 key，或缺少无默认值的必填参数，均返回 **HTTP 400**；校验发生在建档和写 PDF 之前。\n\n"
                "**`file_id` 生成**：`SHA256[:32]((type_id, file_name, time.time_ns(), token_hex(8)))` —— "
                "每次上传都是新 ID，**不做去重**。失败重试请用 `POST /file/{file_id}/retry/{stage}`，"
                "**不要**重新上传（会产生新记录）。\n\n"
                "原始 PDF 字节会同步写到 `uploads/{file_id}.pdf`（供 VL 抽取使用），写盘失败不阻断主管线。\n\n"
                "**文件大小限制**：受 `mineru.max_file_size` 控制（默认 100MB / 104857600 字节），超限返回 "
                "`ResponseWrapper{code:400, message:\"文件大小超过限制 (100MB)\"}`（不抛 HTTP 错误）。\n\n"
                "**`type_id` 校验**：类型必须已存在于 `doc_type`，否则返回 **HTTP 400** "
                "`{detail:\"文档类型不存在: xxx\"}`（区别于文件大小超限的 body 内 `code`——"
                "这里抛真正的 HTTP 错误，且不建档、不写盘）。"
                "只校验存在性，**不校验 `enabled`**——禁用类型仍可上传。`default` 由启动流程保证存在。"
            ),
        }
    },
    "/file/list": {
        "get": {
            "summary": "分页查询文件列表",
            "description": (
                "按 `create_time DESC` 分页。`status` 与 `type_id` 均为**精确匹配**，空字符串表示不过滤。\n\n"
                "**`status` 合法值**（即 `progress` 字段）：`parsing` / `tableing` / `chunking` / "
                "`embedding` / `extracting` / `analyzing` / `complete`，以及对应的 `*_failed` 失败态。\n\n"
                "返回 `data=FileListResponse{items:[FileListItem], total, page, page_size, total_pages}`；"
                "`FileListItem = {file_id, file_name, file_size, progress, type_id, error, create_time}`。"
            ),
        }
    },
    "/file/batch": {
        "delete": {
            "summary": "批量删除文件",
            "description": (
                "删除请求体中所有 `file_id` 关联的 MySQL 记录、Milvus 向量、`uploads/{file_id}.pdf`。\n\n"
                "不存在的 `file_id` 不报错，会出现在响应 `failed_ids` 中。Milvus / PDF 清理走后台任务，"
                "失败仅记 warning，不影响 MySQL 删除。\n\n"
                "返回 `data=BatchDeleteResponse{deleted_count, failed_ids}`。"
            ),
        }
    },
    "/file/context_query": {
        "post": {
            "summary": "文件片段上下文查询",
            "description": (
                "按请求体 `file_id` + `query`（关键词或 MinerU Markdown 文本片段）在整篇 Markdown 中"
                "精确查找，返回每处命中的上下文窗口、页码，并可选返回该文件全部分块。**`file_id` 放在请求体**"
                "（不在 URL）。\n\n"
                "`context_before` / `context_after` 控制命中位置前后返回的字符数；`page_num` 按命中片段"
                "自身位置计算（非上下文窗口）；`include_all_chunks=true` 时 `chunks` 返回全部分块并用 "
                "`hit`/`hit_count` 标记命中。\n\n"
                "文件内容不存在或尚未解析完成时返回 **404**。\n\n"
                "返回 `data=FileContextQueryResponse{file_id, query, query_type, matched, match_count, "
                "matches:[{match_index, keyword, position, match_start_pos, match_end_pos, "
                "context_start_pos, context_end_pos, context, page_num, bboxes}], chunks:[...]}`。"
            ),
        }
    },
    "/file/{file_id}/status": {
        "get": {
            "summary": "查询文件处理进度",
            "description": (
                "返回当前 `progress` 与最近的 `error`，含 `create_time` / `updated_at` 两个时间戳。\n\n"
                "`progress` 取值：`parsing` / `tableing` / `chunking` / `embedding` / `extracting` / "
                "`analyzing` / `complete`，以及对应的 `*_failed` 失败态。\n\n"
                "如需每阶段的开始/结束时间戳（计算阶段耗时），请走 `GET /file/{file_id}/detail`。\n\n"
                "**状态码**：200 / 404（文件不存在）。"
            ),
        }
    },
    "/file/{file_id}/detail": {
        "get": {
            "summary": "文件完整详情",
            "description": (
                "在 `/status` 字段基础上额外返回全套阶段时间戳：`start_parsing_time` / `end_parsing_time` / "
                "`start_tableing_time` / `end_tableing_time` / `start_chunking_time` / `end_chunking_time` / "
                "`start_embedding_time` / `end_embedding_time` / `start_extracting_time` / `end_extracting_time` / "
                "`start_analyzing_time` / `end_analyzing_time`"
                "（六个阶段各有 start+end；存量老数据的 extracting / analyzing start 可能为 null），"
                "可据此计算每阶段耗时。\n\n"
                "**状态码**：200 / 404（文件不存在）。"
            ),
        }
    },
    "/file/{file_id}": {
        "delete": {
            "summary": "删除文件",
            "description": (
                "级联删除：`files` / `file_content` / `file_table` / `file_chunk` / "
                "`extraction_result` / `analysis_result`（MySQL 立即提交），Milvus 向量与 "
                "`uploads/{file_id}.pdf` 走后台清理（失败仅 warning），接口立即返回。\n\n"
                "**状态码**：200 / 404（文件不存在）。"
            ),
        }
    },
    "/file/{file_id}/retry/{stage}": {
        "post": {
            "summary": "从指定阶段重试",
            "description": (
                "清掉指定阶段及其下游已有数据（依赖 `init_service` 同款清理逻辑），从该阶段重跑。\n\n"
                "**有效 `stage`**：`tableing` / `chunking` / `embedding` / `extracting` / `analyzing`。\n"
                "兼容旧别名 `table_name_validating` → `tableing`。其它值返回 **400**。\n\n"
                + MODEL_CONFIG_ENDPOINT_NOTE + " 通过可选 JSON 请求体 `{\"model_config\": {...}}` 传入。\n\n"
                "**`mode`**：`async`（默认，后台任务）/ `sync`（阻塞返回）/ `stream`（SSE 流）。\n\n"
                "**`callback_url`** 仅在 `async` / `sync` 模式生效；`stream` 模式忽略，事件改走 SSE。\n\n"
                "**`callback_mode`**：`full`（默认）/ `simple`（跳过 `field_done`/`rule_done`，只发 `stage_done`）。\n\n"
                "`stream` 返回的事件序列与 `/file/parse?mode=stream` 完全一致。\n\n"
                "**状态码**：200 / 400（无效阶段名）/ 404（文件不存在）。"
            ),
        }
    },
    "/file/{file_id}/retry/extracting": {
        "post": {
            "summary": "快捷重试：字段提取",
            "description": (
                "语义等价于 `POST /file/{file_id}/retry/{stage}` 中 `stage=extracting`，内部即转发调用。\n\n"
                "支持参数：`mode`（async/sync/stream）、`callback_url`（async/sync 生效）、"
                "`callback_mode`（full/simple）。\n\n" + MODEL_CONFIG_ENDPOINT_NOTE
                + " 通过可选 JSON 请求体 `{\"model_config\": {...}}` 传入。\n\n"
            ),
        }
    },
    "/file/{file_id}/retry/analyzing": {
        "post": {
            "summary": "快捷重试：逻辑分析",
            "description": (
                "语义等价于 `POST /file/{file_id}/retry/{stage}` 中 `stage=analyzing`，内部即转发调用。\n\n"
                "支持参数：`mode`（async/sync/stream）、`callback_url`（async/sync 生效）、"
                "`callback_mode`（full/simple）。\n\n" + MODEL_CONFIG_ENDPOINT_NOTE
                + " 通过可选 JSON 请求体 `{\"model_config\": {...}}` 传入。\n\n"
            ),
        }
    },
    "/file/{file_id}/tables": {
        "get": {
            "summary": "文件表格列表",
            "description": (
                "返回 `file_table` 中按 `table_index` 升序的全部表格。\n\n"
                "`table_name` 由 LLM 在 `tableing` 阶段从表前文本识别得出（截断 30 字），"
                "`page_num` 是该表格在 PDF 中的页号（可能是范围如 `\"3-4\"`）。\n\n"
                "返回 `data=[FileTableItem{file_id, table_index, total_table, table_name, "
                "table_content, page_num}]`（文件不存在/无表格时为 `[]`，非 404）。"
            ),
        }
    },
    "/file/{file_id}/chunks": {
        "get": {
            "summary": "文件分块列表",
            "description": (
                "返回 `file_chunk` 按 `chunk_index` 升序的全部分块（表格作为独立 chunk 不拆分）。\n\n"
                "返回 `data=[FileChunkItem{file_id, chunk_id, chunk_index, total_chunks, "
                "chunk_content, page_num}]`（文件不存在/无分块时为 `[]`）。"
            ),
        }
    },
    "/file/{file_id}/outline": {
        "get": {
            "summary": "文件章节大纲",
            "description": (
                "正则解析 Markdown 章节标题（`parse_sections`），与 `extraction.search_type=section` 使用同一套"
                "切片口径 —— 前端看到什么 = 抽取时能匹配到什么。\n\n"
                "返回 `data=[{index, number, title, level, numbered, content, tree_content, start_pos, end_pos, "
                "tree_end_pos, start_page, end_page, content_start_page, content_end_page}]`，"
                "`content` 是该章节平铺正文，`tree_content` 包含子章节；"
                "`start_page`/`end_page` 为含子树的整章起止页码，`content_start_page`/`content_end_page` "
                "为自身平铺正文起止页码（无 `page_mapping` 时为 `null`）。"
                "文件不存在或内容为空返回 `[]`（不返回 404），与 `/tables`、`/chunks` 一致。"
            ),
        }
    },
    "/file/{file_id}/content": {
        "get": {
            "summary": "按页返回 Markdown 内容",
            "description": (
                "基于 `parsing` 阶段落库的 `page_mapping` 把整篇 Markdown 逐页切分，"
                "按页码升序返回：`data=[{page_num, content}]`。\n\n"
                "首页并入首个块锚点前的前导内容，末页切到文末，纯空白页跳过。\n\n"
                "文件不存在 / 内容为空 / 无 `page_mapping`（存量老文件重解析前无逐页锚点）返回 `[]`"
                "（非 404），与 `/tables`、`/chunks`、`/outline` 一致。"
            ),
        }
    },
    "/file/{file_id}/extraction": {
        "get": {
            "summary": "字段提取结果",
            "description": (
                "返回 `extraction_result` 全表行（LEFT JOIN `extraction_field` 获取字段名称）：\n"
                "`data=[{file_id, field_id, field_name, extracted_value, reason, source_refs}]`。\n\n"
                "`field_name` 来自字段配置表，若配置已被删除则为 `null`。\n\n"
                "`source_refs` 为参考块字典：每条 ref 含 `text`（该条命中注入 prompt 的原始片段），"
                "text/table 类 ref 另含 `bboxes`（`[{page_num, bbox, page_size}]` 块级 PDF 框，供前端高亮定位）；"
                "顶层 `_texts` 键为 `{label: 拼接后实际注入占位符的完整文本}`；"
                "顶层 `_model_pages` 键为 `int[]`（模型自报的参考页码，去重升序，1-indexed；text/table 类由 LLM "
                "输出的 `pages` 字段落库，前端定位优先跳这些页；模型未返回 / vl 类 / use_llm=0 时无此键）；"
                "vl 类为 `{_vl: {...}}` 元数据（无检索文本，页码在 `_vl.key_pages`）。"
                "存量老数据无 `text`/`_texts`/`bboxes`/`_model_pages`，消费方需容错。\n\n"
                "如需调试细节请走 `/extraction/test` 或 `/extraction/test/stream`。"
            ),
        }
    },
    "/file/{file_id}/pdf": {
        "get": {
            "summary": "下载原始 PDF",
            "description": (
                "下发 `uploads/{file_id}.pdf` 原始字节（`application/pdf`，Content-Disposition inline），"
                "供前端 PDF 定位预览。`file_id` 仅允许 `[\\w-]` 字符。\n\n"
                "历史文件（vl 持久化机制上线前上传）可能无落盘 PDF，此时 404。"
            ),
        }
    },
    "/file/{file_id}/analysis": {
        "get": {
            "summary": "逻辑分析结果",
            "description": (
                "返回 `analysis_result` 全表行（LEFT JOIN `analysis_rule` 获取规则名称）：\n"
                "`data=[{file_id, rule_id, rule_name, result_value, input_values, reason, source_refs}]`"
                "（含 `input_values` 字典）。\n\n"
                "`rule_name` 来自规则配置表，若配置已被删除则为 `null`。\n\n"
                "`source_refs` 目前仅 judge / custom 规则启用网络搜索时携带 `_web_search` 键："
                "`{query, results: [{name, url, siteName, datePublished, summary}], error?}`；"
                "未启用搜索的规则与存量老数据为 `null`，消费方需容错。"
            ),
        }
    },

    # ─── extraction ────────────────────────────────────────
    "/extraction/match-prompt-defaults": {
        "get": {
            "summary": "获取提示词模板默认值",
            "description": (
                "下发各类提示词模板的**系统默认值**，无参数、只读常量，不查库。\n\n"
                "返回 `data={section, table, output_instruction, vl_batch, vl_locate}`：\n"
                "- `section` / `table`：章节 / 表格 LLM 匹配的默认模板（对应 `search_config.section_match_prompt` "
                "与 `table_match_prompt` 留空时实际使用的内容）\n"
                "- `output_instruction`：匹配模板末尾由系统**恒定追加**的输出格式段，用户不可编辑，"
                "仅供前端只读展示\n"
                "- `vl_batch` / `vl_locate`：`vl_progressive` 的 `batch_prompt_template` 与 "
                "`vl_locate` 的 `locate_prompt_template` 默认值\n\n"
                "**用途**：前端据此渲染「LLM 匹配高级设置」文本框、提供「恢复默认」、并做「是否改过」比对，"
                "从而不必在前端硬编码模板副本——副本一旦落后于后端，用户保存时会把旧模板固化进库。"
            ),
        }
    },
    "/extraction/fields": {
        "get": {
            "summary": "列出字段配置",
            "description": (
                "按 `priority` 升序返回字段配置。`type_id` 为空时返回全量；非空时按精确匹配过滤。\n\n"
                "返回 `data=[ExtractionFieldResponse]`（即 `ExtractionFieldCreate` 各字段 + `created_at` / `updated_at`）。"
            ),
        },
        "post": {
            "summary": "新增/更新字段配置（upsert）",
            "description": (
                "按 `field_id` **全局唯一** upsert。\n\n"
                "**冲突处理**：若 `field_id` 已存在但归属其它 `type_id`，返回 **409**，提示换 ID 或先删除原记录。\n\n"
                "**Prompt / 配置校验（Pydantic 层，违反返回 422）**\n"
                "- `source_type=text` 时 `text_extract_prompt` 必须含至少一个 `<search_result>标签</search_result>`\n"
                "- `source_type=table` 时 `table_extract_prompt` 同上\n"
                "- `source_type=vl` 时 `vl_method` 与 `vl_extract_prompt` 必填，且 prompt 必须含 "
                "`reason` 和 `value` 关键字（大小写不敏感；最终要求 VL 先输出 reason，再输出 value，并返回 `{reason, value}` JSON）\n"
                "- `vl_progressive` 的自定义 `batch_prompt_template` 必含 "
                "`{field_hints}` `{page_label}` `{total_pages}` `{history}`\n"
                "- `vl_locate` 的自定义 `locate_prompt_template` 必含 "
                "`{field_hints}` `{page_labels}` `{position_map}` `{grid_rows}` `{grid_cols}`\n"
                "- `table_match_type=llm` 时非空的 `table_match_prompt` 必含 `{table_list}`；"
                "`section_match_type=llm` 时非空的 `search_config.section_match_prompt` 必含 `{section_list}`"
                "（缺了模型看不到候选列表）\n"
                "- 模板里的字面 `{` `}` 需写成 `{{` `}}` 转义（`str.format()` 渲染）\n\n"
                "返回 `data={field_id}`，`message` 区分「已创建 / 已更新」。"
            ),
        }
    },
    "/extraction/fields/{field_id}": {
        "delete": {
            "summary": "删除字段配置",
            "description": (
                "**硬删除**（直接 `DELETE` 整行及关联版本快照，不走 `enabled=0` 软删除），仅删除字段配置本身——"
                "该字段历史已写入的 `extraction_result` 行**不会级联清理**。\n\n"
                "若被同类型进阶字段引用默认返回 **409**（可传 `force=true` 强删）；字段不存在 → **404**。"
                "成功返回 `message=\"字段配置已删除\"`，`data=null`。"
            ),
        }
    },
    "/extraction/fields/{field_id}/versions": {
        "get": {
            "summary": "查询字段全部版本",
            "description": (
                "按版本号降序返回指定字段的全部已保存版本快照（含 `version`、`name`、完整 `config` 及时间戳），不分页。\n\n"
                "旧主记录尚无版本表行时自动以主记录合成当前版本；字段不存在返回 **404**。"
            ),
        },
    },
    "/extraction/fields/{field_id}/versions/{version}": {
        "get": {
            "summary": "查询字段指定版本详情",
            "description": (
                "读取指定字段某个版本号对应的完整配置快照与版本名称。\n\n"
                "字段或对应版本不存在返回 **404**；无副作用。"
            ),
        },
        "delete": {
            "summary": "删除字段历史版本",
            "description": (
                "删除字段的单个历史版本快照，不级联删除已写入的 `extraction_result`。\n\n"
                "**保护红线**：不允许删除当前最新版本（`latest_version`）或固定默认版本（`default_version`），触犯返回 **409**；"
                "字段或版本不存在返回 **404**。"
            ),
        },
    },
    "/extraction/fields/{field_id}/default-version": {
        "put": {
            "summary": "设置字段固定默认版本",
            "description": (
                "设置字段在未显式指定 `field_versions` 时默认执行的版本号；请求体传 `{\"version\": null}` 可取消固定，"
                "恢复为自动跟随 `latest_version`。\n\n"
                "字段或目标版本不存在返回 **404**；返回 `data={field_id, default_version}`。"
            ),
        },
    },
    "/extraction/fields/{field_id}/versions/{version}/name": {
        "patch": {
            "summary": "修改字段版本名称",
            "description": (
                "仅修改指定字段版本的显示名称（最长 200 字符，自动去除首尾空白），不改动该版本配置内容。\n\n"
                "字段或版本不存在返回 **404**；返回 `data={field_id, version, name}`。"
            ),
        },
    },
    "/extraction/fields/{field_id}/check": {
        "get": {
            "summary": "检查字段 ID 是否存在",
            "description": (
                "只读探测 `field_id` 是否已被占用（前端保存前查重用）。\n\n"
                "**全局**查存在性（不按 `type_id` 过滤），因此 `exists=true` 也可能是该 ID 被**其它类型**占用"
                "——与 upsert 的跨类型 409 冲突一致。无论是否存在都返回 **200** + `data={exists: bool}`（不会 404）。"
            ),
        }
    },
    "/extraction/test": {
        "post": {
            "summary": "字段提取调试（同步）",
            "description": (
                "两种模式（二选一）：传 `field_id` 加载已保存配置，或传 `config`（完整字段配置 dict）用临时配置。\n\n"
                + MODEL_CONFIG_ENDPOINT_NOTE + " 通过 JSON 请求体顶层字段 `model_config` 传入。\n\n"
                "**`search_results` 形态因 `source_type` / `search_type` 不同而异**\n"
                "- `source_type=table`：`[{table_name, table_content(截断 500 字)}, ...]`\n"
                "- `source_type=text` + `search_type=context`：关键词命中前后上下文片段列表\n"
                "- `search_type=section`：章节切片列表\n"
                "- `search_type=rule`：关键词起点 + 停止词边界片段列表\n"
                "- `search_type=chunk_db`：MySQL 分块命中列表\n"
                "- `search_type=vector_db`：Milvus 语义命中列表（含 `score`）\n"
                "- `search_type=page`：按 `page_range` 切出的整页 Markdown\n"
                "- `source_type=vl`：**单元素**数组 `[{type:\"vl_meta\", method, key_pages, "
                "vl_total_tokens, batches_with_info}]`\n\n"
                "**`llm_input` / `llm_output`**\n"
                "- 普通字段：`llm_input` 是渲染后的 prompt，`llm_output` 是 LLM 原始响应，"
                "`extracted_value` / `reason` 是 JSON 解析后的结果\n"
                "- VL 字段：`llm_input` 是追加固定 reason-first 约束后的 `vl_extract_prompt`，`llm_output` = `extracted_value`"
                "（VL 直出 JSON，不再二次抽取）\n\n"
                "text / table 字段的 prompt 末尾会追加 JSON 输出说明，要求模型额外返回 `pages`"
                "（模型自报的参考页码整数数组），解析后落库到 `source_refs._model_pages`（去重升序；"
                "模型未返回则为空、不挂键）。\n\n"
                "返回 `data=ExtractionTestResponse{search_results, llm_input, llm_output, extracted_value, reason}`。\n\n"
                "**状态码**：200 / 400（既未传 `field_id` 也未传 `config`）/ 404（字段或文件内容不存在）/ 500（提取异常）。"
            ),
        }
    },
    "/extraction/test/stream": {
        "post": {
            "summary": "字段提取流式调试（SSE）",
            "description": (
                "通过 SSE 分步推送检索结果 → prompt → LLM/VL 响应 → 最终结果。入参与 `/extraction/test` 相同"
                "（`field_id` 或 `config` 二选一）。\n\n"
                + MODEL_CONFIG_ENDPOINT_NOTE + " 通过 JSON 请求体顶层字段 `model_config` 传入。\n\n"
                "事件类型清单见 `docs/api/sse.md`。VL 字段的进度事件"
                "（`pdf_loaded` / `progressive_batch` / `locate_locate` / `locate_extract`）**仅** SSE 推送，"
                "不走异步 `callback_url`。\n\n"
                "**状态码**：200（SSE 流）/ 400 / 404。"
            ),
        }
    },

    # ─── analysis ──────────────────────────────────────────
    "/analysis/rules": {
        "get": {
            "summary": "列出分析规则",
            "description": (
                "按 `priority` 升序返回规则。`type_id` 为空时返回全量；非空时按精确匹配过滤。\n\n"
                "返回 `data=[AnalysisRuleResponse]`（即 `AnalysisRuleCreate` 各字段 + `created_at` / `updated_at`）。"
            ),
        },
        "post": {
            "summary": "新增/更新分析规则（upsert）",
            "description": (
                "按 `rule_id` **全局唯一** upsert。`rule_id` 已被其它 `type_id` 占用时返回 **409**。\n\n"
                "**校验（Pydantic 层，违反返回 422）**\n"
                "- `expression` 必须包含至少一个 `<field_result>字段ID</field_result>` 占位符\n"
                "- `web_search.enabled=true` 时：仅 `judge` / `custom` 类型可启用、`web_search.query` 不能为空、"
                "`expression` 必须包含 `<web_search_result/>` 占位符\n"
                "- `custom` 类型 `is_formatted=1` 时：`output_schema` 不能为空且结构须合法"
                "（每个节点含非空 `key`，`object` / `array` 须有非空 `children`）\n\n"
                "`system_prompt` 对 `judge` / `custom` 生效；`calc` 类型直接用 `numexpr` 计算，结果按 "
                "`analysis.calc_precision`（默认 2 位）保留小数。`custom` 类型走 LLM 自由生成，要求先输出 reason 再输出 value，返回 "
                "`{reason, value}`（`is_formatted=1` 时 `value` 为按 `output_schema` 组织的结构化 JSON 字符串）。"
                "返回 `data={rule_id}`。"
            ),
        }
    },
    "/analysis/rules/{rule_id}": {
        "delete": {
            "summary": "删除分析规则",
            "description": (
                "**硬删除**（直接 `DELETE` 整行及关联版本快照，不走 `enabled=0` 软删除），仅删除规则配置本身——"
                "该规则历史已写入的 `analysis_result` 行**不会级联清理**。\n\n"
                "规则不存在 → **404**。成功返回 `message=\"规则配置已删除\"`，`data=null`。"
            ),
        }
    },
    "/analysis/rules/{rule_id}/versions": {
        "get": {
            "summary": "查询分析规则全部版本",
            "description": (
                "按版本号降序返回指定分析规则的全部已保存版本快照（含 `version`、`name`、完整 `config` 及时间戳），不分页。\n\n"
                "旧主记录尚无版本表行时自动以主记录合成当前版本；规则不存在返回 **404**。"
            ),
        },
    },
    "/analysis/rules/{rule_id}/versions/{version}": {
        "get": {
            "summary": "查询分析规则指定版本详情",
            "description": (
                "读取指定分析规则某个版本号对应的完整配置快照与版本名称。\n\n"
                "规则或对应版本不存在返回 **404**；无副作用。"
            ),
        },
        "delete": {
            "summary": "删除分析规则历史版本",
            "description": (
                "删除分析规则的单个历史版本快照，不级联删除已写入的 `analysis_result`。\n\n"
                "**保护红线**：不允许删除当前最新版本（`latest_version`）或固定默认版本（`default_version`），触犯返回 **409**；"
                "规则或版本不存在返回 **404**。"
            ),
        },
    },
    "/analysis/rules/{rule_id}/default-version": {
        "put": {
            "summary": "设置分析规则固定默认版本",
            "description": (
                "设置规则在未显式指定 `rule_versions` 时默认执行的版本号；请求体传 `{\"version\": null}` 可取消固定，"
                "恢复为自动跟随 `latest_version`。\n\n"
                "规则或目标版本不存在返回 **404**；返回 `data={rule_id, default_version}`。"
            ),
        },
    },
    "/analysis/rules/{rule_id}/versions/{version}/name": {
        "patch": {
            "summary": "修改分析规则版本名称",
            "description": (
                "仅修改指定分析规则版本的显示名称（最长 200 字符，自动去除首尾空白），不改动该版本配置内容。\n\n"
                "规则或版本不存在返回 **404**；返回 `data={rule_id, version, name}`。"
            ),
        },
    },
    "/analysis/rules/{rule_id}/check": {
        "get": {
            "summary": "检查规则 ID 是否存在",
            "description": (
                "只读探测 `rule_id` 是否已被占用（前端保存前查重用）。\n\n"
                "**全局**查存在性（不按 `type_id` 过滤），因此 `exists=true` 也可能是该 ID 被**其它类型**占用"
                "——与 upsert 的跨类型 409 冲突一致。无论是否存在都返回 **200** + `data={exists: bool}`（不会 404）。"
            ),
        }
    },
    "/analysis/test": {
        "post": {
            "summary": "逻辑分析调试（同步）",
            "description": (
                "两种模式（二选一）：传 `rule_id` 加载已保存规则，或传 `config` 用临时配置。\n\n"
                + MODEL_CONFIG_ENDPOINT_NOTE + " 通过 JSON 请求体顶层字段 `model_config` 传入。\n\n"
                "依赖字段值来自该 `file_id` 已有的 `extraction_result`；`depend_fields` 中缺失提取结果的字段取空串。\n\n"
                "**返回字段**（`data=AnalysisTestResponse`）：\n"
                "- `input_values`：依赖字段（`depend_fields`）的提取值字典；缺失字段值为空串\n"
                "- `expression_resolved`：`<field_result>...</field_result>` 占位符替换后的表达式\n"
                "- `result_value`：最终结果\n"
                "  - `judge`：调用 LLM 判断（受 `system_prompt` 控制），通常返回 `true` / `false`\n"
                "  - `calc`：`numexpr` 计算，按 `analysis.calc_precision`（默认 2 位）保留小数\n"
                "  - `custom`：调用 LLM 自由生成，返回 `value`（`is_formatted=1` 时为按 `output_schema` 组织的结构化 JSON 字符串）\n"
                "- `reason`：LLM 给出的判断理由（calc 类型为计算说明）\n\n"
                "**状态码**：200 / 400（既未传 `rule_id` 也未传 `config`）/ 404（规则不存在）/ 500（分析异常）。"
            ),
        }
    },
    "/analysis/test/stream": {
        "post": {
            "summary": "逻辑分析流式调试（SSE）",
            "description": (
                "SSE 分步推送：`input_values` → `resolved_expression` → "
                "（judge / custom：[启用网络搜索时 `web_search`] → `prompt` → `llm_response`）→ `result` → `done`。"
                "calc 类型无 `prompt` / `llm_response` 步骤。入参与 `/analysis/test` 相同。\n\n"
                + MODEL_CONFIG_ENDPOINT_NOTE + " 通过 JSON 请求体顶层字段 `model_config` 传入。\n\n"
                "`web_search` 事件 data 即溯源结构 `{query, results: [{name, url, siteName, "
                "datePublished, summary}], error?}`（搜索失败不中断流，error 字段说明原因）。\n\n"
                "**状态码**：200（SSE 流）/ 400 / 404。"
            ),
        }
    },

    # ─── search ────────────────────────────────────────────
    "/search": {
        "post": {
            "summary": "向量相似度检索",
            "description": (
                "将 `query` 通过 embedding 接口向量化后在 Milvus 中检索，返回分块及 COSINE 相似度 `score`"
                "（越大越相似，取值约 [-1, 1]）。\n\n"
                "**请求字段**\n"
                "- `query`：必填，检索文本（空串直接返回空列表）\n"
                "- `file_id`：可选，限定检索范围；省略则跨全部已向量化的文件\n"
                "- `top_k`：可选，默认 `10`\n"
                "- `score_threshold`：可选，相似度下限，低于该值的结果被过滤；省略不过滤\n\n"
                "返回 `data=[SearchResultItem{chunk_id, file_id, chunk_index, chunk_content, "
                "score, page_num}]`。"
            ),
        }
    },
    "/runtime/concurrency": {
        "get": {
            "summary": "并发运行时快照",
            "description": (
                "返回**当前 worker 进程内**各并发池的实时水位，供监控面板与容量排查使用。"
                "多 worker 部署时每个进程独立计数，不聚合。\n\n"
                "池分四组：模型通道（`global_llm` / `global_embedding` / `global_vl`）、"
                "业务阶段（`global_table_validation` / `global_extraction` / `global_analysis`）、"
                "独立接口（`independent_analysis`）、"
                "管线调度（`global_pipeline`，同时处理的文件数闸门）。\n\n"
                "单文件限流（`task_table_validation` / `task_extraction` / `task_file_analysis`）"
                "**仍然生效但不在本接口返回**：其每文件上限与对应全局池同量级时会常年显示饱和、"
                "与全局池真实水位相反；被它们吸收的排队改由各池的 `total_wait_p95_ms` 体现。\n\n"
                "每个池给出两个等待口径：`gate_wait_p95_ms` 只算在**这一道闸**上排队的时间，"
                "`total_wait_p95_ms` 从工作项启动算起、含上游闸门（含未展示的单文件限流）的全部排队。"
                "两者差得越大说明背压越靠上游。分位数不可加，故 total 由每个工作项各自实测后单独取分位。\n\n"
                "`status` 取值：`idle`（无占用）/ `normal` / `pressure`（占用 >=75% 或排队 >=2）/ "
                "`saturated`（占满且有排队）/ `offline`（未接入或快照缺失）。`limit` 来自 "
                "`configs/config.yaml` 的 `concurrency` 节。\n\n"
                "返回 `data={updated_at, scope, summary, pools, events, history}`；`events` 为最近 20 条"
                "获取/等待/释放事件（倒序，已滤掉未展示的单文件池）。\n\n"
                "`history` 是进程内按 1 秒采样、保留 30 分钟的压力序列（纯内存，重启清零）："
                "无论 `window` 取 `60s` / `5m` / `30m`，都降采样成固定 60 个桶（桶内取峰值），"
                "空桶为 `null`。"
            ),
        }
    },
    "/settings/login": {
        "post": {
            "summary": "设置页登录",
            "description": (
                "兼容登录路径，推荐使用 `/auth/login`。校验管理员账号和密码，成功后写入 `xijuan_session` Cookie"
                "（HttpOnly、SameSite=strict、`path=/`，有效期 `settings.session_minutes` 分钟）。\n\n"
                "**错误码**：401（密码错误）/ 429（登录尝试过于频繁，按客户端 IP 限流）。"
            ),
        }
    },
    "/settings/session": {
        "get": {
            "summary": "设置会话状态",
            "description": (
                "查询当前 `settings_session` Cookie 是否仍有效。**不需要**已登录即可调用，"
                "未登录或已过期返回 `{authenticated: false}` 而非 401。"
            ),
        }
    },
    "/settings/config": {
        "get": {
            "summary": "读取运行时配置",
            "description": (
                "返回可在设置页编辑的配置分组及当前值。**密钥类字段不返回明文**，"
                "统一呈现为 `{configured: true|false}`。\n\n"
                "`version` 是配置文档的 HMAC-SHA256 指纹，作为 `PATCH /settings/config` 的"
                "乐观锁凭据（`base_version`）。`readonly` 列出不可编辑字段。\n\n"
                "**错误码**：401（会话过期）/ 500（配置文件读取失败）。"
            ),
        },
        "patch": {
            "summary": "更新运行时配置",
            "description": (
                "按分组增量更新配置并**立即生效**（并发限额会同步 replace 到 limiter 注册表），"
                "同时写回 `configs/config.yaml`。\n\n"
                "`base_version` 必须等于最近一次 `GET /settings/config` 返回的 `version`，"
                "否则判定为并发修改冲突（409）。`changes` 为 `{分组: {字段: 值}}`；"
                "`secrets` 为 `{路径: {action, value}}`，`action` 取 `keep`（保持原值）/ "
                "`replace`（写入 `value`）/ `clear`（清空）。\n\n"
                "**错误码**：401（会话过期）/ 409（`base_version` 过期）/ "
                "422（分组或字段不允许修改、值校验失败）/ 500（写入失败）。"
            ),
        },
    },
    "/settings/logout": {
        "post": {
            "summary": "退出设置页",
            "description": "吊销当前会话令牌并清除 `xijuan_session` Cookie；会话已失效时返回 401。",
        }
    },
    "/settings/models/list": {
        "post": {
            "summary": "获取模型服务可用模型列表",
            "description": (
                "根据设置页草稿或已保存配置向指定模型分组的上游服务发送 `GET {base_url}/models`，"
                "返回去重排序后的模型 ID 列表供下拉选择，不修改落盘配置。\n\n"
                "支持 8 个分组：`embedding`、`extraction`、`table_name_validation`、`analysis`、"
                "`agent`、`agent_helper`、`rerank`、`vl_model`；`table_name_validation` 与 `agent_helper` "
                "留空时支持继承父组草稿或已保存配置。\n\n"
                "**安全保护**：当草稿更改了 `base_url` 的源（协议/主机/端口）且 `api_key.action=keep` 时，"
                "返回 HTTP 400，避免已保存密钥泄漏到新主机。\n\n"
                "**错误码**：400（参数缺失或跨源防泄密拒绝）/ 401（未鉴权）/ 422（分组或草稿格式无效）。"
            ),
        }
    },
    "/settings/models/test": {
        "post": {
            "summary": "测试模型服务连接与协议探活",
            "description": (
                "根据设置页草稿或已保存配置，按分组协议发送最小探活请求验证模型可用性，不修改落盘配置：\n"
                "- 文本对话类（`extraction`/`table_name_validation`/`analysis`/`agent`/`agent_helper`）：最小 `/chat/completions`，可透传 `extra_params`。\n"
                "- 视觉类（`vl_model`）：附带 16×16 内嵌 PNG `image_url` 的多模态 `/chat/completions`。\n"
                "- 向量类（`embedding`）：最小 `/embeddings`，并校验返回维度与 `embedding_dim` 是否一致。\n"
                "- 重排类（`rerank`）：最小 `/rerank`。\n\n"
                "**安全保护**：跨源更改 `base_url` 且 `api_key.action=keep` 时返回 HTTP 400。\n\n"
                "**错误码**：400（参数缺失或跨源防泄密拒绝）/ 401（未鉴权）/ 422（分组或参数无效）。"
            ),
        }
    },
    "/log/files": {
        "get": {
            "summary": "应用日志文件列表",
            "description": (
                "列出 `logs/` 下可查看的 `app_*.log` 文件，按修改时间倒序（最新在前）。\n\n"
                "返回 `data={current, items:[{name, size, modified_at}]}`；`current` 为最新文件名"
                "（无日志时为 `null`）。"
            ),
        }
    },
    "/log/recent": {
        "get": {
            "summary": "读取最近日志",
            "description": (
                "读取指定日志文件末尾若干行。`file` 省略时取最新 `app_*.log`；`lines` 默认 200"
                "（`0..1000`）；`level` 按等级精确过滤（`TRACE`/`DEBUG`/`INFO`/`SUCCESS`/"
                "`WARNING`/`ERROR`/`CRITICAL`，省略不过滤）。\n\n"
                "**错误码**：400（文件名不合法 / 等级不合法）/ 404（日志文件不存在）。\n\n"
                "返回 `data={file, lines:[{file, level, line, timestamp, type_id, file_id, "
                "message, offset}]}`（无日志文件时 `file=null`、`lines=[]`）。"
            ),
        }
    },
    "/log/stream": {
        "get": {
            "summary": "实时日志流（SSE）",
            "description": (
                "SSE 实时推送日志。先回放末尾 `tail` 行（默认 200，`0..1000`），再持续跟随追加内容；"
                "未指定 `file` 时自动跟随最新 `app_*.log`（轮转时切换）。`level` 同 `/log/recent`。\n\n"
                "**SSE 事件**：`ready`（连接建立）/ `line`（单行日志，data 同 `/log/recent` 的行结构）/ "
                "`rotated`（已切到新文件）/ `heartbeat`（心跳）。\n\n"
                "**错误码**：400（文件名 / 等级不合法）/ 404（指定的日志文件不存在）。"
            ),
        }
    },
    "/file/processing": {
        "get": {
            "summary": "处理中文件队列",
            "description": (
                "返回所有处于「处理中」（非 complete、非 `*_failed`）的文件，是前端处理队列的唯一数据源。"
                "LEFT JOIN `doc_type` 带出 `type_name` / `project_id`。\n\n"
                "返回 `data=[ProcessingItem{file_id, file_name, progress, type_id, type_name, "
                "project_id, create_time}]`。"
            ),
        }
    },
    "/file/stats": {
        "get": {
            "summary": "全局处理统计",
            "description": (
                "统计页（前端点击左上角标题进入）的唯一数据源，一次返回 6 组聚合结果。\n\n"
                "**口径：全局**——不接受 `type_id` / `project_id` 过滤，统计库中全部文件；"
                "与顶部项目 / 文档类型选择器无关。\n\n"
                "**返回结构**\n"
                "- `overview`：总数 / 已完成 / 失败 / 处理中 / 总体积 / 成功率 / 平均全流程耗时\n"
                "- `status_distribution`：按 `progress` 分组（数量降序）\n"
                "- `by_project`：按项目分组（数量降序），未归类的类型合并到 `__ungrouped__`\n"
                "- `by_type`：按文档类型分组（数量降序）\n"
                "- `trend`：近 `days` 天按 `create_time` 落日的每日上传 / 完成 / 失败数，"
                "**只含有数据的日期**（消费方需自行补零）\n"
                "- `stage_durations`：六阶段耗时，恒按管线顺序返回 6 项\n\n"
                "**两个易误读的口径**\n"
                "1. `overview.avg_total_seconds` 是 `start_parsing_time → end_analyzing_time` 的墙钟时长，"
                "**包含阶段之间的排队等待**，因此通常远大于 `stage_durations` 各阶段均值之和。\n"
                "2. `stage_durations[].samples` 只计该阶段起止时间**双端非空**的文件；"
                "重试会把目标阶段及下游时间戳重置为 NULL，这些文件在重跑完成前不计入。\n\n"
                "**性能**：固定 4 条聚合查询（状态分布、类型×项目、按天趋势、阶段耗时），无 N+1。"
            ),
        }
    },
    "/file/{file_id}/recompute_page_mapping": {
        "post": {
            "summary": "重算页码映射",
            "description": (
                "用已落库的 markdown + middle_json 重新构建 `page_mapping` 并写回 `file_content`，"
                "供存量文件免重传刷新逐页锚点 / bbox。文件内容不存在时返回 404。"
            ),
        }
    },
    "/analysis/run": {
        "post": {
            "summary": "独立逻辑分析执行",
            "description": (
                "按 `type_id` 加载启用规则批量执行逻辑判断 / 计算。支持 `sync` / `async` / `stream`，"
                "可批量 `items`。\n\n"
                + MODEL_CONFIG_ENDPOINT_NOTE + " 通过 JSON 请求体顶层字段 `model_config` 传入，同一批次所有 items 共用。\n\n"
                "**先理解两层数组：** 请求 `items[]` 是待分析的业务对象列表；响应 `data.items[]` "
                "与请求逐项对应，表示每个业务对象的执行汇总；每个响应 item 内的 `results[]` 才是该"
                "业务对象逐条执行规则的结果。即 `请求 items[0] -> 响应 data.items[0] -> "
                "data.items[0].results[]`。即使只提交 1 个业务对象或只执行 1 条规则，对应字段仍保持"
                "数组；没有规则实际执行时 `results` 为 `[]`。\n\n"
                "- 取值来源由请求级 `source` 决定：`values`（默认）用请求里的 `field_values`"
                "（不读文件提取结果、不写 `analysis_result`）；`file` 改读各 item `file_id` 已落库的 "
                "`extraction_result`，此时 `field_values` 不得传（422）、`type_id` 可省"
                "（取 `files.type_id`，传了且不一致该 item 报错）\n"
                "- `persist=true`（仅 `source=file` 可用）把结果 upsert 进 `analysis_result`，"
                "**不改 `files.progress`**；文件不存在 / 无提取结果等查库才知道的问题记在 item 级 "
                "`error` 字段，不影响同批其它 item\n"
                "- 规则范围由 item 级 `rule_ids` 决定：不传 / `null` = 该类型全部启用规则，且只执行 "
                "`field_values` 覆盖了 `depend_fields` 的那些（其余静默跳过）；`[]` = 不执行任何规则；"
                "显式点名 = 只跑指定规则，**不做**覆盖过滤，缺依赖字段的规则产出 `success=false` "
                "结果（`reason` 列出缺失字段）并计入 `total` / `failed`，不会从 `results` 里消失\n"
                "- 显式点名时无视 `enabled` 开关；该 `type_id` 下不存在的 rule_id 不报错，收进 "
                "`AnalysisRunItemResult.unknown_rule_ids` 回传\n"
                "- items 与规则双层并发（闸门在规则层，配置项 `concurrency.independent_analysis`）；"
                "`results` 按 `priority, rule_id` 配置序回填、`rule_done` 按完成序推送；"
                "`source=file` 的读库集中在并发前、"
                "`persist` 写库在并发后（`AsyncSession` 非并发安全）\n"
                "- `sync` 的最终结果在 HTTP 响应 `data`；`async` 可通过 "
                "`GET /analysis/tasks/{task_id}` 的 `data.result` 查询，提供回调时也在 `task_done.data`；"
                "`stream` 的最终结果在 SSE `task_done` 事件的 `data`。三者最终结果均为"
                " `AnalysisRunResponse{total_items, items:[AnalysisRunItemResult]}`\n"
                "- `async` 模式仅在提供 `callback_url` 时用 `task_id` 推送 `rule_done` / `task_done` / `task_failed`"
            ),
        }
    },
    "/analysis/tasks/{task_id}": {
        "get": {
            "summary": "查询独立分析异步任务",
            "description": (
                "使用 POST /analysis/run 的 async 响应 task_id 查询任务。"
                "状态为 queued / analyzing / complete / analysis_failed；"
                "完成时 result 为完整批次结果，失败时 error 为错误说明。不存在返回 HTTP 404。"
                "所有 async 任务均保存查询结果，与 callback_url 和 persist 无关；"
                "persist 仍只控制文件级 analysis_result 写入。"
                "重启后已完成结果保留，中断任务标记为失败（当前单 worker 模式）。"
                "sync/stream 及功能上线前的 task_id 无查询记录。任务记录暂不自动过期。"
            ),
        },
    },
    "/invocations": {
        "get": {
            "summary": "分页查询业务调用日志",
            "description": (
                "按 `created_at DESC, log_id DESC` 分页查询正式业务调用记录（`file_parse` / `file_retry` / `analysis_run` 等）。\n\n"
                "列表仅返回摘要字段（含 `token_usage` 统计与耗时 `duration_ms`），不读取 `request_input` 和结果大 JSON；"
                "支持按 `kind`、`status`、`type_id` 精确过滤及 `q` 模糊匹配文件名 / `file_id` / `task_id` / `log_id`。"
            ),
        },
    },
    "/invocations/{log_id}": {
        "get": {
            "summary": "查询业务调用日志详情",
            "description": (
                "返回单条业务调用的完整详情，包含摘要字段、`request_input`、`parameters`、`stage_times` 和完整 `result` 快照。\n\n"
                "当 `status` 为 `queued` / `running` 且关联了 `file_id` 时，实时从 `files` 表补齐当前 `progress` 与各阶段时间戳；"
                "日志不存在返回 **404**。"
            ),
        },
    },
    "/invocations/{log_id}/result.json": {
        "get": {
            "summary": "下载业务调用结果快照 JSON",
            "description": (
                "以附件形式（`Content-Disposition: attachment; filename=\"invocation-<log_id>.json\"`）返回裸 JSON 结果快照，"
                "仅包含 `extraction` 与 `analysis` 业务结果，不混入原始输入和解析中间产物。\n\n"
                "日志不存在返回 **404**；调用尚未产生可下载结果时返回 **409**。"
            ),
        },
    },
    "/agent/files": {
        "get": {
            "summary": "搜索可引用的已处理文件",
            "description": (
                "只返回 `progress=complete` 的文件，供智能体工作台搜索并多选引用（裸 JSON，不包 ResponseWrapper）。"
                "`q` 同时模糊匹配文件名和 file_id；结果按创建时间倒序分页（page_size 1–50）。"
            ),
        },
    },
    "/agent/conversations": {
        "get": {
            "summary": "分页查询智能体会话",
            "description": (
                "按最近更新时间倒序（updated_at/created_at/conversation_id DESC）返回会话 ID、标题和创建/更新时间，不读取事件正文。"
                "响应为裸 JSON 对象，支持 page/page_size（1–100）分页；会话自最后活动起保留 30 天。"
            ),
        },
    },
    "/agent/conversations/{conversation_id}": {
        "get": {
            "summary": "查询智能体会话详情",
            "description": (
                "返回标题、手动编辑状态、聚合引用文件及按 event_id 升序排列的完整事件历史（裸 JSON）。"
                "历史包含可见流事件、suggested_questions、终态及服务端续聊所需的内部 model_state（含 messages 与 enabled_skills）；"
                "页图不内嵌 Base64，仅返回会话鉴权附件 URL。会话不存在时返回 HTTP 404。"
            ),
        },
        "patch": {
            "summary": "更新智能体会话",
            "description": (
                "仅更新手动标题（1–200 字符，禁止额外字段），响应为裸 JSON。"
                "提交后置 title_edited=true，后续自动标题任务不会覆盖该值；会话不存在返回 HTTP 404。"
            ),
        },
    },
    "/agent/stream": {
        "post": {
            "summary": "流式运行析卷智能体",
            "description": (
                "为当前消息加载 1–20 个已处理完成的文件，使用配置中的 Agent 模型自主迭代调用检索工具，"
                "并通过 SSE（data JSON 的 type 字段区分）推送 token、thinking、工具调用、工具结果、PDF 页图和上下文状态。"
                "省略 conversation_id 会先创建并持久化新会话，首事件返回会话 ID 与标题（第 1/3/5 问后异步 AI 总结标题）。"
                "请求体接收 file_ids、question、可选 conversation_id 和可选 reasoning_effort（none/low/medium/high，仅覆盖主模型、不传则跟随系统设置）；完整事件与模型续聊状态由服务端持久化并恢复。"
                "上下文采用分级压缩（已消费 PDF 页图即时卸载、旧工具结果按滞回水位折叠为可回查坐标信封、"
                "read_table 自动紧凑化 HTML 表格、超阈值由 agent_helper 辅助模型在后台锚定增量合并 4 分区证据台账，并结合真实 prompt_tokens 动态输出 calibration_ratio 校准系数）。"
                "终态 done/error 附带 turn_id、整轮累计 token_usage 与 duration_ms。"
                "模型未配置返回 HTTP 503；文件不存在返回 404；引用文件尚未处理完成或同一会话已有运行轮次返回 HTTP 409。"
                "事件先持久化再推送 SSE；客户端中止连接时保存安全续聊快照及 cancelled 终态；持久化失败返回 persistence_error。"
            ),
        },
    },
    "/agent/skills": {
        "get": {
            "summary": "列出可用智能体 Skills",
            "description": (
                "动态返回当前可用的标准 Skill（如 document-research、workflow-config-advisor）名称与描述数组（裸 JSON），不返回 Skill 正文。"
                "web_search、pdf_reader、calculator 为共享工具，无需激活 Skill 即可调用。"
            ),
        },
    },
    "/agent/conversations/{conversation_id}/attachments/{attachment_id}": {
        "get": {
            "summary": "读取智能体页图附件",
            "description": (
                "返回指定会话拥有的 PDF 页图原始二进制内容（image/jpeg、image/png 或 image/webp），"
                "带 Cache-Control: private, max-age=3600 与 X-Content-Type-Options: nosniff；"
                "附件不属于该会话或不存在时返回 HTTP 404。"
            ),
        },
    },
    "/agent/conversations/{conversation_id}/suggestions": {
        "post": {
            "summary": "生成智能体推荐追问",
            "description": (
                "基于指定已完成轮次（turn_id，默认最新 done 轮次）的问答内容、引用文档与已启用技能，"
                "生成至多 3 条中文推荐追问并持久化为 suggested_questions 事件（裸 JSON）；"
                "同一轮次重复调用直接返回已保存缓存；目标轮次未完成或生成失败时返回空数组，会话不存在返回 HTTP 404。"
            ),
        },
    },
}


# ─── 参数级文档 ──────────────────────────────────────────────
# GLOBAL_PARAM_DOCS 按参数名兜底；PARAM_OVERRIDES 按 (path, method) 精确覆盖。
# 值可为 str（仅 description）或 dict（description / enum / example）。

GLOBAL_PARAM_DOCS: Dict[str, Any] = {
    "file_id": "目标文件 ID（`POST /file/parse` 返回的 32 位 SHA256 摘要）。",
    "field_id": "字段配置 ID（全局唯一，匹配 `^[a-zA-Z0-9_]+$`，最长 100）。",
    "rule_id": "分析规则 ID（全局唯一，匹配 `^[a-zA-Z0-9_]+$`，最长 100）。",
    "version": "配置版本号（正整数，如 `1`、`2`）。",
    "type_id": "文档类型 ID（匹配 `^[a-zA-Z0-9_-]+$`，最长 64）。",
    "param_key": "文档类型入参键名（匹配 `^[a-zA-Z0-9_]+$`，用于 `<param>param_key</param>` 占位符）。",
    "log_id": "业务调用日志 ID（32 位标识）。",
    "project_id": "项目 ID（匹配 `^[a-zA-Z0-9_-]+$`，最长 64）。",
    "page": "页码，从 1 开始。",
    "page_size": "每页条数。",
    "callback_url": "可选回调地址；管线每阶段开始 / `field_done` / `rule_done` / `stage_done` 都会向此 URL POST（超时默认 2.5s，由 `callback.timeout` 配置，失败仅 warning）。仅 `async` / `sync` 模式生效，`stream` 模式忽略。",
    "callback_mode": {
        "description": (
            "回调粒度：`full`（默认）保留逐条 `field_done`/`rule_done`；"
            "`simple` 跳过逐条事件，抽取/分析阶段只发一次 `stage_done`。"
            "`stream` 模式忽略。"
        ),
        "enum": ["full", "simple"],
        "example": "full",
    },
}

PARAM_OVERRIDES: Dict[tuple, Dict[str, Any]] = {
    ("/doctype/list", "get"): {
        "q": "模糊搜索关键词，对 `type_id` / `type_name` 做 `LIKE %q%`；省略不过滤。",
        "scope": {
            "description": "范围过滤：`all` 全部 / `template` 模板（含默认类型）/ `copy` 副本（既非模板也非默认）。",
            "enum": ["all", "template", "copy"],
        },
        "project_id": "项目过滤：具体 `project_id` 只返该项目成员；`__ungrouped__` 只返未分组（含默认类型）；省略不过滤。",
        "page": "页码（从 1 开始）。**与 `page_size` 同时传入才启用分页**，返回 `{items, total}`；否则返回数组。",
        "page_size": "每页条数（1–500）。**与 `page` 同时传入才启用分页**。",
        "sort": {
            "description": "排序字段：`created_at`（降序，默认）或 `type_name`（升序）。默认类型恒置顶，不受影响。",
            "enum": ["created_at", "type_name"],
        },
    },
    ("/file/list", "get"): {
        "status": "按 `progress` 精确过滤：`parsing` / `tableing` / `chunking` / `embedding` / `extracting` / `analyzing` / `complete` 及对应 `*_failed`；空串不过滤。",
        "type_id": "按文档类型精确过滤；空串返回全部类型。",
        "page": "页码，从 1 开始（默认 1）。",
        "page_size": "每页条数（默认 20）。",
    },
    ("/file/stats", "get"): {
        "days": "「历史处理趋势」的天数窗口（默认 30）。**只影响 trend**，概览 / 状态分布 / "
                "项目占比 / 类型排行 / 阶段耗时恒为全量口径。越界值被夹到 `[1, 365]`，"
                "实际生效值在响应的 `trend_days` 里回传。",
    },
    ("/extraction/fields", "get"): {
        "type_id": "按文档类型精确过滤字段配置；空串返回全部。",
    },
    ("/analysis/rules", "get"): {
        "type_id": "按文档类型精确过滤规则；空串返回全部。",
    },
    ("/file/parse", "post"): {
        "mode": {
            "description": "处理模式：`async`（默认，后台任务立即返回）/ `sync`（阻塞至完成）/ `stream`（SSE 流）。其它值按 `sync` 处理。",
            "enum": ["async", "sync", "stream"],
        },
        "type_id": "归属文档类型，默认 `default`；决定使用哪套字段/规则配置。**必须已存在于 `doc_type`**，否则返回 HTTP 400。",
    },
    ("/file/{file_id}/retry/{stage}", "post"): {
        "stage": {
            "description": "重试起点阶段：`tableing` / `chunking` / `embedding` / `extracting` / `analyzing`（兼容旧别名 `table_name_validating` → `tableing`）。该阶段及下游数据会被清理后重跑。",
            "enum": ["tableing", "chunking", "embedding", "extracting", "analyzing"],
        },
        "mode": {
            "description": "处理模式：`async`（默认）/ `sync` / `stream`。",
            "enum": ["async", "sync", "stream"],
        },
    },
    ("/file/{file_id}/retry/extracting", "post"): {
        "mode": {"description": "处理模式：`async`（默认）/ `sync` / `stream`。", "enum": ["async", "sync", "stream"]},
    },
    ("/file/{file_id}/retry/analyzing", "post"): {
        "mode": {"description": "处理模式：`async`（默认）/ `sync` / `stream`。", "enum": ["async", "sync", "stream"]},
    },
    ("/doctype/{type_id}", "delete"): {
        "force": "为 `true` 时级联删除该类型下所有文件、配置、Milvus 向量与 PDF；为 `false`（默认）且有关联数据则返回 409。",
    },
    ("/doctype/{type_id}/params/{param_key}", "delete"): {
        "force": "是否强制删除仍被引用的入参。默认 `false`（被字段或规则引用时返回 409）；`true` 强制删除。",
    },
    ("/invocations", "get"): {
        "kind": "调用类型精确过滤（如 `file_parse`、`file_retry`、`analysis_run`）；留空不过滤。",
        "status": "调用状态精确过滤（如 `queued`、`running`、`complete`、`failed`）；留空不过滤。",
        "q": "模糊搜索关键词（转义 `%/_`），同时匹配 `file_name`、`file_id`、`task_id` 与 `log_id`；留空不过滤。",
        "type_id": "按文档类型 ID 精确过滤；留空不过滤。",
    },
}


# ─── Schema（组件模型）级文档 ────────────────────────────────
# 每个 schema：description（整体说明）、properties（逐字段说明）、examples（请求示例数组）。
# 注：响应模型（如 FileListResponse / DocTypeResponse）因统一包在 ResponseWrapper.data(Any) 中，
# 不会出现在组件 schema 里——其形态写在对应 operation 的 description。

_SEARCH_CONFIG_DOC = (
    "检索配置（自由 JSON，键随 `search_type` 不同）：\n"
    "`context` / `rule` 先补齐窗口边界内的 HTML 表格，再合并同一关键词的重叠或相接窗口；"
    "`max_results` 按每个关键词合并后的片段计数，`max_total_results` 控制总条数（缺省等于 `max_results × 关键词数`，0=不设额外总量上限）。"
    "合并后长度可超过单次窗口长度，注入模型时仍逐页标注，不同关键词分别保留占位符标签。\n"
    "关键词直接按 Python 正则解释；`ignore_whitespace=true` 时忽略行内空格、制表符和全角空格，保留换行并映射回原文坐标（默认 false）。\n"
    "- `context`：`keywords`[必] / `ignore_whitespace`(false) / `context_before`(200) / `context_after`(200) / `max_results`(5) / `sort_order`(asc)\n"
    "- `section`：`section_pattern` / `ignore_whitespace`(false) / `section_match_type`|`match_type`(contains) / `threshold`(0.8) / `max_results`(3) / `sort_order`(asc)"
    "；`section_match_type=llm` 时另可配 `section_match_prompt`（自定义匹配提示词，空=用系统默认，须含 `{section_list}`）\n"
    "- `rule`：`keywords`[必] / `ignore_whitespace`(false) / `stop_words`(默认中文标点集) / `direction`(forward) / `min_length`(2) / `max_length`(200) / `max_results`(5) / `sort_order`(asc)\n"
    "- `chunk_db`：`keywords`[必] / `ignore_whitespace`(false) / `keyword_filter` / `max_results`|`top_k`(10) / `sort_order`(asc)\n"
    "- `bm25`：`query_text`（单串或数组，数组=多路检索，每路一个独立占位符标签） / `top_k`(10) / `k1`(1.5) / `b`(0.75)\n"
    "- `vector_db`：`query_text`（单串或数组，数组=多路检索，每路一个独立占位符标签）"
    " / `top_k`（可选，不配则走阈值+相对分差）/ `score_threshold` / `score_ratio`(0.85)\n"
    "- `page`：`page_range`（如 `\"1-3\"` / `\"all\"` / `\"2\"`）/ `max_length`(30000，末尾截断)"
    "；进阶字段另可配 `page_source_field`（来源普通字段 ID，取其模型自报页码派生区间并覆盖 `page_range`）"
    "/ `max_pages`（派生区间最大跨度）"
)

_VL_CONFIG_DOC = (
    "VL 配置（自由 JSON，键随 `vl_method` 不同）：\n"
    "- **三种方法共用**：`page_range`(默认 `\"all\"`，如 `\"1-3,5\"`) / `max_pages`(候选页上限，"
    "超出取前 N 页；缺省不限) / `max_pixels`\n"
    "- **进阶字段共用**：`page_source_field`(来源普通字段 ID，取其模型自报页码派生**离散**目标页，"
    "覆盖手填 `page_range`；来源字段无页码则该字段失败)\n"
    "- `vl_model`：指定页一次性塞 VL\n"
    "- `vl_progressive`：`field_hints`(\"\") / `batch_size`(2) / 可选 `batch_prompt_template`"
    "（占位符 `{history}` `{field_hints}` `{page_label}` `{total_pages}` `{scan_scope}`）\n"
    "- `vl_locate`：`field_hints`(\"\") / `grid_pages`(6) / `grid_cols`(3) / `max_concurrent`(20) / "
    "`key_pages_limit`(6，定位**后**看几页高清，区别于定位**前**的 `max_pages`) / "
    "`fallback_pages`(3，定位全空时取候选页前 N 个) / "
    "可选 `locate_prompt_template`（占位符 `{field_hints}` `{page_labels}` `{position_map}` "
    "`{grid_rows}` `{grid_cols}`）"
)

SCHEMA_DOCS: Dict[str, Dict[str, Any]] = {
    # ── 通用包装 ──
    "ResponseWrapper": {
        "description": "统一响应包装。业务负载在 `data` 中，其具体形态见各接口描述。",
        "properties": {
            "code": "业务状态码，成功 200；业务校验失败（如文件超限）也可能在 200 响应里返回非 200 的 `code`。",
            "message": "人类可读的结果说明。",
            "data": "业务负载，类型随接口而定（对象 / 数组 / null）。",
        },
    },
    # ── 枚举 ──
    "SourceTypeEnum": {
        "description": "字段提取来源：`table`（按表名匹配后 LLM 抽取）/ `text`（文本检索后 LLM 抽取）/ `vl`（视觉模型端到端抽取，绕过 Markdown）。",
    },
    "TableMatchTypeEnum": {
        "description": "表名匹配方式：`exact` 精确 / `fuzzy` 模糊（相似度）/ `contains` 包含 / `llm` 由 LLM 判定。",
    },
    "SearchTypeEnum": {
        "description": "文本检索方式：`context` 关键词上下文 / `section` 章节匹配 / `rule` 关键词+停止词边界 / `chunk_db` MySQL 分块检索 / `bm25` BM25 词项相关度 / `vector_db` Milvus 语义检索 / `page` 按页码区间切片 / `hybrid` 多通道组合。",
    },
    "VLMethodEnum": {
        "description": "VL 抽取方法：`vl_model` 指定页一次出 JSON / `vl_progressive` 分批扫描+伪历史累积 / `vl_locate` 缩略图网格定位+关键页高清提取。",
    },
    "RuleTypeEnum": {
        "description": "规则类型：`judge`（LLM 真假判断，用 `system_prompt` 调控，先输出 reason 再输出 result）/ `calc`（numexpr 数学计算）/ `custom`（LLM 自由生成，先输出 reason 再输出 value，返回 `{reason, value}`；`is_formatted=1` 时 `value` 为按 `output_schema` 组织的结构化 JSON）。",
    },
    # ── 文档类型 ──
    "DocTypeCreate": {
        "description": "创建/更新文档类型的请求体（按 `type_id` upsert）。",
        "properties": {
            "type_id": "类型 ID，匹配 `^[a-zA-Z0-9_-]+$`（最长 64）；作为 upsert 主键。",
            "type_name": "类型显示名（最长 200）。",
            "description": "类型描述（可空）。",
            "enabled": "是否启用，1 启用 / 0 停用。",
            "project_id": "归属项目 ID；**仅新建时生效**（更新已存在类型时忽略，项目归属由 `batch_assign_project` 管理）。`null`=未分组。",
        },
        "examples": [{"type_id": "financial_report", "type_name": "财务报告", "description": "上市公司年度财报", "enabled": 1}],
    },
    "DocTypeBatchDeleteRequest": {
        "description": "批量删除类型的请求体；逐条记录结果，不因单条失败中断。",
        "properties": {
            "type_ids": "要删除的类型 ID 列表（默认类型 / 不存在 / 有数据未 force 的会被跳过）。",
            "force": "是否级联删除类型下的文件与配置；默认 `false`。",
        },
        "examples": [{"type_ids": ["tmp_a", "tmp_b"], "force": False}],
    },
    "ProjectCreate": {
        "description": "创建/改名项目的请求体（按 `project_id` upsert）。项目对「模板 + 其血缘下游」分类。",
        "properties": {
            "project_id": "项目 ID，匹配 `^[a-zA-Z0-9_-]+$`（最长 64）；作为 upsert 主键。",
            "project_name": "项目显示名（最长 200）。",
            "description": "项目描述（可空）。",
        },
        "examples": [{"project_id": "annual_reports", "project_name": "年报项目", "description": "各类年度报告"}],
    },
    "BatchAssignProjectRequest": {
        "description": "批量把类型归入项目；归类会级联到每个类型的血缘下游，默认类型跳过。",
        "properties": {
            "type_ids": "要归类的类型 ID 列表（各自的血缘后代会一并带入同一项目）。",
            "project_id": "目标项目 ID；`null` 表示移出（变未分组）。",
        },
        "examples": [{"type_ids": ["annual_2023"], "project_id": "annual_reports"}],
    },
    "CopyConfigsRequest": {
        "description": "从源类型复制字段/规则到目标类型（独立副本）。",
        "properties": {
            "source_type_id": "源类型 ID（必填，须 ≠ 目标 `type_id`）。",
            "field_ids": "要复制的字段 ID 列表；不传或 `null` 表示全部字段，空数组 `[]` 表示不复制字段。",
            "rule_ids": "要复制的规则 ID 列表；不传或 `null` 表示全部规则，空数组 `[]` 表示不复制规则。",
            "on_conflict": "目标类型已有同源 ID 副本时的策略：`rename`（默认，生成下一个 `_000N` 副本 ID）或 `skip`（跳过）。字段名/规则名保持不变。",
        },
        "examples": [{"source_type_id": "financial_report", "field_ids": None, "rule_ids": None, "on_conflict": "rename"}],
    },
    "ExportFieldItem": {
        "description": "导出格式的字段项（不含 `type_id` / 时间戳；`field_id` 保留但导入时会重新生成）。",
        "properties": {
            "field_id": "源端字段 ID（导入时不复用，会生成新 ID）。",
            "field_name": "字段显示名（导入时的同名判定依据）。",
            "source_type": "来源类型：`table` / `text` / `vl`。",
            "enabled": "是否启用（1/0）。",
            "priority": "执行优先级，数字越小越先（升序）。",
            "table_name_pattern": "[table] 表名匹配模式。",
            "table_match_type": "[table] 匹配方式：`exact` / `fuzzy` / `contains` / `llm`。",
            "table_match_keywords": "[table] 匹配关键词列表。",
            "table_match_max_results": "[table] 最多命中表数。",
            "table_system_prompt": "[table] LLM system prompt。",
            "table_match_prompt": "[table] LLM 匹配自定义提示词（可空）。",
            "table_extract_prompt": "[table] 抽取 prompt，须含 `<search_result>标签</search_result>` 占位符。",
            "search_type": "[text] 检索方式：`context` / `section` / `rule` / `chunk_db` / `bm25` / `vector_db` / `page` / `hybrid`。",
            "search_config": _SEARCH_CONFIG_DOC,
            "text_system_prompt": "[text] LLM system prompt。",
            "text_extract_prompt": "[text] 抽取 prompt，须含 `<search_result>标签</search_result>` 占位符。",
            "vl_method": "[vl] 方法：`vl_model` / `vl_progressive` / `vl_locate`。",
            "vl_config": _VL_CONFIG_DOC,
            "vl_system_prompt": "[vl] LLM system prompt。",
            "vl_extract_prompt": "[vl] 抽取 prompt，须含 `reason` 与 `value` 关键字；实际发送时固定要求先 reason 后 value。",
        },
    },
    "ExportRuleItem": {
        "description": "导出格式的规则项；依赖用 `depend_field_names`（字段名列表）表达，便于跨环境恢复。",
        "properties": {
            "rule_id": "源端规则 ID（导入时不复用，会生成新 ID）。",
            "rule_name": "规则显示名（导入时的同名判定依据）。",
            "rule_type": "规则类型：`judge` / `calc` / `custom`。",
            "expression": "表达式，含 `<field_result>字段ID</field_result>` 占位符。",
            "system_prompt": "[judge/custom] LLM system prompt。",
            "web_search": "[judge/custom] 网络搜索配置（`{enabled, query, count, freshness}`），导出/导入原样携带（占位符不重映射）。",
            "is_formatted": "[custom] 是否格式化输出（1=按 `output_schema` 返回结构化 JSON）。",
            "output_schema": "[custom] 格式化输出的字段树（`is_formatted=1` 时必填）。",
            "depend_field_names": "依赖字段的**名称**列表（导入时按名重映射到目标类型的 `field_id`）。",
            "enabled": "是否启用（1/0）。",
            "priority": "执行优先级（升序）。",
        },
    },
    "ExportPayload": {
        "description": "导出/导入的整体载荷。`GET /doctype/{type_id}/export` 产出，`POST /doctype/import` 消费。",
        "properties": {
            "type_id": "源类型 ID（导入时若未指定 `target_type_id` 则用它）。",
            "type_name": "源类型名（自动创建目标类型时作为名称）。",
            "description": "源类型描述。",
            "version": "载荷版本号，当前为 1。",
            "fields": "字段项列表（`ExportFieldItem`）。",
            "rules": "规则项列表（`ExportRuleItem`）。",
        },
    },
    "ImportConfigsRequest": {
        "description": "从 JSON 载荷导入字段+规则到目标类型。",
        "properties": {
            "payload": "导出载荷（`ExportPayload`）。",
            "target_type_id": "目标类型 ID；为空时用 `payload.type_id`。",
            "create_type_if_missing": "目标类型不存在时是否自动创建（默认 `true`）；为 `false` 且不存在则 404。",
            "on_conflict": "同名策略：`rename`（默认）或 `skip`。",
        },
    },
    # ── 文件 ──
    "BatchDeleteRequest": {
        "description": "批量删除文件的请求体。",
        "properties": {"file_ids": "要删除的文件 ID 列表（不存在的会进入响应 `failed_ids`）。"},
        "examples": [{"file_ids": ["a1b2c3...", "d4e5f6..."]}],
    },
    # ── 字段提取配置 ──
    "ExtractionFieldCreate": {
        "description": (
            "字段提取配置（按 `field_id` 全局唯一 upsert）。`source_type` 决定哪一组字段生效："
            "`table` 用 `table_*`，`text` 用 `search_type` / `search_config` / `text_*`，`vl` 用 `vl_*`。"
        ),
        "properties": {
            "field_id": "字段 ID，匹配 `^[a-zA-Z0-9_]+$`（最长 100），**全局唯一**。",
            "type_id": "归属文档类型，默认 `default`。",
            "field_name": "字段显示名（最长 200）。",
            "source_type": "来源类型：`table` / `text` / `vl`（决定下面哪组字段生效）。",
            "enabled": "是否启用（1/0）。",
            "priority": "执行优先级，数字越小越先（升序）。",
            "use_llm": "是否走 LLM 二次抽取（1/0，默认 1）。置 0 时跳过占位符校验与 LLM 调用，直接返回检索原文；**仅 text / table 生效**，vl 恒需模型。",
            "is_advanced": (
                "是否进阶字段（1/0，默认 0）。置 1 时该字段在**全部普通字段抽完后**执行，"
                "配置内可用 `<field_result>字段ID</field_result>` 引用普通字段的提取值；"
                "**只能引用同类型的普通字段**，否则 400。"
            ),
            "depend_fields": (
                "进阶字段引用的普通字段 ID 列表。**由服务端扫描配置算出并覆盖**，请求传入无效；"
                "`GET /extraction/fields` 回传。"
            ),
            "table_name_pattern": "[table] 表名匹配模式（配合 `table_match_type`）。",
            "table_match_type": "[table] 匹配方式：`exact` / `fuzzy` / `contains` / `llm`。",
            "table_match_keywords": "[table] 匹配关键词列表。",
            "table_match_max_results": "[table] 最多命中表数。",
            "table_system_prompt": "[table] LLM system prompt（可空）。",
            "table_match_prompt": "[table] table_match_type=llm 时的自定义匹配提示词；空=用系统默认。须含 {table_list} 占位符，输出格式段由系统固定追加。",
            "table_extract_prompt": "[table] 抽取 prompt；`source_type=table` 时须含至少一个 `<search_result>标签</search_result>`。",
            "search_type": "[text] 检索方式：`context` / `section` / `rule` / `chunk_db` / `bm25` / `vector_db` / `page` / `hybrid`。",
            "search_config": "[text] " + _SEARCH_CONFIG_DOC,
            "text_system_prompt": "[text] LLM system prompt（可空）。",
            "text_extract_prompt": "[text] 抽取 prompt；`source_type=text` 时须含至少一个 `<search_result>标签</search_result>`。",
            "vl_method": "[vl] 方法：`vl_model` / `vl_progressive` / `vl_locate`；`source_type=vl` 时必填。",
            "vl_config": "[vl] " + _VL_CONFIG_DOC,
            "vl_system_prompt": "[vl] LLM system prompt（可空）。",
            "vl_extract_prompt": "[vl] 抽取 prompt；`source_type=vl` 时必填，且须含 `reason` 与 `value` 关键字（大小写不敏感；实际发送时固定要求先 reason 后 value）。",
        },
        "examples": [
            {
                "field_id": "company_name",
                "type_id": "financial_report",
                "field_name": "公司名称",
                "source_type": "text",
                "enabled": 1,
                "priority": 0,
                "search_type": "context",
                "search_config": {"keywords": ["公司名称", "企业名称"], "context_before": 50, "context_after": 200, "max_results": 3},
                "text_extract_prompt": "从以下内容提取公司名称：\n<search_result>命中片段</search_result>\n请先输出 reason，再输出 value；以 JSON 输出 {\"reason\": \"依据\", \"value\": \"结果\"}。",
            },
            {
                "field_id": "total_assets",
                "type_id": "financial_report",
                "field_name": "资产总计",
                "source_type": "table",
                "enabled": 1,
                "priority": 1,
                "table_name_pattern": "资产负债表",
                "table_match_type": "contains",
                "table_extract_prompt": "从下表提取资产总计：\n<search_result>表格</search_result>\n请先输出 reason，再输出 value；输出 {\"reason\": \"依据\", \"value\": \"结果\"}。",
            },
            {
                "field_id": "seal_present",
                "type_id": "contract",
                "field_name": "是否盖章",
                "source_type": "vl",
                "enabled": 1,
                "priority": 0,
                "vl_method": "vl_locate",
                "vl_config": {"field_hints": "公章/合同章", "grid_pages": 6, "grid_cols": 3, "max_concurrent": 20},
                "vl_extract_prompt": "判断文档是否盖章，请先输出 reason，再输出 value；输出 JSON {\"reason\": \"判断依据\", \"value\": \"结果\"}。",
            },
        ],
    },
    "ExtractionTestRequest": {
        "description": "字段提取调试请求：`field_id`（用已存配置）或 `config`（临时完整配置）二选一，均需 `file_id`；可选 `model_config` 按字段覆盖本次调试所用模型，完整字段表见请求级模型配置说明。",
        "properties": {
            "model_config": MODEL_CONFIG_DESCRIPTION,
            "file_id": "目标文件 ID（须已完成 parsing，文本类需 `file_content`，VL 类需 `uploads/{file_id}.pdf`）。",
            "field_id": "已保存字段配置 ID；与 `config` 二选一。",
            "config": "临时字段配置 dict（结构同 `ExtractionFieldCreate`）；与 `field_id` 二选一。",
        },
        "examples": [{"file_id": "a1b2c3...", "field_id": "company_name"}],
    },
    # ── 逻辑分析配置 ──
    "AnalysisRuleCreate": {
        "description": "逻辑分析规则配置（按 `rule_id` 全局唯一 upsert）。",
        "properties": {
            "rule_id": "规则 ID，匹配 `^[a-zA-Z0-9_]+$`（最长 100），**全局唯一**。",
            "type_id": "归属文档类型，默认 `default`。",
            "rule_name": "规则显示名（最长 200）。",
            "rule_type": "规则类型：`judge`（LLM 判断，先输出 reason 再输出 result）/ `calc`（numexpr 计算）/ `custom`（LLM 自由生成，先输出 reason 再输出 value，返回 `{reason, value}`）。",
            "expression": "表达式 / 提示词，须含至少一个 `<field_result>字段ID</field_result>` 占位符（渲染时替换为字段提取值）。",
            "system_prompt": "[judge/custom] 调控 LLM 的 system prompt；`calc` 类型忽略。",
            "depend_fields": "依赖的字段 ID 列表（用于取值并填充占位符）。",
            "web_search": (
                "[judge/custom] 网络搜索配置（自由 JSON）：`{enabled: bool, query: str, count?: int, freshness?: str}`。"
                "启用时判断前先调博查搜索，`query` 支持 `<field_result>字段ID</field_result>` 占位符，"
                "搜索结果文本替换 `expression` 中的 `<web_search_result/>` 占位符（启用时必须存在）。"
                "搜索失败不致命（占位符替换为失败提示继续判断）。"
            ),
            "is_formatted": (
                "[custom] 格式化输出开关（0/1，默认 0）。0=模型返回纯文本 `value`；"
                "1=按 `output_schema` 返回结构化 JSON 字符串。仅 `custom` 生效。"
            ),
            "output_schema": (
                "[custom] 格式化输出的字段树（`is_formatted=1` 时必填）。节点结构 "
                "`{key, type, example?, desc?, children?}`，`type` ∈ `string`/`number`/`boolean`/`object`/`array`，"
                "`object`/`array` 须含非空 `children`；渲染为结构说明 + 示例 JSON 注入提示词。"
            ),
            "enabled": "是否启用（1/0）。",
            "priority": "执行优先级（升序）。",
        },
        "examples": [
            {
                "rule_id": "assets_positive",
                "type_id": "financial_report",
                "rule_name": "资产为正",
                "rule_type": "calc",
                "expression": "<field_result>total_assets</field_result> > 0",
                "depend_fields": ["total_assets"],
                "enabled": 1,
                "priority": 0,
            },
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
                    {
                        "key": "主要股东",
                        "type": "array",
                        "children": [
                            {"key": "名称", "type": "string", "example": "张三"},
                            {"key": "持股比例", "type": "string", "example": "51%"},
                        ],
                    },
                ],
                "enabled": 1,
                "priority": 0,
            }
        ],
    },
    "AnalysisTestRequest": {
        "description": "逻辑分析调试请求：`rule_id`（用已存规则）或 `config`（临时配置）二选一，均需 `file_id`；可选 `model_config` 按字段覆盖本次调试所用模型，完整字段表见请求级模型配置说明。",
        "properties": {
            "model_config": MODEL_CONFIG_DESCRIPTION,
            "file_id": "目标文件 ID（其 `extraction_result` 提供依赖字段值）。",
            "rule_id": "已保存规则 ID；与 `config` 二选一。",
            "config": "临时规则配置 dict（`rule_type` / `expression` / `system_prompt` / `depend_fields`；custom 另含 `is_formatted` / `output_schema`）；与 `rule_id` 二选一。",
        },
        "examples": [{"file_id": "a1b2c3...", "rule_id": "assets_positive"}],
    },
    # ── 向量检索 ──
    "SearchRequest": {
        "description": "向量相似度检索请求。",
        "properties": {
            "query": "检索文本（必填，空串返回空列表）。",
            "file_id": "限定检索的文件；省略则跨全部已向量化文件。",
            "top_k": "返回条数，默认 10。",
            "score_threshold": "相似度下限，低于则过滤；省略不过滤。",
        },
        "examples": [{"query": "公司注册资本是多少", "file_id": None, "top_k": 5, "score_threshold": None}],
    },
    # ── 响应模型（由 _inject_responses 注入 components 后，此处补字段说明）──
    "FileListItem": {
        "description": "文件列表项。",
        "properties": {
            "file_id": "文件唯一 ID", "file_name": "原始文件名", "file_size": "文件字节数",
            "progress": "处理进度（见 progress 状态机）", "type_id": "归属文档类型",
            "error": "最近失败的错误信息（可空）", "create_time": "创建时间",
        },
    },
    "FileListResponse": {
        "description": "分页文件列表。",
        "properties": {
            "items": "当前页文件列表", "total": "总条数", "page": "当前页码（从 1 起）",
            "page_size": "每页条数", "total_pages": "总页数",
        },
    },
    "FileStatusResponse": {
        "description": "文件处理进度。",
        "properties": {
            "file_id": "文件唯一 ID", "file_name": "原始文件名", "file_size": "文件字节数",
            "progress": "处理进度（见 progress 状态机）", "type_id": "归属文档类型",
            "error": "最近失败的错误信息（可空）", "create_time": "创建时间", "updated_at": "最近更新时间",
        },
    },
    "FileDetailResponse": {
        "description": "文件完整详情（含六阶段起止时间戳，可算每阶段耗时）。",
        "properties": {
            "file_id": "文件唯一 ID", "file_name": "原始文件名", "file_size": "文件字节数",
            "progress": "处理进度", "type_id": "归属文档类型", "error": "错误信息（可空）",
            "create_time": "创建时间", "updated_at": "最近更新时间",
            "start_parsing_time": "解析开始", "end_parsing_time": "解析结束",
            "start_tableing_time": "表名校验开始", "end_tableing_time": "表名校验结束",
            "start_chunking_time": "分块开始", "end_chunking_time": "分块结束",
            "start_embedding_time": "向量化开始", "end_embedding_time": "向量化结束",
            "start_extracting_time": "抽取开始", "end_extracting_time": "抽取结束",
            "start_analyzing_time": "分析开始", "end_analyzing_time": "分析结束",
        },
    },
    "ProcessingItem": {
        "description": "处理中队列项。",
        "properties": {
            "file_id": "文件唯一 ID", "file_name": "原始文件名", "progress": "处理进度",
            "type_id": "归属文档类型", "type_name": "类型名（JOIN doc_type，可空）",
            "project_id": "所属项目 ID（可空）", "create_time": "创建时间",
        },
    },
    "StatsOverview": {
        "description": "统计概览 KPI（全局口径）。",
        "properties": {
            "total_files": "文件总数", "completed": "已完成数（progress=complete）",
            "failed": "失败数（progress 为任一 `*_failed`）", "processing": "处理中数",
            "total_size": "所有文件字节数之和", "success_rate": "成功率百分比（completed/total×100，保留 2 位）",
            "avg_total_seconds": "平均全流程耗时（秒）：`start_parsing_time` → `end_analyzing_time`，"
                                 "**含阶段间排队等待**，故通常大于各阶段耗时之和；无样本时为 null",
            "type_count": "出现在统计里的文档类型数", "project_count": "出现在统计里的项目数（含「未分组」）",
        },
    },
    "StatsCountItem": {
        "description": "分组计数项（状态分布 / 项目占比 / 类型排行共用）。",
        "properties": {
            "key": "分组键：状态分布为 `progress`，项目为 `project_id`（未分组为 `__ungrouped__`），类型为 `type_id`",
            "label": "可读名：项目/类型取库中名称；状态分布无可读名，回落为 `key` 原值（中文由前端映射）",
            "count": "该组文件数", "size": "该组文件字节数之和",
        },
    },
    "StatsTrendItem": {
        "description": "按天聚合的处理趋势（按 `files.create_time` 落日）。仅返回有数据的日期，空白日期需消费方自行补零。",
        "properties": {
            "date": "日期，`YYYY-MM-DD`", "count": "当日上传文件数",
            "completed": "当日上传中已完成数", "failed": "当日上传中失败数",
        },
    },
    "StatsStageItem": {
        "description": "单阶段耗时统计（秒）。仅统计该阶段 `start_*_time` / `end_*_time` **双端非空**的文件，"
                       "因此 `samples` 通常小于文件总数（未跑到该阶段、重试后被重置为 NULL、"
                       "或只有 end 没有 start 的历史遗留行都不计入）。",
        "properties": {
            "stage": "阶段名：`parsing`/`tableing`/`chunking`/`embedding`/`extracting`/`analyzing`",
            "samples": "参与统计的文件数", "avg_seconds": "平均耗时（秒）",
            "min_seconds": "最短耗时（秒）", "max_seconds": "最长耗时（秒）",
            "total_seconds": "累计耗时（秒）",
        },
    },
    "FileStatsResponse": {
        "description": "全局处理统计聚合结果。",
        "properties": {
            "overview": "概览 KPI", "status_distribution": "按 progress 的分布（按数量降序）",
            "by_project": "按项目的分布（按数量降序，未分组归入 `__ungrouped__`）",
            "by_type": "按文档类型的分布（按数量降序）",
            "trend": "近 `trend_days` 天的按天趋势（升序，仅含有数据的日期）",
            "stage_durations": "六阶段耗时，按管线执行顺序固定返回 6 项",
            "trend_days": "实际生效的趋势天数（入参 `days` 夹到 [1,365] 后的值）",
        },
    },
    "FileTableItem": {
        "description": "文件表格项。",
        "properties": {
            "file_id": "文件唯一 ID", "table_index": "表序号（从 0）", "total_table": "表总数",
            "table_name": "表名（tableing 阶段 LLM 识别，截断 30 字）", "table_content": "表格 HTML 内容",
            "page_num": "所在页（可能为范围如 3-4，可空）",
        },
    },
    "FileChunkItem": {
        "description": "文件分块项。",
        "properties": {
            "file_id": "文件唯一 ID", "chunk_id": "分块 ID", "chunk_index": "分块序号",
            "total_chunks": "分块总数", "chunk_content": "分块正文", "page_num": "所在页（可空）",
        },
    },
    "FileContextMatchItem": {
        "description": "上下文命中项。",
        "properties": {
            "match_index": "命中序号", "keyword": "命中的关键词/片段", "position": "命中位置偏移",
            "match_start_pos": "命中起始偏移", "match_end_pos": "命中结束偏移",
            "context_start_pos": "上下文窗口起始", "context_end_pos": "上下文窗口结束",
            "context": "上下文文本", "page_num": "命中所在页", "bboxes": "块级 PDF 框（高亮定位）",
        },
    },
    "FileContextChunkItem": {
        "description": "上下文查询返回的分块项。",
        "properties": {
            "file_id": "文件唯一 ID", "chunk_id": "分块 ID", "chunk_index": "分块序号",
            "total_chunks": "分块总数", "chunk_content": "分块正文", "start_pos": "起始偏移",
            "end_pos": "结束偏移", "page_num": "所在页", "hit": "该分块是否命中", "hit_count": "命中次数",
        },
    },
    "FileContextQueryResponse": {
        "description": "文件片段上下文查询结果。",
        "properties": {
            "file_id": "文件唯一 ID", "query": "查询词", "query_type": "查询类型（keyword/text_fragment）",
            "matched": "是否有命中", "match_count": "命中数", "matches": "命中列表",
            "chunks": "全部分块（include_all_chunks=true 时含命中标记）",
        },
    },
    "ExtractionResultItem": {
        "description": "字段提取结果行。",
        "properties": {
            "file_id": "文件唯一 ID", "field_id": "字段 ID", "field_name": "字段名（配置删除则 null）",
            "extracted_value": "抽取值", "reason": "抽取理由（可空）",
            "pages": "模型自报参考页（1-indexed int 数组）；VL / use_llm=0 / 模型未返回时为 []",
            "source_pages": "可用页码：pages 优先、程序命中页兜底。键恒存在，无命中时为 []。区间已展开，不含 \"12-15\" 形式",
            "source_refs": "溯源（结构见 source-refs 指南）",
        },
    },
    "AnalysisResultItem": {
        "description": "逻辑分析结果行。",
        "properties": {
            "file_id": "文件唯一 ID", "rule_id": "规则 ID", "rule_name": "规则名（配置删除则 null）",
            "rule_type": "规则类型：`judge` / `calc` / `custom`（配置删除则 null）",
            "result_value": "分析结果", "input_values": "依赖字段取值", "reason": "判断/计算理由（可空）",
            "source_refs": "溯源（judge 启用网络搜索时含 _web_search）",
        },
    },
    "SearchResultItem": {
        "description": "向量检索命中项。",
        "properties": {
            "chunk_id": "分块 ID", "file_id": "文件唯一 ID", "chunk_index": "分块序号",
            "chunk_content": "分块正文", "score": "COSINE 相似度（越大越相似）", "page_num": "所在页（可空）",
        },
    },
    "BatchDeleteResponse": {
        "description": "批量删除文件结果。",
        "properties": {"deleted_count": "成功删除数", "failed_ids": "删除失败/不存在的 file_id 列表"},
    },
    "CopyConfigsResponse": {
        "description": "跨类型复制配置结果。",
        "properties": {
            "copied_fields": "复制字段数", "skipped_fields": "跳过字段数", "copied_rules": "复制规则数",
            "skipped_rules": "跳过规则数", "missing_dependencies": "丢失的依赖（格式 规则名::源field_id）",
        },
    },
    "ImportConfigsResponse": {
        "description": "导入配置结果。",
        "properties": {
            "target_type_id": "目标类型 ID", "created_type": "是否自动创建了类型",
            "copied_fields": "导入字段数", "skipped_fields": "跳过字段数", "copied_rules": "导入规则数",
            "skipped_rules": "跳过规则数", "missing_dependencies": "丢失的依赖",
        },
    },
    "ProjectResponse": {
        "description": "项目项。",
        "properties": {
            "project_id": "项目 ID", "project_name": "项目名", "description": "项目描述（可空）",
            "type_count": "该项目下类型数", "created_at": "创建时间", "updated_at": "更新时间",
        },
    },
    "DocTypeResponse": {
        "description": "文档类型项。",
        "properties": {
            "type_id": "类型 ID", "type_name": "类型名", "description": "描述（可空）",
            "max_parse_pages": "最大解析页数（可空）", "enable_embedding": "是否启用向量化",
            "is_default": "是否默认类型", "enabled": "是否启用", "is_template": "是否模板",
            "parent_type_id": "复制来源类型 ID（血缘，可空）", "project_id": "所属项目 ID（可空）",
            "project_name": "所属项目名（可空）", "created_at": "创建时间", "updated_at": "更新时间",
        },
    },
    "AnalysisRunRuleResult": {
        "description": (
            "某一个业务输入 item 执行某一条分析规则所得的结果。它是 "
            "`AnalysisRunItemResult.results[]` 的元素，不代表一个新的业务输入。"
        ),
        "properties": {
            "rule_id": "本条结果对应的规则 ID。",
            "rule_name": "本条结果对应的规则名称。",
            "rule_type": "规则类型：`judge` / `calc` / `custom`。",
            "result": "规则执行结果；失败时通常为空字符串，结合 `success` 和 `reason` 判断。",
            "reason": "规则给出的理由，或执行失败原因。",
            "input_values": "本条规则实际使用的依赖字段值，形如 `{field_id: value}`。",
            "source_refs": "依赖字段溯源；`source=values` 通常为 null，`source=file` 可包含提取溯源。",
            "success": "本条规则是否执行成功；不是规则业务结论本身。",
            "index": "本条规则在当前 item 的执行序号，从 1 开始。",
            "total": "当前 item 实际执行的规则总数，与外层 item 的 `total` 相同。",
        },
    },
    "AnalysisRunRequest": {
        "description": (
            "独立逻辑分析请求。`items[]` 是批量业务输入：一个元素代表一组需要独立分析的字段值"
            "或一个文件，不代表规则。响应会为每个请求 item 返回一个同位置的 item 结果。可选 `model_config`"
            "对同一批次所有 items 生效，按字段覆盖六个模型分组，未传字段沿用设置。"
        ),
        "properties": {
            "model_config": MODEL_CONFIG_DESCRIPTION + " 同一批次所有 items 共用本配置。",
            "mode": "执行模式：`sync` 同步返回 / `async` 后台执行（可选回调） / `stream` SSE 流式",
            "source": (
                "字段值来源：`values`（默认）用请求里的 `field_values`；"
                "`file` 读各 item `file_id` 已落库的 `extraction_result`"
            ),
            "persist": (
                "是否把结果 upsert 进 `analysis_result`；仅 `source=file` 可用，"
                "**不改 `files.progress`**"
            ),
            "callback_url": "可选；仅在 `async` 模式提供时推送 `rule_done` / `task_done` / `task_failed`",
            "callback_mode": (
                "回调粒度：`full`（默认）推送每条 `rule_done`；"
                "`simple` 跳过 `rule_done`，只推任务开始与一次 `task_done`"
            ),
            "items": (
                "待分析的业务输入列表，至少 1 项。一个 item 代表一个业务对象；item 与其规则均并发执行，"
                "响应 `data.items[]` 按请求顺序逐项对应。即使只分析一个对象也必须传数组。"
            ),
        },
        "examples": [{
            "mode": "sync",
            "source": "values",
            "items": [
                {
                    "type_id": "financial_report",
                    "biz_id": "doc-001",
                    "field_values": {"net_profit": "5000000", "revenue": "150000000"},
                    "rule_ids": ["profit_positive", "profit_margin"],
                },
                {
                    "type_id": "financial_report",
                    "biz_id": "doc-002",
                    "field_values": {"net_profit": "-100000", "revenue": "8000000"},
                    "rule_ids": ["profit_positive", "profit_margin"],
                },
            ],
        }],
    },
    "AnalysisRunItem": {
        "description": (
            "独立分析的一组业务输入。一个 item 通常代表一份合同、一张订单、一份报表或一个文件；"
            "服务会在该 item 上执行零到多条规则，并把规则结果放进对应响应 item 的 `results[]`。"
        ),
        "properties": {
            "type_id": "文档类型 ID；`source=file` 时可省，取 `files.type_id`",
            "biz_id": "调用方业务 ID（原样回传）",
            "field_values": (
                "外部传入的 `{field_id: value}` 映射，替代文件提取结果；"
                "`source=values` 时必填，`source=file` 时禁传"
            ),
            "rule_ids": (
                "可选的规则白名单。不传 / `null` = 跑该类型全部启用规则（仅执行 `depend_fields` "
                "被 `field_values` 覆盖的，其余静默跳过）；`[]` = 不执行任何规则；显式点名 = 只跑指定"
                "规则且不做覆盖过滤，缺依赖字段的规则会产出 `success=false` 结果而非消失"
            ),
            "file_id": "`source=file` 时必传，取该文件已落库的 extraction_result 作字段值",
        },
    },
    "AnalysisRunItemResult": {
        "description": (
            "一个请求 item 的执行汇总。响应 `items[i]` 对应请求 `items[i]`；其中 `results[]` 是"
            "这个业务对象实际执行的逐规则结果。即使只有一条规则也仍是数组，没有规则执行时为 `[]`。"
        ),
        "properties": {
            "item_index": "对应请求 `items[]` 的零基下标；响应顺序与请求保持一致。",
            "biz_id": "对应请求 item 的业务 ID，原样回传，方便调用方关联结果。",
            "type_id": "该业务输入实际使用的文档类型 ID。",
            "total": "当前业务输入实际执行的规则总数，等于 `results` 数组长度。",
            "succeeded": "当前 `results[]` 中 `success=true` 的数量。",
            "failed": "当前 `results[]` 中 `success=false` 的数量；正常满足 `succeeded + failed = total`。",
            "results": (
                "当前业务输入的逐规则结果列表，每个元素对应一条实际执行的规则。"
                "它不是另一批 item；一条规则也仍用单元素数组表示。"
            ),
            "unknown_rule_ids": "请求点名了但该类型下不存在的 rule_id；不点名时恒为空。显式点名的禁用规则仍会执行，不属于 unknown。",
            "error": (
                "file 模式的 item 级错误（文件不存在 / type_id 不一致 / 无提取结果）；正常为 null"
            ),
        },
    },
    "AnalysisRunResponse": {
        "description": (
            "独立逻辑分析的批量最终结果。`items[]` 按顺序对应请求 `items[]`；每个 item 内的"
            " `results[]` 再列出该业务输入执行的规则结果。sync 直接返回此结构，async/stream 在"
            " `task_done.data` 中返回此结构。"
        ),
        "properties": {
            "total_items": "本批业务输入总数，等于请求 `items` 长度，也等于响应 `items` 长度。",
            "items": (
                "逐业务输入的执行汇总列表。响应 `items[i]` 对应请求 `items[i]`，"
                "不是逐规则列表；逐规则列表位于各元素的 `results[]`。"
            ),
        },
        "examples": [{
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
                            "rule_name": "是否盈利",
                            "rule_type": "judge",
                            "result": "true",
                            "reason": "净利润大于 0。",
                            "input_values": {"net_profit": "5000000"},
                            "source_refs": None,
                            "success": True,
                            "index": 1,
                            "total": 2,
                        },
                        {
                            "rule_id": "profit_margin",
                            "rule_name": "净利率",
                            "rule_type": "calc",
                            "result": "0.0333333333",
                            "reason": "计算成功",
                            "input_values": {"net_profit": "5000000", "revenue": "150000000"},
                            "source_refs": None,
                            "success": True,
                            "index": 2,
                            "total": 2,
                        },
                    ],
                    "unknown_rule_ids": [],
                    "error": None,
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
                            "rule_name": "是否盈利",
                            "rule_type": "judge",
                            "result": "false",
                            "reason": "净利润小于 0。",
                            "input_values": {"net_profit": "-100000"},
                            "source_refs": None,
                            "success": True,
                            "index": 1,
                            "total": 2,
                        },
                        {
                            "rule_id": "profit_margin",
                            "rule_name": "净利率",
                            "rule_type": "calc",
                            "result": "-0.0125",
                            "reason": "计算成功",
                            "input_values": {"net_profit": "-100000", "revenue": "8000000"},
                            "source_refs": None,
                            "success": True,
                            "index": 2,
                            "total": 2,
                        },
                    ],
                    "unknown_rule_ids": [],
                    "error": None,
                },
            ],
        }],
    },
    "ExtractionTestResponse": {
        "description": "字段提取调试结果。",
        "properties": {
            "search_results": "检索结果（形态随 source_type/search_type 不同）", "llm_input": "渲染后的 prompt",
            "llm_output": "LLM/VL 原始输出", "extracted_value": "解析后的值", "reason": "抽取理由",
            "pages": "模型自报参考页（1-indexed int 数组）；VL / use_llm=0 / 模型未返回时为 []",
            "source_pages": "可用页码：pages 优先、程序命中页兜底。键恒存在，无命中时为 []",
        },
    },
    "AnalysisTestResponse": {
        "description": "逻辑分析调试结果。",
        "properties": {
            "input_values": "依赖字段取值", "expression_resolved": "占位符替换后的表达式",
            "result_value": "结果", "reason": "理由",
        },
    },
    "ExtractionFieldResponse": {
        "description": "字段提取配置（含时间戳）；各字段含义同「新增/更新字段配置」请求体。",
        "properties": {"created_at": "创建时间", "updated_at": "更新时间"},
    },
    "AnalysisRuleResponse": {
        "description": "逻辑分析规则配置（含时间戳）；各字段含义同「新增/更新分析规则」请求体。",
        "properties": {"created_at": "创建时间", "updated_at": "更新时间"},
    },
}


# ─── 响应 schema 注入 ──────────────────────────────────────
# 每个 (path, method) 的响应 data 形态。值可为:
#   "ModelName"                 → 单个响应模型（model/schemas.py 中的类名）
#   ["ModelName"] / [ {..} ]    → 数组（元素为模型名或内联对象）
#   {"字段": "类型 — 说明", ...}  → 内联对象（ad-hoc dict 响应）
# 未列出的接口（data=null / SSE / 二进制响应）不注入。
RESPONSE_DATA: Dict[tuple, Any] = {
    # doctype
    ("/doctype/list", "get"): ["DocTypeResponse"],
    ("/doctype", "post"): {"type_id": "string — 新建/更新的类型 ID"},
    ("/doctype/{type_id}", "put"): {
        "old_type_id": "string — 原类型 ID", "type_id": "string — 新类型 ID",
        "renamed": "boolean — 是否发生改名", "updated_files": "integer — 改名级联的文件数",
        "updated_fields": "integer — 改名级联的字段数", "updated_rules": "integer — 改名级联的规则数",
        "updated_children": "integer — 改名级联的子类型数"},
    ("/doctype/{type_id}", "delete"): {
        "type_id": "string — 被删类型 ID", "deleted_files": "integer — 级联删除文件数",
        "deleted_fields": "integer — 级联删除字段数", "deleted_rules": "integer — 级联删除规则数"},
    ("/doctype/batch_delete", "post"): {"results": "array — 逐条删除结果", "deleted": "integer — 成功删除条数"},
    ("/doctype/{type_id}/copy_from", "post"): "CopyConfigsResponse",
    ("/doctype/{type_id}/export", "get"): "ExportPayload",
    ("/doctype/{type_id}/config_version", "get"): {
        "type_id": "string — 查询的文档类型 ID",
        "fields": "object — 提取字段版本 `{count, latest}`，latest 为 ISO 时间串或 null",
        "rules": "object — 分析规则版本 `{count, latest}`，latest 为 ISO 时间串或 null"},
    ("/doctype/import", "post"): "ImportConfigsResponse",
    ("/doctype/{type_id}/promote", "post"): {"type_id": "string — 类型 ID"},
    ("/doctype/{type_id}/demote", "post"): {"type_id": "string — 类型 ID"},
    ("/doctype/{type_id}/params", "get"): ["TypeParamItem"],
    ("/doctype/{type_id}/params", "post"): {
        "type_id": "string — 文档类型 ID", "param_key": "string — 新增或更新的入参键名"},
    ("/doctype/{type_id}/params/{param_key}", "delete"): {
        "type_id": "string — 文档类型 ID", "param_key": "string — 已删除的入参键名"},
    ("/doctype/projects", "get"): ["ProjectResponse"],
    ("/doctype/projects", "post"): {"project_id": "string — 项目 ID"},
    ("/doctype/projects/{project_id}", "delete"): {"project_id": "string — 被删项目 ID"},
    ("/doctype/batch_assign_project", "post"): {
        "requested": "integer — 入参类型数", "affected": "integer — 实际写入数（含级联）",
        "project_id": "string — 目标项目 ID（null=移出）"},
    # file
    ("/file/parse", "post"): {"file_id": "string — 新建文件 ID"},
    ("/file/list", "get"): "FileListResponse",
    ("/file/processing", "get"): ["ProcessingItem"],
    ("/file/stats", "get"): "FileStatsResponse",
    ("/file/context_query", "post"): "FileContextQueryResponse",
    ("/file/batch", "delete"): "BatchDeleteResponse",
    ("/file/{file_id}/status", "get"): "FileStatusResponse",
    ("/file/{file_id}/detail", "get"): "FileDetailResponse",
    ("/file/{file_id}/tables", "get"): ["FileTableItem"],
    ("/file/{file_id}/chunks", "get"): ["FileChunkItem"],
    ("/file/{file_id}/outline", "get"): [{
        "index": "integer — 序号", "number": "string — 章节号", "title": "string — 标题",
        "content": "string — 章节切片正文", "start_pos": "integer — 起始偏移", "end_pos": "integer — 结束偏移"}],
    ("/file/{file_id}/content", "get"): [{"page_num": "integer — 页码", "content": "string — 该页 markdown"}],
    ("/file/{file_id}/extraction", "get"): ["ExtractionResultItem"],
    ("/file/{file_id}/analysis", "get"): ["AnalysisResultItem"],
    # extraction
    ("/extraction/match-prompt-defaults", "get"): {
        "section": "string — 章节 LLM 匹配默认模板", "table": "string — 表格 LLM 匹配默认模板",
        "output_instruction": "string — 系统固定追加的输出格式段（只读）",
        "vl_batch": "string — vl_progressive 批次提示词默认模板",
        "vl_locate": "string — vl_locate 定位提示词默认模板"},
    ("/extraction/fields", "get"): ["ExtractionFieldResponse"],
    ("/extraction/fields", "post"): {"field_id": "string — 字段 ID"},
    ("/extraction/fields/{field_id}/check", "get"): {"exists": "boolean — 是否已存在"},
    ("/extraction/fields/{field_id}/versions", "get"): {
        "field_id": "string — 字段 ID", "latest_version": "integer — 最新版本号",
        "versions": "array — 按版本号降序排列的版本快照列表"},
    ("/extraction/fields/{field_id}/versions/{version}", "get"): {
        "field_id": "string — 字段 ID", "version": "integer — 版本号",
        "name": "string — 版本名称（可空）", "config": "object — 完整字段配置快照"},
    ("/extraction/fields/{field_id}/default-version", "put"): {
        "field_id": "string — 字段 ID", "default_version": "integer — 固定默认版本号（null 表示跟随最新版）"},
    ("/extraction/fields/{field_id}/versions/{version}/name", "patch"): {
        "field_id": "string — 字段 ID", "version": "integer — 版本号", "name": "string — 更新后的版本名称"},
    ("/extraction/test", "post"): "ExtractionTestResponse",
    # analysis
    ("/analysis/rules", "get"): ["AnalysisRuleResponse"],
    ("/analysis/rules", "post"): {"rule_id": "string — 规则 ID"},
    ("/analysis/rules/{rule_id}/check", "get"): {"exists": "boolean — 是否已存在"},
    ("/analysis/rules/{rule_id}/versions", "get"): {
        "rule_id": "string — 规则 ID", "latest_version": "integer — 最新版本号",
        "versions": "array — 按版本号降序排列的版本快照列表"},
    ("/analysis/rules/{rule_id}/versions/{version}", "get"): {
        "rule_id": "string — 规则 ID", "version": "integer — 版本号",
        "name": "string — 版本名称（可空）", "config": "object — 完整规则配置快照"},
    ("/analysis/rules/{rule_id}/default-version", "put"): {
        "rule_id": "string — 规则 ID", "default_version": "integer — 固定默认版本号（null 表示跟随最新版）"},
    ("/analysis/rules/{rule_id}/versions/{version}/name", "patch"): {
        "rule_id": "string — 规则 ID", "version": "integer — 版本号", "name": "string — 更新后的版本名称"},
    ("/analysis/test", "post"): "AnalysisTestResponse",
    ("/analysis/run", "post"): "AnalysisRunResponse",
    # invocations
    ("/invocations", "get"): {
        "items": "array — 调用日志摘要列表", "total": "integer — 总条数",
        "page": "integer — 当前页码", "page_size": "integer — 每页条数"},
    ("/invocations/{log_id}", "get"): {
        "log_id": "string — 调用日志 ID", "kind": "string — 调用类型", "status": "string — 调用状态",
        "request_input": "object — 请求输入快照", "parameters": "object — 参数快照",
        "stage_times": "object — 各阶段起止时间", "result": "object — 业务结果快照"},
    # search
    ("/search", "post"): ["SearchResultItem"],
    # log
    ("/log/files", "get"): {"current": "string — 最新日志文件名（可空）", "items": "array — 文件列表"},
    ("/log/recent", "get"): {"file": "string — 日志文件名（可空）", "lines": "array — 日志行"},
    # runtime
    ("/runtime/concurrency", "get"): {
        "updated_at": "string — 快照生成时间（ISO8601，带时区）",
        "scope": "string — 统计范围，恒为 single-process",
        "summary": "object — 全局池汇总 {active, capacity, queued, hot_pools, total_wait_p95_ms}",
        "pools": "array — 各并发池记录（模型通道 / 业务阶段 / 独立接口 / 管线闸门），单文件池不在其中",
        "events": "array — 最近 20 条并发事件（倒序）",
        "history": (
            "object — 压力历史 {window, window_seconds, bucket_seconds, interval_ms, "
            "retention_seconds, windows, points}；points 定长 60 桶，空桶为 null"
        ),
    },
    # settings
    ("/settings/login", "post"): {"authenticated": "boolean — 恒为 true（失败走错误码）"},
    ("/settings/session", "get"): {"authenticated": "boolean — 当前会话是否有效"},
    ("/settings/config", "get"): {
        "version": "string — 配置指纹，PATCH 时作为 base_version 回传",
        "config": "object — 可编辑分组及当前值（密钥呈现为 configured 布尔）",
        "readonly": "object — 各分组的只读字段清单",
    },
    ("/settings/config", "patch"): {
        "version": "string — 更新后的新配置指纹",
        "config": "object — 更新后的配置（密钥仍不返回明文）",
        "readonly": "object — 各分组的只读字段清单",
    },
    ("/settings/logout", "post"): {"authenticated": "boolean — 恒为 false"},
    ("/settings/models/list", "post"): {
        "ok": "boolean — 拉取是否成功",
        "models": "array — 可用模型 ID 字符串列表",
        "total": "integer — 模型总数",
        "status_code": "integer — 上游 HTTP 状态码（网络失败或超时时省略）",
        "latency_ms": "integer — 探测耗时（毫秒）",
        "message": "string — 状态或错误说明",
        "inherited_from": "string — 继承父组名称（未继承时为 null）",
    },
    ("/settings/models/test", "post"): {
        "ok": "boolean — 连接测试是否成功",
        "status_code": "integer — 上游 HTTP 状态码（网络失败或超时时省略）",
        "latency_ms": "integer — 探活耗时（毫秒）",
        "message": "string — 测试结果或错误摘要",
        "inherited_from": "string — 继承父组名称（未继承时为 null）",
        "model_echo": "string — Chat/VL 响应回显模型名",
        "reply_preview": "string — Chat/VL 响应正文预览",
        "has_reasoning": "boolean — Chat/VL 响应是否含思考链",
        "embedding_dim": "integer — Embedding 实测向量维度",
        "configured_dim": "integer — Embedding 当前配置向量维度",
        "warning": "string — 非致命告警（无则为 null）",
    },
}


def _register_model(components: Dict[str, Any], model_cls) -> Dict[str, Any]:
    """把 Pydantic 模型（含嵌套 $defs）登记进 components.schemas，返回 $ref。"""
    name = model_cls.__name__
    js = model_cls.model_json_schema(ref_template="#/components/schemas/{model}")
    for dname, dschema in js.pop("$defs", {}).items():
        components.setdefault(dname, dschema)
    components[name] = js
    return {"$ref": f"#/components/schemas/{name}"}


def _data_schema(components: Dict[str, Any], shape: Any, schemas) -> Dict[str, Any]:
    """把 RESPONSE_DATA 的形态描述转成 JSON schema。"""
    if isinstance(shape, str):
        return _register_model(components, getattr(schemas, shape))
    if isinstance(shape, list):
        return {"type": "array", "items": _data_schema(components, shape[0], schemas)}
    if isinstance(shape, dict):
        props: Dict[str, Any] = {}
        for key, spec in shape.items():
            type_part, _, desc = spec.partition(" — ")
            prop: Dict[str, Any] = {"type": type_part.strip()}
            if desc.strip():
                prop["description"] = desc.strip()
            props[key] = prop
        return {"type": "object", "properties": props}
    raise ValueError(f"无法识别的响应形态: {shape!r}")


def _inject_responses(schema: Dict[str, Any]) -> None:
    """把响应模型注入 components + 各 operation 的 200 响应（纯文档增强，不改运行时行为）。"""
    from model import schemas as _schemas

    components = schema.setdefault("components", {}).setdefault("schemas", {})
    paths = schema.get("paths", {})
    injected = 0
    for (path, method), shape in RESPONSE_DATA.items():
        op = paths.get(path, {}).get(method)
        if not op:
            print(f"  [warn] RESPONSE_DATA 路径缺失: {method.upper()} {path}")
            continue
        wrapper = {
            "type": "object",
            "properties": {
                "code": {"type": "integer", "default": 200},
                "message": {"type": "string"},
                "data": _data_schema(components, shape, _schemas),
            },
        }
        resp = op.setdefault("responses", {}).setdefault("200", {})
        resp.setdefault("description", "Successful Response")
        resp["content"] = {"application/json": {"schema": wrapper}}
        injected += 1
    print(f"  injected {injected} 个响应 schema")


# ─── 富化逻辑 ──────────────────────────────────────────────

def _apply_params(op: Dict[str, Any], path: str, method: str) -> None:
    """给单个 operation 的参数注入 description / enum / example。"""
    overrides = PARAM_OVERRIDES.get((path, method), {})
    for param in op.get("parameters", []):
        name = param.get("name")
        meta = overrides.get(name)
        if meta is None and name in GLOBAL_PARAM_DOCS:
            meta = GLOBAL_PARAM_DOCS[name]
        if meta is None:
            continue
        if isinstance(meta, str):
            meta = {"description": meta}
        if "description" in meta:
            param["description"] = meta["description"]
        if "example" in meta:
            param["example"] = meta["example"]
        if "enum" in meta:
            param.setdefault("schema", {})["enum"] = meta["enum"]


def _apply_schema_docs(schema: Dict[str, Any]) -> None:
    """给 components.schemas 注入整体说明 / 逐属性 description / examples。"""
    components = schema.get("components", {}).get("schemas", {})
    for name, doc in SCHEMA_DOCS.items():
        target = components.get(name)
        if target is None:
            print(f"  [warn] schema 不在 spec 中: {name}")
            continue
        if "description" in doc:
            target["description"] = doc["description"]
        if "examples" in doc:
            target["examples"] = doc["examples"]
        props = target.get("properties", {})
        for prop_name, prop_desc in doc.get("properties", {}).items():
            if prop_name not in props:
                print(f"  [warn] 属性不在 schema {name} 中: {prop_name}")
                continue
            props[prop_name]["description"] = prop_desc


def enrich(schema: Dict[str, Any]) -> Dict[str, Any]:
    """对生成的 openapi schema 做就地丰富。"""
    schema.setdefault("info", {})["description"] = API_INFO_DESCRIPTION
    schema["tags"] = TAGS
    schema.setdefault("servers", []).append({
        "url": "http://localhost:5019",
        "description": "本地开发",
    })

    paths = schema.get("paths", {})
    enriched_ops = 0
    covered = set()
    for path, ops in ENRICHMENTS.items():
        if path not in paths:
            print(f"  [warn] 路径不在 schema 中: {path}")
            continue
        for method, fields in ops.items():
            op = paths[path].get(method)
            if not op:
                print(f"  [warn] 方法不在 schema 中: {method.upper()} {path}")
                continue
            if "summary" in fields:
                op["summary"] = fields["summary"]
            else:
                op.setdefault("summary", "")
            if "description" in fields:
                op["description"] = fields["description"]
            enriched_ops += 1
            covered.add((path, method))

    # 参数级丰富（对所有 operation 应用，不限于 ENRICHMENTS 覆盖的）
    for path, methods in paths.items():
        for method, op in methods.items():
            if not isinstance(op, dict) or "parameters" not in op and "requestBody" not in op and "responses" not in op:
                continue
            _apply_params(op, path, method)

    # 响应 schema 注入（把响应模型补进 components + responses.200，纯文档）
    _inject_responses(schema)

    # schema 级丰富
    _apply_schema_docs(schema)
    from utils.auth_openapi import apply_auth_schema
    covered.update(apply_auth_schema(schema))

    # 覆盖率自检：列出未被 ENRICHMENTS 覆盖的 operation
    missing = []
    for path, methods in paths.items():
        for method in methods:
            if method in ("get", "post", "put", "delete", "patch") and (path, method) not in covered:
                missing.append(f"{method.upper()} {path}")
    if missing:
        print(f"  [warn] 未被 ENRICHMENTS 覆盖的 operation ({len(missing)}):")
        for m in missing:
            print(f"          {m}")

    print(f"  enriched {enriched_ops} operations；schema_docs {len(SCHEMA_DOCS)} 个")
    return schema
