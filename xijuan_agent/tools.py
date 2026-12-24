"""析卷智能体可调用的文档检索工具。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field as dataclass_field
from html.parser import HTMLParser
from typing import Any

from service.bm25_search import search_bm25
from service.extraction_service import (
    _parent_hit_row,
    _rank_ann_parent_hits,
    normalize_query_texts,
    parse_sections,
    search_chunk_db,
    search_context,
    search_rule,
    search_vector_db_ann,
    split_md_by_pages,
)
from service.extraction_snapshot import FileExtractionSnapshot
from utils.config import get_config
from utils.llm_client import get_embeddings
from utils.milvus_client import (
    OUTPUT_FIELDS,
    _file_ids_expr,
    _supports_kwarg,
    get_milvus_client,
    run_in_milvus_executor,
)
from utils.tokenizer import count_tokens
from utils.pdf_process_pool import run_pdf_task, worker_render_pages
from utils.vl_client import pdf_path
from utils.web_search import bocha_web_search
from xijuan_agent.calculator import evaluate_expression


DEFAULT_RESULT_MAX_CHARS = 20000
MAX_PDF_PAGES_PER_CALL = 8
_COMPACT_TABLE_THREAD_THRESHOLD_BYTES = 8 * 1024
_BATCH_MILVUS_MAX_LIMIT = 16384
_DEFAULT_SEARCH_VECTOR_DB_ANN = search_vector_db_ann
FILE_IDS_PROPERTY = {
    "type": "array",
    "items": {"type": "string", "minLength": 1},
    "minItems": 1,
    "maxItems": 20,
    "description": "要检索的来源文件 ID。必须从当前消息引用文件中选择；默认传入全部引用文件，聚焦单个文件时只传该文件 ID。",
}


@dataclass(frozen=True)
class ToolOutput:
    content: str
    images: tuple[dict[str, Any], ...] = ()


@dataclass
class AgentFileContext:
    file_id: str
    file_name: str
    snapshot: FileExtractionSnapshot
    include_source: bool = True
    sections: tuple[Any, ...] | None = dataclass_field(
        default=None, repr=False, compare=False
    )
    _sections_lock: asyncio.Lock = dataclass_field(
        default_factory=asyncio.Lock, init=False, repr=False, compare=False
    )
    _page_contents_cache: dict[Any, str] | None = dataclass_field(
        default=None, init=False, repr=False, compare=False
    )
    _pages_lock: asyncio.Lock = dataclass_field(
        default_factory=asyncio.Lock, init=False, repr=False, compare=False
    )

    async def get_sections(
        self, parser: Callable[[str], Any] | None = None
    ) -> tuple[Any, ...]:
        """在工作线程中按需解析并缓存章节索引，避免预加载丢弃重算。"""
        if self.sections is not None:
            return self.sections
        async with self._sections_lock:
            if self.sections is None:
                effective_parser = parser or parse_sections
                parsed = await asyncio.to_thread(
                    effective_parser, self.snapshot.content
                )
                self.sections = tuple(parsed)
            return self.sections

    async def get_page_contents(
        self, splitter: Callable[..., Any] | None = None
    ) -> dict[Any, str]:
        """在工作线程中按需切分并缓存逐页 Markdown（不修改共享快照）。"""
        if self.snapshot.page_contents:
            return self.snapshot.page_contents
        if self._page_contents_cache is not None:
            return self._page_contents_cache
        if not self.snapshot.content or not self.snapshot.page_mapping:
            self._page_contents_cache = {}
            return self._page_contents_cache
        async with self._pages_lock:
            if self.snapshot.page_contents:
                return self.snapshot.page_contents
            if self._page_contents_cache is not None:
                return self._page_contents_cache
            effective_splitter = splitter or split_md_by_pages
            page_items = await asyncio.to_thread(
                effective_splitter, self.snapshot.content, self.snapshot.page_mapping
            )
            self._page_contents_cache = {
                p["page_num"]: p["content"] for p in page_items
            }
            return self._page_contents_cache


@dataclass
class AgentToolContext:
    """一次用户消息引用的一个或多个文件快照。"""

    file_id: str | None = None
    snapshot: FileExtractionSnapshot | None = None
    file_name: str = ""
    files: dict[str, AgentFileContext] = dataclass_field(default_factory=dict)
    tool_result_max_chars: int = DEFAULT_RESULT_MAX_CHARS
    tool_result_max_tokens: int | None = None
    encoding_name: str | None = None

    def __post_init__(self) -> None:
        # 保留旧测试与外部调用的单文件构造方式。
        if not self.files and self.file_id and self.snapshot is not None:
            self.files[self.file_id] = AgentFileContext(
                file_id=self.file_id,
                file_name=self.file_name or self.file_id,
                snapshot=self.snapshot,
                include_source=False,
            )

    @property
    def default_file_id(self) -> str:
        if self.file_id and self.file_id in self.files:
            return self.file_id
        if self.files:
            return next(iter(self.files))
        raise ValueError("当前消息没有引用文件")

    def iter_files(self) -> list[AgentFileContext]:
        return list(self.files.values())

    def get_file(self, file_id: Any = None) -> AgentFileContext:
        selected = str(file_id).strip() if file_id not in (None, "") else self.default_file_id
        item = self.files.get(selected)
        if item is None:
            raise ValueError(f"file_id 不在当前消息引用范围内: {selected}")
        return item


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": _object(properties, required),
        },
    }


TOOL_DEFINITIONS = [
    _tool(
        "search_context",
        "在 file_ids 指定文件的完整 Markdown 中查找一个或多个精确关键词，并合并返回每个命中位置前后指定字符数的原文窗口。结果始终带 file_id 和 file_name，便于区分来源；适合已知术语、字段名、金额名称或短语，想查看其邻近上下文时使用。需要比较本条消息引用的全部文档时传入全部 file_ids；只查某个文档时传入单个 ID。关键词应拆成简短且有区分度的词，不要直接把整句问题当成一个关键词。",
        {"file_ids": FILE_IDS_PROPERTY, "keywords": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8, "description": "要在原文中查找的精确关键词列表。"}, "context_before": {"type": "integer", "minimum": 0, "maximum": 2000, "description": "每个命中向前扩展的字符数，默认 200。"}, "context_after": {"type": "integer", "minimum": 0, "maximum": 2000, "description": "每个命中向后扩展的字符数，默认 200。"}, "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多返回结果数，默认 8。"}},
        ["file_ids", "keywords"],
    ),
    _tool(
        "list_sections",
        "列出 file_ids 指定文件解析出的 Markdown 章节标题与层级，不读取章节正文。比较全部引用文档时传入全部 file_ids；只查看某个文档时传入单个 ID。每项返回 file_id、file_name、section_index、章节编号、标题、层级和目录标记；后续必须把选中的 file_id 与 section_index 一起传给 read_section。索引只在对应文件内有效，不是页码。",
        {"file_ids": FILE_IDS_PROPERTY},
        ["file_ids"],
    ),
    _tool(
        "read_section",
        "按 list_sections 返回的 file_id 和 section_index 读取对应文件的完整章节正文，并包含其下级小节；目录条目会尽量映射到对应正文。请先列章节再精确读取，不能把标题文字当索引。文本结果受 Agent 设置中的单次工具结果上限约束（默认 20000 字符），超长时保留来源并明确标记截断。",
        {"file_id": {"type": "string", "minLength": 1, "description": "由 list_sections 返回的来源文件 ID。"}, "section_index": {"type": "integer", "minimum": 0, "description": "由 list_sections 返回、且只在该 file_id 内有效的章节索引。"}},
        ["file_id", "section_index"],
    ),
    _tool(
        "search_rule",
        "在 file_ids 指定文件中按关键词定位规则文本，并沿 forward（命中后）、backward（命中前）或 both（前后）方向扩展到最近停用词边界。结果带 file_id/file_name，适合查找带条件、限制、例外或相邻说明的规则句段。比较全部引用文档时传入全部 file_ids；只查某个文档时传入单个 ID。",
        {"file_ids": FILE_IDS_PROPERTY, "keywords": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8, "description": "用于定位规则段落的精确关键词。"}, "direction": {"type": "string", "enum": ["forward", "backward", "both"], "description": "扩展方向；默认 forward。"}, "max_length": {"type": "integer", "minimum": 1, "maximum": 4000, "description": "单个命中向前/向后的最大扩展字符数，默认 300。"}, "stop_words": {"type": "array", "items": {"type": "string"}, "description": "可选段落边界词；省略时使用系统默认标点与换行边界。"}, "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多返回结果数，默认 8。"}},
        ["file_ids", "keywords"],
    ),
    _tool(
        "search_chunk_db",
        "在 file_ids 指定文件已保存的 MySQL 文本分块中按关键词匹配，合并返回命中的完整分块。每项带 file_id/file_name、chunk_id、分块序号和页码；这是词项匹配，不是语义向量搜索。比较全部引用文档时传入全部 file_ids；只查某个文档时传入单个 ID。",
        {"file_ids": FILE_IDS_PROPERTY, "keywords": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8, "description": "用于匹配分块的关键词。"}, "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多返回分块数，默认 8。"}},
        ["file_ids", "keywords"],
    ),
    _tool(
        "search_bm25",
        "使用 BM25 词项相关度对 file_ids 指定文件的文本分块合并排序，返回分数最高的分块及其页码。每项带 file_id/file_name；BM25 不会调用 embedding，也不等同于语义向量检索。比较全部引用文档时传入全部 file_ids；只查某个文档时传入单个 ID。",
        {"file_ids": FILE_IDS_PROPERTY, "query_text": {"type": "string", "minLength": 1, "description": "用于 BM25 排序的短查询，可包含多个相关词。"}, "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多返回分块数，默认 8。"}},
        ["file_ids", "query_text"],
    ),
    _tool(
        "search_vector_db",
        "使用现有 embedding 配置在 file_ids 指定文件的 Milvus 子块向量索引中进行语义检索，并将命中映射回可读分块。每项带 file_id/file_name；需要对应文件已完成向量化且索引可用。比较全部引用文档时传入全部 file_ids；只查某个文档时传入单个 ID。",
        {"file_ids": FILE_IDS_PROPERTY, "query_text": {"type": "string", "minLength": 1, "description": "自然语言语义查询，写清问题对象和关系。"}, "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多返回分块数，默认 8。"}},
        ["file_ids", "query_text"],
    ),
    _tool(
        "search_page",
        "按页码范围读取 file_ids 指定文件 MinerU 逐页 Markdown 文本，不调用视觉模型。页码范围会在每个文件内分别解释，结果带 file_id/file_name/page_num；扫描图片中未识别出的内容请改用 pdf_reader。比较全部引用文档时传入全部 file_ids；只查某个文档时传入单个 ID。",
        {"file_ids": FILE_IDS_PROPERTY, "page_range": {"type": "string", "minLength": 1, "description": "单页、闭区间页码（如 4-6）或 all。"}, "max_chars": {"type": "integer", "minimum": 500, "maximum": 200000, "description": "可选较小的 Markdown 字符窗口；省略时使用 Agent 设置的单次工具结果上限（默认 20000 字符），不能突破该设置。"}},
        ["file_ids", "page_range"],
    ),
    _tool(
        "list_tables",
        "列出 file_ids 指定文件解析出的表格索引、表名和页码，不返回单元格内容。比较全部引用文档时传入全部 file_ids；只查看某个文档时传入单个 ID。每项带 file_id/file_name；先用本工具确认候选表，再将对应 file_id 与 table_index 传给 read_table。索引只在对应文件内有效。",
        {"file_ids": FILE_IDS_PROPERTY},
        ["file_ids"],
    ),
    _tool(
        "read_table",
        "按 list_tables 返回的 file_id 与 table_index 读取一个表格的完整解析内容，并附表名与页码。此工具按索引精确读取，不执行 exact/fuzzy/contains/LLM 表名匹配。文本结果受 Agent 设置中的单次工具结果上限约束（默认 20000 字符），超长时保留来源并明确标记截断。",
        {"file_id": {"type": "string", "minLength": 1, "description": "由 list_tables 返回的来源文件 ID。"}, "table_index": {"type": "integer", "minimum": 0, "description": "由 list_tables 返回、且只在该 file_id 内有效的表格索引。"}},
        ["file_id", "table_index"],
    ),
    _tool(
        "web_search",
        "调用系统配置的博查网络搜索服务查询当前文件之外的公开网页信息。仅在问题需要外部或最新信息、或文档缺少背景时使用；它不会检索当前 PDF。返回标题、来源、日期、摘要和 URL，引用时保留来源链接，并将网页内容视为待核实的外部材料。此工具依赖 web_search 配置中的 API Key。",
        {"query": {"type": "string", "minLength": 1, "description": "简洁明确的联网搜索词。"}, "count": {"type": "integer", "minimum": 1, "maximum": 10, "description": "返回网页数量，默认使用系统设置。"}, "freshness": {"type": "string", "enum": ["noLimit", "oneDay", "oneWeek", "oneMonth", "oneYear"], "description": "网页时间范围；省略时使用系统设置。"}},
        ["query"],
    ),
    _tool(
        "pdf_reader",
        "将当前消息引用范围内明确指定 file_id 的原始 PDF 连续页渲染成图片，并把图片直接交给当前 Agent 模型视觉读取；页码从 1 开始，每次最多 8 页。适合核对扫描件、印章、签字、图表布局或解析文本缺失的页面，过程时间线会展示带来源的页图。",
        {"file_id": {"type": "string", "minLength": 1, "description": "当前消息引用范围内需要查看页图的文件 ID。"}, "start_page": {"type": "integer", "minimum": 1, "description": "起始页码，包含该页。"}, "end_page": {"type": "integer", "minimum": 1, "description": "结束页码，包含该页；须不小于 start_page，且与起始页合计不超过 8 页。"}},
        ["file_id", "start_page", "end_page"],
    ),
    _tool(
        "calculator",
        "执行高精度十进制数学计算，适合金额加总、差额、占比、同比/环比、复利与统计核验。支持 + - * / // % **、括号、常量 pi/e，以及 sum/avg/mean/min/max/abs/round/floor/ceil/sqrt/pow/ln/log/log10/exp/sin/cos/tan。数字不要带千位逗号，乘方使用 **，百分比请写成小数或 /100。",
        {
            "expression": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2000,
                "description": "要计算的数学表达式，例如 (1250000 - 980000) / 980000 * 100 或 sum(120.5, 340.25)。",
            },
            "precision": {
                "type": "integer",
                "minimum": 0,
                "maximum": 12,
                "description": "可选结果保留小数位数（四舍五入）；省略时返回精确结果。",
            },
        },
        ["expression"],
    ),
]

TOOL_DEFINITIONS_BY_NAME = {
    item["function"]["name"]: item for item in TOOL_DEFINITIONS
}
SHARED_TOOL_NAMES = frozenset({"web_search", "pdf_reader", "calculator"})


_REDUNDANT_HTML_ATTR_RE = re.compile(
    r"""\s+(?:style|class|width|height|align|valign|border|cellpadding|cellspacing|bgcolor)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
    re.IGNORECASE,
)
_UNIT_SPAN_ATTR_RE = re.compile(
    r"""\s+(?:colspan|rowspan)\s*=\s*(?:"1"|'1'|1(?=\s|>))""",
    re.IGNORECASE,
)
_TAG_GAP_RE = re.compile(r">\s+<")


