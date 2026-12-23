"""Pydantic v2 请求/响应模型。"""

from __future__ import annotations

import math
import re
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_serializer,
    model_validator,
)
from service.text_matching import compile_keyword
from utils.config import merge_extra_params
from utils.model_config import ModelConfigRequest


# ── 可复用参数边界与校验助手 ────────────────────────────────

_FILE_ID_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"
_FILE_ID_RE = re.compile(_FILE_ID_PATTERN)
# field_id / rule_id / type_id 兼容历史中文字符，仅拦截空白与控制字符
_NO_WS_CTRL_PATTERN = r"^[^\s\x00-\x1f\x7f]+$"


def _reject_bool_numeric(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("数值参数不能为布尔值")
    return value


def _ensure_finite_float(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("数值参数必须是有限实数（不允许 NaN/Infinity）")
    return value


SafeId = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=_FILE_ID_PATTERN),
]
CompatFieldId = Annotated[
    str,
    Field(min_length=1, max_length=100, pattern=_NO_WS_CTRL_PATTERN),
]
CompatTypeId = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=_NO_WS_CTRL_PATTERN),
]
FiniteFloat = Annotated[
    float,
    BeforeValidator(_reject_bool_numeric),
    AfterValidator(_ensure_finite_float),
]


def bounded_dict_validator(max_keys: int, max_str_len: int):
    """生成限制字典键数、数组长度、嵌套深度与字符串长度的校验器（防巨包/OOM）。"""

    def _walk(value: Any, path: str, depth: int) -> None:
        if depth > 12:
            raise ValueError(f"{path} 嵌套层级过深（上限 12）")
        if isinstance(value, str):
            if len(value) > max_str_len:
                raise ValueError(f"{path} 字符串长度不能超过 {max_str_len} 字符")
        elif isinstance(value, dict):
            if len(value) > max_keys:
                raise ValueError(f"{path} 键数量不能超过 {max_keys}")
            for k, v in value.items():
                if isinstance(k, str) and len(k) > 256:
                    raise ValueError(f"{path} 键名长度不能超过 256 字符")
                _walk(v, f"{path}.{k}", depth + 1)
        elif isinstance(value, list):
            if len(value) > max_keys:
                raise ValueError(f"{path} 数组元素数量不能超过 {max_keys}")
            for idx, item in enumerate(value):
                _walk(item, f"{path}[{idx}]", depth + 1)

    def _validate(value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("参数必须是对象")
        if len(value) > max_keys:
            raise ValueError(f"对象键数量不能超过 {max_keys}")
        for k, v in value.items():
            if isinstance(k, str) and len(k) > 256:
                raise ValueError("对象键名长度不能超过 256 字符")
            _walk(v, str(k), 1)
        return value

    return _validate


_VALIDATE_RUN_DICT = bounded_dict_validator(500, 200_000)
_VALIDATE_RUN_RULE_VERSIONS = bounded_dict_validator(500, 200)
_VALIDATE_TEST_DICT = bounded_dict_validator(200, 200_000)


# ── 通用响应包装 ────────────────────────────────────────────

class ResponseWrapper(BaseModel):
    code: int = 200
    message: str = "success"
    data: Any = None


ConfigVersionNumber = Annotated[StrictInt, Field(ge=1)]
ConfigVersionMap = Dict[str, ConfigVersionNumber]


class ConfigDefaultVersionRequest(BaseModel):
    version: Optional[ConfigVersionNumber]


class ConfigVersionNameRequest(BaseModel):
    name: str = Field(..., max_length=200)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        return value.strip()


# ── 文档类型 ────────────────────────────────────────────────

ParserLiteral = Literal["mineru", "pymupdf"]


def _normalize_optional_parser(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip().lower()
        return cleaned or None
    return value


class DocTypeCreate(BaseModel):
    type_id: str = Field(..., pattern=r"^[a-zA-Z0-9_-]+$", max_length=64)
    type_name: str = Field(..., max_length=200)
    description: Optional[str] = None
    max_parse_pages: Optional[int] = Field(None, ge=1)
    default_parser: Optional[ParserLiteral] = None
    enable_embedding: int = Field(1, ge=0, le=1)
    enabled: int = Field(1, ge=0, le=1)
    # 归属项目；仅新建（upsert 建档分支）生效，更新已存在类型时忽略。None = 未分组
    project_id: Optional[str] = None

    @field_validator("default_parser", mode="before")
    @classmethod
    def _clean_default_parser(cls, value: Any) -> Any:
        return _normalize_optional_parser(value)


class DocTypeResponse(BaseModel):
    type_id: str
    type_name: str
    description: Optional[str] = None
    max_parse_pages: Optional[int] = None
    default_parser: Optional[str] = None
    enable_embedding: int = 1
    is_default: int = 0
    enabled: int = 1
    is_template: int = 0
    parent_type_id: Optional[str] = None
    project_id: Optional[str] = None
    project_name: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class CopyConfigsRequest(BaseModel):
    """从源类型复制配置到目标类型。

    field_ids / rule_ids 不传或为 null 表示全部复制；空数组表示不复制；
    on_conflict 决定目标类型已有同源 field_id/rule_id 副本时的行为。
    """
    source_type_id: CompatTypeId
    field_ids: Optional[List[CompatFieldId]] = Field(None, max_length=500)
    rule_ids: Optional[List[CompatFieldId]] = Field(None, max_length=500)
    on_conflict: str = Field("rename", pattern=r"^(skip|rename)$")


class CopyConfigsResponse(BaseModel):
    copied_fields: int = 0
    skipped_fields: int = 0
    copied_rules: int = 0
    skipped_rules: int = 0
    # 入参按 param_key 整表复制（同名覆盖），没有 skipped 一说
    copied_params: int = 0
    missing_dependencies: List[str] = []


class ExportFieldItem(BaseModel):
    """导出格式的字段项（不含 type_id / field_id / 时间戳）。"""
    field_id: CompatFieldId
    field_name: str = Field(..., max_length=200)
    source_type: str
    enabled: int = Field(1, ge=0, le=1)
    priority: int = 0
    use_llm: int = Field(1, ge=0, le=1)
    empty_retry_enabled: bool = False
    empty_retry_count: int = Field(2, ge=1, le=5)
    is_advanced: int = Field(0, ge=0, le=1)
    depend_fields: Optional[List[CompatFieldId]] = Field(None, max_length=200)
    extra_params: Optional[Dict[str, Any]] = None
    table_name_pattern: Optional[str] = Field(None, max_length=500)
    table_match_type: Optional[str] = None
    table_match_keywords: Optional[List[Annotated[str, Field(max_length=256)]]] = Field(
        None, max_length=50
    )
    table_match_max_results: Optional[int] = Field(None, ge=0, le=200)
    table_system_prompt: Optional[str] = Field(None, max_length=100_000)
    table_match_prompt: Optional[str] = Field(None, max_length=100_000)
    table_extract_prompt: Optional[str] = Field(None, max_length=100_000)
    search_type: Optional[str] = None
    search_config: Optional[Dict[str, Any]] = None
    text_system_prompt: Optional[str] = Field(None, max_length=100_000)
    text_extract_prompt: Optional[str] = Field(None, max_length=100_000)
    vl_method: Optional[str] = None
    vl_config: Optional[Dict[str, Any]] = None
    vl_system_prompt: Optional[str] = Field(None, max_length=100_000)
    vl_extract_prompt: Optional[str] = Field(None, max_length=100_000)

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value):
        if value is not None:
            merge_extra_params(value)
        return value


class ExportRuleItem(BaseModel):
    """导出格式的规则项。depend_fields 用 field_name 列表，便于跨环境恢复。"""
    rule_id: CompatFieldId
    rule_name: str = Field(..., max_length=200)
    rule_type: str
    expression: str = Field(..., max_length=100_000)
    system_prompt: Optional[str] = Field(None, max_length=100_000)
    web_search: Optional[Dict[str, Any]] = None
    extra_params: Optional[Dict[str, Any]] = None
    is_formatted: int = Field(0, ge=0, le=1)
    output_schema: Optional[List[Dict[str, Any]]] = None
    depend_field_names: List[str] = Field(default_factory=list, max_length=200)
    enabled: int = Field(1, ge=0, le=1)
    priority: int = 0

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value):
        if value is not None:
            merge_extra_params(value)
        return value


