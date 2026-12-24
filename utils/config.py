"""配置加载模块：从 YAML 加载配置并通过 Pydantic Settings 管理。"""

from __future__ import annotations

import os
from pathlib import Path
from threading import RLock
from typing import Any, Dict, List, Literal, Mapping, Optional
from urllib.parse import urlparse

import yaml
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from utils.auth_config import AccessControlConfig

_CONFIG_DIR = Path(__file__).resolve().parent.parent / "configs"
_DEFAULT_CONFIG_PATH = _CONFIG_DIR / "config.yaml"

_RESERVED_EXTRA_PARAM_KEYS = {"model", "messages", "stream"}
_RETIRED_MODEL_CONFIG_FIELDS = {
    "extraction": {"enable_thinking", "extra_body", "llm_extra_body"},
    "table_name_validation": {"extra_body", "llm_extra_body"},
    "analysis": {"enable_thinking", "extra_body"},
    "vl_model": {"extra_body"},
}


def _validate_extra_params(value: Any) -> Any:
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("extra_params 的键必须是字符串")
        reserved = sorted(_RESERVED_EXTRA_PARAM_KEYS.intersection(value))
        if reserved:
            raise ValueError(
                "extra_params 不允许覆盖请求结构字段: " + ", ".join(reserved)
            )
    return value


def apply_lightweight_thinking_override(
    target: Dict[str, Any],
    source_extra: Mapping[str, Any] | None,
) -> None:
    """为摘要/标题/追问等轻量辅助请求关闭已显式配置的思考参数。"""
    if not isinstance(source_extra, Mapping):
        return
    if "enable_thinking" in source_extra:
        target["enable_thinking"] = False
    if isinstance(source_extra.get("thinking"), Mapping) and "type" in source_extra["thinking"]:
        target["thinking"] = {"type": "disabled"}
    if "reasoning_effort" in source_extra:
        target["reasoning_effort"] = "none"
    chat_kwargs = source_extra.get("chat_template_kwargs")
    if isinstance(chat_kwargs, Mapping) and "enable_thinking" in chat_kwargs:
        merged_kwargs = dict(chat_kwargs)
        merged_kwargs["enable_thinking"] = False
        target["chat_template_kwargs"] = merged_kwargs


def same_endpoint_origin(url_a: str, url_b: str) -> bool:
    """判断两个服务地址是否属于同一协议/主机/端口，用于防止复用密钥外泄到新主机。"""
    a = urlparse((url_a or "").strip())
    b = urlparse((url_b or "").strip())
    if not a.scheme or not a.netloc or not b.scheme or not b.netloc:
        return (url_a or "").strip().rstrip("/") == (url_b or "").strip().rstrip("/")
    return a.scheme.lower() == b.scheme.lower() and a.netloc.lower() == b.netloc.lower()


def merge_extra_params(*values: Mapping[str, Any] | None) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    for value in values:
        if value is None:
            continue
        if not isinstance(value, Mapping):
            raise ValueError("extra_params 必须是 JSON 对象")
        merged.update(value)
    return _validate_extra_params(merged)


# ── 子配置模型 ──────────────────────────────────────────────

class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    limit_concurrency: int = Field(200, ge=10)
    timeout_keep_alive: int = Field(15, ge=1)
    timeout_graceful_shutdown: int = Field(20, ge=1)
    lease_ttl_seconds: int = Field(90, ge=30)
    lease_heartbeat_seconds: int = Field(20, ge=5)
    lease_reaper_interval_seconds: int = Field(30, ge=10)


