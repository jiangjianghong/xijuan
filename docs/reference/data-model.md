# 数据模型 · 数据库表结构

> 对应服务版本 0.3.0

数据库表结构、JSON 子结构（`page_mapping` / `search_config` / `vl_config` / `source_refs` / `web_search`）、Milvus 集合与建表 SQL 的**唯一权威**。接口文档（`api/*`）中的响应字段与 `source_refs` 结构均以此处为准。

> **数据库**: MySQL 8.0+
> **字符集**: utf8mb4
> **排序规则**: utf8mb4_unicode_ci

---

## 目录

1. [表关系总览](#1-表关系总览)
2. [文件处理相关表](#2-文件处理相关表)
   - [2.1 doc_type - 文档类型表](#21-doc_type---文档类型表)
   - [2.2 files - 文件主表](#22-files---文件主表)
   - [2.3 file_content - 文件内容表](#23-file_content---文件内容表)
   - [2.4 file_table - 文件表格表](#24-file_table---文件表格表)
   - [2.5 file_chunk - 文件分块表](#25-file_chunk---文件分块表)
3. [配置相关表](#3-配置相关表)
   - [3.1 extraction_field - 字段提取配置表](#31-extraction_field---字段提取配置表)
   - [3.2 analysis_rule - 逻辑分析规则表](#32-analysis_rule---逻辑分析规则表)
4. [结果相关表](#4-结果相关表)
   - [4.1 extraction_result - 提取结果表](#41-extraction_result---提取结果表)
   - [4.2 analysis_result - 分析结果表](#42-analysis_result---分析结果表)
5. [向量数据库](#5-向量数据库-milvus)
6. [建表 SQL](#6-建表-sql)
7. [文档智能体会话](#7-文档智能体会话-agent_conversation)

---

## 1. 表关系总览

### 1.1 ER 图

```
┌─────────────────┐
│    doc_type     │ 1:N（type_id 作用域隔离）
│  (文档类型表)    │ ──────────┬──────────────────┬─────────────────┐
└─────────────────┘           ▼                  ▼                 ▼
                     ┌─────────────────┐ ┌─────────────────┐ ┌─────────────────┐
                     │     files       │ │extraction_field │ │  analysis_rule  │
                     │   (文件主表)     │ │  (字段提取配置)  │ │  (逻辑分析配置)  │
                     └────────┬────────┘ └────────┬────────┘ └────────┬────────┘
                              │ 1:1               │ 根据配置提取       │ 根据配置分析
                              ▼                   ▼                   ▼
                     ┌─────────────────┐ ┌─────────────────┐ ┌─────────────────┐
                     │  file_content   │ │extraction_result│ │ analysis_result │
                     │ (全文/页码映射)  │ │   (提取结果)     │◀┤   (分析结果)     │
                     └────────┬────────┘ └─────────────────┘ └─────────────────┘
                              │ 1:N                 ▲ 被 analysis 引用
                  ┌───────────┴───────────┐
                  ▼                       ▼
         ┌─────────────────┐     ┌─────────────────┐
         │   file_table    │     │   file_chunk    │
         │  (解析出的表格)  │     │  (文本分块)      │
         └─────────────────┘     └─────────────────┘
```

### 1.2 表清单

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
| 10 | `type_param` | 文档类型入参定义（`<param>` 占位符的取值来源） | `type_id` + `param_key` |
| 11 | `agent_conversation` | 文档智能体会话标题、可见问答和引用文件 | `conversation_id` |

> **权威来源**：所有表结构以 `model/tables.py` ORM 定义为准，启动时 `service/init_service.py:run_init` 自动建库建表并对旧库做增量 ALTER 迁移。本文档为同步说明。

---

## 2. 文件处理相关表

### 2.1 doc_type - 文档类型表

文档类型定义。每个文件、字段配置、规则配置都绑定一个 `type_id`，实现多类型配置隔离（配置不跨类型共享，共享靠 `POST /doctype/{id}/copy_from` 显式复制）。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `type_id` | VARCHAR(64) | PK, NOT NULL | - | 类型唯一标识（默认类型固定为 `default`） |
| `type_name` | VARCHAR(200) | NOT NULL | - | 类型显示名称 |
| `description` | TEXT | NULLABLE | NULL | 类型描述 |
| `max_parse_pages` | INT | NULLABLE | NULL | 解析页数上限（NULL=不限制） |
| `enable_embedding` | TINYINT | NOT NULL | 1 | 是否执行 embedding 阶段（0=跳过向量化） |
| `is_default` | TINYINT | - | 0 | 默认类型标记（默认类型不可删除） |
| `is_template` | TINYINT | - | 0 | 模板标记（`POST /doctype/{id}/promote|demote` 切换；顶部选择器只展示模板+默认+当前） |
| `parent_type_id` | VARCHAR(64) | NULLABLE | NULL | 复制来源类型（`copy_from`/`import` 自动记录的血缘） |
| `enabled` | TINYINT | - | 1 | 是否启用 |
| `created_at` | DATETIME | - | CURRENT_TIMESTAMP | 创建时间 |
| `updated_at` | DATETIME | - | CURRENT_TIMESTAMP | 更新时间（自动更新） |

#### 说明

- 与 `files` / `extraction_field` / `analysis_rule` 均为 **1:N**（通过各表 `type_id` 列关联，无外键约束）
- 删除非默认类型且其下有文件/配置时需 `force=true`（级联清理文件内容 + Milvus 向量 + 配置）

---

### 2.2 files - 文件主表

记录上传文件的基本信息和处理进度状态。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `file_id` | VARCHAR(64) | PK, NOT NULL | - | 文件唯一标识（`SHA256(type_id|file_name|纳秒时间戳|随机盐)[:32]`，每次上传必产新 ID，同名重传不去重） |
| `type_id` | VARCHAR(64) | NOT NULL | 'default' | 所属文档类型（决定字段/规则配置作用域） |
| `file_name` | VARCHAR(512) | NOT NULL | - | 原始文件名 |
| `file_size` | BIGINT | - | 0 | 文件大小（字节） |
| `input_params` | JSON | NULLABLE | NULL | 提交解析时传入的入参快照，**存合并后完整结果**（默认值 ← 传入值覆盖）。`retry` 沿用当时的值；代价是之后改了参数默认值 retry 不跟 |
| `create_time` | DATETIME | - | CURRENT_TIMESTAMP | 文件上传时间 |
| `start_parsing_time` | DATETIME | NULLABLE | NULL | 开始解析时间 |
| `end_parsing_time` | DATETIME | NULLABLE | NULL | 解析完成时间 |
| `start_tableing_time` | DATETIME | NULLABLE | NULL | 开始表格名识别时间 |
| `end_tableing_time` | DATETIME | NULLABLE | NULL | 表格名识别完成时间 |
| `start_chunking_time` | DATETIME | NULLABLE | NULL | 开始分块时间 |
| `end_chunking_time` | DATETIME | NULLABLE | NULL | 分块完成时间 |
| `start_embedding_time` | DATETIME | NULLABLE | NULL | 开始向量化时间 |
| `end_embedding_time` | DATETIME | NULLABLE | NULL | 向量化完成时间 |
| `start_extracting_time` | DATETIME | NULLABLE | NULL | 开始字段提取时间 |
| `end_extracting_time` | DATETIME | NULLABLE | NULL | 字段提取完成时间 |
| `start_analyzing_time` | DATETIME | NULLABLE | NULL | 开始逻辑分析时间 |
| `end_analyzing_time` | DATETIME | NULLABLE | NULL | 逻辑分析完成时间 |
| `progress` | VARCHAR(32) | - | 'parsing' | 当前处理进度状态 |
| `error` | TEXT | NULLABLE | NULL | 错误信息（失败时记录） |
| `updated_at` | DATETIME | - | CURRENT_TIMESTAMP | 最后更新时间（自动更新） |

#### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_files_type_id` | `type_id` | 普通索引 |

#### progress 字段枚举值

| 值 | 说明 | 下一状态 |
|----|------|----------|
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

#### 状态流转图

```
parsing ──▶ tableing ──▶ chunking ──▶ embedding ──▶ extracting ──▶ analyzing ──▶ complete
    │           │            │            │              │              │
    ▼           ▼            ▼            ▼              ▼              ▼
parsing_   tableing_    chunking_   embedding_    extracting_    analyzing_
 failed     failed       failed       failed        failed         failed
```

#### 示例数据

```json
{
  "file_id": "a1b2c3d4e5f6",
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

### 2.3 file_content - 文件内容表

存储文件解析后的完整 Markdown 格式文本内容、MinerU 原始布局 JSON 以及位置→页码/bbox 映射。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `file_id` | VARCHAR(64) | PK, NOT NULL | - | 文件 ID（关联 files 表） |
| `file_content` | LONGTEXT | NOT NULL | - | 解析后的全文内容（Markdown 格式） |
| `middle_json` | LONGTEXT | NULLABLE | NULL | MinerU 原始布局 JSON（`pdf_info[].para_blocks` 结构，page_mapping 的构建来源） |
| `page_mapping` | JSON | NULLABLE | NULL | Markdown 位置 → PDF 页码/bbox 映射（parsing 阶段由 `utils/page_mapping.py:build_page_mapping` 构建） |

#### 说明

- 与 `files` 表是 **1:1** 关系
- 内容为 Markdown 格式，章节使用 `# 编号 标题` 格式
- 存储上限约 4GB（LONGTEXT）

#### 示例数据

```json
{
  "file_id": "a1b2c3d4e5f6",
  "file_content": "# 1 公司简介\n\n某某科技有限公司成立于2010年...\n\n# 2 财务报表\n\n## 2.1 资产负债表\n\n..."
}
```

#### page_mapping 结构

按 `start_pos` 排序的数组，每项把 markdown 中一个锚点位置映射到 PDF 页码与块级框：

```json
[
  {"start_pos": 0,    "end_pos": 50,   "page_num": 1, "bbox": [88.0, 72.5, 507.3, 96.1],   "page_size": [595.0, 842.0]},
  {"start_pos": 1208, "end_pos": 1214, "page_num": 2, "bbox": [90.2, 110.0, 505.8, 396.4], "page_size": [595.0, 842.0]}
]
```

- **构建方式**（parsing 阶段，`build_page_mapping(md_content, middle_json)`）有两种锚点：
  - **文本块**：取块文本前缀（依次尝试 50/30/20/10 字符）在 markdown 中前向扫描定位，`bbox` 为该段落块的框；
  - **表格块**（middle_json 中 `type == "table"`，无 lines/spans 文本）：改在 markdown 中前向找 `<table` 字面量定位，`bbox` 为整表框；找不到 `<table` 或块无 bbox 时不产锚点。
- **坐标系**：`page_num` 为 1-indexed 页码；`bbox = [x0, y0, x1, y1]` 为左上原点坐标，与 `page_size = [w, h]` 同一单位（MinerU 输出）；前端按 `canvas尺寸 / page_size` 线性缩放画框。
- **容错**：`bbox` / `page_size` 在 middle_json 缺失时不带该键（存量老数据全部不带 bbox）；`middle_json` 为空时 `page_mapping` 为 `[]`，下游页码/高亮功能降级。
- page_mapping 是表格页码、分块页码、抽取结果 `source_refs.bboxes` 高亮的**唯一来源**。查询入口：`lookup_page_num(mapping, start, end)` 返回页码字符串（`"3"` 或跨页 `"3-5"`）；`lookup_bboxes(mapping, start, end)` 返回命中范围内 `[{page_num, bbox, page_size}]`（无 bbox 条目跳过）。

---

### 2.4 file_table - 文件表格表

存储从文件中提取的表格数据（tableing 阶段写入，表名由 LLM 从表格前文识别）。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `file_id` | VARCHAR(64) | PK, NOT NULL | - | 文件 ID |
| `table_index` | INT | PK, NOT NULL | - | 表格序号（从 0 开始） |
| `total_table` | INT | - | 0 | 该文件的表格总数 |
| `table_name` | VARCHAR(500) | - | '' | 表格名称（LLM 从前文识别，截断至 30 字符；失败回退表格前最后一行） |
| `table_content` | LONGTEXT | NOT NULL | - | 表格内容（`<table>...</table>` HTML，MinerU 原样输出） |
| `start_pos` | INT | - | 0 | 表格 HTML 在 markdown 全文中的起始位置 |
| `end_pos` | INT | - | 0 | 表格 HTML 在 markdown 全文中的结束位置 |
| `page_num` | VARCHAR(20) | NULLABLE | '' | 所在 PDF 页码（`"3"` 或跨页 `"3-5"`，经 page_mapping 查得） |

#### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_file_table_file_id` | `file_id` | 普通索引 |

#### 说明

- 与 `files` 表是 **1:N** 关系（一个文件可有多个表格）
- 复合主键：`file_id` + `table_index`
- `table_content` 为 **HTML `<table>` 片段**（非 Markdown 表格）；`start_pos`/`end_pos` 是 table 类字段抽取时 `source_refs.bboxes` 定位的坐标来源

#### 示例数据

```json
{
  "file_id": "a1b2c3d4e5f6",
  "table_index": 0,
  "total_table": 3,
  "table_name": "合并资产负债表",
  "table_content": "<table><tr><td>项目</td><td>期末余额</td><td>期初余额</td></tr><tr><td>货币资金</td><td>1,234,567</td><td>987,654</td></tr></table>",
  "start_pos": 5120,
  "end_pos": 6890,
  "page_num": "12"
}
```

---

### 2.5 file_chunk - 文件分块表

存储文件文本分块，用于检索和向量化。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `file_id` | VARCHAR(64) | PK, NOT NULL | - | 文件 ID |
| `chunk_id` | VARCHAR(64) | PK, NOT NULL | - | 分块唯一 ID（`SHA256(file_id + chunk_index)[:32]`，确定性可重算） |
| `chunk_index` | INT | - | 0 | 分块序号（从 0 开始） |
| `total_chunks` | INT | - | 0 | 该文件的分块总数 |
| `chunk_content` | TEXT | NOT NULL | - | 分块文本内容 |
| `start_pos` | INT | - | 0 | 在 markdown 全文中的起始位置 |
| `end_pos` | INT | - | 0 | 在 markdown 全文中的结束位置 |
| `page_num` | VARCHAR(20) | NULLABLE | '' | 所在 PDF 页码（`"3"` 或跨页 `"3-5"`） |

#### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_file_chunk_file_id` | `file_id` | 普通索引 |

#### 说明

- 与 `files` 表是 **1:N** 关系
- 复合主键：`file_id` + `chunk_id`
- 分块参数由 `configs/config.yaml` 的 `chunking` 节决定（默认 `chunk_size: 512`、`chunk_overlap: 50`，递归分隔符 `["\n\n", "\n", "。", " "]`）
- **表格作为独立 chunk 保留**（不参与递归切分），`chunk_content` 含 `table_name\n<table>...` 前缀；超过 8192 字符的超长表格按 `</tr>` / `</td>` / `\n` 边界拆分
- `start_pos`/`end_pos` 是 `chunk_db`/`bm25`/`vector_db` 检索结果做 bbox 定位的坐标来源

#### 示例数据

```json
{
  "file_id": "a1b2c3d4e5f6",
  "chunk_id": "9f86d081884c7d659a2feaa0c55ad015",
  "chunk_index": 0,
  "total_chunks": 15,
  "chunk_content": "# 1 公司简介\n\n某某科技有限公司（以下简称"公司"）成立于2010年，是一家专注于人工智能技术研发的高新技术企业...",
  "start_pos": 0,
  "end_pos": 512,
  "page_num": "1"
}
```

---

## 3. 配置相关表

### 3.1 extraction_field - 字段提取配置表

定义需要从文档中提取的字段及其提取方式。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `field_id` | VARCHAR(100) | PK, NOT NULL | - | 字段唯一标识 |
| `type_id` | VARCHAR(64) | NOT NULL | 'default' | 所属文档类型（抽取时按 `file.type_id` 过滤） |
| `field_name` | VARCHAR(200) | NOT NULL | - | 字段显示名称 |
| `source_type` | ENUM | NOT NULL | - | 数据源类型 |
| `enabled` | TINYINT | - | 1 | 是否启用（1=启用, 0=禁用） |
| `priority` | INT | - | 0 | 执行优先级（越小越优先） |
| `use_llm` | TINYINT | NOT NULL | 1 | 是否走 LLM 二次抽取（0=直接返回检索原文；仅 text / table 生效，vl 恒需模型） |
| `is_advanced` | TINYINT | NOT NULL | 0 | 是否进阶字段（1=依赖前序普通字段，在普通字段全部抽完后执行；NULL/0=普通字段） |
| `depend_fields` | JSON | NULLABLE | NULL | 进阶字段引用的普通字段 ID 数组（保存时由服务端扫描配置算出，非调用方指定） |
| `created_at` | DATETIME | - | CURRENT_TIMESTAMP | 创建时间 |
| `updated_at` | DATETIME | - | CURRENT_TIMESTAMP | 更新时间（自动更新） |
| `table_name_pattern` | VARCHAR(500) | NULLABLE | NULL | 【表格类】表格名称匹配模式（兼容旧配置；也作为占位符 label） |
| `table_match_type` | ENUM | NULLABLE | NULL | 【表格类】表格匹配方式 |
| `table_match_keywords` | JSON | NULLABLE | NULL | 【表格类】匹配关键词数组（优先于 table_name_pattern） |
| `table_match_max_results` | INT | NULLABLE | NULL | 【表格类】最多匹配的表格数（0/NULL=不限） |
| `table_system_prompt` | TEXT | NULLABLE | NULL | 【表格类】LLM system 提示词（可选） |
| `table_extract_prompt` | TEXT | NULLABLE | NULL | 【表格类】LLM 提取提示词 |
| `search_type` | ENUM | NULLABLE | NULL | 【文本类】检索方式 |
| `search_config` | JSON | NULLABLE | NULL | 【文本类】检索配置参数 |
| `text_system_prompt` | TEXT | NULLABLE | NULL | 【文本类】LLM system 提示词（可选） |
| `text_extract_prompt` | TEXT | NULLABLE | NULL | 【文本类】LLM 提取提示词 |
| `vl_method` | ENUM | NULLABLE | NULL | 【VL 类】VL 抽取方法 |
| `vl_config` | JSON | NULLABLE | NULL | 【VL 类】VL 方法参数（按 vl_method 不同） |
| `vl_system_prompt` | TEXT | NULLABLE | NULL | 【VL 类】VL 系统提示词（可选） |
| `vl_extract_prompt` | TEXT | NULLABLE | NULL | 【VL 类】VL 最终提取提示词（vl 类必填，含 `reason`/`value` 关键字；实际发送时固定要求先 reason 后 value） |

#### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_extraction_field_type_id` | `type_id` | 普通索引 |

> 上述 4 列与 `source_type` ENUM 加入 `'vl'` 的扩展由 `service/init_service.py` 启动时自动 ALTER TABLE 迁移（ADD COLUMN + MODIFY COLUMN），不需要手工迁移脚本。

#### 枚举值说明

**source_type（数据源类型）**

| 值 | 说明 |
|----|------|
| `table` | 从 file_table 表中匹配表格后送 LLM 抽取 |
| `text` | 从 file_content / file_chunk / Milvus 检索后送 LLM 抽取 |
| `vl` | 直接读 `uploads/{file_id}.pdf`，由 VL 视觉模型先输出 reason 再输出 value，直出 `{reason, value}` JSON，**不**走文本 LLM 二次抽取 |

**table_match_type（表格匹配方式）**

| 值 | 说明 |
|----|------|
| `exact` | 精确匹配 |
| `fuzzy` | 模糊匹配（相似度≥80%） |
| `contains` | 包含匹配 |
| `llm` | LLM 语义匹配 |

**search_type（文本检索方式）**

| 值 | 说明 |
|----|------|
| `context` | 上下文检索（关键词 + 前后文窗口） |
| `section` | 章节检索（按 `# 编号 标题` 匹配） |
| `rule` | 规则检索（关键词 + 停止词边界） |
| `chunk_db` | 数据库分块检索（file_chunk LIKE） |
| `vector_db` | 向量数据库检索（Milvus 语义） |
| `page` | 按页码直接切 markdown 喂 LLM（占位符固定 `page_content`） |

**vl_method（VL 抽取方法）**

| 值 | 说明 |
|----|------|
| `vl_model` | 全量模式：把 `page_range` 指定页一次性塞 VL，1 次调用产 JSON |
| `vl_progressive` | 逐批扫描：按 `batch_size` 分批，让 VL 自判相关性 + 摘要，最后一次文本聚合 |
| `vl_locate` | 两轮：第一轮缩略图网格并行让 VL 定位关键页，第二轮把关键页高清重渲染塞给 VL |

#### search_config JSON 结构

根据 `search_type` 不同，结构有所差异：

`context` / `rule` 会先补齐窗口边界内的 HTML 表格，再按原文坐标合并同一关键词的重叠或相接窗口。`max_results` 按每个关键词合并后的片段计数，`max_total_results` 控制总条数（缺省等于 `max_results × 关键词数`，显式 `0` 表示不设额外总量上限）；合并后的长度可能超过单个窗口长度。不同关键词的占位符标签分别保留，注入模型时继续按页标注。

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
  "max_results": 3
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
  "query_text": "查询文本或查询文本数组（数组=多路检索，每路一个独立占位符标签）",
  "top_k": 5,
  "score_threshold": 0.5,
  "score_ratio": 0.85
}
```

**page 模式**
```json
{
  "page_range": "3-5",
  "max_length": 30000
}
```
- `page_range`：`"3"` / `"3-5"`，按 page_mapping 切出对应页的 markdown
- `max_length`：注入 prompt 的最大字符数，超出从末尾截断（默认 30000）
- `page_source_field`（仅 `is_advanced=1`）：来源普通字段的 `field_id`。抽取时取该字段的
  **`source_pages`（可用页码：模型自报优先、程序命中页兜底）** 派生 `page_range = [min, max]`，
  **覆盖**手填的 `page_range`；来源字段**无任何可用页码**时该进阶字段才失败
- `max_pages`（仅 `is_advanced=1`）：派生区间的最大跨度，超出时从最小页起收敛为该页数

#### vl_config JSON 结构

根据 `vl_method` 不同，结构差异较大：

**vl_model 模式**
```json
{
  "page_range": "all",
  "max_pixels": 4000000
}
```
- `page_range`：`"all"` 或 `"1-3"` / `"1-3,5"`；后端 `parse_page_range` 解析，超界页码会被 clamp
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
- `grid_pages` × `grid_cols`：第一轮每张网格图的布局（如 6 页 × 3 列 = 2 行）
- `max_concurrent`：第一轮多网格并行上限（与全局 `concurrency.global_vl` 取小）
- `thumb_scale`：缩略图缩放系数
- `key_pages_limit`：第一轮命中的关键页上限（去重排序后截断）
- `fallback_pages`：第一轮一页未命中时回退取前 N 页
- `locate_prompt_template`：可选自定义模板，留 `null` 时用 `_defaults.py:DEFAULT_LOCATE_PROMPT`；必须含占位符 `{field_hints} {page_labels} {position_map} {grid_rows} {grid_cols}`

> VL 模板里字面 `{ }` 必须写成 `{{ }}` 转义（后端用 `str.format()` 渲染）。

#### 示例数据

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

### 3.2 analysis_rule - 逻辑分析规则表

定义基于提取字段进行二次计算或判断的规则。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `rule_id` | VARCHAR(100) | PK, NOT NULL | - | 规则唯一标识 |
| `type_id` | VARCHAR(64) | NOT NULL | 'default' | 所属文档类型（分析时按 `file.type_id` 过滤） |
| `rule_name` | VARCHAR(200) | NOT NULL | - | 规则显示名称 |
| `rule_type` | ENUM | NOT NULL | - | 规则类型 |
| `expression` | TEXT | NOT NULL | - | 表达式/提示词 |
| `system_prompt` | TEXT | NULLABLE | NULL | LLM system 提示词（judge / custom 类可选） |
| `depend_fields` | JSON | NULLABLE | NULL | 依赖的字段 ID 列表 |
| `web_search` | JSON | NULLABLE | NULL | 网络搜索配置（judge / custom 类可选，见下） |
| `is_formatted` | TINYINT | NOT NULL | 0 | 格式化输出开关（custom 类，1=按 `output_schema` 返回结构化 JSON） |
| `output_schema` | JSON | NULLABLE | NULL | 格式化输出的字段树（custom 且 `is_formatted=1` 时必填，见下） |
| `enabled` | TINYINT | - | 1 | 是否启用 |
| `priority` | INT | - | 0 | 执行优先级 |
| `created_at` | DATETIME | - | CURRENT_TIMESTAMP | 创建时间 |
| `updated_at` | DATETIME | - | CURRENT_TIMESTAMP | 更新时间 |

#### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_analysis_rule_type_id` | `type_id` | 普通索引 |

#### 枚举值说明

**rule_type（规则类型）**

| 值 | 说明 | expression 用途 |
|----|------|-----------------|
| `judge` | 判断类 | 发送给 LLM 进行判断的完整提示词 |
| `calc` | 计算类 | 数学表达式（支持 +、-、*、/、()） |
| `custom` | 自定义类 | 发送给 LLM 自由生成的完整提示词（先输出 reason 再输出 value，返回 `{reason, value}`；`is_formatted=1` 时按 `output_schema` 产出结构化 JSON） |

#### depend_fields JSON 结构

字符串数组，列出该规则依赖的所有 `field_id`：

```json
["total_revenue", "net_profit", "total_assets"]
```

#### web_search JSON 结构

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

#### output_schema JSON 结构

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

#### 示例数据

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

### 3.3 type_param - 文档类型入参表

按 `type_id` 定义可传入的运行时参数。字段与规则配置里用 `<param>参数标识</param>` 引用，是继 `<search_result>`（文档内检索原文）、`<field_result>`（其它字段抽取结果）之后的**第三类占位符**，承载文档里没有、只有外部系统知道的信息（当前日期、申报年度等）。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `type_id` | VARCHAR(64) | PK, NOT NULL | - | 所属文档类型 |
| `param_key` | VARCHAR(64) | PK, NOT NULL | - | 参数标识，占位符里写的就是它；限 `^[A-Za-z0-9_]+$` |
| `param_name` | VARCHAR(200) | NOT NULL | - | 中文名，仅用于 UI 展示 |
| `description` | TEXT | NULLABLE | NULL | 说明，告诉上游该传什么 |
| `default_value` | TEXT | NULLABLE | NULL | 调用方未传时的兜底值 |
| `required` | TINYINT | NOT NULL | 0 | 1 = 未传且无 `default_value` 时直接拒绝请求 |
| `priority` | INT | - | 0 | UI 排序 |
| `created_at` / `updated_at` | DATETIME | - | CURRENT_TIMESTAMP | 时间戳 |

#### 设计要点

**用 `param_key` 而非生成式 id 做主键的一半**：`copy_from` / `import` 时 `param_key` 不变，字段与规则里的 `<param>` 占位符**无需重映射** —— 对比 `extraction_field.field_id` 需要 `A -> A_0002 -> A_0003` 的重映射链路。

**没有 `enabled` 列**：字段与规则有 `enabled` 是因为它们要「执行」，禁用即跳过；参数不执行，只是个值。留着会生出「传了一个被禁用的参数算不算未知 key」这种没有好答案的中间态 —— 算，则禁用参数会瞬间打断上游调用方；不算，则该列什么也没约束。定义了就用，不要了就删。

**实参来源**：`POST /file/parse` 的 `params` form 字段（落 `files.input_params`）；`POST /analysis/run` 的 item 级 `params`；调试接口的 `params`。三处都做未知 key 与必填校验。

**引用关系不落列**：哪些字段/规则引用了某个参数是**现算**的（删除时扫该类型全部配置），没有 `depend_params` 派生列 —— 派生列要在保存 / 复制 / 导入三处同步维护，而参数没有「决定执行顺序」那种刚需。

---

## 4. 结果相关表

### 4.1 extraction_result - 提取结果表

存储每个文件的字段提取结果。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `file_id` | VARCHAR(64) | PK, NOT NULL | - | 文件 ID |
| `field_id` | VARCHAR(100) | PK, NOT NULL | - | 字段 ID（关联 extraction_field） |
| `extracted_value` | LONGTEXT | NOT NULL | '' | 提取的值 |
| `reason` | TEXT | NULLABLE | NULL | 提取理由/依据（LLM 返回） |
| `source_refs` | JSON | NULLABLE | NULL | 参考块（检索来源/页码/检索原文/bboxes/VL 元数据），提取失败时为 NULL |
| `model_pages` | JSON | NULLABLE | NULL | 模型自报参考页 `int[]`（LLM 输出的 `pages`）；VL 类 / `use_llm=0` / 模型未返回时为 NULL |

#### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_extraction_result_file_id` | `file_id` | 普通索引 |

#### 说明

- 复合主键：`file_id` + `field_id`
- 每个文件的每个字段只有一条记录
- 提取失败时 `extracted_value` 为空字符串，`source_refs` 与 `model_pages` 均为 NULL
- `model_pages` 是 2026-08 新增列。**存量行为 NULL**，它们的模型自报页码在
  `source_refs["_model_pages"]` 里；读取一律走 `extraction_service.read_model_pages()`
  兼容两处，不要直读本列。对外 API 把该值提升为顶层 `pages` 字段，并另算一个
  `source_pages`（模型自报优先、程序命中页兜底，恒为已展开的 `int[]`）——
  `source_pages` **不落库**，是 `model_pages` + `source_refs` 的纯派生值，
  每次输出时由 `derive_source_pages()` 现算，避免与 `source_refs` 脱节。
  详见 [source-refs §7](../guides/source-refs.md#7-顶层-pages--source_pages页码不再藏在-source_refs-里)。
- `extracted_value` 用 **LONGTEXT** 而非 TEXT：TEXT 上限 65535 **字节**，utf8mb4 下中文只能存约
  21845 字；而 `search_type=page` + `use_llm=0` 会把整段原文直接当字段值落库，`max_length`
  默认 30000 **字符**（≈90000 字节）即已超 TEXT 上限。字符与字节的单位错配曾导致线上
  `DataError 1406`（2026-07-28）。`analysis_result.result_value` 同理 —— 规则通过
  `<field_result>` 引用超长字段时结果也会超限。旧库由 `service/init_service.py` 的
  `longtext_migrations` 自动 `MODIFY COLUMN` 扩容，幂等。

#### source_refs JSON 结构

按占位符 label 分组的 dict，形态随字段的 `source_type` 不同（生成位置：`service/extraction_service.py` 的 `_build_table_source_refs` / `_build_text_source_refs`）。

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

**vl 类**（整个 source_refs 仅含 `_vl` 一个键，无检索文本）：

```json
{"_vl": {"method": "vl_locate", "total_pages": 48, "key_pages": [12, 13, 15], "vl_total_tokens": 8421}}
```

字段说明：

- 每条 ref 通用字段：`type`、`start_pos`、`end_pos`、`page_num`（字符串，可能为范围如 `"3-5"`）、`text`（该条命中注入 prompt 的原始片段，table 类含 `表格名称: xxx\n` 前缀）。
- `chunk_db` / `bm25` / `vector_db` 检索的 ref 另带 `chunk_id` / `chunk_index`；table 类另带 `table_index` / `table_name`；page 检索 ref 为 `{type:"page", page_range, start_pos, end_pos, length, truncated, page_num, text}`。
- 顶层 `_texts` 键 = `{label: 拼接后实际注入 <search_result> 占位符的完整文本}`（多条命中以 `\n---\n` 拼接）。
- `bboxes` = `[{page_num(int), bbox, page_size}]`，由 `lookup_bboxes` 从 `file_content.page_mapping` 查得，text 检索（context/section/rule/chunk_db/bm25/vector_db）与 table 类携带（**非空才挂键**）；page 检索（整页切片）与 vl 类不挂。
- **容错**：提取失败时整个 `source_refs` 为 NULL；存量老数据无 `text` / `_texts` / `bboxes` 键（老文件 page_mapping 无 bbox，重新解析后才有），消费方读取时需容错。
- **进阶字段专属键**（`is_advanced=1` 才可能出现）：`_resolved_refs` = `{被引用 field_id: 实际填入的值}`；`_page_link` = `{source_field, model_pages, derived_range: [start, end], capped}`（仅 `page` 检索且配了 `page_source_field` 时）。

#### 示例数据

```json
{
  "file_id": "a1b2c3d4e5f6",
  "field_id": "total_revenue",
  "extracted_value": "150000000",
  "reason": "从合并利润表第3行「营业总收入」列提取，金额为1.5亿元"
}
```

---

### 4.2 analysis_result - 分析结果表

存储每个文件的逻辑分析结果。

#### 表结构

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `file_id` | VARCHAR(64) | PK, NOT NULL | - | 文件 ID |
| `rule_id` | VARCHAR(100) | PK, NOT NULL | - | 规则 ID（关联 analysis_rule） |
| `result_value` | LONGTEXT | NOT NULL | '' | 分析结果值 |
| `input_values` | JSON | NULLABLE | NULL | 输入字段值快照 |
| `reason` | TEXT | NULLABLE | NULL | 分析理由/依据 |
| `source_refs` | JSON | NULLABLE | NULL | 依赖字段的参考块，`{field_id: 该字段的 extraction_result.source_refs}`；启用网络搜索的规则另含 `_web_search` 键（query/结果列表溯源）。无依赖参考时为 NULL |

#### 索引

| 索引名 | 字段 | 类型 |
|--------|------|------|
| `ix_analysis_result_file_id` | `file_id` | 普通索引 |

#### 说明

- 复合主键：`file_id` + `rule_id`
- `result_value` 对于 judge 类型为 `"true"` 或 `"false"`
- `result_value` 对于 calc 类型为计算结果（保留2位小数）
- `result_value` 对于 custom 类型为模型自由生成的 `value`（`is_formatted=1` 时为按 `output_schema` 组织的结构化 JSON 字符串）
- `input_values` 记录分析时使用的字段值，便于追溯

#### input_values JSON 结构

```json
{
  "net_profit": "5000000",
  "total_revenue": "150000000"
}
```

#### 示例数据

**判断类结果**
```json
{
  "file_id": "a1b2c3d4e5f6",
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
  "file_id": "a1b2c3d4e5f6",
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

## 5. 向量数据库 (Milvus)

除 MySQL 外，系统还使用 Milvus 存储文本分块的向量表示（embedding 阶段写入；`doc_type.enable_embedding=0` 的类型跳过）。

### 5.1 Collection 结构

**Collection 名称**: 由 `configs/config.yaml` 的 `milvus.collection_name` 配置，启动时自动创建（`utils/milvus_client.py:ensure_collection`）。

| 字段名 | 类型 | 说明 |
|--------|------|------|
| `chunk_id` | VARCHAR(64) | 主键（与 `file_chunk.chunk_id` 一致） |
| `file_id` | VARCHAR(64) | 文件 ID |
| `chunk_index` | INT64 | 分块序号 |
| `total_chunks` | INT64 | 分块总数 |
| `chunk_content` | VARCHAR(65535) | 分块文本（冗余存储，检索结果直接可用） |
| `start_pos` | INT64 | 在 markdown 全文中的起始位置 |
| `end_pos` | INT64 | 在 markdown 全文中的结束位置 |
| `page_num` | VARCHAR(20) | 所在 PDF 页码 |
| `embedding` | FLOAT_VECTOR | 向量（维度 = `embedding.embedding_dim` 配置，须与所用嵌入模型输出维度一致） |

### 5.2 索引配置

由 `milvus` 配置节决定（默认值见 `utils/config.py`）：

- **索引类型**: `index_type`（默认 IVF_FLAT）
- **度量方式**: `metric_type`（默认 L2 欧氏距离）
- **nlist**: `nlist` 配置项
- **检索 topK**: `search_topk` 配置项

> `vector_db` 检索返回的 `chunk_content`/`start_pos`/`end_pos`/`page_num` 直接来自 Milvus 冗余字段，无需回查 MySQL；`start_pos`/`end_pos` 同样用于 `source_refs.bboxes` 定位。

---

## 6. 建表 SQL

> 实际建库建表由启动时 `service/init_service.py:run_init` 按 `model/tables.py` ORM 自动完成（含旧库增量 ALTER 迁移），库名取 `configs/config.yaml` 的 `mysql.database`。以下 SQL 仅作参考。

```sql
-- 创建数据库（库名以 mysql.database 配置为准）
CREATE DATABASE IF NOT EXISTS wanz_parse
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE wanz_parse;

-- 0. doc_type 表
CREATE TABLE IF NOT EXISTS doc_type (
  type_id VARCHAR(64) PRIMARY KEY,
  type_name VARCHAR(200) NOT NULL,
  description TEXT NULL,
  max_parse_pages INT NULL,
  enable_embedding TINYINT NOT NULL DEFAULT 1,
  is_default TINYINT DEFAULT 0,
  is_template TINYINT DEFAULT 0,
  parent_type_id VARCHAR(64) NULL,
  enabled TINYINT DEFAULT 1,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 1. files 表
CREATE TABLE IF NOT EXISTS files (
  file_id VARCHAR(64) PRIMARY KEY,
  type_id VARCHAR(64) NOT NULL DEFAULT 'default',
  file_name VARCHAR(512) NOT NULL,
  file_size BIGINT DEFAULT 0,
  input_params JSON NULL,
  create_time DATETIME DEFAULT CURRENT_TIMESTAMP,
  start_parsing_time DATETIME NULL,
  end_parsing_time DATETIME NULL,
  start_tableing_time DATETIME NULL,
  end_tableing_time DATETIME NULL,
  start_chunking_time DATETIME NULL,
  end_chunking_time DATETIME NULL,
  start_embedding_time DATETIME NULL,
  end_embedding_time DATETIME NULL,
  start_extracting_time DATETIME NULL,
  end_extracting_time DATETIME NULL,
  start_analyzing_time DATETIME NULL,
  end_analyzing_time DATETIME NULL,
  progress VARCHAR(32) DEFAULT 'parsing',
  error TEXT NULL,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  INDEX ix_files_type_id (type_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 2. file_content 表
CREATE TABLE IF NOT EXISTS file_content (
  file_id VARCHAR(64) PRIMARY KEY,
  file_content LONGTEXT NOT NULL,
  middle_json LONGTEXT NULL,
  page_mapping JSON NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 3. file_table 表
CREATE TABLE IF NOT EXISTS file_table (
  file_id VARCHAR(64) NOT NULL,
  table_index INT NOT NULL,
  total_table INT DEFAULT 0,
  table_name VARCHAR(500) DEFAULT '',
  table_content LONGTEXT NOT NULL,
  start_pos INT DEFAULT 0,
  end_pos INT DEFAULT 0,
  page_num VARCHAR(20) NULL DEFAULT '',
  PRIMARY KEY (file_id, table_index),
  INDEX ix_file_table_file_id (file_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 4. file_chunk 表
CREATE TABLE IF NOT EXISTS file_chunk (
  file_id VARCHAR(64) NOT NULL,
  chunk_id VARCHAR(64) NOT NULL,
  chunk_index INT DEFAULT 0,
  total_chunks INT DEFAULT 0,
  chunk_content TEXT NOT NULL,
  start_pos INT DEFAULT 0,
  end_pos INT DEFAULT 0,
  page_num VARCHAR(20) NULL DEFAULT '',
  PRIMARY KEY (file_id, chunk_id),
  INDEX ix_file_chunk_file_id (file_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 5. extraction_field 表
CREATE TABLE IF NOT EXISTS extraction_field (
  field_id VARCHAR(100) PRIMARY KEY,
  type_id VARCHAR(64) NOT NULL DEFAULT 'default',
  field_name VARCHAR(200) NOT NULL,
  source_type ENUM('table', 'text', 'vl') NOT NULL,
  enabled TINYINT DEFAULT 1,
  priority INT DEFAULT 0,
  use_llm TINYINT NOT NULL DEFAULT 1,
  is_advanced TINYINT NOT NULL DEFAULT 0,
  depend_fields JSON NULL,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  table_name_pattern VARCHAR(500) NULL,
  table_match_type ENUM('exact', 'fuzzy', 'contains', 'llm') NULL,
  table_match_keywords JSON NULL,
  table_match_max_results INT NULL,
  table_system_prompt TEXT NULL,
  table_extract_prompt TEXT NULL,
  search_type ENUM('context', 'section', 'rule', 'chunk_db', 'bm25', 'vector_db', 'page', 'hybrid') NULL,
  search_config JSON NULL,
  text_system_prompt TEXT NULL,
  text_extract_prompt TEXT NULL,
  vl_method VARCHAR(32) NULL,        -- 应用层 enum：vl_model/vl_progressive/vl_locate
  vl_config JSON NULL,
  vl_system_prompt TEXT NULL,
  vl_extract_prompt TEXT NULL,
  INDEX ix_extraction_field_type_id (type_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 注：vl_method 在 ORM (model/tables.py) 层用 ENUM('vl_model','vl_progressive','vl_locate')；
-- DDL 用 VARCHAR(32) 是 init_service.py 自动迁移逻辑的兼容选择，旧库 ALTER ADD 时不需重排 ENUM。

-- 6. analysis_rule 表
CREATE TABLE IF NOT EXISTS analysis_rule (
  rule_id VARCHAR(100) PRIMARY KEY,
  type_id VARCHAR(64) NOT NULL DEFAULT 'default',
  rule_name VARCHAR(200) NOT NULL,
  rule_type ENUM('judge', 'calc', 'custom') NOT NULL,
  expression TEXT NOT NULL,
  system_prompt TEXT NULL,
  depend_fields JSON NULL,
  web_search JSON NULL,
  is_formatted TINYINT NOT NULL DEFAULT 0,
  output_schema JSON NULL,
  enabled TINYINT DEFAULT 1,
  priority INT DEFAULT 0,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  INDEX ix_analysis_rule_type_id (type_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 7. type_param 表（文档类型入参）
CREATE TABLE IF NOT EXISTS type_param (
  type_id VARCHAR(64) NOT NULL,
  param_key VARCHAR(64) NOT NULL,
  param_name VARCHAR(200) NOT NULL,
  description TEXT NULL,
  default_value TEXT NULL,
  required TINYINT NOT NULL DEFAULT 0,
  priority INT DEFAULT 0,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (type_id, param_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 8. extraction_result 表
CREATE TABLE IF NOT EXISTS extraction_result (
  file_id VARCHAR(64) NOT NULL,
  field_id VARCHAR(100) NOT NULL,
  extracted_value LONGTEXT NOT NULL,
  reason TEXT NULL,
  source_refs JSON NULL,
  model_pages JSON NULL,
  PRIMARY KEY (file_id, field_id),
  INDEX ix_extraction_result_file_id (file_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 9. analysis_result 表
CREATE TABLE IF NOT EXISTS analysis_result (
  file_id VARCHAR(64) NOT NULL,
  rule_id VARCHAR(100) NOT NULL,
  result_value LONGTEXT NOT NULL,
  input_values JSON NULL,
  reason TEXT NULL,
  source_refs JSON NULL,
  PRIMARY KEY (file_id, rule_id),
  INDEX ix_analysis_result_file_id (file_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 10. agent_conversation 表
CREATE TABLE IF NOT EXISTS agent_conversation (
  conversation_id VARCHAR(36) PRIMARY KEY,
  title VARCHAR(200) NOT NULL,
  title_edited BOOLEAN NOT NULL DEFAULT FALSE,
  title_generation_count INT NOT NULL DEFAULT 0,
  question_count INT NOT NULL DEFAULT 0,
  questions JSON NOT NULL,
  messages JSON NOT NULL,
  file_ids JSON NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX ix_agent_conversation_updated_at (updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

---

## 7. 文档智能体会话 `agent_conversation`

独立保存智能体会话标题、可见问答和引用文件，不依赖文件删除级联；`file_ids` 中的文件可能后来被删除。`questions` 仅保存前 5 个用户问题供自动标题生成使用；`question_count` 记录会话总问题数。第 1、3、5 个问题会触发标题总结，标题被手动编辑后不再生成。

| 字段名 | 类型 | 约束 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `conversation_id` | VARCHAR(36) | PK, NOT NULL | - | UUID 会话标识 |
| `title` | VARCHAR(200) | NOT NULL | - | 规则初始标题、AI 标题或用户编辑标题 |
| `title_edited` | BOOLEAN | NOT NULL | FALSE | 用户是否手动编辑；为 true 时跳过自动标题 |
| `title_generation_count` | INT | NOT NULL | 0 | 当前有效标题任务所对应的问题序号，用于丢弃过期结果 |
| `question_count` | INT | NOT NULL | 0 | 已提交用户问题总数 |
| `questions` | JSON | NOT NULL | `[]` | 前 5 个用户问题；标题生成输入只取这些用户问题 |
| `messages` | JSON | NOT NULL | `[]` | 工作台可见的问答文本及可选 outcome 状态 |
| `file_ids` | JSON | NOT NULL | `[]` | 当前会话引用文件 ID 列表，不建文件外键 |
| `created_at` | DATETIME | NOT NULL | CURRENT_TIMESTAMP | 会话创建时间 |
| `updated_at` | DATETIME | NOT NULL | CURRENT_TIMESTAMP | 最近问答或标题更新时间；列表按此倒序 |

工作台重载时用 `messages` 恢复可见问答，并以问答文本继续后续请求；之前轮次的工具结果和 PDF 页图不会写入本表。

## 附录：字段类型速查

| MySQL 类型 | 存储范围 | 用途 |
|------------|----------|------|
| VARCHAR(64) | 最多 64 字符 | ID 类字段 |
| VARCHAR(100) | 最多 100 字符 | 配置 ID |
| VARCHAR(200) | 最多 200 字符 | 名称字段 |
| VARCHAR(500) | 最多 500 字符 | 模式/结果值 |
| VARCHAR(512) | 最多 512 字符 | 文件名 |
| TEXT | 最多 64KB | 中等文本 |
| LONGTEXT | 最多 4GB | 大文本（全文、表格内容） |
| JSON | 变长 | 结构化配置 |
| TINYINT | 0-255 | 布尔标志 |
| INT | ±21亿 | 序号、计数 |
| BIGINT | ±922亿亿 | 文件大小 |
| DATETIME | 日期时间 | 时间戳 |
| ENUM | 枚举值 | 固定选项 |

---

*文档版本: 2.0.0 | 最后更新: 2026-06 | 以 model/tables.py 为权威来源*