class TypeParamItem(BaseModel):
    """文档类型入参的读取形态。"""
    param_key: str
    param_name: str
    description: Optional[str] = None
    default_value: Optional[str] = None
    required: int = 0
    priority: int = 0


class TypeParamUpsert(BaseModel):
    """按 param_key upsert 一条入参定义。

    param_key 限制为 [A-Za-z0-9_]：它要出现在 <param>key</param> 里，允许尖括号
    或空白会让占位符正则的行为变得难以预料。
    """
    param_key: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_]+$")
    param_name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    default_value: Optional[str] = None
    required: int = Field(0, ge=0, le=1)
    priority: int = 0


class ExportPayload(BaseModel):
    """导出/导入的整体载荷。"""
    type_id: CompatTypeId
    type_name: str = Field(..., max_length=200)
    description: Optional[str] = None
    max_parse_pages: Optional[int] = Field(None, ge=1)
    default_parser: Optional[ParserLiteral] = None
    enable_embedding: int = Field(1, ge=0, le=1)
    version: int = 1
    params: List[TypeParamItem] = Field(default_factory=list, max_length=200)
    fields: List[ExportFieldItem] = Field(default_factory=list, max_length=500)
    rules: List[ExportRuleItem] = Field(default_factory=list, max_length=500)

    @field_validator("default_parser", mode="before")
    @classmethod
    def _clean_default_parser(cls, value: Any) -> Any:
        return _normalize_optional_parser(value)


class ImportConfigsRequest(BaseModel):
    """从 JSON 载荷导入到目标类型。

    target_type_id 为空则使用 payload.type_id；
    create_type_if_missing=true 时若目标类型不存在则自动创建。
    """
    payload: ExportPayload
    target_type_id: Optional[CompatTypeId] = None
    create_type_if_missing: bool = True
    on_conflict: str = Field("rename", pattern=r"^(skip|rename)$")


class ImportConfigsResponse(BaseModel):
    target_type_id: str
    created_type: bool = False
    copied_fields: int = 0
    skipped_fields: int = 0
    copied_rules: int = 0
    skipped_rules: int = 0
    missing_dependencies: List[str] = []


class DocTypeBatchDeleteRequest(BaseModel):
    type_ids: List[CompatTypeId] = Field(..., min_length=1, max_length=50)
    force: bool = False


class ProjectCreate(BaseModel):
    """创建/改名项目（按 project_id upsert）。"""
    project_id: str = Field(..., pattern=r"^[a-zA-Z0-9_-]+$", max_length=64)
    project_name: str = Field(..., max_length=200)
    description: Optional[str] = None


class ProjectResponse(BaseModel):
    project_id: str
    project_name: str
    description: Optional[str] = None
    type_count: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class BatchAssignProjectRequest(BaseModel):
    """批量把类型归入项目；project_id 为 None 表示移出（未分组）。

    归类会级联到每个 type_id 的血缘下游（服务端计算），default 类型不受影响。
    """
    type_ids: List[CompatTypeId] = Field(..., min_length=1, max_length=100)
    project_id: Optional[str] = None


# ── 文件相关 ────────────────────────────────────────────────

class FileStatusResponse(BaseModel):
    file_id: str
    file_name: str
    file_size: int
    progress: str
    parsing_substage: Optional[str] = None
    type_id: str = "default"
    error: Optional[str] = None
    create_time: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class FileTableItem(BaseModel):
    file_id: str
    table_index: int
    total_table: int
    table_name: str
    table_content: str
    page_num: Optional[str] = None


class FileChunkItem(BaseModel):
    file_id: str
    chunk_id: str
    chunk_index: int
    total_chunks: int
    chunk_content: str
    page_num: Optional[str] = None


class FileContextQueryRequest(BaseModel):
    """文件片段上下文查询请求。"""
    file_id: SafeId
    query: str = Field(..., min_length=1, max_length=2000)
    query_type: str = Field("keyword", pattern=r"^(keyword|text_fragment)$")
    context_before: int = Field(200, ge=0, le=5000)
    context_after: int = Field(200, ge=0, le=5000)
    max_matches: int = Field(200, ge=1, le=500)
    case_sensitive: bool = False
    include_all_chunks: bool = True

    @field_validator("file_id", "query")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class FileContextMatchItem(BaseModel):
    match_index: int
    keyword: str
    position: int
    match_start_pos: int
    match_end_pos: int
    context_start_pos: int
    context_end_pos: int
    context: str
    page_num: str = ""
    bboxes: List[Dict[str, Any]] = Field(default_factory=list)