class MineruConfig(BaseModel):
    default_parser: Literal["mineru", "pymupdf"] = "mineru"
    request_mode: Literal["sync", "async"] = "sync"
    base_url: str = "http://localhost:8888"
    backend: str = "vllm-async-engine"
    queue_width: int = Field(1, ge=1)
    max_remote_inflight: Optional[int] = Field(None, ge=1)
    submit_concurrency: int = Field(1, ge=1)
    coordinator_poll_seconds: float = Field(3.0, ge=1.0, le=30.0)
    pymupdf_queue_width: int = Field(4, ge=1)
    fast_parse_fallback_action: Literal["warn_keep", "auto_mineru", "fail"] = "warn_keep"
    pdf_task_timeout: int = Field(180, ge=10)
    pdf_max_tasks_per_child: int = Field(50, ge=5)
    parse_timeout: int = Field(300, ge=1)
    submit_timeout: int = Field(60, ge=1)
    poll_interval: float = Field(2.0, ge=0.5, le=60.0)
    poll_timeout: int = Field(15, ge=1)
    result_timeout: int = Field(120, ge=1)
    poll_max_consecutive_errors: int = Field(8, ge=1, le=50)
    max_file_size: int = Field(104857600, ge=1)
    result_spool_threshold_bytes: int = Field(32 * 1024 * 1024, ge=1048576)
    zip_warn_ratio: float = Field(50.0, ge=2.0)

    @model_validator(mode="after")
    def validate_async_polling(self) -> "MineruConfig":
        parsed = urlparse((self.base_url or "").strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("base_url 必须为合法的 http:// 或 https:// 地址")
        if self.poll_interval > self.parse_timeout:
            raise ValueError("poll_interval 不能大于 parse_timeout")
        if self.submit_timeout > self.parse_timeout:
            raise ValueError("submit_timeout 不能大于 parse_timeout")
        if self.poll_timeout > self.parse_timeout:
            raise ValueError("poll_timeout 不能大于 parse_timeout")
        if self.result_timeout > self.parse_timeout:
            raise ValueError("result_timeout 不能大于 parse_timeout")
        return self


class ChunkingConfig(BaseModel):
    chunk_size: int = Field(512, ge=1)
    chunk_overlap: int = Field(50, ge=0)
    max_chunk_size: int = Field(2048, ge=1)
    length_unit: Literal["characters", "tokens"] = "characters"
    separators: List[str] = ["\n\n", "\n", "。", " "]

    @model_validator(mode="after")
    def validate_sizes(self):
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap 必须小于 chunk_size")
        if self.chunk_size > self.max_chunk_size:
            raise ValueError("chunk_size 不能大于 max_chunk_size")
        return self


class EmbeddingConfig(BaseModel):
    base_url: str = "http://localhost:8000/v1"
    model: str = "bge-large-zh"
    api_key: str = ""
    embedding_dim: int = Field(1024, ge=1)
    batch_size: int = Field(32, ge=1)
    timeout: int = Field(60, ge=1)
    retry_count: int = Field(3, ge=1)
    milvus_flush_window: int = Field(1000, ge=100, le=5000)

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_keys(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        if "model" not in data and "model_name" in data:
            data["model"] = data["model_name"]
        return data

    @property
    def model_name(self) -> str:
        """兼容旧业务代码和旧配置消费者。"""
        return self.model


class MilvusConfig(BaseModel):
    host: str = "localhost"
    port: int = 19530
    user: str = ""
    password: str = ""
    collection_name: str = "file_chunks"
    index_type: str = "IVF_FLAT"
    metric_type: str = "COSINE"
    nlist: int = 1024
    search_topk: int = 10
    # 抽取链路单文件全量打分的子块数上限。超过则回落 ANN——4096 维下
    # 4000 子块 ≈ 62.5 MiB 单份 float32 矩阵峰值可控；设为 0 时关闭精确路径全走 ANN。
    max_bruteforce_subchunks: int = Field(4000, ge=0, le=20000)
    # 大文件/Agent 过滤 ANN 检索的 IVF 探簇数（nprobe）。
    ann_nprobe: int = Field(64, ge=8, le=4096)
    # 相对分差：只保留 score >= max_score * score_ratio 的结果。
    # 取代 top_k 硬切（硬 top_k 本身就是「召回不到」的另一半原因）。
    score_ratio: float = 0.85
    # 未显式配 top_k 时的返回条数安全上限。
    max_results: int = 20
    # 单次 insert 的保守报文预算。Milvus 默认 gRPC 接收上限为 64 MiB，
    # 留一半空间给 protobuf 列编码、字段元数据和估算误差。
    max_insert_bytes: int = Field(32 * 1024 * 1024, ge=1)
    # 分级超时与保活参数（支持设置 API 热配置，每次 RPC 现读最新值）
    connect_timeout: float = Field(10.0, ge=1.0, le=120.0)
    rpc_timeout: float = Field(30.0, ge=1.0, le=300.0)
    insert_timeout: float = Field(60.0, ge=1.0, le=600.0)
    flush_timeout: float = Field(60.0, ge=1.0, le=600.0)
    keep_alive_time_ms: int = Field(30000, ge=5000, le=300000)
    keep_alive_timeout_ms: int = Field(10000, ge=1000, le=60000)
    # Bug 30 阶段 1：专用有界线程池上限（与 asyncio 默认共享线程池隔离）与检索一致性级别
    thread_pool_size: int = Field(8, ge=1, le=64)
    consistency_level: Literal["Strong", "Session", "Bounded", "Eventually"] = "Bounded"


class MySQLConfig(BaseModel):
    host: str = "localhost"
    port: int = 3306
    database: str = "file_parser"
    username: str = "root"
    password: str = ""
    pool_size: int = 50
    max_overflow: int = 10
    pool_timeout: int = 10
    # 建连与会话级超时默认值；暂不切换隔离级别（需配合事务审计后评估）
    connect_timeout: int = Field(5, ge=1)
    max_execution_time_ms: int = Field(30000, ge=1000)
    lock_wait_timeout: int = Field(15, ge=1)
    innodb_lock_wait_timeout: int = Field(10, ge=1)
    net_read_timeout: int = Field(30, ge=1)
    net_write_timeout: int = Field(30, ge=1)


class ExtractionConfig(BaseModel):
    base_url: str = "http://localhost:8000/v1"
    model: str = "qwen-7b"
    api_key: str = ""
    timeout: int = Field(60, ge=1)
    retry_count: int = Field(3, ge=1)
    max_context_length: int = Field(4096, ge=1)
    max_context_tokens: int = Field(4096, ge=1)
    temperature: float = Field(0.1, ge=0)
    top_p: float | None = Field(None, ge=0, le=1)
    extra_params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value: Any) -> Any:
        return _validate_extra_params(value)

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_keys(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        aliases = {
            "llm_base_url": "base_url",
            "llm_model": "model",
            "llm_api_key": "api_key",
            "llm_timeout": "timeout",
            "llm_retry_count": "retry_count",
        }
        for old, new in aliases.items():
            if new not in data and old in data:
                data[new] = data[old]
        return data

    @property
    def llm_base_url(self) -> str:
        return self.base_url

    @property
    def llm_model(self) -> str:
        return self.model

    @property
    def llm_api_key(self) -> str:
        return self.api_key

    @property
    def llm_timeout(self) -> int:
        return self.timeout

    @property
    def llm_retry_count(self) -> int:
        return self.retry_count


class TableNameValidationConfig(BaseModel):
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    timeout: int | None = Field(None, ge=1)
    retry_count: int | None = Field(None, ge=1)
    max_context_length: int | None = Field(None, ge=1)
    max_context_tokens: int | None = Field(None, ge=1)
    max_context_lines: int | None = Field(None, ge=1)
    max_concurrency: int | None = Field(None, ge=1)
    temperature: float | None = Field(None, ge=0)
    top_p: float | None = Field(None, ge=0, le=1)
    extra_params: Dict[str, Any] | None = None

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value: Any) -> Any:
        return _validate_extra_params(value)

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_keys(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        aliases = {
            "llm_base_url": "base_url",
            "llm_model": "model",
            "llm_api_key": "api_key",
            "llm_timeout": "timeout",
            "llm_retry_count": "retry_count",
        }
        for old, new in aliases.items():
            if new not in data and old in data:
                data[new] = data[old]
        return data

    @property
    def llm_base_url(self) -> str | None:
        return self.base_url

    @property
    def llm_model(self) -> str | None:
        return self.model

    @property
    def llm_api_key(self) -> str | None:
        return self.api_key

    @property
    def llm_timeout(self) -> int | None:
        return self.timeout

    @property
    def llm_retry_count(self) -> int | None:
        return self.retry_count


class AnalysisConfig(BaseModel):
    # 分析模型独立配置，空地址或模型在调用时明确报错，不继承抽取配置。
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    retry_count: int = Field(3, ge=1)
    temperature: float = Field(0.1, ge=0)
    top_p: float | None = Field(None, ge=0, le=1)
    extra_params: Dict[str, Any] = Field(default_factory=dict)
    max_context_tokens: int = Field(20_000, ge=1)
    calc_precision: int = Field(2, ge=0)
    # 分析阶段（judge 与 custom，正式与调试）单次 LLM 请求超时。
    judge_timeout: int = Field(60, ge=1)
    # 独立分析热配置限额（Bug 44）
    max_batch_items: int = Field(200, ge=1, le=5000)
    max_batch_total_rules: int = Field(2000, ge=1, le=50000)
    stream_queue_maxsize: int = Field(256, ge=16, le=4096)

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value: Any) -> Any:
        return _validate_extra_params(value)


class AgentConfig(BaseModel):
    """Agent 主模型：工具调用、文字回答和 PDF 图片阅读共用的 OpenAI 兼容模型。"""

    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout: int = Field(180, ge=1)
    retry_count: int = Field(2, ge=1)
    temperature: float = Field(0.1, ge=0)
    max_tokens: int = Field(4096, ge=1)
    max_rounds: int = Field(25, ge=1, le=100)
    context_max_tokens: int = Field(24_000, ge=4_000, le=1_000_000)
    context_compress_threshold: int = Field(20_000, ge=1_000, le=1_000_000)
    context_recent_tool_rounds: int = Field(4, ge=1, le=50)
    tool_result_max_chars: int = Field(20_000, ge=1_000, le=200_000)
    tool_result_max_tokens: int = Field(10_000, ge=500, le=200_000)
    # Bug 48：Agent 会话跨实例租约 TTL 与全库最大活跃会话上限（支持热配置）
    turn_lock_ttl_seconds: int = Field(60, ge=20, le=300)
    max_active_sessions: int = Field(20, ge=1, le=500)
    # Bug 49：整流总超时与流式 delta 批量落库聚合阈值（支持热配置）
    stream_total_timeout_seconds: int = Field(300, ge=30, le=1800)
    event_flush_interval_ms: int = Field(300, ge=50, le=2000)
    event_flush_max_chars: int = Field(2048, ge=256, le=16384)
    extra_params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value: Any) -> Any:
        return _validate_extra_params(value)

    @model_validator(mode="after")
    def validate_context_window(self) -> "AgentConfig":
        if self.context_compress_threshold > self.context_max_tokens:
            raise ValueError("context_compress_threshold 不能大于 context_max_tokens")
        return self