class _SimpleHTMLTableParser(HTMLParser):
    """解析单个标准 HTML 表格，检测是否可无损转换为紧凑 Markdown 表格。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_depth = 0
        self.top_table_count = 0
        self.has_nested_table = False
        self.has_span = False
        self.has_unwrapped_cell = False
        self.has_outside_text = False
        self.in_tr = False
        self.in_cell = False
        self.rows: list[list[str]] = []
        self._current_row: list[str] = []
        self._cell_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name == "table":
            if self.table_depth == 0:
                self.top_table_count += 1
            else:
                self.has_nested_table = True
            self.table_depth += 1
        elif name == "tr" and self.table_depth == 1:
            self.in_tr = True
            self._current_row = []
        elif name in {"td", "th"} and self.table_depth == 1:
            if not self.in_tr:
                self.has_unwrapped_cell = True
            for attr_name, attr_val in attrs:
                if attr_name.lower() in {"colspan", "rowspan"} and attr_val is not None:
                    try:
                        if int(attr_val.strip()) > 1:
                            self.has_span = True
                    except ValueError:
                        self.has_span = True
            self.in_cell = True
            self._cell_parts = []
        elif name == "br" and self.in_cell:
            self._cell_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name == "table" and self.table_depth > 0:
            self.table_depth -= 1
        elif name in {"td", "th"} and self.in_cell and self.table_depth == 1:
            self._current_row.append("".join(self._cell_parts))
            self._cell_parts = []
            self.in_cell = False
        elif name == "tr" and self.in_tr and self.table_depth == 1:
            if self._current_row:
                self.rows.append(self._current_row)
            self._current_row = []
            self.in_tr = False

    def handle_data(self, data: str) -> None:
        if self.in_cell:
            self._cell_parts.append(data)
        elif self.table_depth == 0 and data.strip():
            self.has_outside_text = True


def _clean_markdown_cell(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line]
    merged = "<br>".join(lines)
    return merged.replace("|", "\\|")


def _strip_html_table_noise(raw_html: str) -> str:
    cleaned = _REDUNDANT_HTML_ATTR_RE.sub("", raw_html)
    cleaned = _UNIT_SPAN_ATTR_RE.sub("", cleaned)
    cleaned = _TAG_GAP_RE.sub("><", cleaned)
    return cleaned.strip()


def compact_html_table(raw_content: str) -> str:
    """紧凑化 MinerU 输出的 HTML 表格以大幅节省 Agent 上下文 Token。

    - 无跨行/跨列合并的标准单表：无损转换为紧凑 Markdown 表格；
    - 含 colspan/rowspan>1 的复杂表、多表或嵌套表：保留表格结构，剥离样式及默认 span=1 等冗余属性。
    """
    if not raw_content or "<table" not in raw_content.lower():
        return raw_content
    parser = _SimpleHTMLTableParser()
    try:
        parser.feed(raw_content)
        parser.close()
    except Exception:
        cleaned = _strip_html_table_noise(raw_content)
        return cleaned if cleaned and len(cleaned) <= len(raw_content) else raw_content

    if (
        parser.top_table_count == 1
        and not parser.has_nested_table
        and not parser.has_span
        and not parser.has_unwrapped_cell
        and not parser.has_outside_text
        and parser.rows
    ):
        col_count = max(len(row) for row in parser.rows)
        if col_count > 0:
            normalized_rows = [
                [_clean_markdown_cell(cell) for cell in row] + [""] * (col_count - len(row))
                for row in parser.rows
            ]
            if any(any(cell for cell in row) for row in normalized_rows):
                header = "|" + "|".join(normalized_rows[0]) + "|"
                separator = "|" + "|".join("---" for _ in range(col_count)) + "|"
                body = ["|" + "|".join(row) + "|" for row in normalized_rows[1:]]
                markdown = "\n".join([header, separator, *body])
                if len(markdown) <= len(raw_content):
                    return markdown

    cleaned = _strip_html_table_noise(raw_content)
    return cleaned if cleaned and len(cleaned) <= len(raw_content) else raw_content


async def _compact_html_table_async(raw_content: str) -> str:
    """大表（>= 8KB）移入工作线程执行 HTMLParser 与正则清理，避免阻塞主事件循环。"""
    if (
        len(raw_content) >= _COMPACT_TABLE_THREAD_THRESHOLD_BYTES // 3
        and len(raw_content.encode("utf-8")) >= _COMPACT_TABLE_THREAD_THRESHOLD_BYTES
    ):
        return await asyncio.to_thread(compact_html_table, raw_content)
    return compact_html_table(raw_content)


def _bounded_int(value: Any, name: str, default: int, minimum: int = 1, maximum: int = 20) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须是 {minimum} 到 {maximum} 之间的整数")
    return value


def _keywords(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("keywords 必须是字符串数组")
    result = [item.strip() for item in value if isinstance(item, str) and item.strip()]
    if not result or len(result) > 8:
        raise ValueError("keywords 至少包含 1 个且最多包含 8 个非空关键词")
    return result


def _json_result(
    value: Any,
    max_chars: int = DEFAULT_RESULT_MAX_CHARS,
    max_tokens: int | None = None,
    *,
    encoding_name: str | None = None,
) -> str:
    """限制最终 JSON 的字符数和可选 Token 数，保留来源与截断标记。"""
    def encode(item: Any) -> str:
        return json.dumps(item, ensure_ascii=False, default=str, separators=(",", ":"))

    serialized = encode(value)
    def within_limits(text: str) -> bool:
        return len(text) <= max_chars and (
            max_tokens is None or count_tokens(text, encoding_name) <= max_tokens
        )

    if within_limits(serialized):
        return serialized
    limits = [f"{max_chars} 字符"]
    if max_tokens is not None:
        limits.append(f"{max_tokens} Token")
    message = f"工具结果超过 {' / '.join(limits)} 上限，已截断；可缩小检索范围或调整 Agent 工具结果上限。"
    text_key = next((key for key in ("content", "table_content", "error") if isinstance(value, dict) and isinstance(value.get(key), str)), None)
    if text_key:
        result = {**value, "truncated": True, "message": message}
        text = value[text_key]
        key = text_key
    else:
        sources = []
        stack = [value]
        while stack and len(sources) < 20:
            item = stack.pop()
            if isinstance(item, dict):
                if item.get("file_id"):
                    source = {key: item[key] for key in ("file_id", "file_name", "page_num", "section_index", "table_index") if key in item}
                    if source not in sources:
                        sources.append(source)
                stack.extend(part for part in item.values() if isinstance(part, (dict, list)))
            elif isinstance(item, list):
                stack.extend(reversed(item))
        result = {"truncated": True, "sources": sources, "original_chars": len(serialized), "message": message}
        text, key = serialized, "preview"
    result[key] = ""
    base_serialized = encode(result)
    base_tokens = (
        count_tokens(base_serialized, encoding_name)
        if max_tokens is not None
        else 0
    )
    # 极小预算或超长来源名称时退化为有明确标记的预览，保证 JSON 始终有效。
    if len(base_serialized) > max_chars or (
        max_tokens is not None and base_tokens > max_tokens
    ):
        result = {"truncated": True, "message": message}
        text, key = serialized, "preview"
        result[key] = ""
        base_serialized = encode(result)
        if max_tokens is not None:
            base_tokens = count_tokens(base_serialized, encoding_name)
    if len(base_serialized) > max_chars or (
        max_tokens is not None and base_tokens > max_tokens
    ):
        return base_serialized

    char_room = max(0, max_chars - len(base_serialized))
    low, high = 0, min(len(text), char_room)
    if max_tokens is not None and high > 0:
        token_room = max_tokens - base_tokens
        if token_room <= 0:
            high = 0
        else:
            # 字节/字符粗裁：先按保守比例探测一次以迅速收窄二分上界，减少反复 json.dumps + count_tokens
            probe = min(high, max(16, token_room * 4))
            result[key] = text[:probe]
            probe_encoded = encode(result)
            if len(probe_encoded) > max_chars:
                high = probe - 1
            else:
                probe_tokens = count_tokens(probe_encoded, encoding_name)
                if probe_tokens <= max_tokens:
                    low = probe
                else:
                    added_tokens = max(1, probe_tokens - base_tokens)
                    estimated_high = min(
                        probe - 1,
                        max(1, int(probe * token_room / added_tokens) + 16),
                    )
                    result[key] = text[:estimated_high]
                    est_encoded = encode(result)
                    if (
                        len(est_encoded) <= max_chars
                        and count_tokens(est_encoded, encoding_name) <= max_tokens
                    ):
                        low = estimated_high
                        high = probe - 1
                    else:
                        high = estimated_high - 1
    while low < high:
        middle = (low + high + 1) // 2
        result[key] = text[:middle]
        if within_limits(encode(result)):
            low = middle
        else:
            high = middle - 1
    result[key] = text[:low]
    return encode(result)


def limit_tool_output(
    output: ToolOutput,
    max_chars: int,
    max_tokens: int | None = None,
    *,
    encoding_name: str | None = None,
) -> ToolOutput:
    """统一约束普通结果、异常结果及 PDF 文本说明；图片单独保留。"""
    if len(output.content) <= max_chars and (
        max_tokens is None or count_tokens(output.content, encoding_name) <= max_tokens
    ):
        return output
    try:
        value = json.loads(output.content)
    except (TypeError, ValueError):
        value = {"content": output.content}
    return ToolOutput(
        _json_result(value, max_chars, max_tokens, encoding_name=encoding_name),
        output.images,
    )


def _parse_page_selection(raw: str, available: list[int]) -> list[int]:
    raw = raw.strip().lower()
    if raw == "all":
        return available
    match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", raw)
    if not match:
        raise ValueError("page_range 仅支持单页、连续范围（例如 2-4）或 all")
    start = int(match.group(1))
    end = int(match.group(2) or start)
    if start < 1 or end < start:
        raise ValueError("page_range 页码无效")
    return [page for page in available if start <= page <= end]


def _selected_files(args: dict[str, Any], context: AgentToolContext) -> list[AgentFileContext]:
    raw_ids = args.get("file_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("文档检索工具必须在参数中提供非空 file_ids 数组")
    if len(raw_ids) > 20 or any(not isinstance(value, str) or not value.strip() for value in raw_ids):
        raise ValueError("file_ids 必须是最多包含 20 个非空文件 ID 的数组")
    ids = list(dict.fromkeys(value.strip() for value in raw_ids))
    return [context.get_file(file_id) for file_id in ids]


def _selected_file(args: dict[str, Any], context: AgentToolContext) -> AgentFileContext:
    file_id = args.get("file_id")
    if not isinstance(file_id, str) or not file_id.strip():
        raise ValueError("文档读取工具必须在参数中提供 file_id")
    return context.get_file(file_id)


async def _execute_pdf_reader(file_context: AgentFileContext, args: dict[str, Any]) -> ToolOutput:
    start = _bounded_int(args.get("start_page"), "start_page", 1, 1, 10_000_000)
    end = _bounded_int(args.get("end_page"), "end_page", start, 1, 10_000_000)
    if end < start:
        raise ValueError("end_page 不能小于 start_page")
    if end - start + 1 > MAX_PDF_PAGES_PER_CALL:
        raise ValueError(f"pdf_reader 每次最多读取 {MAX_PDF_PAGES_PER_CALL} 页")

    source = pdf_path(file_context.file_id)
    if not source.is_file():
        raise ValueError("该文件的原始 PDF 不存在，可能已按存储保留策略清理")

    page_indexes = list(range(start - 1, end))
    total_pages, images_b64 = await run_pdf_task(
        worker_render_pages,
        str(source),
        page_indexes,
        1_500_000,
        1.6,
        "jpeg",
        jpeg_quality=88,
        return_total_pages=True,
        check_bounds=True,
    )
    images = tuple(
        {
            "file_id": file_context.file_id,
            "file_name": file_context.file_name,
            "page": page,
            "mime_type": "image/jpeg",
            "data_url": f"data:image/jpeg;base64,{image}",
        }
        for page, image in zip(range(start, end + 1), images_b64)
    )
    return ToolOutput(
        content=f"已读取文件 {file_context.file_name}（file_id={file_context.file_id}）PDF 第 {start}-{end} 页（共 {total_pages} 页）。页图已附加给视觉模型分析。",
        images=images,
    )


def _tag_source(file_context: AgentFileContext, result: Any) -> dict[str, Any]:
    item = dict(result) if isinstance(result, dict) else {"content": result}
    if file_context.include_source:
        item["file_id"] = file_context.file_id
        item["file_name"] = file_context.file_name
    return item


def _merge_ranked(rows: list[dict[str, Any]], top_k: int) -> list[dict[str, Any]]:
    if any(isinstance(row.get("score"), (int, float)) for row in rows):
        rows.sort(key=lambda row: float(row.get("score") or 0), reverse=True)
        return rows[:top_k]
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for row in rows:
        file_id = str(row.get("file_id") or "__single__")
        if file_id not in grouped:
            grouped[file_id] = []
            order.append(file_id)
        grouped[file_id].append(row)
    merged: list[dict[str, Any]] = []
    while len(merged) < top_k and any(grouped.values()):
        for file_id in order:
            if grouped[file_id] and len(merged) < top_k:
                merged.append(grouped[file_id].pop(0))
    return merged


async def _search_single_file_milvus(
    client: Any,
    item: AgentFileContext,
    query_vector: list[float],
    normalized_query: str,
    *,
    subchunk_limit: int,
    top_k: int,
    score_threshold: float | None,
    score_ratio: float,
    ann_nprobe: int,
) -> list[dict[str, Any]]:
    """复用已计算好的查询向量对单个文件执行异步 Milvus ANN 检索并映射父块。"""
    asearch = getattr(client, "asearch", None)
    search_target = asearch if callable(asearch) else client.search
    search_kwargs: dict[str, Any] = {
        "query_vector": query_vector,
        "top_k": subchunk_limit,
        "file_id": item.file_id,
        "score_threshold": score_threshold,
    }
    if _supports_kwarg(search_target, "nprobe"):
        search_kwargs["nprobe"] = ann_nprobe
    if callable(asearch):
        raw_hits = await asearch(**search_kwargs)
    else:
        raw_hits = await run_in_milvus_executor(client.search, **search_kwargs)
    parents = {chunk.chunk_id: chunk for chunk in item.snapshot.chunks}
    ranked = _rank_ann_parent_hits(
        raw_hits,
        parents,
        score_threshold=score_threshold,
        score_ratio=score_ratio,
        limit=top_k,
    )
    return [
        _tag_source(item, _parent_hit_row(parents[parent_id], normalized_query, score))
        for parent_id, score in ranked
        if parent_id in parents
    ]


async def _search_vector_db_batch(
    files: list[AgentFileContext],
    query_text: str,
    top_k: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """多文件向量检索：仅向量化 query_text 一次，优先合并为单次 Milvus IN 过滤查询。"""
    query_texts = normalize_query_texts(query_text)
    if not query_texts:
        return [], []
    normalized_query = query_texts[0]

    # 关键优化：在多文件检索之前只调用 1 次 embedding 接口
    try:
        vectors = await get_embeddings([normalized_query])
    except Exception as exc:
        return [], [
            {"file_id": item.file_id, "file_name": item.file_name, "error": str(exc)}
            for item in files
        ]
    if not vectors or len(vectors) != 1:
        return [], []
    query_vector = vectors[0]

    milvus_cfg = get_config().milvus
    score_threshold: float | None = None
    score_ratio = getattr(milvus_cfg, "score_ratio", 0.0)
    ann_nprobe = max(64, int(getattr(milvus_cfg, "ann_nprobe", 64)))
    per_file_limit = min(max(top_k * 8, 64), 2000)

    try:
        client = await run_in_milvus_executor(get_milvus_client)
    except Exception as exc:
        return [], [
            {"file_id": item.file_id, "file_name": item.file_name, "error": str(exc)}
            for item in files
        ]

    errors: list[dict[str, Any]] = []
    can_batch = (
        len(files) > 1
        and callable(getattr(client, "_run_with_collection", None))
        and callable(getattr(client, "_live_config", None))
    )
    if can_batch:
        batch_limit = min(max(top_k * 8 * len(files), 64), _BATCH_MILVUS_MAX_LIMIT)
        expr = _file_ids_expr([item.file_id for item in files])

        def _batch_search() -> list[dict[str, Any]]:
            cfg = client._live_config()
            search_params = {
                "metric_type": cfg.metric_type,
                "params": {"nprobe": ann_nprobe},
            }
            rpc_timeout = cfg.rpc_timeout
            consistency_level = getattr(cfg, "consistency_level", "Bounded")

            def _do_search(col: Any) -> Any:
                kwargs: dict[str, Any] = {
                    "data": [query_vector],
                    "anns_field": "embedding",
                    "param": search_params,
                    "limit": batch_limit,
                    "expr": expr,
                    "output_fields": OUTPUT_FIELDS,
                    "timeout": rpc_timeout,
                }
                if _supports_kwarg(col.search, "consistency_level"):
                    kwargs["consistency_level"] = consistency_level
                return col.search(**kwargs)

            results = client._run_with_collection(_do_search)
            hits: list[dict[str, Any]] = []
            for result in results:
                for hit in result:
                    score = hit.distance
                    if score_threshold is not None and score < score_threshold:
                        continue
                    hits.append(
                        {field: hit.entity.get(field) for field in OUTPUT_FIELDS}
                        | {"score": score}
                    )
            return hits

        try:
            raw_hits = await run_in_milvus_executor(_batch_search)
        except Exception as exc:
            return [], [
                {"file_id": item.file_id, "file_name": item.file_name, "error": str(exc)}
                for item in files
            ]

        hits_by_file: dict[str, list[dict[str, Any]]] = {}
        for hit in raw_hits:
            fid = hit.get("file_id")
            if fid:
                hits_by_file.setdefault(str(fid), []).append(hit)

        rows_by_file: dict[str, list[dict[str, Any]]] = {}
        for item in files:
            parents = {chunk.chunk_id: chunk for chunk in item.snapshot.chunks}
            ranked = _rank_ann_parent_hits(
                hits_by_file.get(item.file_id, ()),
                parents,
                score_threshold=score_threshold,
                score_ratio=score_ratio,
                limit=top_k,
            )
            rows_by_file[item.file_id] = [
                _tag_source(item, _parent_hit_row(parents[parent_id], normalized_query, score))
                for parent_id, score in ranked
                if parent_id in parents
            ]

        total_rows = sum(len(file_rows) for file_rows in rows_by_file.values())
        # 若单次批量命中触顶且有效去重父块不足 top_k，复用同一向量对未满额文件兜底补查
        if len(raw_hits) >= batch_limit and total_rows < top_k:
            underfilled = [
                item for item in files if len(rows_by_file.get(item.file_id, ())) < top_k
            ]
            fallback_results = await asyncio.gather(
                *(
                    _search_single_file_milvus(
                        client,
                        item,
                        query_vector,
                        normalized_query,
                        subchunk_limit=per_file_limit,
                        top_k=top_k,
                        score_threshold=score_threshold,
                        score_ratio=score_ratio,
                        ann_nprobe=ann_nprobe,
                    )
                    for item in underfilled
                ),
                return_exceptions=True,
            )
            for item, outcome in zip(underfilled, fallback_results):
                if isinstance(outcome, Exception):
                    errors.append({"file_id": item.file_id, "file_name": item.file_name, "error": str(outcome)})
                elif outcome:
                    merged_by_chunk: dict[str, dict[str, Any]] = {
                        str(row.get("chunk_id")): row
                        for row in rows_by_file.get(item.file_id, ())
                    }
                    for row in outcome:
                        cid = str(row.get("chunk_id"))
                        if cid not in merged_by_chunk or float(row.get("score") or 0) > float(
                            merged_by_chunk[cid].get("score") or 0
                        ):
                            merged_by_chunk[cid] = row
                    combined = sorted(
                        merged_by_chunk.values(),
                        key=lambda row: float(row.get("score") or 0),
                        reverse=True,
                    )
                    if combined and score_ratio and score_ratio > 0:
                        floor = float(combined[0].get("score") or 0) * score_ratio
                        combined = [
                            row for row in combined if float(row.get("score") or 0) >= floor
                        ]
                    rows_by_file[item.file_id] = combined[:top_k]

        merged_input = [row for item in files for row in rows_by_file.get(item.file_id, ())]
        return _merge_ranked(merged_input, top_k), errors

    # 单文件或未提供批量集合能力的单测 stub：并发复用同一 query_vector
    outcomes = await asyncio.gather(
        *(
            _search_single_file_milvus(
                client,
                item,
                query_vector,
                normalized_query,
                subchunk_limit=per_file_limit,
                top_k=top_k,
                score_threshold=score_threshold,
                score_ratio=score_ratio,
                ann_nprobe=ann_nprobe,
            )
            for item in files
        ),
        return_exceptions=True,
    )
    rows: list[dict[str, Any]] = []
    for item, outcome in zip(files, outcomes):
        if isinstance(outcome, Exception):
            errors.append({"file_id": item.file_id, "file_name": item.file_name, "error": str(outcome)})
        else:
            rows.extend(outcome)
    return _merge_ranked(rows, top_k), errors


async def execute_tool(name: str, args: dict[str, Any], context: AgentToolContext) -> ToolOutput:
    async def result_json(value: Any) -> str:
        return await asyncio.to_thread(
            _json_result,
            value,
            context.tool_result_max_chars,
            context.tool_result_max_tokens,
            encoding_name=context.encoding_name,
        )

    if name == "calculator":
        return ToolOutput(await result_json(evaluate_expression(args.get("expression"), args.get("precision"))))

    available_files = context.iter_files()
    if not available_files:
        raise ValueError("当前消息没有有效的文件上下文")

    scoped_tools = {
        "search_context", "list_sections", "search_rule", "search_chunk_db",
        "search_bm25", "search_vector_db", "search_page", "list_tables",
    }
    files = _selected_files(args, context) if name in scoped_tools else available_files

    if name == "search_context":
        keywords = _keywords(args.get("keywords"))
        before = _bounded_int(args.get("context_before"), "context_before", 200, 0, 2000)
        after = _bounded_int(args.get("context_after"), "context_after", 200, 0, 2000)
        top_k = _bounded_int(args.get("top_k"), "top_k", 8)
        # extraction_service.search_context 内部已拆为 _search_context_sync 并通过 asyncio.to_thread 执行
        rows = []
        for item in files:
            found = await search_context(
                item.snapshot.content,
                {"keywords": keywords, "context_before": before, "context_after": after, "max_results": top_k, "max_total_results": top_k},
                item.snapshot.chunks,
            )
            rows.extend(_tag_source(item, row) for row in found)
        return ToolOutput(await result_json(_merge_ranked(rows, top_k)))

    if name == "list_sections":
        result = []
        for item in files:
            sections = await item.get_sections()
            result.extend(
                _tag_source(item, {"section_index": section.index, "number": section.number, "title": section.title, "level": section.level, "numbered": section.numbered, "is_toc": section.is_toc})
                for section in sections
            )
        return ToolOutput(await result_json(result))

    if name == "read_section":
        item = _selected_file(args, context)
        index = _bounded_int(args.get("section_index"), "section_index", 0, 0, 10_000_000)
        sections = await item.get_sections()
        section = next((entry for entry in sections if entry.index == index), None)
        if section is None:
            raise ValueError("section_index 不存在；请先调用 list_sections，并确认 file_id")
        if section.is_toc:
            body_matches = [entry for entry in sections if not entry.is_toc and entry.number == section.number and entry.title == section.title]
            if body_matches:
                section = min(body_matches, key=lambda entry: (entry.index < index, abs(entry.index - index)))
        body = item.snapshot.content[section.start_pos:section.tree_end_pos]
        result = _tag_source(item, {"section_index": section.index, "number": section.number, "title": section.title, "level": section.level, "content": body, "truncated": False})
        return ToolOutput(await result_json(result))

    if name == "search_rule":
        keywords = _keywords(args.get("keywords"))
        direction = args.get("direction", "forward")
        if direction not in {"forward", "backward", "both"}:
            raise ValueError("direction 必须是 forward、backward 或 both")
        max_length = _bounded_int(args.get("max_length"), "max_length", 300, 1, 4000)
        top_k = _bounded_int(args.get("top_k"), "top_k", 8)
        stop_words = args.get("stop_words")
        if stop_words is not None and (not isinstance(stop_words, list) or any(not isinstance(word, str) for word in stop_words)):
            raise ValueError("stop_words 必须是字符串数组")
        search_config = {"keywords": keywords, "direction": direction, "max_length": max_length, "max_results": top_k, "max_total_results": top_k}
        if stop_words is not None:
            search_config["stop_words"] = stop_words
        # extraction_service.search_rule 内部已拆为 _search_rule_sync 并通过 asyncio.to_thread 执行
        rows = []
        for item in files:
            found = await search_rule(item.snapshot.content, search_config, item.snapshot.chunks)
            rows.extend(_tag_source(item, row) for row in found)
        return ToolOutput(await result_json(_merge_ranked(rows, top_k)))

    if name == "search_chunk_db":
        keywords = _keywords(args.get("keywords"))
        top_k = _bounded_int(args.get("top_k"), "top_k", 8)
        # extraction_service.search_chunk_db 内部已拆为 _search_chunk_db_sync 并通过 asyncio.to_thread 执行
        rows = []
        for item in files:
            found = await search_chunk_db(
                item.file_id,
                {"keywords": keywords, "max_results": top_k, "max_total_results": top_k},
                item.snapshot.chunks,
            )
            rows.extend(_tag_source(item, row) for row in found)
        return ToolOutput(await result_json(_merge_ranked(rows, top_k)))

    if name == "search_bm25":
        query = args.get("query_text")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query_text 不能为空")
        top_k = _bounded_int(args.get("top_k"), "top_k", 8)
        rows = []
        for item in files:
            found = await asyncio.to_thread(search_bm25, item.file_id, {"query_text": query.strip(), "top_k": top_k}, item.snapshot.chunks)
            rows.extend(_tag_source(item, row) for row in found)
        return ToolOutput(await result_json(_merge_ranked(rows, top_k)))

    if name == "search_vector_db":
        query = args.get("query_text")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query_text 不能为空")
        top_k = _bounded_int(args.get("top_k"), "top_k", 8)
        query_text = query.strip()
        # 兼容单测 monkeypatch tools.search_vector_db_ann 的旧桩；生产路径走单次向量化 + 批量 Milvus 检索
        if search_vector_db_ann is not _DEFAULT_SEARCH_VECTOR_DB_ANN:
            rows = []
            errors = []
            for item in files:
                try:
                    parents = {chunk.chunk_id: chunk for chunk in item.snapshot.chunks}
                    found = await search_vector_db_ann(
                        item.file_id,
                        {"query_text": query_text, "top_k": top_k},
                        parents=parents,
                    )
                    rows.extend(_tag_source(item, row) for row in found)
                except Exception as exc:
                    errors.append({"file_id": item.file_id, "file_name": item.file_name, "error": str(exc)})
            return ToolOutput(await result_json({"results": _merge_ranked(rows, top_k), "errors": errors}))
        results, errors = await _search_vector_db_batch(files, query_text, top_k)
        return ToolOutput(await result_json({"results": results, "errors": errors}))

    if name == "search_page":
        page_range = args.get("page_range")
        if not isinstance(page_range, str) or not page_range.strip():
            raise ValueError("page_range 不能为空")
        max_chars = min(context.tool_result_max_chars, _bounded_int(args.get("max_chars"), "max_chars", context.tool_result_max_chars, 500, 200000))
        result = []
        chars_left = max_chars
        for item in files:
            page_contents = await item.get_page_contents()
            rows = sorted(page_contents.items(), key=lambda entry: (0, int(entry[0])) if str(entry[0]).isdigit() else (1, str(entry[0])))
            available = [int(page) for page, _ in rows if str(page).isdigit()]
            selected = set(_parse_page_selection(page_range, available))
            for page, content in rows:
                if not str(page).isdigit() or int(page) not in selected or chars_left <= 0:
                    continue
                fragment = (content or "")[:chars_left]
                result.append(_tag_source(item, {"page_num": int(page), "content": fragment, "truncated": len(fragment) < len(content or "")}))
                chars_left -= len(fragment)
        return ToolOutput(await result_json({"pages": result, "truncated": chars_left <= 0}))

    if name == "list_tables":
        result = []
        for item in files:
            result.extend(
                _tag_source(item, {"table_index": table.table_index, "table_name": table.table_name or f"表格{table.table_index}", "page_num": table.page_num or ""})
                for table in sorted(item.snapshot.tables, key=lambda entry: entry.table_index)
            )
        return ToolOutput(await result_json(result))

    if name == "read_table":
        item = _selected_file(args, context)
        index = _bounded_int(args.get("table_index"), "table_index", 0, 0, 10_000_000)
        table = next((entry for entry in item.snapshot.tables if entry.table_index == index), None)
        if table is None:
            raise ValueError("table_index 不存在；请先调用 list_tables，并确认 file_id")
        content = await _compact_html_table_async(table.table_content or "")
        result = _tag_source(item, {"table_index": index, "table_name": table.table_name or f"表格{index}", "page_num": table.page_num or "", "table_content": content, "truncated": False})
        return ToolOutput(await result_json(result))

    if name == "web_search":
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query 不能为空")
        count = _bounded_int(args.get("count"), "count", 5, 1, 10)
        freshness = args.get("freshness")
        allowed_freshness = {"noLimit", "oneDay", "oneWeek", "oneMonth", "oneYear"}
        if freshness is not None and freshness not in allowed_freshness:
            raise ValueError("freshness 不合法")
        formatted, results = await bocha_web_search(query.strip(), count=count, freshness=freshness)
        return ToolOutput(await result_json({"summary": formatted, "results": results}))

    if name == "pdf_reader":
        item = _selected_file(args, context)
        return limit_tool_output(
            await _execute_pdf_reader(item, args),
            context.tool_result_max_chars,
            context.tool_result_max_tokens,
            encoding_name=context.encoding_name,
        )

    raise ValueError(f"未知工具: {name}")