class FileContextChunkItem(BaseModel):
    file_id: str
    chunk_id: str
    chunk_index: int
    total_chunks: int
    chunk_content: str
    start_pos: int
    end_pos: int
    page_num: str = ""
    hit: bool = False
    hit_count: int = 0


class FileContextQueryResponse(BaseModel):
    file_id: str
    query: str
    query_type: str
    matched: bool
    match_count: int
    truncated: bool = False
    matches: List[FileContextMatchItem] = Field(default_factory=list)
    chunks: List[FileContextChunkItem] = Field(default_factory=list)


# ── 字段提取配置 ────────────────────────────────────────────

class SourceTypeEnum(str, Enum):
    table = "table"
    text = "text"
    vl = "vl"


class TableMatchTypeEnum(str, Enum):
    exact = "exact"
    fuzzy = "fuzzy"
    contains = "contains"
    llm = "llm"


class SearchTypeEnum(str, Enum):
    context = "context"
    section = "section"
    rule = "rule"
    chunk_db = "chunk_db"
    bm25 = "bm25"
    vector_db = "vector_db"
    page = "page"
    hybrid = "hybrid"


class VLMethodEnum(str, Enum):
    vl_model = "vl_model"
    vl_progressive = "vl_progressive"
    vl_locate = "vl_locate"


class VLConfig(BaseModel):
    """VL 抽取数值参数强校验模型，保留 page_range / field_hints / 模板等扩展字段。"""

    model_config = ConfigDict(extra="allow")

    max_concurrent: int = Field(4, ge=1, le=32)
    batch_size: int = Field(2, ge=1, le=10)
    grid_pages: int = Field(4, ge=1, le=16)
    grid_cols: int = Field(2, ge=1, le=6)
    thumb_scale: float = Field(0.5, gt=0.1, le=2.0)
    max_pixels: int = Field(4_000_000, ge=100_000, le=16_000_000)
    key_pages_limit: int = Field(5, ge=1, le=20)
    fallback_pages: int = Field(2, ge=0, le=10)
    max_pages: int = Field(30, ge=1, le=100)
    max_batches: int = Field(60, ge=1, le=200)

    @field_validator(
        "max_concurrent",
        "batch_size",
        "grid_pages",
        "grid_cols",
        "max_pixels",
        "key_pages_limit",
        "fallback_pages",
        "max_pages",
        "max_batches",
        mode="before",
    )
    @classmethod
    def reject_bool_for_int(cls, v):
        if isinstance(v, bool):
            raise ValueError("VL 配置整数参数不能为布尔值")
        return v

    @field_validator("thumb_scale", mode="before")
    @classmethod
    def reject_bool_for_float(cls, v):
        if isinstance(v, bool):
            raise ValueError("VL 配置 thumb_scale 不能为布尔值")
        return v


def _validate_vl_config_templates_for_method(
    config: Dict[str, Any], method: Any
) -> None:
    """按 vl_method 校验模板占位符。"""
    method_val = method.value if isinstance(method, Enum) else method
    if method_val == VLMethodEnum.vl_progressive.value:
        tpl = config.get("batch_prompt_template")
        if tpl:
            required = ["{field_hints}", "{page_label}", "{total_pages}", "{history}"]
            missing = [r for r in required if r not in tpl]
            if missing:
                raise ValueError(f"batch_prompt_template 缺少占位符 {missing}")
    elif method_val == VLMethodEnum.vl_locate.value:
        tpl = config.get("locate_prompt_template")
        if tpl:
            required = [
                "{field_hints}",
                "{page_labels}",
                "{position_map}",
                "{grid_rows}",
                "{grid_cols}",
            ]
            missing = [r for r in required if r not in tpl]
            if missing:
                raise ValueError(f"locate_prompt_template 缺少占位符 {missing}")


def validate_vl_config_dict(
    v: Dict[str, Any], method: Any = None
) -> Dict[str, Any]:
    """校验 vl_config 数值边界与模板占位符，保留原始键不注入多余默认值。"""
    if not isinstance(v, dict):
        raise ValueError("vl_config 必须是对象")
    VLConfig.model_validate(v)
    if method is not None:
        _validate_vl_config_templates_for_method(v, method)
    return v


def _validate_bm25_config(config: Dict[str, Any]) -> None:
    """校验 BM25 的数值参数，避免配置错误在抽取任务中才暴露。"""
    top_k = config.get("top_k", config.get("max_results"))
    if top_k is not None and (
        isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1 or top_k > 200
    ):
        raise ValueError("BM25 top_k 必须是 1 到 200 之间的整数")

    for name, default in (("k1", 1.5), ("b", 0.75)):
        value = config.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"BM25 {name} 必须是有限数字")
        if name == "k1" and value <= 0:
            raise ValueError("BM25 k1 必须大于 0")
        if name == "b" and not 0 <= value <= 1:
            raise ValueError("BM25 b 必须在 0 到 1 之间")