class AgentHelperConfig(BaseModel):
    """Agent 辅助模型：专用于后台上下文台账摘要、会话自动标题和推荐追问。

    所有字段均允许留空；留空项自动继承主模型 `agent` 的对应配置。
    """

    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    timeout: int | None = Field(None, ge=1)
    retry_count: int | None = Field(None, ge=1)
    temperature: float | None = Field(None, ge=0)
    max_tokens: int | None = Field(None, ge=1)
    extra_params: Dict[str, Any] | None = None

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value: Any) -> Any:
        return _validate_extra_params(value)


def resolve_agent_helper_config(
    primary: AgentConfig,
    helper: AgentHelperConfig | None = None,
) -> tuple[AgentConfig, bool]:
    """解析智能体辅助模型的有效配置，返回 `(effective_config, inherited_primary_extra)`。

    - 若辅助模型未单独指定 `base_url` / `model` 等，自动回退继承主模型；
    - 仅在辅助模型留空 `base_url` 或与主模型同源时复用主模型 `api_key`，避免将主密钥发往异源主机；
    - 当 `helper.extra_params` 为 None 且未单独指定辅助 `model`（完全回退主模型）时，
      `inherited_primary_extra=True`，调用方应对继承来的思考参数执行轻量关闭覆写。
    """
    if not isinstance(primary, AgentConfig):
        primary = AgentConfig(
            base_url=getattr(primary, "base_url", "") or "",
            model=getattr(primary, "model", "") or "",
            api_key=getattr(primary, "api_key", "") or "",
            timeout=getattr(primary, "timeout", 180),
            retry_count=getattr(primary, "retry_count", 2),
            temperature=getattr(primary, "temperature", 0.1),
            max_tokens=getattr(primary, "max_tokens", 4096),
            extra_params=dict(getattr(primary, "extra_params", None) or {}),
        )
    if helper is None:
        return primary.model_copy(deep=True), True

    helper_base = (helper.base_url or "").strip()
    helper_model = (helper.model or "").strip()
    effective_base = helper_base or primary.base_url
    effective_model = helper_model or primary.model

    if helper.api_key is not None and helper.api_key.strip():
        effective_key = helper.api_key
    elif not helper_base or same_endpoint_origin(helper_base, primary.base_url):
        effective_key = primary.api_key
    else:
        effective_key = ""

    if helper.extra_params is not None:
        effective_extra = dict(helper.extra_params)
        inherited_primary_extra = False
    elif helper_model:
        effective_extra = {}
        inherited_primary_extra = False
    else:
        effective_extra = dict(primary.extra_params)
        inherited_primary_extra = True

    effective = primary.model_copy(update={
        "base_url": effective_base,
        "model": effective_model,
        "api_key": effective_key,
        "timeout": helper.timeout if helper.timeout is not None else primary.timeout,
        "retry_count": helper.retry_count if helper.retry_count is not None else primary.retry_count,
        "temperature": helper.temperature if helper.temperature is not None else primary.temperature,
        "max_tokens": helper.max_tokens if helper.max_tokens is not None else primary.max_tokens,
        "extra_params": effective_extra,
    })
    return effective, inherited_primary_extra


