"""ORM 模型定义：对应 design.md 中的所有关系数据库表。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    event,
    func,
)
from sqlalchemy.dialects.mysql import JSON, LONGTEXT, MEDIUMBLOB, TINYINT
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


class Base(DeclarativeBase):
    pass


class SchemaMeta(Base):
    """数据库 schema 版本与迁移元信息。"""

    __tablename__ = "schema_meta"

    meta_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    meta_value: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisTask(Base):
    """独立分析异步任务；与文件级 analysis_result 的 persist 开关无关。"""

    __tablename__ = "analysis_task"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_analysis_task_status_created", "status", "created_at"),
    )


class AgentConversation(Base):
    """文档研究智能体的持久化会话。"""

    __tablename__ = "agent_conversation"

    conversation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    title_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    title_generation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    question_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    questions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    messages: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    file_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    context_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Bug 48：多实例原子租约锁列（active_turn_id 作为 fencing 令牌）
    active_turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    turn_lock_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    turn_lock_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=func.now(), onupdate=func.now(), index=True
    )

    __table_args__ = (
        Index("ix_agent_conv_lock_exp", "turn_lock_expires_at"),
        Index("idx_ac_updated_created_id", "updated_at", "created_at", "conversation_id"),
    )


class AgentConversationEvent(Base):
    """有序保存智能体会话事件。"""

    __tablename__ = "agent_conversation_event"

    event_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_conversation.conversation_id", ondelete="CASCADE"),
        nullable=False,
    )
    turn_id: Mapped[str] = mapped_column(String(100), nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_agent_conversation_event_order", "conversation_id", "event_id"),
        Index("idx_ace_conv_type_event", "conversation_id", "event_type", "event_id"),
        Index("idx_ace_conv_turn_type", "conversation_id", "turn_id", "event_type"),
    )


class AgentConversationAttachment(Base):
    """按会话归属保存智能体工具产生的图片附件。"""

    __tablename__ = "agent_conversation_attachment"

    attachment_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_conversation.conversation_id", ondelete="CASCADE"),
        nullable=False,
    )
    turn_id: Mapped[str] = mapped_column(String(100), nullable=False)
    tool_call_id: Mapped[str] = mapped_column(String(100), nullable=False)
    file_id: Mapped[str] = mapped_column(String(64), nullable=False)
    page_num: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    image_bytes: Mapped[bytes] = mapped_column(
        LargeBinary().with_variant(MEDIUMBLOB(), "mysql"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=func.now())

    __table_args__ = (
        Index("ix_agent_conversation_attachment_owner", "conversation_id"),
    )


class InvocationLog(Base):
    """业务调用日志；与运行时文本日志分离，便于审计和结果回看。"""

    __tablename__ = "invocation_log"

    log_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    file_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    type_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    request_input: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    parameters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    stage_times: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    token_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    actual_total_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    estimated_total_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actual_calls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_calls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_inv_kind_created", "kind", "created_at", "log_id"),
        Index("ix_inv_status_created", "status", "created_at", "log_id"),
        Index("ix_inv_type_created", "type_id", "created_at", "log_id"),
    )


# ── 0. doc_type 表 ──────────────────────────────────────────

class DocType(Base):
    __tablename__ = "doc_type"

    type_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    type_name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    max_parse_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    default_parser: Mapped[str | None] = mapped_column(String(32), nullable=True)
    enable_embedding: Mapped[int] = mapped_column(TINYINT, nullable=False, default=1)
    is_default: Mapped[int] = mapped_column(TINYINT, default=0)
    is_template: Mapped[int] = mapped_column(TINYINT, default=0)
    parent_type_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 归属项目；NULL = 未分组。项目对「模板 + 其血缘下游」分类，一个 type 属 ≤1 个项目
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[int] = mapped_column(TINYINT, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class Project(Base):
    """项目：对文档类型（模板及其血缘下游）分类的容器。"""

    __tablename__ = "project"

    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class TypeParam(Base):
    """文档类型入参：调用方提交时传入的运行时上下文。

    配置里用 <param>param_key</param> 引用，是继 <search_result>（文档内检索原文）、
    <field_result>（其它字段抽取结果）之后的第三类占位符，承载文档里没有的外部
    信息（当前时间、申报年度等）。

    用 param_key 而非生成式 id 做主键的一半，换来 copy_from / import 时占位符
    无需重映射（对比 extraction_field 的 field_id 需要 A -> A_0002 重映射）。

    不设 enabled 列：字段与规则有 enabled 是因为它们要「执行」，禁用即跳过；
    参数不执行，只是个值。留着会生出「传了被禁用的参数算不算未知 key」这种
    没有好答案的中间态。定义了就用，不要了就删。
    """

    __tablename__ = "type_param"

    type_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    param_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    param_name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 调用方未传时的兜底值
    default_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 1 = 未传且无 default_value 时直接拒绝请求
    required: Mapped[int] = mapped_column(TINYINT, nullable=False, default=0)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


# ── 1. files 表 ─────────────────────────────────────────────

class File(Base):
    __tablename__ = "files"

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    type_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    file_name: Mapped[str] = mapped_column(String(512), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, default=0)
    parser: Mapped[str | None] = mapped_column(String(32), nullable=True)
    mineru_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Bug 23：MinerU 异步任务参数指纹，防跨参数/跨服误续接
    mineru_task_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 提交解析时传入的入参快照（默认值 <- 传入值覆盖后的完整结果）。
    # 存合并后的完整快照而非仅传入部分：retry 天然沿用当时的值，事后也能查到
    # 那一次跑用的到底是什么。代价是改了参数默认值后 retry 不会用新默认值——
    # 可复现性在这里优先于时效性。
    input_params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 本次执行实际使用的完整配置快照，避免排队期间配置变更影响运行。
    config_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    create_time: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    start_parsing_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_parsing_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    start_tableing_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_tableing_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    start_chunking_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_chunking_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    start_embedding_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_embedding_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    start_extracting_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_extracting_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    start_analyzing_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_analyzing_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    progress: Mapped[str] = mapped_column(String(32), default="parsing")
    # Bug 13 阶段 1：轻量租约、重试起始阶段与运行版本列（不引入 job_run 多版本表）
    retry_from_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_stable_progress: Mapped[str | None] = mapped_column(String(32), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    run_version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    parsing_substage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_files_type_id", "type_id"),
        Index("ix_files_progress_create", "progress", "create_time", "file_id"),
        Index("ix_files_type_progress_create", "type_id", "progress", "create_time", "file_id"),
        Index("ix_files_create", "create_time", "file_id"),
    )


# ── 2. file_content 表 ──────────────────────────────────────

class FileContent(Base):
    __tablename__ = "file_content"

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    file_content: Mapped[str] = mapped_column(LONGTEXT, nullable=False)
    middle_json: Mapped[str | None] = mapped_column(LONGTEXT, nullable=True)
    page_mapping: Mapped[list | None] = mapped_column(JSON, nullable=True)


# ── 3. file_table 表 ────────────────────────────────────────

class FileTable(Base):
    __tablename__ = "file_table"

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    table_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    total_table: Mapped[int] = mapped_column(Integer, default=0)
    table_name: Mapped[str] = mapped_column(String(500), default="")
    table_content: Mapped[str] = mapped_column(LONGTEXT, nullable=False)
    start_pos: Mapped[int] = mapped_column(Integer, default=0)  # 原文起始位置
    end_pos: Mapped[int] = mapped_column(Integer, default=0)    # 原文结束位置
    page_num: Mapped[str | None] = mapped_column(String(20), nullable=True, default="")


# ── 4. file_chunk 表 ────────────────────────────────────────

class FileChunk(Base):
    __tablename__ = "file_chunk"

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    chunk_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    total_chunks: Mapped[int] = mapped_column(Integer, default=0)
    chunk_content: Mapped[str] = mapped_column(Text, nullable=False)
    start_pos: Mapped[int] = mapped_column(Integer, default=0)  # 原文起始位置
    end_pos: Mapped[int] = mapped_column(Integer, default=0)    # 原文结束位置
    page_num: Mapped[str | None] = mapped_column(String(20), nullable=True, default="")


# ── 5. extraction_field 表 ──────────────────────────────────

class ExtractionField(Base):
    __tablename__ = "extraction_field"

    field_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    type_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    latest_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    default_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    field_name: Mapped[str] = mapped_column(String(200), nullable=False)
    source_type: Mapped[str] = mapped_column(
        Enum("table", "text", "vl", name="source_type_enum"), nullable=False
    )
    enabled: Mapped[int] = mapped_column(TINYINT, default=1)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    # 进阶字段：1=依赖前序普通字段的进阶字段，0=普通字段（NULL/0 视为普通）
    is_advanced: Mapped[int] = mapped_column(TINYINT, nullable=False, default=0)
    # 进阶字段引用的普通字段 ID 列表（服务端由占位符/page_source_field 扫描汇总）
    depend_fields: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 该字段调用模型时覆盖全局 extra_params
    extra_params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 是否走 LLM 二次抽取；0 表示跳过 LLM 直接返回检索原文（仅 text/table 生效，NULL/1 视为启用）
    use_llm: Mapped[int] = mapped_column(TINYINT, default=1)
    # 空值重试次数为首次之外的追加次数。
    empty_retry_enabled: Mapped[bool] = mapped_column(TINYINT, nullable=False, default=False)
    empty_retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
    # 表格类专用
    table_name_pattern: Mapped[str | None] = mapped_column(String(500), nullable=True)
    table_match_type: Mapped[str | None] = mapped_column(
        Enum("exact", "fuzzy", "contains", "llm", name="table_match_type_enum"),
        nullable=True,
    )
    table_match_keywords: Mapped[list | None] = mapped_column(JSON, nullable=True)
    table_match_max_results: Mapped[int | None] = mapped_column(Integer, nullable=True)
    table_system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # LLM 匹配方式下的自定义匹配提示词（空=用 service/match_prompts.py 的默认模板）
    table_match_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    table_extract_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 文本类专用
    search_type: Mapped[str | None] = mapped_column(
        Enum("context", "section", "rule", "chunk_db", "bm25", "vector_db", "page", "hybrid", name="search_type_enum"),
        nullable=True,
    )
    search_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    text_system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    text_extract_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # VL 类专用
    vl_method: Mapped[str | None] = mapped_column(
        Enum("vl_model", "vl_progressive", "vl_locate", name="vl_method_enum"),
        nullable=True,
    )
    vl_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    vl_system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    vl_extract_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_extraction_field_type_id", "type_id"),
    )


# ── 6. analysis_rule 表 ─────────────────────────────────────

class AnalysisRule(Base):
    __tablename__ = "analysis_rule"

    rule_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    type_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    latest_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    default_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_name: Mapped[str] = mapped_column(String(200), nullable=False)
    rule_type: Mapped[str] = mapped_column(
        Enum("judge", "calc", "custom", name="rule_type_enum"), nullable=False
    )
    expression: Mapped[str] = mapped_column(Text, nullable=False)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    depend_fields: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 该规则调用模型时覆盖全局 analysis.extra_params
    extra_params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    web_search: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 自定义规则专用：格式化输出开关 + 字段树
    is_formatted: Mapped[int] = mapped_column(TINYINT, nullable=False, default=0)
    output_schema: Mapped[list | None] = mapped_column(JSON, nullable=True)
    enabled: Mapped[int] = mapped_column(TINYINT, default=1)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_analysis_rule_type_id", "type_id"),
    )


class ExtractionFieldVersion(Base):
    """字段配置版本；extraction_field 保留稳定 ID 与当前最新配置。"""

    __tablename__ = "extraction_field_version"

    field_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("extraction_field.field_id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    type_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    config: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("ix_extraction_field_version_type_id", "type_id"),)


class AnalysisRuleVersion(Base):
    """分析规则版本；analysis_rule 保留稳定 ID 与当前最新配置。"""

    __tablename__ = "analysis_rule_version"

    rule_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("analysis_rule.rule_id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    type_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    config: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("ix_analysis_rule_version_type_id", "type_id"),)


# ── 8. extraction_result 表 ─────────────────────────────────

class ExtractionResult(Base):
    __tablename__ = "extraction_result"

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    field_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    field_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # LONGTEXT 而非 TEXT：TEXT 上限 65535 字节，utf8mb4 中文只能存约 21845 字，
    # 而 page 检索 + use_llm=0 会把整章原文直接当字段值落库（max_length 默认 30000
    # 字符即已超限）。字符与字节的单位错配曾导致 2026-07-28 线上 DataError 1406。
    extracted_value: Mapped[str] = mapped_column(LONGTEXT, default="")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_refs: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # 参考块列表
    # 模型自报的参考页码 int[]（text/table 的 LLM 输出 pages 字段）。
    # 存量行为 NULL——老数据的值在 source_refs["_model_pages"] 里，
    # 读取一律走 read_model_pages() 兼容，不要直读本列。
    model_pages: Mapped[list | None] = mapped_column(JSON, nullable=True)
    token_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Bug 14：执行版本隔离列（与 files.run_version 对齐，避免旧执行器覆盖新结果）
    run_version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )


# ── 9. analysis_result 表 ───────────────────────────────────

class AnalysisResult(Base):
    __tablename__ = "analysis_result"

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    rule_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    rule_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # LONGTEXT：judge/calc/custom 规则通过 <field_result> 引用字段值，
    # is_formatted 的 JSON 输出会把超长字段值带进结果，TEXT 装不下。
    result_value: Mapped[str] = mapped_column(LONGTEXT, default="")
    input_values: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_refs: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # 依赖字段的参考块
    token_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Bug 14：执行版本隔离列（与 files.run_version 对齐，避免旧执行器覆盖新结果）
    run_version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )


# ── 10. pending_cleanup 表 ──────────────────────────────────

class PendingCleanup(Base):
    """外部资源待清理清单：随 DB 删除事务原子写入，提交后异步执行并支持失败重试。"""

    __tablename__ = "pending_cleanup"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    file_id: Mapped[str] = mapped_column(String(64), nullable=False)
    target: Mapped[str] = mapped_column(String(32), nullable=False)  # 'milvus' / 'pdf'
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_pending_cleanup_status", "status", "created_at"),
        Index("ix_pending_cleanup_file", "file_id", "target"),
    )


@event.listens_for(Session, "before_flush")
def _snapshot_new_config_rows(session: Session, _flush_context, _instances) -> None:
    """确保通过复制、导入或集成代码创建的配置自动生成首个版本快照。"""
    pending_fields = {
        (row.field_id, row.version)
        for row in session.new
        if isinstance(row, ExtractionFieldVersion)
    }
    pending_rules = {
        (row.rule_id, row.version)
        for row in session.new
        if isinstance(row, AnalysisRuleVersion)
    }
    for row in list(session.new):
        if isinstance(row, ExtractionField):
            version = max(1, int(getattr(row, "latest_version", 1) or 1))
            key = (row.field_id, version)
            if key not in pending_fields:
                config = _new_row_config_snapshot(row, version)
                session.add(ExtractionFieldVersion(
                    field_id=row.field_id,
                    version=version,
                    type_id=row.type_id or "default",
                    config=config,
                ))
                pending_fields.add(key)
        elif isinstance(row, AnalysisRule):
            version = max(1, int(getattr(row, "latest_version", 1) or 1))
            key = (row.rule_id, version)
            if key not in pending_rules:
                config = _new_row_config_snapshot(row, version)
                session.add(AnalysisRuleVersion(
                    rule_id=row.rule_id,
                    version=version,
                    type_id=row.type_id or "default",
                    config=config,
                ))
                pending_rules.add(key)


def _new_row_config_snapshot(row: Any, version: int) -> dict:
    """读取新 ORM 对象配置，同时应用尚未 flush 的 SQLAlchemy 列默认值。"""
    excluded = {"latest_version", "default_version", "created_at", "updated_at"}
    config = {}
    for column in row.__table__.columns:
        if column.key in excluded:
            continue
        value = getattr(row, column.key, None)
        if value is None and column.default is not None:
            value = column.default.arg
            if callable(value):
                value = value()
        config[column.key] = value
    config["type_id"] = row.type_id or "default"
    config["version"] = version
    return config