class ExtractionFieldCreate(BaseModel):
    field_id: CompatFieldId
    type_id: CompatTypeId = "default"
    version: Optional[ConfigVersionNumber] = Field(
        None, description="缺省时新增下一版本；指定时更新该版本"
    )
    version_name: Optional[str] = Field(None, max_length=200, exclude=True)
    expected_updated_at: Optional[datetime] = Field(
        None, exclude=True, description="可选乐观锁：仅当当前配置 updated_at 一致时允许更新"
    )
    field_name: str = Field(..., max_length=200)
    source_type: SourceTypeEnum
    enabled: int = Field(1, ge=0, le=1)
    priority: int = 0
    # 0=跳过 LLM 直接返回检索原文（仅 text/table 生效）；须早于 *_extract_prompt 声明，供其校验器读取
    use_llm: int = Field(1, ge=0, le=1)
    empty_retry_enabled: bool = False
    empty_retry_count: int = Field(2, ge=1, le=5)
    # 表格类
    table_name_pattern: Optional[str] = Field(None, max_length=500)
    table_match_type: Optional[TableMatchTypeEnum] = None
    table_match_keywords: Optional[List[Annotated[str, Field(max_length=256)]]] = Field(
        None, max_length=50
    )
    # 0 表示不限制匹配条数（与 extraction_service 语义对齐）
    table_match_max_results: Optional[int] = Field(None, ge=0, le=200)
    table_system_prompt: Optional[str] = Field(None, max_length=100_000)
    # LLM 匹配方式下的自定义匹配提示词；须晚于 table_match_type 声明，供其校验器读取
    table_match_prompt: Optional[str] = Field(None, max_length=100_000)
    table_extract_prompt: Optional[str] = Field(None, max_length=100_000)
    # 文本类
    search_type: Optional[SearchTypeEnum] = None
    search_config: Optional[Dict[str, Any]] = None
    text_system_prompt: Optional[str] = Field(None, max_length=100_000)
    text_extract_prompt: Optional[str] = Field(None, max_length=100_000)
    # VL 类
    vl_method: Optional[VLMethodEnum] = None
    vl_config: Optional[Dict[str, Any]] = None
    vl_system_prompt: Optional[str] = Field(None, max_length=100_000)
    vl_extract_prompt: Optional[str] = Field(None, max_length=100_000)
    # 进阶字段标志与依赖（depend_fields 服务端会按实际配置重算覆盖）
    is_advanced: int = Field(0, ge=0, le=1)
    depend_fields: Optional[List[CompatFieldId]] = Field(None, max_length=200)
    extra_params: Optional[Dict[str, Any]] = None

    @field_validator("version_name")
    @classmethod
    def strip_version_name(cls, value: Optional[str]) -> Optional[str]:
        return value.strip() if value is not None else None

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value):
        if value is not None:
            merge_extra_params(value)
        return value

    @field_validator("table_match_keywords")
    @classmethod
    def validate_table_match_keywords(cls, v, info):
        if cls.__name__ == "ExtractionFieldCreate" and info.data.get("table_match_type") != TableMatchTypeEnum.llm:
            for keyword in v or []:
                compile_keyword(keyword)
        return v

    @field_validator("text_extract_prompt")
    @classmethod
    def validate_text_prompt(cls, v, info):
        if cls.__name__ != "ExtractionFieldCreate":
            return v
        if info.data.get("use_llm") == 0:
            return v
        if info.data.get("source_type") == SourceTypeEnum.text and v:
            if not re.search(r"<search_result>.+?</search_result>", v):
                raise ValueError("text_extract_prompt 必须包含至少一个 <search_result>标签</search_result> 占位符")
        return v

    @field_validator("table_extract_prompt")
    @classmethod
    def validate_table_prompt(cls, v, info):
        if cls.__name__ != "ExtractionFieldCreate":
            return v
        if info.data.get("use_llm") == 0:
            return v
        if info.data.get("source_type") == SourceTypeEnum.table and v:
            if not re.search(r"<search_result>.+?</search_result>", v):
                raise ValueError("table_extract_prompt 必须包含至少一个 <search_result>标签</search_result> 占位符")
        return v

    @field_validator("table_match_prompt")
    @classmethod
    def validate_table_match_prompt(cls, v, info):
        """LLM 匹配的自定义模板必须含 {table_list}，否则模型看不到候选表格。"""
        if cls.__name__ != "ExtractionFieldCreate":
            return v
        if not v or not v.strip():
            return v
        if info.data.get("table_match_type") != TableMatchTypeEnum.llm:
            return v
        if "{table_list}" not in v:
            raise ValueError("table_match_prompt 必须包含 {table_list} 占位符")
        return v

    @field_validator("search_config")
    @classmethod
    def validate_section_match_prompt(cls, v, info):
        """章节 LLM 匹配的自定义模板必须含 {section_list}。"""
        if cls.__name__ != "ExtractionFieldCreate":
            return v
        if not isinstance(v, dict):
            return v
        if cls.__name__ == "ExtractionFieldCreate" and v.get("ignore_whitespace") is not None and not isinstance(v.get("ignore_whitespace"), bool):
            raise ValueError("ignore_whitespace 必须是布尔值")
        search_type = info.data.get("search_type")
        if getattr(search_type, "value", search_type) == SearchTypeEnum.bm25.value:
            _validate_bm25_config(v)
        if cls.__name__ == "ExtractionFieldCreate":
            section_type = v.get("section_match_type") or v.get("match_type")
            if section_type != "llm":
                regex_values = list(v.get("keywords") or [])
                if v.get("section_pattern"):
                    regex_values.append(v["section_pattern"])
                for value in regex_values:
                    if isinstance(value, str) and value:
                        compile_keyword(value)
        tpl = v.get("section_match_prompt")
        if not isinstance(tpl, str) or not tpl.strip():
            return v
        match_type = v.get("section_match_type") or v.get("match_type")
        if match_type != "llm":
            return v
        if "{section_list}" not in tpl:
            raise ValueError("section_match_prompt 必须包含 {section_list} 占位符")
        return v

    @model_validator(mode="after")
    def validate_hybrid_search_config(self):
        """校验混合检索的策略、通道类型与顺序配置。"""
        if self.__class__.__name__ != "ExtractionFieldCreate":
            return self
        if self.search_type != SearchTypeEnum.hybrid:
            return self
        if self.use_llm != 0:
            prompt = self.table_extract_prompt if self.source_type == SourceTypeEnum.table else self.text_extract_prompt
            if not isinstance(prompt, str) or "<search_result>混合检索结果</search_result>" not in prompt:
                raise ValueError("hybrid 模式的提取提示词必须包含 <search_result>混合检索结果</search_result>")
        config = self.search_config or {}
        strategy = config.get("strategy")
        if strategy not in {"union", "fallback"}:
            raise ValueError("hybrid search_config.strategy 必须是 union 或 fallback")
        items = config.get("items")
        if not isinstance(items, list) or not items:
            raise ValueError("hybrid search_config.items 必须是非空数组")
        seen_ids = set()
        vl_count = 0
        allowed_text = {e.value for e in SearchTypeEnum if e not in {SearchTypeEnum.hybrid}}
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("hybrid items 每项必须是对象")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id.strip():
                raise ValueError("hybrid item.id 必填")
            if item_id in seen_ids:
                raise ValueError(f"hybrid item.id 重复: {item_id}")
            seen_ids.add(item_id)
            source_type = item.get("source_type")
            method = item.get("method")
            if source_type not in {"text", "table", "vl"}:
                raise ValueError("hybrid item.source_type 必须是 text、table 或 vl")
            if not isinstance(method, str) or not method.strip():
                raise ValueError("hybrid item.method 必填")
            if not isinstance(item.get("config", {}), dict):
                raise ValueError("hybrid item.config 必须是对象")
            item_config = item.get("config") or {}
            item_method = item.get("method")
            if source_type == "text" and item_method == SearchTypeEnum.bm25.value:
                _validate_bm25_config(item_config)
            should_validate_regex = not (
                item.get("source_type") == "table"
                and (item_config.get("table_match_type") or item_config.get("match_type")) == "llm"
            ) and not (
                item.get("source_type") == "text"
                and item_method == "section"
                and (item_config.get("section_match_type") or item_config.get("match_type")) == "llm"
            )
            if should_validate_regex:
                for keyword in item_config.get("keywords") or item_config.get("table_match_keywords") or []:
                    if isinstance(keyword, str) and keyword:
                        compile_keyword(keyword)
            if should_validate_regex and item_config.get("section_pattern"):
                compile_keyword(item_config["section_pattern"])
            if item_config.get("ignore_whitespace") is not None and not isinstance(item_config["ignore_whitespace"], bool):
                raise ValueError("hybrid item.config.ignore_whitespace 必须是布尔值")
            if source_type == "text" and method not in allowed_text:
                raise ValueError(f"text 混合通道不支持检索方法: {method}")
            if source_type == "table" and method not in {"table_match", "table"}:
                raise ValueError(f"table 混合通道不支持方法: {method}")
            if source_type == "vl":
                vl_count += 1
                if strategy == "union":
                    raise ValueError("union 模式不允许 VL 通道")
                if method not in {m.value for m in VLMethodEnum}:
                    raise ValueError(f"VL 混合通道不支持方法: {method}")
                nested_vl_cfg = item_config.get("vl_config")
                if nested_vl_cfg is not None:
                    validate_vl_config_dict(nested_vl_cfg, method)
                else:
                    validate_vl_config_dict(item_config, method)
        if vl_count > 1:
            raise ValueError("fallback 模式最多允许一个 VL 通道")
        return self

    @field_validator("vl_method")
    @classmethod
    def validate_vl_method_required(cls, v, info):
        if cls.__name__ != "ExtractionFieldCreate":
            return v
        if info.data.get("source_type") == SourceTypeEnum.vl and not v:
            raise ValueError("source_type='vl' 时 vl_method 必填")
        return v

    @field_validator("vl_extract_prompt")
    @classmethod
    def validate_vl_extract_prompt(cls, v, info):
        if cls.__name__ != "ExtractionFieldCreate":
            return v
        if info.data.get("source_type") == SourceTypeEnum.vl:
            if not v:
                raise ValueError("source_type='vl' 时 vl_extract_prompt 必填")
            lower = v.lower()
            if "value" not in lower or "reason" not in lower:
                raise ValueError(
                    "vl_extract_prompt 必须包含 'value' 与 'reason' 关键字（大小写不敏感），"
                    "因为最终要求 VL 先输出 reason 再输出 value，返回 {reason, value} JSON"
                )
        return v

    @field_validator("vl_config")
    @classmethod
    def validate_vl_config_templates(cls, v, info):
        if cls.__name__ != "ExtractionFieldCreate":
            return v
        if v is None:
            return v
        method = info.data.get("vl_method")
        return validate_vl_config_dict(v, method)

    @model_validator(mode="after")
    def validate_required_prompt_by_source_type(self):
        """按 source_type 补齐字段级校验。

        field_validator 默认不在字段未提供时触发，所以补一道 model 层校验。
        """
        if self.__class__.__name__ != "ExtractionFieldCreate":
            return self
        # use_llm=0：text/table 直接返回检索原文，不需要提取提示词（vl 不受影响，恒需 LLM）
        skip_prompt = self.use_llm == 0
        if self.source_type == SourceTypeEnum.table:
            if skip_prompt:
                return self
            prompt = (self.table_extract_prompt or "").strip()
            if not prompt:
                raise ValueError("source_type='table' 时 table_extract_prompt 必填")
            if not re.search(r"<search_result>.+?</search_result>", prompt):
                raise ValueError("table_extract_prompt 必须包含至少一个 <search_result>标签</search_result> 占位符")
        elif self.source_type == SourceTypeEnum.text:
            if skip_prompt:
                return self
            prompt = (self.text_extract_prompt or "").strip()
            if not prompt:
                raise ValueError("source_type='text' 时 text_extract_prompt 必填")
            if not re.search(r"<search_result>.+?</search_result>", prompt):
                raise ValueError("text_extract_prompt 必须包含至少一个 <search_result>标签</search_result> 占位符")
        elif self.source_type == SourceTypeEnum.vl:
            if not self.vl_method:
                raise ValueError("source_type='vl' 时 vl_method 必填")
            if not self.vl_extract_prompt:
                raise ValueError("source_type='vl' 时 vl_extract_prompt 必填")
        return self

    @model_validator(mode="after")
    def validate_query_text_placeholders(self):
        """query_text 检索的每个 query 都必须在提取提示词里有对应占位符。

        replace_search_result_placeholders 按 label 替换，prompt 里没有的
        label 结果会被**静默丢弃**——用户加了同义词却没改 prompt，那一路
        检索白跑且完全不可察，故在此 fail-fast。
        """
        if self.__class__.__name__ != "ExtractionFieldCreate":
            return self
        if self.search_type not in {SearchTypeEnum.vector_db, SearchTypeEnum.bm25}:
            return self
        # use_llm=0 直接返回检索原文，不经占位符替换
        if self.use_llm == 0:
            return self

        config = self.search_config or {}
        raw = config.get("query_text")
        items = raw if isinstance(raw, list) else [raw]
        labels = [i.strip() for i in items if isinstance(i, str) and i.strip()]
        if not labels:
            return self

        prompt = self.text_extract_prompt or ""
        missing = [
            label
            for label in labels
            if f"<search_result>{label}</search_result>" not in prompt
        ]
        if missing:
            raise ValueError(
                f"text_extract_prompt 缺少这些 query_text 的占位符: {missing}。"
                f"每路 query 各需一个 <search_result>查询词</search_result>，"
                f"否则该路检索结果会被静默丢弃"
            )
        return self