class RerankConfig(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout: int = Field(30, ge=1)
    retry_count: int = Field(2, ge=1)


class ConcurrencyConfig(BaseModel):
    global_llm: int = Field(16, ge=1)
    # Bug 49：Agent 主流与辅助子池（标题/追问/L3 摘要），防止挤占管线 global_llm
    global_agent: int = Field(8, ge=1)
    global_agent_helper: int = Field(4, ge=1)
    global_embedding: int = Field(8, ge=1)
    global_vl: int = Field(8, ge=1)
    global_rerank: int = Field(8, ge=1)
    global_web_search: int = Field(8, ge=1)
    global_table_validation: int = Field(10, ge=1)
    global_extraction: int = Field(8, ge=1)
    global_analysis: int = Field(8, ge=1)
    task_table_validation: int = Field(4, ge=1)
    task_extraction: int = Field(4, ge=1)
    task_file_analysis: int = Field(4, ge=1)
    task_embedding: int = Field(4, ge=1)
    independent_analysis: int = Field(4, ge=1)
    global_pipeline: int = Field(4, ge=1)

    @model_validator(mode="after")
    def _warn_ineffective_task_limits(self) -> "ConcurrencyConfig":
        """单文件上限 >= 对应全局上限时这层限流不生效，给出告警。

        两者相等时单个文件就能占满全局池，文件间公平性消失——一个几百张表
        的文件会把后到的小文件连续堵在队尾。这三个池不在运行台展示，光看
        界面发现不了，故在配置层点出来。仅告警，不阻断启动。
        """
        pairs = (
            ("task_table_validation", "global_table_validation"),
            ("task_extraction", "global_extraction"),
            ("task_file_analysis", "global_analysis"),
            ("task_embedding", "global_embedding"),
        )
        for task_key, global_key in pairs:
            task_limit = getattr(self, task_key)
            global_limit = getattr(self, global_key)
            if task_limit >= global_limit:
                logger.warning(
                    "并发配置 {}={} >= {}={}，该单文件限流不会生效："
                    "单个文件即可占满全局池，多文件并行时后到的文件会被堵在队尾。"
                    "建议将 {} 调小到全局值以下。",
                    task_key,
                    task_limit,
                    global_key,
                    global_limit,
                    task_key,
                )
        return self


class VLModelConfig(BaseModel):
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    api_key: str = ""
    model: str = "qwen-vl-max"
    temperature: float = Field(0.1, ge=0)
    max_tokens: int = Field(4096, ge=1)
    timeout: int = Field(180, ge=1)
    extra_params: Dict[str, Any] = Field(default_factory=dict)
    global_max_concurrency: int = Field(8, ge=1)
    default_max_pixels: int = Field(4_000_000, ge=1)
    pdf_storage_dir: str = "uploads"

    @field_validator("extra_params", mode="before")
    @classmethod
    def validate_extra_params(cls, value: Any) -> Any:
        return _validate_extra_params(value)


class WebSearchConfig(BaseModel):
    base_url: str = "https://api.bochaai.com/v1/web-search"
    api_key: str = ""
    count: int = Field(5, ge=1)
    summary: bool = True
    freshness: str = "noLimit"
    timeout: int = Field(10, ge=1)
    retry_count: int = Field(2, ge=1)
    max_result_length: int = Field(4000, ge=1)
    max_result_tokens: int = Field(4000, ge=1)


class TokenizerConfig(BaseModel):
    """全局 token 估算与截断所采用的本地 tiktoken 编码。"""

    encoding: str = Field("o200k_base", min_length=1, max_length=64)


class CallbackConfig(BaseModel):
    """异步回调 POST 的请求参数。"""

    # 单次回调 HTTP 超时（秒）。默认 2.5s——回调失败只记日志、不阻断主流程，
    # 故这个值宁短不长，避免接收端慢把管线拖住。
    timeout: float = Field(2.5, ge=0.5, le=60.0)
    # 纯内存有界异步保序队列容量上限（best-effort 语义）。
    queue_maxsize: int = Field(2000, ge=100, le=50000)
    # 同一目标 host（netloc）最大并发推送数。
    max_concurrency_per_host: int = Field(4, ge=1, le=32)
    # 载荷估算超过该字节数时放入线程池做 JSON 序列化，避免卡住主事件循环。
    serialize_thread_threshold_bytes: int = Field(1024 * 1024, ge=65536)
    # 终态事件失败后的有限退避重试次数。
    terminal_retry_count: int = Field(3, ge=0, le=5)
    # 同一目标连续网络超时/5xx 达该次数后触发短熔断。
    circuit_fail_threshold: int = Field(5, ge=2, le=50)
    # 短熔断冷却时间（秒）。
    circuit_cooldown_seconds: float = Field(15.0, ge=1.0, le=300.0)


class StorageConfig(BaseModel):
    max_total_bytes: int = Field(0, ge=0)            # uploads 下 PDF 总大小上限(字节)，0=不限
    max_retention_minutes: int = Field(0, ge=0)      # PDF 最久保存时间(分钟)，0=不限
    cleanup_interval_minutes: int = Field(10, ge=1)  # 后台清理扫描周期(分钟)
    protect_recent_minutes: int = Field(15, ge=1)    # 近期上传保护窗(分钟)，保护刚上传文件及临时分片
    max_queued_files: int = Field(50, ge=1)          # 在传/排队/执行文件件数上限
    max_queued_bytes: int = Field(4 * 1024 * 1024 * 1024, ge=0)     # 排队/在传总字节预算上限，0=不限
    min_free_disk_bytes: int = Field(2 * 1024 * 1024 * 1024, ge=0)  # 上传目录最小磁盘剩余字节，0=不限
    # 数据库调用日志与独立分析任务 TTL 热配置（0 表示关闭自动清理，保护历史审计记录）
    invocation_log_retention_days: int = Field(0, ge=0, le=3650)
    analysis_task_retention_days: int = Field(0, ge=0, le=3650)
    retention_batch_size: int = Field(500, ge=50, le=5000)


class SettingsSecurityConfig(BaseModel):
    username: str = Field("admin", min_length=1, max_length=80)
    password_hash: str = ""
    # 兼容旧配置，启动后自动转为 Argon2id 哈希并清除明文。
    password: str = ""
    session_minutes: int = Field(300, ge=1)  # 登录会话有效期（分钟），从登录成功起固定计时
    secure_cookie: bool = False


# ── 顶层配置 ────────────────────────────────────────────────

class AppConfig(BaseSettings):
    """应用配置，可通过环境变量 APP_CONFIG_PATH 指定配置文件路径。"""

    model_config = SettingsConfigDict(extra="ignore")

    server: ServerConfig = ServerConfig()
    mineru: MineruConfig = MineruConfig()
    chunking: ChunkingConfig = ChunkingConfig()
    tokenizer: TokenizerConfig = TokenizerConfig()
    embedding: EmbeddingConfig = EmbeddingConfig()
    milvus: MilvusConfig = MilvusConfig()
    mysql: MySQLConfig = MySQLConfig()
    extraction: ExtractionConfig = ExtractionConfig()
    table_name_validation: TableNameValidationConfig = TableNameValidationConfig()
    analysis: AnalysisConfig = AnalysisConfig()
    agent: AgentConfig = AgentConfig()
    agent_helper: AgentHelperConfig = AgentHelperConfig()
    rerank: RerankConfig = RerankConfig()
    concurrency: ConcurrencyConfig = ConcurrencyConfig()
    vl_model: VLModelConfig = VLModelConfig()
    web_search: WebSearchConfig = WebSearchConfig()
    callback: CallbackConfig = CallbackConfig()
    storage: StorageConfig = StorageConfig()
    settings: SettingsSecurityConfig = SettingsSecurityConfig()
    access_control: AccessControlConfig = AccessControlConfig()

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_concurrency(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        limits = dict(data.get("concurrency") or {})
        table = data.get("table_name_validation") or {}
        vl = data.get("vl_model") or {}
        legacy_map = {
            "task_table_validation": table.get("max_concurrency"),
            "global_vl": vl.get("global_max_concurrency"),
        }
        for key, old_value in legacy_map.items():
            if key not in limits and old_value is not None:
                limits[key] = old_value
        if limits:
            data["concurrency"] = limits
        return data

    @model_validator(mode="after")
    def _warn_queue_width_over_pipeline(self) -> "AppConfig":
        """解析并发上限大于管线容量时提示实际并发受总闸约束。"""
        if self.mineru.queue_width > self.concurrency.global_pipeline:
            logger.warning(
                "并发配置 mineru.queue_width={} > concurrency.global_pipeline={}，"
                "MinerU 解析并发将先受管线总闸限制，建议 queue_width 不超过 global_pipeline。",
                self.mineru.queue_width,
                self.concurrency.global_pipeline,
            )
        if self.mineru.pymupdf_queue_width > self.concurrency.global_pipeline:
            logger.warning(
                "并发配置 mineru.pymupdf_queue_width={} > concurrency.global_pipeline={}，"
                "PyMuPDF 快速解析并发将先受管线总闸限制，建议 pymupdf_queue_width 不超过 global_pipeline。",
                self.mineru.pymupdf_queue_width,
                self.concurrency.global_pipeline,
            )
        return self


def _load_yaml(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def get_config_path() -> Path:
    """返回当前配置文件路径。"""
    return Path(os.getenv("APP_CONFIG_PATH", str(_DEFAULT_CONFIG_PATH)))


def load_config(path: Path | None = None) -> AppConfig:
    """从磁盘加载并校验完整配置。"""
    config_path = path or get_config_path()
    if config_path.exists():
        data = _load_yaml(config_path)
        for group, retired_fields in _RETIRED_MODEL_CONFIG_FIELDS.items():
            values = data.get(group)
            if not isinstance(values, Mapping):
                continue
            found = sorted(retired_fields.intersection(values))
            if found:
                logger.warning(
                    "配置 {} 的 {} 使用了已移除字段 {}；这些值未迁移且不会生效，请手动配置 extra_params。",
                    config_path,
                    group,
                    ", ".join(found),
                )
        config = AppConfig(**data)
    else:
        config = AppConfig()

    from utils.tokenizer import validate_encoding

    validate_encoding(config.tokenizer.encoding)
    return config


_config_lock = RLock()
_current_config: AppConfig | None = None


def get_config() -> AppConfig:
    """获取当前进程的不可变配置快照。"""
    global _current_config
    with _config_lock:
        if _current_config is None:
            _current_config = load_config()
        return _current_config


def replace_config(config: AppConfig) -> None:
    """原子替换进程内配置；调用方必须先完成完整校验。"""
    global _current_config
    with _config_lock:
        _current_config = config


def reset_config() -> None:
    """清空进程内配置，下次读取时重新从磁盘加载。"""
    global _current_config
    with _config_lock:
        _current_config = None