class ExtractionFieldResponse(ExtractionFieldCreate):
    version: int = 1
    available_versions: list[int] = Field(default_factory=list)
    default_version: Optional[int] = None
    version_names: Dict[str, Optional[str]] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ── 逻辑分析配置 ────────────────────────────────────────────

class RuleTypeEnum(str, Enum):
    judge = "judge"
    calc = "calc"
    custom = "custom"


class AnalysisRuleCreate(BaseModel):
    rule_id: CompatFieldId
    type_id: CompatTypeId = "default"
    version: Optional[ConfigVersionNumber] = Field(
        None, description="缺省时新增下一版本；指定时更新该版本"
    )
    version_name: Optional[str] = Field(None, max_length=200, exclude=True)
    expected_updated_at: Optional[datetime] = Field(
        None, exclude=True, description="可选乐观锁：仅当当前配置 updated_at 一致时允许更新"
    )
    rule_name: str = Field(..., max_length=200)
    rule_type: RuleTypeEnum
    expression: str = Field(..., max_length=100_000)
    system_prompt: Optional[str] = Field(None, max_length=100_000)
    depend_fields: Optional[List[CompatFieldId]] = Field(None, max_length=200)
    extra_params: Optional[Dict[str, Any]] = None
    web_search: Optional[Dict[str, Any]] = None
    # 自定义规则：格式化输出开关 + 字段树
    is_formatted: int = Field(0, ge=0, le=1)
    output_schema: Optional[List[Dict[str, Any]]] = None
    enabled: int = Field(1, ge=0, le=1)
    priority: int = 0

    @field_validator("version_name")
    @classmethod
    def strip_version_name(cls, value: Optional[str]) -> Optional[str]:
        return value.strip() if value is not None else None

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value):
        if value is not None:
            merge_extra_params(value)
        return value

    @field_validator("expression")
    @classmethod
    def validate_expression(cls, v):
        if v and not re.search(r"<field_result>.+?</field_result>", v):
            raise ValueError("expression 必须包含至少一个 <field_result>字段标识</field_result> 占位符")
        return v

    @model_validator(mode="after")
    def validate_web_search(self):
        """启用网络搜索时校验：judge 或 custom、query 非空、expression 含占位符。"""
        ws = self.web_search
        if ws and ws.get("enabled"):
            if self.rule_type not in (RuleTypeEnum.judge, RuleTypeEnum.custom):
                raise ValueError("仅 judge / custom 类型规则支持网络搜索")
            if not (ws.get("query") or "").strip():
                raise ValueError("启用网络搜索时 query 不能为空")
            if "<web_search_result/>" not in self.expression:
                raise ValueError("启用网络搜索时 expression 必须包含 <web_search_result/> 占位符")
        return self

    @model_validator(mode="after")
    def validate_output_schema_when_formatted(self):
        """custom 且开启格式化时，output_schema 必须存在且结构合法。"""
        if self.rule_type == RuleTypeEnum.custom and self.is_formatted == 1:
            if not self.output_schema:
                raise ValueError("custom 规则开启格式化输出时 output_schema 不能为空")
            from utils.output_schema import OutputSchemaError, validate_output_schema
            try:
                validate_output_schema(self.output_schema)
            except OutputSchemaError as e:
                raise ValueError(f"output_schema 结构非法：{e}")
        return self


class AnalysisRuleResponse(AnalysisRuleCreate):
    version: int = 1
    available_versions: list[int] = Field(default_factory=list)
    default_version: Optional[int] = None
    version_names: Dict[str, Optional[str]] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


# ── 独立逻辑分析 ────────────────────────────────────────────

class AnalysisRunModeEnum(str, Enum):
    sync = "sync"
    async_ = "async"
    stream = "stream"


class CallbackModeEnum(str, Enum):
    """回调粒度：full 保留逐条事件；simple 只发阶段/任务终态。"""

    full = "full"
    simple = "simple"


class AnalysisRunSourceEnum(str, Enum):
    values = "values"   # 字段值由请求 field_values 提供
    file = "file"       # 字段值取自该 file_id 已落库的 extraction_result


class AnalysisRunItem(BaseModel):
    """独立逻辑分析的单组输入。

    `source=values`（默认）时 type_id + field_values 必填、不得传 file_id；
    `source=file` 时 file_id 必填、不得传 field_values，type_id 省略则取
    files.type_id（传了且不一致会在该 item 结果里报错）。
    rule_ids 语义两种模式一致：不传/null=全部启用规则（仅跑依赖被覆盖的）、
    []=不跑、显式点名=只跑指定的且缺依赖字段产出失败结果。
    """

    type_id: Optional[CompatTypeId] = None
    biz_id: str = Field(..., min_length=1, max_length=200)
    field_values: Dict[str, str] = Field(default_factory=dict)
    rule_ids: Optional[List[CompatFieldId]] = Field(None, max_length=200)
    file_id: Optional[SafeId] = None
    # 该 item 的入参实参。不设顶层 params：参数是 type 级配置而 type_id 是 item
    # 级的（异构批次合法），顶层广播必然要面对「这个 key 对 A 有效、对 B 未知」，
    # 无论静默忽略还是报错都要多一条特例规则。
    params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("field_values", mode="before")
    @classmethod
    def validate_field_values_bounds(cls, value: Any) -> Any:
        return _VALIDATE_RUN_DICT(value)

    @field_validator("params")
    @classmethod
    def validate_params_are_scalar(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        """值必须是标量——这条能从请求体直接判断，故走 422 而非 item 级 error。"""
        _VALIDATE_RUN_DICT(value)
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                raise ValueError(f"params.{key} 必须是标量，不支持对象或数组")
        return value

    @field_validator("biz_id")
    @classmethod
    def strip_biz_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("biz_id 不能为空")
        return value


class AnalysisRunRuleResult(BaseModel):
    rule_id: str
    version: int = 1
    rule_name: str
    rule_type: str
    result: str = ""
    reason: str = ""
    input_values: Dict[str, str] = Field(default_factory=dict)
    source_refs: Optional[Dict[str, Any]] = None
    token_usage: Optional[Dict[str, Any]] = None
    success: bool
    index: int
    total: int

    @model_serializer(mode="wrap")
    def omit_uncollected_token_usage(self, handler):
        data = handler(self)
        if self.token_usage is None:
            data.pop("token_usage", None)
        return data


class AnalysisRunItemResult(BaseModel):
    item_index: int
    biz_id: str
    type_id: str
    total: int
    succeeded: int
    failed: int
    results: List[AnalysisRunRuleResult] = Field(default_factory=list)
    # 请求点名了但该类型下不存在的 rule_id；显式点名的禁用规则仍会执行
    unknown_rule_ids: List[str] = Field(default_factory=list)
    # file 模式的 item 级错误（文件不存在 / type_id 不一致 / 无提取结果）；正常为 None
    error: Optional[str] = None


class AnalysisRunResponse(BaseModel):
    total_items: int
    items: List[AnalysisRunItemResult] = Field(default_factory=list)
    token_usage: Optional[Dict[str, Any]] = None

    @model_serializer(mode="wrap")
    def omit_uncollected_token_usage(self, handler):
        data = handler(self)
        if self.token_usage is None:
            data.pop("token_usage", None)
        return data


class AnalysisTaskStatusResponse(BaseModel):
    """独立分析异步任务快照；非完成状态的 result 为 null。"""

    task_id: str = Field(description="异步提交返回的任务编号")
    status: Literal["queued", "analyzing", "complete", "analysis_failed"] = Field(
        description="任务状态：排队 / 执行中 / 完成 / 失败"
    )
    result: Optional[AnalysisRunResponse] = Field(None, description="完整批次结果，仅完成时有值")
    error: Optional[str] = Field(None, description="任务失败原因；单规则失败请查看 result")
    created_at: datetime = Field(description="任务创建时间")
    updated_at: datetime = Field(description="最后状态更新时间")


class AnalysisTaskQueryResponse(ResponseWrapper):
    data: AnalysisTaskStatusResponse


class AnalysisRunRequest(ModelConfigRequest):
    """独立逻辑分析请求；callback_url 可选，仅提供时发送异步回调。"""

    mode: AnalysisRunModeEnum
    source: AnalysisRunSourceEnum = AnalysisRunSourceEnum.values
    persist: bool = False
    callback_url: Optional[AnyHttpUrl] = None
    callback_mode: CallbackModeEnum = CallbackModeEnum.full
    rule_versions: ConfigVersionMap = Field(default_factory=dict)
    items: List[AnalysisRunItem] = Field(..., min_length=1)

    @field_validator("rule_versions", mode="before")
    @classmethod
    def validate_rule_versions_bounds(cls, value: Any) -> Any:
        return _VALIDATE_RUN_RULE_VERSIONS(value)

    @model_validator(mode="after")
    def validate_source_items(self):
        is_file = self.source == AnalysisRunSourceEnum.file
        if self.persist and not is_file:
            raise ValueError("persist=true 仅在 source=file 时可用")

        for item in self.items:
            if is_file:
                if not item.file_id:
                    raise ValueError("source=file 时每个 item 必须提供 file_id")
                if item.field_values:
                    raise ValueError(
                        "source=file 时不能传 field_values（字段值取自库内提取结果）"
                    )
            else:
                if item.file_id:
                    raise ValueError("source=values 时不能传 file_id")
                if not item.type_id:
                    raise ValueError("source=values 时每个 item 必须提供 type_id")
        return self


# ── 提取结果 ────────────────────────────────────────────────

class ExtractionResultItem(BaseModel):
    file_id: str
    field_id: str
    version: int = 1
    field_name: Optional[str] = None
    extracted_value: str
    reason: Optional[str] = None
    # 模型自报参考页（text/table 的 LLM 输出 pages）；VL / use_llm=0 / 模型未返回时为 []
    pages: List[int] = Field(default_factory=list)
    # 可用页码：pages 优先，无则由 source_refs 现算的程序命中页兜底。
    # 键恒存在，值可能为空数组（失败字段 / 无命中 / vl_progressive）
    source_pages: List[int] = Field(default_factory=list)
    source_refs: Optional[Dict[str, Any]] = None
    token_usage: Optional[Dict[str, Any]] = None


class AnalysisResultItem(BaseModel):
    file_id: str
    rule_id: str
    version: int = 1
    rule_name: Optional[str] = None
    rule_type: Optional[str] = None
    result_value: str
    input_values: Optional[Dict[str, str]] = None
    reason: Optional[str] = None
    source_refs: Optional[Dict[str, Any]] = None
    token_usage: Optional[Dict[str, Any]] = None


# ── 调试接口 ────────────────────────────────────────────────

class ExtractionTestRequest(ModelConfigRequest):
    """字段提取调试请求：field_id + file_id 模式 或 完整 config 模式。"""
    file_id: SafeId
    field_id: Optional[CompatFieldId] = None
    version: Optional[ConfigVersionNumber] = None
    config: Optional[Dict[str, Any]] = None
    # 调试用入参；未传的走该类型的 default_value，缺必填一律报错（与正式路径
    # 一致，避免「调试能过、正式跑不了」）
    params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("config", "params", mode="before")
    @classmethod
    def validate_test_dicts(cls, value: Any) -> Any:
        return _VALIDATE_TEST_DICT(value)


class ExtractionTestResponse(BaseModel):
    version: int = 1
    search_results: List[Dict[str, Any]] = []
    llm_input: str = ""
    llm_output: str = ""
    extracted_value: str = ""
    reason: str = ""
    # 模型自报参考页；VL / use_llm=0 / 模型未返回时为 []
    pages: List[int] = Field(default_factory=list)
    # 可用页码：pages 优先，程序命中页兜底，键恒存在
    source_pages: List[int] = Field(default_factory=list)
    # 进阶字段（is_advanced=1）专属：引用解析溯源 {_resolved_refs?, _page_link?}；普通字段为 None
    resolved_refs: Optional[Dict[str, Any]] = None
    # 组合调试的逐通道摘要与真实执行事件，普通字段为 None。
    hybrid: Optional[Dict[str, Any]] = None
    debug_events: Optional[List[Dict[str, Any]]] = None
    token_usage: Optional[Dict[str, Any]] = None


class AnalysisTestRequest(ModelConfigRequest):
    """逻辑分析调试请求：rule_id + file_id 模式 或 完整 config 模式。"""
    file_id: SafeId
    rule_id: Optional[CompatFieldId] = None
    version: Optional[ConfigVersionNumber] = None
    config: Optional[Dict[str, Any]] = None
    re_extract: bool = False
    # 调试用入参；语义同 ExtractionTestRequest.params
    params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("config", "params", mode="before")
    @classmethod
    def validate_test_dicts(cls, value: Any) -> Any:
        return _VALIDATE_TEST_DICT(value)


class AnalysisTestResponse(BaseModel):
    version: int = 1
    input_values: Dict[str, str] = {}
    expression_resolved: str = ""
    result_value: str = ""
    reason: str = ""
    token_usage: Optional[Dict[str, Any]] = None


# ── 向量检索 ────────────────────────────────────────────────

class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    file_id: Optional[SafeId] = None
    top_k: int = Field(10, ge=1, le=100)
    score_threshold: Optional[FiniteFloat] = None


class SearchResultItem(BaseModel):
    chunk_id: str
    file_id: str
    chunk_index: int
    chunk_content: str
    score: float
    page_num: Optional[str] = None


# ── 文件列表与详情 ────────────────────────────────────────────

class FileListItem(BaseModel):
    file_id: str
    file_name: str
    file_size: int
    progress: str
    type_id: str = "default"
    parser: Optional[str] = None
    error: Optional[str] = None
    create_time: Optional[datetime] = None


class FileListResponse(BaseModel):
    items: List[FileListItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class ProcessingItem(BaseModel):
    """处理中队列项：/file/processing 返回。带 doc_type JOIN 出来的 type_name/project_id。"""
    file_id: str
    file_name: str
    progress: str
    parsing_substage: Optional[str] = None
    type_id: str = "default"
    parser: Optional[str] = None
    type_name: Optional[str] = None
    project_id: Optional[str] = None
    create_time: Optional[datetime] = None


class FileDetailResponse(BaseModel):
    file_id: str
    file_name: str
    file_size: int
    progress: str
    parsing_substage: Optional[str] = None
    type_id: str = "default"
    parser: Optional[str] = None
    # 提交解析时传入的入参快照（默认值 ← 传入值合并后的完整结果）。
    # 老文件建档时没有这一列，为 None。
    input_params: Optional[Dict[str, str]] = None
    config_versions: Optional[Dict[str, Dict[str, int]]] = None
    error: Optional[str] = None
    create_time: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    start_parsing_time: Optional[datetime] = None
    end_parsing_time: Optional[datetime] = None
    start_tableing_time: Optional[datetime] = None
    end_tableing_time: Optional[datetime] = None
    start_chunking_time: Optional[datetime] = None
    end_chunking_time: Optional[datetime] = None
    start_embedding_time: Optional[datetime] = None
    end_embedding_time: Optional[datetime] = None
    start_extracting_time: Optional[datetime] = None
    end_extracting_time: Optional[datetime] = None
    start_analyzing_time: Optional[datetime] = None
    end_analyzing_time: Optional[datetime] = None


class BatchDeleteRequest(BaseModel):
    file_ids: List[SafeId] = Field(..., min_length=1, max_length=200)


class BatchDeleteResponse(BaseModel):
    deleted_count: int
    failed_ids: List[str] = []


# ── 文件统计 ────────────────────────────────────────────────

class StatsRangeEnum(str, Enum):
    """统计时间窗口。窗口对 `files.create_time` 生效，**统一作用于整页所有指标**。

    `1h` / `24h` 是滚动时钟窗口（从此刻往前推）；`today` / `yesterday` / `Nd`
    是自然日窗口（从某天 00:00 起算），因为按天分桶的图表用自然日更符合直觉。
    """
    ALL = "all"
    H1 = "1h"
    H24 = "24h"
    TODAY = "today"
    YESTERDAY = "yesterday"
    D3 = "3d"
    D7 = "7d"
    D30 = "30d"
    D90 = "90d"
    D365 = "365d"


class StatsOverview(BaseModel):
    """统计概览 KPI（全部文档类型 / 项目，但受时间窗口约束）。"""
    total_files: int = 0
    completed: int = 0
    failed: int = 0
    processing: int = 0
    total_size: int = 0
    success_rate: float = 0.0
    # 全流程平均耗时（秒）：每个文件六阶段 end-start 之和；缺失阶段按 0，全部文件计入
    avg_total_seconds: Optional[float] = None
    type_count: int = 0
    project_count: int = 0


class StatsCountItem(BaseModel):
    """分组计数项：状态分布 / 项目占比 / 类型排行共用。

    `label` 取数据库里的可读名（type_name / project_name）；状态分布没有可读名，
    此处回落为 `key` 原值，中文文案由前端 `Utils.getStatusText` 统一映射，
    避免后端再维护一份会漂移的状态中文表。
    """
    key: str
    label: str
    count: int = 0
    size: int = 0


class StatsTrendItem(BaseModel):
    """按桶聚合的处理趋势（按 files.create_time 落桶）。

    `date` 的格式随 `granularity` 变化：`day` 为 `YYYY-MM-DD`，`hour` 为 `YYYY-MM-DD HH:00`。
    只返回**有数据的桶**，空桶需消费方自行补零。
    """
    date: str
    count: int = 0
    completed: int = 0
    failed: int = 0


class StatsStageItem(BaseModel):
    """单阶段耗时统计（秒）。

    仅统计 `start_*_time` / `end_*_time` 双端非空的文件，因此 `samples` 通常小于
    文件总数（未跑到该阶段、或只有 end 没有 start 的历史遗留行都不计入）。
    阶段中文名由前端 `Utils.getStageText` 映射。
    """
    stage: str
    samples: int = 0
    avg_seconds: float = 0.0
    min_seconds: float = 0.0
    max_seconds: float = 0.0
    total_seconds: float = 0.0


class FileStatsResponse(BaseModel):
    overview: StatsOverview
    status_distribution: List[StatsCountItem] = []
    by_project: List[StatsCountItem] = []
    by_type: List[StatsCountItem] = []
    trend: List[StatsTrendItem] = []
    stage_durations: List[StatsStageItem] = []
    # Token 用量按 invocation_log.create_time 窗口聚合；旧调用不计入采集量。
    token_usage: Dict[str, Any] = Field(default_factory=dict)
    # 生效的时间窗口：range 为入参回显，start/end 为解析后的实际边界
    range: StatsRangeEnum = StatsRangeEnum.D30
    granularity: str = "day"
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
