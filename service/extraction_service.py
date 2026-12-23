"""字段提取服务：对应 design.md 第 7 节。"""

from __future__ import annotations

import copy
import asyncio
import inspect
import json
import re
from types import SimpleNamespace
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass
from difflib import SequenceMatcher
from time import perf_counter
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional, Tuple
from uuid import uuid4

import numpy as np
from loguru import logger
from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import release_read_transaction, rollback_if_broken
from model.tables import ExtractionField, ExtractionResult, File, FileChunk, FileContent, FileTable
from service import vl_service
from service.extraction_snapshot import (
    ChunkRow,
    FileExtractionSnapshot,
    SnapshotRequirements,
    _read_all_rows,
    _read_single_row,
    load_extraction_snapshot,
    resolve_snapshot_requirements,
)
from service.bm25_search import search_bm25
from service.file_vector_index import FileVectorIndex, select_parent_hits
from service.match_prompts import build_section_match_prompt, build_table_match_prompt
from service.stage_status import StaleRunError, assert_run_active
from service.vl_service._common import append_reason_first_output_instruction
from service.search_ranking import compute_keyword_weights, rank_and_truncate
from service.search_merge import merge_keyword_spans
from service.text_matching import TextProjection, matches_text
from utils import vl_client
from utils.callback import is_simple_callback, notify_callback
from utils.config import get_config
from utils.model_config import (
    resolve_model_config,
    with_field_extra_params,
    with_model_config,
)
from utils.concurrency import (
    get_limiter,
    task_limiter_scope,
    work_item,
)
from utils.errors import MAX_TEXT_BYTES, format_exception, truncate_utf8_bytes
from utils.llm_client import chat_completion, chat_completion_stream_events, get_embeddings
from utils.empty_retry import (
    DEFAULT_EMPTY_RETRY_BACKOFF_BASE,
    DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
    MAX_VL_EMPTY_RETRY_COUNT,
    empty_retry_scope,
    is_empty_value,
    mark_retry_failure,
    retry_backoff_delay,
    retry_budget,
    retry_failure_boundary,
    run_with_empty_retry,
)
from utils.milvus_client import get_milvus_client, run_in_milvus_executor
from utils.rerank_client import RerankNotConfiguredError, rerank_indices
from utils.page_mapping import (
    build_page_projection,
    lookup_bboxes,
    lookup_page_num,
    select_page_projection,
    split_span_by_pages,
    to_int_page,
)
from utils.text_utils import normalize_cjk_quotes, salvage_value_reason
from utils.prompt_contract import REASON_FIRST_VALUE_CONSTRAINT
from utils.tokenizer import (
    count_tokens,
    encoding_name_for,
    estimate_message_tokens,
    truncate_text_to_tokens,
)
from utils.token_usage import token_usage_scope


# ── JSON 解析辅助 ────────────────────────────────────────────

# 模型自报页码里的范围串，如 "2-4"、"第2页到第4页"、"7~9"
_PAGE_RANGE_RE = re.compile(
    r"^第?\s*(\d+)\s*页?\s*[-~–—至到]\s*第?\s*(\d+)\s*页?$"
)
# 范围展开的跨度上限，防御 "1-9999" 这类异常输入灌爆页码列表
_MAX_PAGE_RANGE_SPAN = 50


def _normalize_pages(raw: Any) -> List[int]:
    """把模型返回的 pages 归一化为去重升序的正整数列表。

    容错：接受 list（元素可为 int / 数字字符串 / "第X页" 等含数字文本）、
    单个 int、逗号分隔字符串。取出所有正整数，非法值跳过，去重后升序。
    范围串（"2-4"、"第2页到第4页"）展开成逐页；跨度超 _MAX_PAGE_RANGE_SPAN
    或首尾倒置时不展开，退回「取首个数字」。解析不出任何页码时返回空列表。
    """
    if raw is None:
        return []
    items: List[Any]
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    elif isinstance(raw, int):
        items = [raw]
    elif isinstance(raw, str):
        items = re.split(r"[，,、\s]+", raw.strip())
    else:
        items = [raw]

    pages: List[int] = []
    for it in items:
        if isinstance(it, bool):
            continue
        if isinstance(it, int):
            if it >= 1:
                pages.append(it)
            continue
        s = str(it).strip()
        # 范围串展开："2-4" -> [2,3,4]。跨度超上限或首尾倒置时不展开，
        # 退回下面的「取首个数字」老行为。
        rm = _PAGE_RANGE_RE.match(s)
        if rm:
            lo, hi = int(rm.group(1)), int(rm.group(2))
            if 1 <= lo <= hi and hi - lo + 1 <= _MAX_PAGE_RANGE_SPAN:
                pages.extend(range(lo, hi + 1))
                continue
        m = re.search(r"\d+", s)
        if not m:
            continue
        n = int(m.group())
        if n >= 1:
            pages.append(n)
    return sorted(set(pages))


def _extract_value_reason_pages(data: Dict[str, Any]) -> Tuple[str, str, List[int]]:
    """从单个 dict 中取出 (value, reason, pages)。

    value 为 list/dict 时转 JSON 字符串存储；其余转字符串并归一化中文标点。
    pages 走 _normalize_pages 归一（去重升序正整数）。
    """
    raw_value = data.get("value", "")
    if raw_value is None:
        value = ""
    elif isinstance(raw_value, (list, dict)):
        value = json.dumps(raw_value, ensure_ascii=False)
    else:
        value = normalize_cjk_quotes(str(raw_value).strip())
    reason = normalize_cjk_quotes(str(data.get("reason", "")).strip())
    pages = _normalize_pages(data.get("pages"))
    return value, reason, pages


def _sanitize_json_escapes(s: str) -> str:
    """清洗 JSON 字符串中的非法反斜杠转义。

    模型在 value 里照抄原文时，MinerU 解析的 LaTeX（如 $5\\%$）会产生非法
    JSON 转义（\\% 不在合法集合里），导致 json.loads 失败。本函数把非法转义
    的反斜杠补成 \\\\，让 JSON 合法，同时保留 \\n \\t \\" \\\\ 等合法转义。

    合法 JSON 转义：\" \\\\ \\/ \\b \\f \\n \\r \\t \\uXXXX。
    """
    # 正则同时消费「合法转义对」与「落单反斜杠+任意字符」。
    # group(1) 匹配到 -> 合法转义，原样保留；group(2) 匹配到 -> 非法字符，补 \\\\。
    _INVALID_ESCAPE = re.compile(r'\\(?:(["\\/bfnrt]|u[0-9a-fA-F]{4})|(.))', re.DOTALL)
    return _INVALID_ESCAPE.sub(
        lambda m: m.group(0) if m.group(1) else '\\\\' + m.group(2), s
    )


def parse_llm_json_response(response: str) -> Tuple[str, str, List[int]]:
    """解析 LLM 返回的 JSON 响应，提取 value、reason 和 pages。

    Args:
        response: LLM 返回的原始响应（可能是 JSON 或纯文本）。

    Returns:
        (value, reason, pages) 元组。pages 为模型自报的引用页码（去重升序正整数
        列表），模型未返回 / 解析失败时为空列表。
    """
    response = response.strip()

    # 尝试提取 JSON 块（支持 ```json ... ``` 格式）
    json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", response, re.DOTALL)
    if json_match:
        response = json_match.group(1)

    # 清洗非法反斜杠转义（\\% -> \\\\%），保留合法转义（\\n \\t \\\\ 等）
    response = _sanitize_json_escapes(response)

    # 尝试解析 JSON
    try:
        data = json.loads(response)
        if isinstance(data, dict):
            return _extract_value_reason_pages(data)
        # 模型违规返回对象数组（本应单个对象）：不静默丢弃后续元素，
        # 把每个对象的 value 逐条拼接、pages 合并去重后返回，避免数据丢失。
        if isinstance(data, list):
            objs = [x for x in data if isinstance(x, dict)]
            if objs:
                values, reasons, all_pages = [], [], []
                for obj in objs:
                    v, r, p = _extract_value_reason_pages(obj)
                    if v:
                        values.append(v)
                    if r:
                        reasons.append(r)
                    all_pages.extend(p)
                return (
                    "\n".join(values),
                    normalize_cjk_quotes("\n".join(reasons)),
                    sorted(set(all_pages)),
                )
    except json.JSONDecodeError:
        pass

    # 尝试直接提取 JSON 对象
    json_obj_match = re.search(r"\{[^{}]*\"value\"[^{}]*\}", response, re.DOTALL)
    if json_obj_match:
        try:
            data = json.loads(json_obj_match.group())
            return _extract_value_reason_pages(data)
        except json.JSONDecodeError:
            pass

    # 解析失败：先尝试从非法 JSON 里抢救 value/reason（模型吐裸英文双引号时常见），
    # 抢救到值则用之，否则退回把整段响应当 value。pages 抢救不了，返回空。
    salvaged_value, salvaged_reason = salvage_value_reason(response)
    if salvaged_value or salvaged_reason:
        return salvaged_value, salvaged_reason, []
    return response.strip(), "", []


# ── 搜索结果占位符处理 ────────────────────────────────────────


def replace_search_result_placeholders(
    prompt_template: str,
    results_by_label: Dict[str, str],
    no_result_hint: str = "（未找到 '{}' 的相关内容）"
) -> str:
    """替换 prompt 中的 <search_result>标签</search_result> 占位符。

    Args:
        prompt_template: 包含占位符的提示词模板
        results_by_label: {标签: 搜索结果文本} 字典
        no_result_hint: 无结果时的提示模板，{} 会被替换为标签名

    Returns:
        替换后的提示词
    """
    pattern = r"<search_result>(.+?)</search_result>"

    def replacer(match):
        label = match.group(1).strip()
        if label in results_by_label and results_by_label[label]:
            return results_by_label[label]
        return no_result_hint.format(label)

    # 进阶字段引用展开后，标签可能是含换行的抽取值。
    return re.sub(pattern, replacer, prompt_template, flags=re.DOTALL)


def validate_prompt_has_placeholder(prompt: str) -> bool:
    """校验 prompt 中是否包含至少一个有效占位符。"""
    pattern = r"<search_result>.+?</search_result>"
    return bool(re.search(pattern, prompt, flags=re.DOTALL))


# source_refs 中非 ref 列表的保留键（元数据），遍历命中 / 判定成败时都要跳过
# （_model_pages 是模型自报页码的 int 数组，非 ref 列表，不可当 ref 排序）
_NON_REF_KEYS = frozenset(
    {
        "_texts", "_vl", "_web_search", "_model_pages",
        "_resolved_refs", "_page_link", "_empty_refs", "_params",
        "_hybrid", "_hybrid_page_links",
    }
)


def _has_real_source_refs(source_refs: Optional[Dict]) -> bool:
    """source_refs 里是否存在至少一组**真实命中**（而非纯元数据）。

    `_resolved_refs` / `_page_link` / `_model_pages` / `_vl` 等 `_` 前缀键只是溯源元数据：
    进阶字段哪怕一条都没检索到，只要解析过引用就会带 `_resolved_refs`，若按 `bool(source_refs)`
    判定会把「什么都没抽到」误记成成功。故只认非元数据键下的非空内容。
    """
    if not isinstance(source_refs, dict):
        return False
    return any(
        key not in _NON_REF_KEYS and refs
        for key, refs in source_refs.items()
    )


def _is_extraction_success(value: Any, source_refs: Optional[Dict]) -> bool:
    """正式抽取成功至少需要有值或可追溯来源（元数据键不算来源）。"""
    return _has_real_source_refs(source_refs) or bool(str(value or "").strip())


class NoExtractionResultError(ValueError):
    """检索或模型未返回有效字段结果，属于可预期的业务无结果。"""


def _log_field_extraction_failure(field_id: str, error: Exception) -> None:
    if isinstance(error, NoExtractionResultError):
        logger.warning("字段提取无结果: field_id={}, reason={}", field_id, error)
        return
    logger.error("字段提取失败: field_id={}, error={}", field_id, error)


def _ensure_valid_extraction_result(
    field: ExtractionField,
    extracted_value: Any,
    reason: str,
    source_refs: Optional[Dict],
) -> None:
    if _is_extraction_success(extracted_value, source_refs):
        return
    raise NoExtractionResultError(
        reason or f"字段 {field.field_name} 未提取到有效结果或来源引用"
    )


# ── LLM 开关（use_llm=0 直接返回检索原文，不走二次抽取） ──────────

# 关闭 LLM 时写入的固定 reason
NO_LLM_REASON = "未启用 LLM，直接返回检索原文"

# page 检索未配 max_length 时的默认切片长度（字符）。注意这是字符不是字节：
# 30000 个中文字在 utf8mb4 下达 90000 字节，故 extracted_value 必须是 LONGTEXT
# 而非 TEXT（65535 字节上限），见 model/tables.py 的 ExtractionResult。
_DEFAULT_PAGE_MAX_LENGTH = 30000


def _is_llm_disabled(field: ExtractionField) -> bool:
    """字段是否关闭了 LLM 二次抽取。

    use_llm 为 0 时关闭；NULL / 1 / 缺省（临时构建的对象）一律视为启用。
    仅 text / table 生效，vl 路径不读该开关。
    """
    val = getattr(field, "use_llm", None)
    return val is not None and int(val) == 0


def _join_retrieved_text(results_text_by_label: Dict[str, str]) -> str:
    """把各 label 的检索文本拼成一个字符串，等价于原本注入 prompt 的内容。"""
    return "\n---\n".join(v for v in results_text_by_label.values() if v)


# ── 页码归一：source_pages 的计算基础 ────────────────────────

# 区间串展开上限：ref.page_num 是 "1-200" 时只取前 5 页。
# 与 _MAX_PAGE_RANGE_SPAN（模型自报页码防胡说，超限退回起始页）不是一回事：
# 这里超限取「前 N 页」而非退回首页——page_range 是用户明确配置的，
# 起始页之后的页确实被读了，只是不必把几百个页码全列进 source_pages。
_MAX_SOURCE_PAGE_SPAN = 5


def parse_page_num_str(raw: Any) -> List[int]:
    """把 ref.page_num 归一成去重升序的 int 列表。

    生产数据里 page_num 有两种类型，必须都吃：
    - int：page 检索走 page_mapping 主路径时的逐页 ref
    - str：lookup_page_num 反查结果（可能是 "3-5" 区间）、page_range 原串

    "12" / 12 -> [12]；"12-15" -> [12,13,14,15]；"1,3,5" -> [1,3,5]；
    "1-200" -> [1,2,3,4,5]（超 _MAX_SOURCE_PAGE_SPAN 取前 5）；
    "" / None / "all" / 首尾倒置 -> []。
    """
    if raw is None or isinstance(raw, bool):
        return []
    if isinstance(raw, int):
        return [raw] if raw >= 1 else []
    if not isinstance(raw, str):
        return []

    pages: List[int] = []
    for part in raw.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_raw, _, b_raw = part.partition("-")
            a, b = to_int_page(a_raw), to_int_page(b_raw)
            if a is None or b is None or a < 1 or b < a:
                continue
            pages.extend(range(a, min(b, a + _MAX_SOURCE_PAGE_SPAN - 1) + 1))
        else:
            n = to_int_page(part)
            if n is not None and n >= 1:
                pages.append(n)
    return sorted(set(pages))


def collect_ref_pages(source_refs: Optional[Dict]) -> List[int]:
    """从 source_refs 算出「程序命中页」，去重升序 int 列表。

    每条 ref 按精度降序取第一个可用来源（取到就不再看后面的）：
    1. ref["bboxes"][i]["page_num"] —— 已是 int、恒单页，最精确
    2. ref["page_nums"]             —— 跨页命中时逐页算好的 int 数组
    3. ref["page_num"]              —— int 或 str，str 走 parse_page_num_str

    vl 类另读 _vl.key_pages（已是 int 数组；vl_progressive 为 null → 无页码）。
    元数据键（_NON_REF_KEYS）一律跳过。异常形态一律容错返回 []。
    """
    if not isinstance(source_refs, dict):
        return []

    pages: List[int] = []

    vl = source_refs.get("_vl")
    if isinstance(vl, dict):
        for p in vl.get("key_pages") or []:
            n = to_int_page(p)
            if n is not None and n >= 1:
                pages.append(n)

    for label, refs in source_refs.items():
        if label in _NON_REF_KEYS or not isinstance(refs, list):
            continue
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            bboxes = ref.get("bboxes")
            if isinstance(bboxes, list) and bboxes:
                for b in bboxes:
                    if not isinstance(b, dict):
                        continue
                    n = to_int_page(b.get("page_num"))
                    if n is not None and n >= 1:
                        pages.append(n)
                continue
            page_nums = ref.get("page_nums")
            if isinstance(page_nums, list) and page_nums:
                for p in page_nums:
                    n = to_int_page(p)
                    if n is not None and n >= 1:
                        pages.append(n)
                continue
            pages.extend(parse_page_num_str(ref.get("page_num")))

    return sorted(set(pages))


def derive_source_pages(
    model_pages: Optional[List[int]], source_refs: Optional[Dict]
) -> List[int]:
    """算出「可用页码」：模型自报页优先，没有则回落程序命中页。

    这是对外 source_pages 字段的唯一来源。恒返回 int 列表；两者皆无时为
    空列表（键仍然存在，由调用方保证）。
    """
    if model_pages:
        normalized = {
            n for n in (to_int_page(p) for p in model_pages) if n is not None and n >= 1
        }
        if normalized:
            return sorted(normalized)
    return collect_ref_pages(source_refs)


def read_model_pages(row: "ExtractionResult") -> List[int]:
    """从 extraction_result 行取模型自报页码，兼容存量数据。

    新数据在 model_pages 列；本次改动前落库的老数据在
    source_refs["_model_pages"] 里，列为 NULL——两处都要读，否则老文件的
    模型页码会凭空消失。
    """
    if row.model_pages:
        return [
            n for n in (to_int_page(p) for p in row.model_pages)
            if n is not None and n >= 1
        ]
    refs = row.source_refs
    if isinstance(refs, dict):
        return [
            n for n in (to_int_page(p) for p in (refs.get("_model_pages") or []))
            if n is not None and n >= 1
        ]
    return []


def strip_legacy_model_pages(source_refs: Optional[Dict]) -> Optional[Dict]:
    """对外输出前剔除存量 source_refs 里的 _model_pages。

    该值已提升到顶层 pages 字段，留在 source_refs 里会让消费方看到同一份
    数据的两个副本。新数据本就没有这个键，本函数只对老数据生效。
    """
    if not isinstance(source_refs, dict) or "_model_pages" not in source_refs:
        return source_refs
    return {k: v for k, v in source_refs.items() if k != "_model_pages"}


# ── 进阶字段：字段间引用解析（<field_result>字段ID</field_result>） ──

FIELD_REF_PATTERN = re.compile(r"<field_result>(.+?)</field_result>")


def collect_field_refs(text: Any) -> List[str]:
    """从字符串中抽出被引用的字段 ID，按出现顺序去重。非字符串返回 []。"""
    if not isinstance(text, str) or not text:
        return []
    seen: Dict[str, None] = {}
    for m in FIELD_REF_PATTERN.finditer(text):
        fid = m.group(1).strip()
        if fid and fid not in seen:
            seen[fid] = None
    return list(seen.keys())


def resolve_field_refs(text: str, field_values: Dict[str, str]) -> str:
    """把字符串中的 <field_result>id</field_result> 替换为 field_values[id]。

    缺失 / 空值替换为空串（未命中的引用消失，避免污染关键词检索）。
    """
    def _repl(m: "re.Match") -> str:
        fid = m.group(1).strip()
        return field_values.get(fid, "") or ""

    return FIELD_REF_PATTERN.sub(_repl, text)


def derive_page_range_from_model_pages(
    pages: List[int], max_pages: Optional[int]
) -> Tuple[int, int, bool]:
    """由模型自报页码列表派生连续取文区间。

    区间 = [min(pages), max(pages)]；若设置 max_pages 且跨度超限，则从最小页起
    收敛为 max_pages 页。返回 (start, end, capped)。pages 为空抛 ValueError。
    """
    if not pages:
        raise ValueError("模型自报页码为空，无法派生取文区间")
    start = min(pages)
    end = max(pages)
    capped = False
    if max_pages and (end - start + 1) > max_pages:
        end = start + max_pages - 1
        capped = True
    return start, end, capped


def pick_model_pages(
    pages: List[int], max_pages: Optional[int]
) -> Tuple[List[int], bool]:
    """由模型自报页码列表派生**离散**目标页（VL 用）。

    与 derive_page_range_from_model_pages（取 [min,max] 连续区间，text 的 page
    检索用）并列：VL 按页渲染图片，跳页零代价，取离散页可省掉中间无关页的 token。

    Args:
        pages: 模型自报页码（1-indexed，可能重复/乱序）。
        max_pages: 页数上限；None/0/负数表示不限。

    Returns:
        (picked, capped)。pages 为空抛 ValueError。
    """
    if not pages:
        raise ValueError("模型自报页码为空，无法派生 VL 目标页")
    picked = sorted(set(pages))
    if max_pages and max_pages > 0 and len(picked) > max_pages:
        return picked[:max_pages], True
    return picked, False


def _hybrid_page_config(item: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    """仅返回实际支持页码联动的子项配置，忽略其他方法残留的同名键。"""
    config = item.get("config") or {}
    if item.get("source_type") == "text" and item.get("method") == "page":
        return config, "range"
    if item.get("source_type") == "vl":
        return config.get("vl_config", config), "discrete"
    return {}, None


def collect_depend_fields(field: Any) -> List[str]:
    """扫描字段所有可能承载 <field_result> 占位符的位置 + page_source_field，
    汇总被引用的字段 ID（按出现顺序去重）。供保存时写 depend_fields 与校验。
    """
    seen: Dict[str, None] = {}

    def _add_from(text: Any) -> None:
        for fid in collect_field_refs(text):
            seen.setdefault(fid, None)

    # 提示词 + table_name_pattern（后者同时充当表格抽取的占位符 label）
    for attr in (
        "table_name_pattern",
        "table_extract_prompt", "table_system_prompt", "table_match_prompt",
        "text_extract_prompt", "text_system_prompt",
        "vl_extract_prompt", "vl_system_prompt",
    ):
        _add_from(getattr(field, attr, None))

    # 表格匹配词
    for kw in (getattr(field, "table_match_keywords", None) or []):
        _add_from(kw)

    # search_config：所有字符串值 + keywords 列表 + page_source_field
    sc = getattr(field, "search_config", None) or {}
    if isinstance(sc, dict):
        def _walk(value: Any) -> None:
            if isinstance(value, str):
                _add_from(value)
            elif isinstance(value, list):
                for child in value:
                    _walk(child)
            elif isinstance(value, dict):
                for child in value.values():
                    _walk(child)
        if getattr(field, "search_type", None) == "hybrid":
            _walk(sc)
            for item in sc.get("items", []):
                config, _ = _hybrid_page_config(item)
                src = config.get("page_source_field")
                if isinstance(src, str) and src.strip():
                    seen.setdefault(src.strip(), None)
        for key, val in sc.items():
            if isinstance(val, str):
                _add_from(val)
            elif isinstance(val, list):
                for item in val:
                    _add_from(item)
        # page_source_field 只在 page 检索下才真正生效，其它检索方式下的残留键
        # 不算依赖（否则会产生幻影依赖，甚至因该 id 不存在被保存校验拒绝）
        if getattr(field, "search_type", None) == "page":
            src = sc.get("page_source_field")
            if isinstance(src, str) and src.strip():
                seen.setdefault(src.strip(), None)

    # vl_config：field_hints + 模板 + page_source_field
    vc = getattr(field, "vl_config", None) or {}
    if isinstance(vc, dict):
        for key in ("field_hints", "batch_prompt_template", "locate_prompt_template"):
            _add_from(vc.get(key))
        # 与 search_config.page_source_field 同理：只在真正生效的来源类型下算依赖，
        # 否则其它来源类型下的残留键会产生幻影依赖而被保存校验拒绝
        if getattr(field, "source_type", None) == "vl":
            src = vc.get("page_source_field")
            if isinstance(src, str) and src.strip():
                seen.setdefault(src.strip(), None)

    return list(seen.keys())


def _resolve_str_list(items: List[Any], resolve) -> List[Any]:
    """逐项解析列表里的字符串，**只剔除「本来含引用、解析后变空」的项**。

    不含 `<field_result>` 的项原样保留（含刻意留的空白项，例如 `stop_words`），
    这样进阶字段与普通字段对同一份配置的行为保持一致；被剔除的只有那些因为
    上游字段没抽到值而变成空串的项——留着会让关键词退化成全文命中。
    """
    out: List[Any] = []
    for it in items:
        if not isinstance(it, str):
            out.append(it)
            continue
        had_ref = bool(collect_field_refs(it))
        val = resolve(it)
        if had_ref and not str(val).strip():
            continue
        out.append(val)
    return out


def _clone_field_transient(
    field: ExtractionField | SimpleNamespace, **overrides: Any
) -> ExtractionField | SimpleNamespace:
    """复制 ORM 字段或版本快照，仅覆盖指定属性。

    避免直接改动会话内对象（否则 commit 时会把解析后的配置误写回 extraction_field）。
    快照保留原载体及 version 等元数据，不交给 SQLAlchemy 检查或 ORM 构造器。
    """
    if isinstance(field, SimpleNamespace):
        data = copy.deepcopy(vars(field))
        data.update(overrides)
        return SimpleNamespace(**data)

    data = {c.key: getattr(field, c.key) for c in sa_inspect(field).mapper.column_attrs}
    data.update(overrides)
    return ExtractionField(**data)


def resolve_advanced_field(
    field: ExtractionField | SimpleNamespace,
    field_values: Dict[str, str],
    field_source_pages: Dict[str, Optional[List[int]]],
    pages_from: Optional[Dict[str, str]] = None,
) -> Tuple[ExtractionField | SimpleNamespace, Dict[str, Any]]:
    """把进阶字段解析为「等价普通字段」：占位符→值、page_source_field→page_range。

    Args:
        field_values: {普通字段 field_id: 抽取值}。
        field_source_pages: {普通字段 field_id: 可用页码}。模型自报优先、程序
            命中页兜底，由调用方经 derive_source_pages 算好。
        pages_from: {field_id: "model" | "refs"}，仅用于 provenance 记录页码来源，
            不影响联动结果；不传时一律记为 "refs"。

    Returns:
        (resolved_field, provenance)。provenance 含 _resolved_refs（各引用实际填入值）
        与（page 联动时）_page_link。来源字段无任何可用页码时抛 ValueError。
    """
    resolved_refs: Dict[str, str] = {}
    provenance: Dict[str, Any] = {}

    def _res(text: Any) -> Any:
        if not isinstance(text, str) or not text:
            return text
        for fid in collect_field_refs(text):
            resolved_refs[fid] = field_values.get(fid, "") or ""
        return resolve_field_refs(text, field_values)

    # search_config 深拷贝后就地解析
    sc = copy.deepcopy(field.search_config) if isinstance(field.search_config, dict) else field.search_config
    if isinstance(sc, dict):
        if field.search_type == "hybrid":
            def _resolve_nested(value: Any) -> Any:
                if isinstance(value, str):
                    return _res(value)
                if isinstance(value, list):
                    return [_resolve_nested(child) if not isinstance(child, str) else child
                            for child in _resolve_str_list(value, _res)]
                if isinstance(value, dict):
                    return {key: _resolve_nested(child) for key, child in value.items()}
                return value
            sc = _resolve_nested(sc)
            for item in sc.get("items", []):
                config, mode = _hybrid_page_config(item)
                src = config.get("page_source_field")
                if not src:
                    continue
                pages = (field_source_pages or {}).get(src) or []
                if not pages:
                    raise ValueError(f"来源字段 {src} 无可用页码，无法按页码联动混合检索")
                link = {"source_field": src, "source_pages": pages,
                        "pages_from": (pages_from or {}).get(src, "refs"), "mode": mode}
                if mode == "range":
                    start, end, capped = derive_page_range_from_model_pages(pages, config.get("max_pages"))
                    config["page_range"] = f"{start}-{end}"
                    link.update(derived_range=[start, end], capped=capped)
                else:
                    picked, capped = pick_model_pages(pages, config.get("max_pages"))
                    config["page_range"] = ",".join(str(p) for p in picked)
                    link.update(derived_pages=picked, capped=capped)
                provenance.setdefault("_hybrid_page_links", {})[item["id"]] = link
        for key, val in list(sc.items()):
            if isinstance(val, str):
                sc[key] = _res(val)
            elif isinstance(val, list):
                sc[key] = _resolve_str_list(val, _res)
        # Feature B：page 联动。取来源字段的**可用页码**（source_pages：模型自报
        # 优先、程序命中页兜底），不再要求模型必须自报——模型不返回 pages 是常态，
        # 老逻辑会让这类进阶字段永久失败。
        if field.search_type == "page" and sc.get("page_source_field"):
            src = sc["page_source_field"]
            pages = (field_source_pages or {}).get(src) or []
            if not pages:
                raise ValueError(f"来源字段 {src} 无可用页码，无法按页码联动取文")
            start, end, capped = derive_page_range_from_model_pages(pages, sc.get("max_pages"))
            sc["page_range"] = f"{start}-{end}"
            provenance["_page_link"] = {
                "source_field": src,
                "source_pages": pages,
                "pages_from": (pages_from or {}).get(src, "refs"),
                "mode": "range",
                "derived_range": [start, end], "capped": capped,
            }

    # table_match_keywords 解析（只剔除因引用变空的项）
    tmk = field.table_match_keywords
    if isinstance(tmk, list):
        tmk = _resolve_str_list(tmk, _res)

    # vl_config 解析（field_hints + 模板）
    vc = copy.deepcopy(field.vl_config) if isinstance(field.vl_config, dict) else field.vl_config
    if isinstance(vc, dict):
        for key in ("field_hints", "batch_prompt_template", "locate_prompt_template"):
            if isinstance(vc.get(key), str):
                vc[key] = _res(vc[key])
        # VL 页码联动：取来源字段可用页码派生**离散**目标页，改写成
        # page_range 逗号串复用现有通路（vl_service 三个方法无需感知联动）
        if field.source_type == "vl" and vc.get("page_source_field"):
            src = vc["page_source_field"]
            pages = (field_source_pages or {}).get(src) or []
            if not pages:
                raise ValueError(
                    f"来源字段 {src} 无可用页码，无法按页码联动 VL 抽取"
                )
            picked, capped = pick_model_pages(pages, vc.get("max_pages"))
            vc["page_range"] = ",".join(str(p) for p in picked)
            provenance["_page_link"] = {
                "source_field": src,
                "source_pages": pages,
                "pages_from": (pages_from or {}).get(src, "refs"),
                "mode": "discrete", "derived_pages": picked, "capped": capped,
            }

    resolved = _clone_field_transient(
        field,
        search_config=sc,
        table_match_keywords=tmk,
        vl_config=vc,
        # table_name_pattern 同时是表格抽取的占位符 label，必须与 prompt 一起解析，
        # 否则 label 仍是占位符原文、prompt 已是实际值，两边对不上导致「未找到」
        table_name_pattern=_res(field.table_name_pattern),
        table_extract_prompt=_res(field.table_extract_prompt),
        table_system_prompt=_res(field.table_system_prompt),
        table_match_prompt=_res(field.table_match_prompt),
        text_extract_prompt=_res(field.text_extract_prompt),
        text_system_prompt=_res(field.text_system_prompt),
        vl_extract_prompt=_res(field.vl_extract_prompt),
        vl_system_prompt=_res(field.vl_system_prompt),
    )

    if resolved_refs:
        provenance["_resolved_refs"] = resolved_refs
    # 引用解析成空串 = 上游字段没抽到值（或被删/被禁用），下游几乎必然空手而归，
    # 记一条 warning，避免用户只看到「进阶字段抽出来是空的」而无从排查
    empty_refs = [fid for fid, val in resolved_refs.items() if not str(val).strip()]
    if empty_refs:
        logger.warning(
            "进阶字段 {} 的引用未取到值: {}（来源字段未抽到 / 被删除 / 被禁用）",
            field.field_id, ", ".join(empty_refs),
        )
        provenance["_empty_refs"] = empty_refs
    return resolved, provenance


async def load_basic_field_results(
    file_id: str, session: AsyncSession
) -> Tuple[Dict[str, str], Dict[str, Optional[List[int]]], Dict[str, str]]:
    """载入某文件**已落库**的普通字段提取结果，供调试接口解析进阶字段引用。

    Returns:
        (field_values, field_source_pages, pages_from)，键均为普通字段 field_id。
        field_source_pages 是兜底后的可用页码（模型自报优先、程序命中页兜底）；
        pages_from 标记该页码来自模型自报（"model"）还是程序命中（"refs"），
        仅供 provenance 展示。
    """
    frow = (
        await session.execute(select(File).where(File.file_id == file_id))
    ).scalar_one_or_none()
    type_id = (frow.type_id if frow else None) or "default"
    rows = (
        await session.execute(
            select(ExtractionField, ExtractionResult)
            .join(ExtractionResult, ExtractionField.field_id == ExtractionResult.field_id)
            .where(
                ExtractionResult.file_id == file_id,
                ExtractionField.type_id == type_id,
                ExtractionField.is_advanced == 0,
            )
        )
    ).all()

    field_values: Dict[str, str] = {}
    field_source_pages: Dict[str, Optional[List[int]]] = {}
    pages_from: Dict[str, str] = {}
    for ef, er in rows:
        field_values[ef.field_id] = er.extracted_value
        model_pages = read_model_pages(er)
        field_source_pages[ef.field_id] = derive_source_pages(model_pages, er.source_refs) or None
        pages_from[ef.field_id] = "model" if model_pages else "refs"
    return field_values, field_source_pages, pages_from


async def resolve_advanced_field_from_db(
    file_id: str, field: ExtractionField | SimpleNamespace, session: AsyncSession
) -> Tuple[ExtractionField | SimpleNamespace, Dict[str, Any]]:
    """调试场景下解析进阶字段：用该文件已落库的普通字段结果填充引用。

    正式抽取走 `run_extraction` 的内存映射，不用这个（那里普通字段刚跑完，结果更新）。
    """
    field_values, field_source_pages, pages_from = await load_basic_field_results(file_id, session)
    return resolve_advanced_field(field, field_values, field_source_pages, pages_from)


# ── 页码区间解析（page 检索方式） ─────────────────────────────


def _parse_page_range(raw: Any) -> Optional[Tuple[int, int]]:
    """解析 '5' 或 '5-7' 形式的页码区间。

    Returns:
        (start_page, end_page)；不合法返回 None。
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if "-" in s:
        parts = s.split("-")
        if len(parts) != 2:
            return None
        a_str, b_str = parts[0].strip(), parts[1].strip()
        if not a_str or not b_str:
            return None
        try:
            a = int(a_str)
            b = int(b_str)
        except ValueError:
            return None
    else:
        try:
            a = int(s)
        except ValueError:
            return None
        b = a
    if a < 1 or b < a:
        return None
    return a, b


def slice_by_page_range(
    md: str,
    page_mapping: List[Dict[str, Any]],
    start_page: int,
    end_page: int,
    max_length: int,
) -> Dict[str, Any]:
    """按页码区间切 markdown。

    Returns:
        {"ok": True, "text": str, "start_pos": int, "end_pos": int,
         "length": int, "truncated": bool}
        失败时返回 {"ok": False, "reason": str}。
    """
    if not md:
        return {"ok": False, "reason": "文档内容为空"}
    if not page_mapping:
        return {
            "ok": False,
            "reason": "该文件无 page_mapping，无法按页码取文本",
        }

    anchors = [
        (page_num, entry["start_pos"])
        for entry in page_mapping
        if (page_num := to_int_page(entry.get("page_num"))) is not None
        and isinstance(entry.get("start_pos"), int)
    ]
    if not anchors:
        return {
            "ok": False,
            "reason": "该文件无有效 page_mapping，无法按页码取文本",
        }
    anchors.sort(key=lambda item: item[1])

    first_anchor_page = min(page_num for page_num, _ in anchors)
    leading_unmapped = start_page < first_anchor_page
    if leading_unmapped:
        slice_start = 0
    else:
        slice_start = next(
            (
                start_pos
                for page_num, start_pos in anchors
                if start_page <= page_num <= end_page
            ),
            None,
        )
    if slice_start is None:
        return {
            "ok": False,
            "reason": f"页码区间 {start_page}-{end_page} 不在文档范围内",
        }

    slice_end = len(md)
    for page_num, start_pos in anchors:
        if page_num > end_page:
            slice_end = start_pos
            break

    if slice_end <= slice_start:
        return {
            "ok": False,
            "reason": f"页码区间 {start_page}-{end_page} 切片为空",
        }

    text = md[slice_start:slice_end]
    truncated = False
    if len(text) > max_length:
        text = text[:max_length]
        truncated = True

    result = {
        "ok": True,
        "text": text,
        "start_pos": slice_start,
        "end_pos": slice_start + len(text),
        "length": len(text),
        "truncated": truncated,
    }
    if leading_unmapped:
        result["leading_unmapped"] = True
    return result


def split_md_by_pages(
    md: str,
    page_mapping: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """把整篇 markdown 按 page_mapping 拆成逐页列表。

    以每一页首个 block 锚点的 start_pos 作为页边界；仅首个锚点确为第 1 页时才
    从 0 起纳入前导内容，避免把未知前导内容错误标为后续页，末页切到文末。
    无内容（空白）的页码跳过。

    Args:
        md: 整篇 markdown。
        page_mapping: build_page_mapping 返回的映射（按 start_pos 排序）。

    Returns:
        [{"page_num": int, "content": str}, ...]，按页码升序。
        md 为空或无 page_mapping 时返回空列表。
    """
    if not md or not page_mapping:
        return []

    # 收集每一页首次出现的锚点位置（page_mapping 已按 start_pos 升序）
    page_starts: List[Tuple[int, int]] = []  # (page_num, start_pos)
    seen_pages: set = set()
    for entry in page_mapping:
        p = entry["page_num"]
        if p not in seen_pages:
            seen_pages.add(p)
            page_starts.append((p, entry["start_pos"]))

    # 按页码排序（防止映射中页序错乱）
    page_starts.sort(key=lambda x: x[0])

    results: List[Dict[str, Any]] = []
    for i, (page_num, start_pos) in enumerate(page_starts):
        # 只有首个锚点本身属于第 1 页，前导内容才可安全归属为第 1 页。
        slice_start = 0 if i == 0 and page_num == 1 else start_pos
        slice_end = page_starts[i + 1][1] if i + 1 < len(page_starts) else len(md)
        content = md[slice_start:slice_end]
        if not content.strip():
            continue
        results.append({"page_num": page_num, "content": content})

    return results


def slice_pages_in_range(
    md: str,
    page_mapping: List[Dict[str, Any]],
    start_page: int,
    end_page: int,
) -> List[Dict[str, Any]]:
    """按页码区间逐页切 markdown，返回每页 {page_num, content, start_pos, end_pos}。

    与 slice_by_page_range 返回单块整片不同，这里保留逐页边界，供 page 检索
    把区间拆成若干「单页」分别喂给模型（每页各带真实页码）。切片逻辑同
    split_md_by_pages（仅第 1 页锚点可含前导内容，末页切到文末），只额外做区间
    过滤并带上位置。未知前导内容不伪装成任何单页，交给 slice_by_page_range
    作为低置信范围回退。空白页跳过。md 为空或无 page_mapping 返回空列表。
    """
    if not md or not page_mapping:
        return []

    page_starts: List[Tuple[int, int]] = []
    seen_pages: set = set()
    for entry in page_mapping:
        p = entry["page_num"]
        if p not in seen_pages:
            seen_pages.add(p)
            page_starts.append((p, entry["start_pos"]))
    page_starts.sort(key=lambda x: x[0])

    results: List[Dict[str, Any]] = []
    for i, (page_num, start_pos) in enumerate(page_starts):
        slice_start = 0 if i == 0 and page_num == 1 else start_pos
        slice_end = page_starts[i + 1][1] if i + 1 < len(page_starts) else len(md)
        if page_num < start_page or page_num > end_page:
            continue
        content = md[slice_start:slice_end]
        if not content.strip():
            continue
        results.append({
            "page_num": page_num,
            "content": content,
            "start_pos": slice_start,
            "end_pos": slice_end,
        })

    return results


# ── 页码标记（注入模型的检索文本前缀，与 source_refs 页码对齐） ────

def _page_prefix(page_num: Any) -> str:
    """把页码格式化成注入模型的行首标记 '【第X页】\\n'；页码缺失时返回空串。"""
    s = str(page_num if page_num is not None else "").strip()
    return f"【第{s}页】\n" if s else ""


def _page_annotated_text(
    text: str,
    page_mapping: List[Dict[str, Any]],
    start_pos: Any,
    end_pos: Any,
    fallback_page: Any,
) -> str:
    """给一段检索原文加页码标记；跨页时按页边界逐段各标真实单页页码。

    模型只能依据标记判断内容在哪一页，因此跨页命中必须逐页标注——单一的
    「【第2-4页】+一大段文本」会让模型无从判断分布，自报页码只能靠猜。

    三级降级，任一条件不满足都退回与单一标记完全相同的行为：
    - page_mapping 为空 / 坐标缺失 → fallback_page 单标记
    - 文本长度与坐标跨度不吻合（如 chunk_service 给表格 chunk 加了表名前缀，
      此时 chunk_content != md[start:end]，按偏移切会错位）→ fallback_page 单标记
    - 切分结果只有一段（未跨页）→ fallback_page 单标记

    Args:
        text: 该条命中注入 prompt 的原文片段。
        page_mapping: 文件的块级页码映射。
        start_pos: 该片段在全文中的起始坐标。
        end_pos: 该片段在全文中的结束坐标。
        fallback_page: 降级时使用的页码（通常是 _result_page_num 的结果）。

    Returns:
        带【第X页】标记的文本；无任何可用页码时返回原文。
    """
    if (
        not page_mapping
        or not isinstance(start_pos, int)
        or not isinstance(end_pos, int)
        or len(text) != end_pos - start_pos
    ):
        return _page_prefix(fallback_page) + text

    segments = split_span_by_pages(page_mapping, start_pos, end_pos)
    if len(segments) <= 1:
        return _page_prefix(fallback_page) + text

    # 用 "\n" 连接，保证【第X页】标记总在行首（片段自身末尾未必带换行）
    return "\n".join(
        _page_prefix(seg["page_num"])
        + text[seg["start_pos"] - start_pos: seg["end_pos"] - start_pos]
        for seg in segments
    )


def _result_page_num(r: Dict[str, Any], page_mapping: List[Dict[str, Any]]) -> Any:
    """取检索结果页码：自带非空 page_num 优先，否则用 start/end_pos 查 page_mapping。"""
    if r.get("page_num") not in (None, ""):
        return r["page_num"]
    if r.get("start_pos") is not None and r.get("end_pos") is not None:
        return lookup_page_num(page_mapping, r["start_pos"], r["end_pos"])
    return ""


# ── source_refs 按「抽取值 ↔ 命中页内容」包含相似度排序 ────────────


def _norm_for_match(s: str) -> str:
    """归一化文本用于包含匹配：去空白/常见中英标点，转小写。"""
    s = re.sub(r"\s+", "", s or "")
    s = re.sub(r"[，。、；：！？,.;:!?\"'()（）\[\]【】]", "", s)
    return s.lower()


def containment_score(value: str, page_content: str) -> float:
    """抽取值被某页内容「包含」的程度，∈ [0, 1]。

    非对称：分母只用抽取值长度，故短抽取值被整页完全包含时得 1.0，
    避免用对称 ratio 导致「值短页长」时相似度被稀释到接近 0。

    - 完全包含 → 1.0
    - 部分命中（解析/OCR 差几个字）→ 最长公共子串占抽取值的比例
    - 无关 → 接近 0
    """
    v = _norm_for_match(value)
    p = _norm_for_match(page_content)
    if not v or not p:
        return 0.0
    if v in p:
        return 1.0
    m = SequenceMatcher(None, v, p).find_longest_match(0, len(v), 0, len(p))
    return m.size / len(v)


def _ref_best_containment(
    value: str, ref: Dict[str, Any], page_contents: Dict[int, str]
) -> float:
    """取该 ref 覆盖的各页中与抽取值包含度最高的分数。

    跨页 ref 用 page_nums 逐页取分（取最高），单页 ref 用 page_num；
    页码统一归一成 int 后查表——page_contents 的 key 来自 split_md_by_pages
    （int），而 ref.page_num 来自 lookup_page_num（str），不归一会恒 miss。
    """
    pages = ref.get("page_nums")
    if not isinstance(pages, list) or not pages:
        single = to_int_page(ref.get("page_num"))
        pages = [single] if single is not None else []
    return max(
        (
            containment_score(value, page_contents.get(to_int_page(p), ""))
            for p in pages
        ),
        default=0.0,
    )


def _sort_source_refs_by_page_containment(
    source_refs: Optional[Dict[str, Any]],
    extracted_value: str,
    page_contents: Dict[Any, str],
) -> None:
    """就地按包含相似度对 source_refs 各 label 分组内的 ref 排序（降序）。

    每条 ref 取其覆盖页的整页内容与 extracted_value 算 containment_score，
    跨页 ref（带 page_nums）取各页最高分。页码解析不出 / 该页无内容 → 得分 0，
    稳定地沉到末尾，不影响其余 ref。稳定排序保证同分保持原相对顺序。

    非 ref 列表键（_texts/_vl/_web_search）与非 list 值原样跳过。
    """
    if not source_refs or not extracted_value:
        return
    # page_contents 的 key 归一成 int，兼容历史数据里的字符串页码
    normalized: Dict[int, str] = {}
    for k, v in page_contents.items():
        ik = to_int_page(k)
        if ik is not None:
            normalized[ik] = v
    for key, refs in source_refs.items():
        if key in _NON_REF_KEYS or not isinstance(refs, list) or len(refs) < 2:
            continue
        refs.sort(
            key=lambda ref: _ref_best_containment(extracted_value, ref, normalized),
            reverse=True,
        )


# ── 章节解析 ────────────────────────────────────────────────

# 无编号标题的 level（叶子：恒大于任何编号 level，不参与父级边界）
_PLAIN_LEVEL = 90


def _strip_trailing_page_num(title: str) -> str:
    """去掉目录页码及其引导点，避免目录和正文产生不同标题。"""
    stripped = re.sub(r"(?:\s+|[.．…·]{2,}\s*)\d+$", "", title).strip()
    return stripped.rstrip(" .．…·") if stripped != title.strip() else stripped


# 编号体系 → level。顺序敏感：点分十进制必须早于单数字，否则 '7.1' 被切成 '7.'
_HEADING_RULES = [
    (1, re.compile(r"^第\s*[零〇一二三四五六七八九十百千\d]+\s*[章卷篇部]")),
    (1, re.compile(r"^[一二三四五六七八九十]+\s*[、.．]")),          # 一、 二.
    (2, re.compile(r"^[（(]\s*[一二三四五六七八九十]+\s*[)）]")),    # （一） (一)
    (2, re.compile(r"^第\s*[零〇一二三四五六七八九十百千\d]+\s*[节条]")),
    (4, re.compile(r"^[（(]\s*\d+\s*[)）]")),                        # (1) （1）
    (5, re.compile(r"^\d+\s*[)）]")),                               # 1）
    (3, re.compile(r"^\d+\s*[.．]\s*\d+(?:\s*[.．]\s*\d+)*")),       # 7.1  8.1.2
    (3, re.compile(r"^\d+\s*[、.．]")),                              # 1.  2、  3．
    (3, re.compile(r"^\d+(?=\s)")),                                  # 1 概述（纯数字+空格，兼容旧格式）
]


def _classify_heading(raw_title: str):
    """判定标题的编号层级。

    Returns:
        (level, number, clean_title, numbered) 四元组。
        无编号标题返回 (_PLAIN_LEVEL, "", 原标题, False)。
    """
    t = _strip_trailing_page_num(raw_title)
    # 工程图名中的尺寸不是编号，不能让“2.5米高挡土墙”截断 4.4.2。
    if re.match(r"^\d+(?:[.．]\d+)?(?:毫米|厘米|公里|米|公顷|亩|吨|万元|元|[%％])", t):
        return _PLAIN_LEVEL, "", t, False
    for level, pat in _HEADING_RULES:
        m = pat.match(t)
        if m:
            number = m.group(0).strip()
            clean = t[m.end():].strip()
            # 点分阿拉伯编号的段数就是其相对层级：1.1 → 3，
            # 1.1.1 → 4，避免所有多级编号都被压成同一层而截断父节。
            if level == 3 and re.match(r"^\d+\s*[.．]\s*\d", number):
                level = len(re.findall(r"\d+", number)) + 1
                clean = clean.lstrip(".．").strip()
            return level, number, clean or t, True
    return _PLAIN_LEVEL, "", t, False


@dataclass
class SectionInfo:
    """章节信息。"""
    index: int
    number: str
    title: str
    level: int
    numbered: bool
    start_pos: int
    end_pos: int        # 平铺边界：下一个任意标题（自身正文，向后兼容）
    tree_end_pos: int   # 层级边界：下一个 level ≤ 自己的标题（含子树）
    is_toc: bool = False  # 带尾部页码的目录候选；检索时有正文同章则优先正文


def _infer_heading_levels(metas):
    """对 MinerU 压平为同级 # 的标题，按章节作用域恢复混合编号层级。"""
    levels = []
    # 栈元素为（体系、体系内深度、实际层级）；局部序号只在当前章/节内比较。
    stack = []
    numeric_root = None
    next_numbers = [""] * len(metas)
    next_number = ""
    for i in range(len(metas) - 1, -1, -1):
        next_numbers[i] = next_number
        if metas[i][3]:
            next_number = re.sub(r"\s+", "", metas[i][1]).replace("．", ".")
    for i, (fallback, number, _title, numbered) in enumerate(metas):
        if not numbered:
            levels.append(_PLAIN_LEVEL)
            continue

        structural = number.startswith("第")
        parts = re.findall(r"\d+", number)
        decimal = bool(re.fullmatch(r"\d+(?:\s*[.．]\s*\d+)+", number))
        # 纯数字章节若后接同前缀多级编号，作为该编号树的根，而非局部列表。
        root = False
        if re.fullmatch(r"\d+[.．]?", number):
            marker = re.sub(r"\d+", "", number).replace("．", ".")
            next_number = next_numbers[i]
            root = next_number.startswith(parts[0] + ".") and bool(re.match(r"^\d+\.\d", next_number))
            # 已建立的根编号体系持续有效：后继章即使没有子节也必须闭合前章。
            local_series = any(entry[0] == "local" and entry[1] == fallback for entry in stack)
            if numeric_root and not local_series and marker == numeric_root[0] and int(parts[0]) > numeric_root[1]:
                root = True
            if root:
                numeric_root = marker, int(parts[0])

        if structural:
            numeric_root = None
            rank = {"部": 0, "篇": 0, "卷": 0, "章": 1, "节": 2, "条": 3}[number[-1]]
            while stack and not (stack[-1][0] == "structural" and stack[-1][1] < rank):
                stack.pop()
            level = max(fallback, stack[-1][2] + 1 if stack else 1)
            kind = "structural"
        elif fallback in (1, 2) and (
            not any(entry[0] == "decimal" for entry in stack)
            or any(entry[0] == "outline" and entry[1] == fallback for entry in stack)
        ):
            # 已有中文上层章不能因进入 1.1 被丢弃；章内第一次出现的中文枚举仍属局部。
            numeric_root = None
            rank = fallback
            while stack and not (
                stack[-1][0] == "structural"
                or (stack[-1][0] == "outline" and stack[-1][1] < rank)
            ):
                stack.pop()
            level = max(fallback, stack[-1][2] + 1 if stack else fallback)
            kind = "outline"
        elif decimal or root:
            rank = len(parts)
            while stack and (stack[-1][0] == "local" or (stack[-1][0] == "decimal" and stack[-1][1] >= rank)):
                stack.pop()
            structural_level = next((entry[2] for entry in reversed(stack) if entry[0] in ("structural", "outline")), 0)
            root_level = next((entry[2] for entry in stack if entry[0] == "decimal" and entry[1] == 1), None)
            level = (root_level + rank - 1) if root_level is not None else max(3, structural_level + 1) + max(0, rank - 2)
            kind = "decimal"
        else:
            rank = fallback
            while stack and stack[-1][0] == "local" and stack[-1][1] >= rank:
                stack.pop()
            scoped = any(entry[0] != "local" for entry in stack)
            level = stack[-1][2] + 1 if stack else fallback
            if not scoped:
                level = max(fallback, level)
            kind = "local"
        stack.append((kind, rank, level))
        levels.append(level)
    return levels


def parse_sections(content: str) -> List[SectionInfo]:
    """解析 Markdown 文档中所有章节（层级化）。

    编号及当前章/节上下文推断层级；Markdown 深度补充无编号标题及显式父子关系。
    全部压平为同级 # 时，无编号标题仍记为叶子。
    end_pos 为平铺边界（下一个任意标题），tree_end_pos 为层级边界（下一个
    level ≤ 自己的标题，父章因此包含全部子节内容）。

    Args:
        content: Markdown 文档内容。

    Returns:
        章节信息列表。
    """
    pattern = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
    matches = list(pattern.finditer(content))
    n = len(matches)

    raw_titles = [m.group(2).strip() for m in matches]
    metas = [_classify_heading(title) for title in raw_titles]
    markdown_levels = [len(m.group(1)) for m in matches]
    levels = _infer_heading_levels(metas)
    if len(set(markdown_levels)) > 1:
        markdown_stack = []
        last_numbered_level = 0
        for i, markdown_level in enumerate(markdown_levels):
            while markdown_stack and markdown_stack[-1][0] >= markdown_level:
                markdown_stack.pop()
            parent_level = markdown_stack[-1][1] if markdown_stack else 0
            if not metas[i][3]:
                # 混合压平文档的同级插图仍属于当前编号章节，不提升为新根。
                levels[i] = (parent_level or last_numbered_level) + 1
            elif markdown_stack:
                levels[i] = max(levels[i], parent_level + 1)
            if metas[i][3]:
                last_numbered_level = levels[i]
            markdown_stack.append((markdown_level, levels[i]))
    sections: List[SectionInfo] = []

    for i, m in enumerate(matches):
        _fallback, number, title, numbered = metas[i]
        level = levels[i]
        flat_end = matches[i + 1].start() if i + 1 < n else len(content)
        tree_end = len(content)
        for j in range(i + 1, n):
            if levels[j] <= level:
                tree_end = matches[j].start()
                break
        sections.append(
            SectionInfo(
                index=i,
                number=number,
                title=title,
                level=level,
                numbered=numbered,
                start_pos=m.start(),
                end_pos=flat_end,
                tree_end_pos=tree_end,
                is_toc=numbered and _strip_trailing_page_num(raw_titles[i]) != raw_titles[i],
            )
        )

    return sections


def _section_body_aliases(sections: List[SectionInfo]) -> Dict[int, SectionInfo]:
    """只合并同编号、同标题的目录/正文，保留不同正文中的同名章节。"""
    def key(section):
        number = re.sub(r"\s+", "", section.number).replace("．", ".").rstrip(".")
        return number, re.sub(r"\s+", "", section.title)

    bodies = {}
    for section in sections:
        if not section.is_toc:
            bodies.setdefault(key(section), []).append(section)
    aliases = {}
    for section in sections:
        candidates = bodies.get(key(section), []) if section.is_toc else []
        if candidates:
            # 合订文件可能多次出现相同编号，优先该目录后最近的正文。
            aliases[section.index] = min(
                candidates,
                key=lambda body: (body.index < section.index, abs(body.index - section.index)),
            )
    return aliases


# ── 检索方法 ────────────────────────────────────────────────

def _default_max_total_results(max_results: int, keywords: Optional[Sequence[str]]) -> int:
    """默认总量按每关键词上限乘关键词数；无关键词时保留单组上限。"""
    keyword_count = len(keywords or ())
    return max_results * max(keyword_count, 1)


def _search_context_sync(
    content: str,
    config: Dict[str, Any],
    chunks: Sequence["ChunkRow"] = (),
    *,
    candidate_only: bool = False,
    chunk_projections: Optional[Sequence[TextProjection]] = None,
) -> List[Dict[str, Any]]:
    keywords = config.get("keywords", [])
    context_before = config.get("context_before", 200)
    context_after = config.get("context_after", 200)
    max_results = config.get("max_results", 5)
    # 留空时允许每个关键词都拿满各自的 max_results；显式写 0 表示不限总量。
    max_total = config.get("max_total_results")
    if max_total is None:
        max_total = _default_max_total_results(max_results, keywords)
    sort_order = config.get("sort_order", "relevance")
    ignore_whitespace = bool(config.get("ignore_whitespace", False))

    results = []
    projection = TextProjection.build(content, ignore_whitespace)
    for keyword in keywords:
        for pos, match_end in projection.spans(keyword):
            start = max(0, pos - context_before)
            end = min(len(content), match_end + context_after)
            context_text = content[start:end]
            results.append({
                "keyword": keyword,
                "position": pos,
                "context": context_text,
                "start_pos": start,
                "end_pos": end,
            })

    # 先合并原文窗口，避免密集命中重复注入并占满条数限额；后续仍逐页标注。
    results = merge_keyword_spans(content, results, text_key="context", sort_order=sort_order)
    # 分组排序 + 每关键词限额 + 轮转合并到总量上限
    return rank_and_truncate(
        results,
        weights=compute_keyword_weights(
            keywords,
            chunks,
            ignore_whitespace=ignore_whitespace,
            projections=chunk_projections,
        ),
        segment_key="context",
        ignore_whitespace=ignore_whitespace,
        order_key="position",
        max_results=max_results,
        max_total=0 if candidate_only else max_total,
        sort_order=sort_order,
    )


async def search_context(
    content: str,
    config: Dict[str, Any],
    chunks: Sequence["ChunkRow"] = (),
    *,
    candidate_only: bool = False,
    chunk_projections: Optional[Sequence[TextProjection]] = None,
) -> List[Dict[str, Any]]:
    """上下文检索：定位关键词，补齐表格并合并重叠窗口后排序截断。

    Args:
        content: 文档全文。
        config: search_config 配置，包含:
            - keywords: 关键词列表
            - context_before: 关键词前取的字符数（默认 200）
            - context_after: 关键词后取的字符数（默认 200）
            - max_results: **每个关键词**最大返回条数（默认 5）
            - max_total_results: 总条数上限（缺省 = max_results × 关键词数；显式 0 = 不限）
            - sort_order: relevance（默认）/ asc / desc
        chunks: 该文件的分块快照，仅用于算 IDF；缺省时相关度退化为覆盖度计数。
        chunk_projections: 可选的快照分块投影缓存，避免重复构建 TextProjection。

    Returns:
        检索结果列表，每项包含 keyword, position, context。
    """
    return await asyncio.to_thread(
        _search_context_sync,
        content,
        config,
        chunks,
        candidate_only=candidate_only,
        chunk_projections=chunk_projections,
    )


async def search_section(
    content: str, config: Dict[str, Any], *, candidate_only: bool = False
) -> List[Dict[str, Any]]:
    """章节检索：匹配章节标题并返回章节内容。

    Args:
        content: 文档全文。
        config: search_config 配置，包含:
            - section_pattern: 章节标题模式
            - section_match_type 或 match_type: 匹配方式 (exact/fuzzy/contains/llm)
            - threshold: 模糊匹配阈值（默认 0.8）
            - max_results: 最大返回条数（默认 3）
            - sort_order: 排序方式 asc/desc（默认 asc，按章节顺序）

    Returns:
        检索结果列表，每项包含 keyword(=section_pattern), section_number, section_title, content。
    """
    section_pattern = config.get("section_pattern", "")
    # 兼容两种字段名：section_match_type（设计文档）和 match_type
    match_type = config.get("section_match_type") or config.get("match_type", "contains")
    threshold = config.get("threshold", 0.8)
    max_results = config.get("max_results", 3)
    sort_order = config.get("sort_order", "asc")

    sections = parse_sections(content)
    body_aliases = _section_body_aliases(sections)
    results = []

    # LLM 匹配：一次性给出所有章节标题列表，让模型返回匹配的序号
    if match_type == "llm" and section_pattern:
        section_lines = [
            f"{i + 1}. {section.number} {section.title}"
            for i, section in enumerate(sections)
        ]
        try:
            runtime_config = get_config()
            extraction_config = resolve_model_config(runtime_config).extraction
            prompt = _fit_section_match_prompt(
                section_lines,
                section_pattern,
                len(sections) if candidate_only else max_results,
                config.get("section_match_prompt"),
                extraction_config.max_context_tokens,
                encoding_name_for(runtime_config),
            )
            response = await chat_completion(prompt)
            indices = [int(x) for x in re.findall(r"\d+", response)]
            for idx in indices:
                if 1 <= idx <= len(sections):
                    section = sections[idx - 1]
                    section = body_aliases.get(section.index, section)
                    section_content = content[section.start_pos:section.tree_end_pos]
                    results.append({
                        "section_number": section.number,
                        "section_title": section.title,
                        "section_index": section.index,
                        "level": section.level,
                        "content": section_content,
                        "start_pos": section.start_pos,
                        "end_pos": section.tree_end_pos,
                    })
        except Exception as e:
            logger.warning("LLM 章节匹配失败: {}", e)
            mark_retry_failure()
    elif match_type != "llm":
        # 非 LLM 匹配：移出事件循环避免大文档或慢正则阻塞协程
        ignore_whitespace = bool(config.get("ignore_whitespace", False))

        def _match_sections_sync() -> List[Dict[str, Any]]:
            matched_rows: List[Dict[str, Any]] = []
            for section in sections:
                target = body_aliases.get(section.index, section)
                if matches_text(
                    target.title,
                    section_pattern,
                    match_type=match_type,
                    ignore_whitespace=ignore_whitespace,
                    threshold=threshold,
                ):
                    matched_rows.append({
                        "section_number": target.number,
                        "section_title": target.title,
                        "section_index": target.index,
                        "level": target.level,
                        "content": content[target.start_pos:target.tree_end_pos],
                        "start_pos": target.start_pos,
                        "end_pos": target.tree_end_pos,
                    })
            return matched_rows

        results = await asyncio.to_thread(_match_sections_sync)

    # 目录命中已映射到正文；按节点去重，不丢掉不同章中同名的“保障措施”等。
    deduped: Dict[int, Dict[str, Any]] = {}
    for r in results:
        deduped[r["section_index"]] = r
    results = list(deduped.values())

    # 按章节索引排序
    results.sort(key=lambda x: x["section_index"], reverse=(sort_order == "desc"))

    # section_pattern 作为占位符标签（与前端下拉插入的标签一致，contains/fuzzy/llm
    # 命中标题 ≠ pattern 时也能对上）；空 pattern 时下游回退 section_title
    for r in results:
        r["keyword"] = section_pattern

    # 限制返回条数
    return results if candidate_only else results[:max_results]


def _search_rule_sync(
    content: str,
    config: Dict[str, Any],
    chunks: Sequence["ChunkRow"] = (),
    *,
    candidate_only: bool = False,
    chunk_projections: Optional[Sequence[TextProjection]] = None,
) -> List[Dict[str, Any]]:
    keywords = config.get("keywords", [])
    # 设计文档指定的默认停用词
    default_stop_words = ["#", "##", "###", "\n\n", "\n", "。", ".", "；", ";"]
    stop_words = config.get("stop_words", default_stop_words)
    direction = config.get("direction", "forward")
    min_length = config.get("min_length", 2)
    max_length = config.get("max_length", 200)
    max_results = config.get("max_results", 5)
    # 留空时允许每个关键词都拿满各自的 max_results；显式写 0 表示不限总量。
    max_total = config.get("max_total_results")
    if max_total is None:
        max_total = _default_max_total_results(max_results, keywords)
    sort_order = config.get("sort_order", "relevance")
    ignore_whitespace = bool(config.get("ignore_whitespace", False))

    results = []

    projection = TextProjection.build(content, ignore_whitespace)
    for keyword in keywords:
        for pos, end_pos in projection.spans(keyword):

            # 向【前文】方向扩展（direction=backward）：从关键词开头 pos 向左，
            # 止于最近停用词之后；无停用词时扩展到 max_length。
            # 仅在该方向启用时才扩展，否则 start 固定在关键词开头。
            start = pos
            if direction in ("backward", "both"):
                search_start = max(0, pos - max_length)
                start = search_start  # 无停用词时扩展到最大范围
                for stop_word in stop_words:
                    stop_span = next(
                        projection.literal_spans(
                            stop_word, search_start, pos,
                            require_end=True, from_end=True
                        ),
                        None,
                    )
                    if stop_span:
                        # 保留最靠近关键词的停用词边界（最大的结束位置）
                        start = max(start, stop_span[1])

            # 向【后文】方向扩展（direction=forward）：从关键词结尾 end_pos 向右，
            # 止于最近停用词之前；无停用词时扩展到 max_length。
            # 仅在该方向启用时才扩展，否则 end 固定在关键词结尾。
            end = end_pos
            if direction in ("forward", "both"):
                search_end = min(len(content), end_pos + max_length)
                end = search_end  # 无停用词时扩展到最大范围
                for stop_word in stop_words:
                    stop_span = next(
                        projection.literal_spans(
                            stop_word, end_pos, search_end,
                            require_end=False
                        ),
                        None,
                    )
                    if stop_span:
                        # 保留最靠近关键词的停用词（最小的开始位置）；停止词末端
                        # 可越过窗口，但其起点已落入本次扩展范围。
                        end = min(end, stop_span[0])

            raw_text = content[start:end]
            extracted_text = raw_text.strip()
            # 去掉首尾空白时同步收紧全文坐标，保证逐页标注及引用定位不偏移。
            start += len(raw_text) - len(raw_text.lstrip())
            end = start + len(extracted_text)

            # 检查最小长度
            if len(extracted_text) < min_length:
                continue

            results.append({
                "keyword": keyword,
                "position": pos,
                "extracted_text": extracted_text,
                "start_pos": start,
                "end_pos": end,
            })

    # 规则扩展同样可能重叠，补齐表格后按原文坐标合并，再应用条数限额。
    results = merge_keyword_spans(content, results, text_key="extracted_text", sort_order=sort_order)
    # 分组排序 + 每关键词限额 + 轮转合并到总量上限
    return rank_and_truncate(
        results,
        weights=compute_keyword_weights(
            keywords,
            chunks,
            ignore_whitespace=ignore_whitespace,
            projections=chunk_projections,
        ),
        segment_key="extracted_text",
        ignore_whitespace=ignore_whitespace,
        order_key="position",
        max_results=max_results,
        max_total=0 if candidate_only else max_total,
        sort_order=sort_order,
    )


async def search_rule(
    content: str,
    config: Dict[str, Any],
    chunks: Sequence["ChunkRow"] = (),
    *,
    candidate_only: bool = False,
    chunk_projections: Optional[Sequence[TextProjection]] = None,
) -> List[Dict[str, Any]]:
    """规则检索：关键词 + 停用词边界扩展。

    Args:
        content: 文档全文。
        config: search_config 配置，包含:
            - keywords: 关键词列表
            - stop_words: 停用词列表（默认 ["#", "##", "###", "\\n\\n", "\\n", "。", ".", "；", ";"]）
            - direction: 扩展方向。forward=向关键词【后文】扩展；
              backward=向关键词【前文】扩展；both=双向（默认 forward）
            - min_length: 最小提取长度（默认 2）
            - max_length: 最大提取长度（默认 200）
            - max_results: **每个关键词**最大返回条数（默认 5）
            - max_total_results: 总条数上限（缺省 = max_results × 关键词数；显式 0 = 不限）
            - sort_order: relevance（默认）/ asc / desc
        chunks: 该文件的分块快照，仅用于算 IDF；缺省时相关度退化为覆盖度计数。
        chunk_projections: 可选的快照分块投影缓存，避免重复构建 TextProjection。

    Returns:
        检索结果列表，每项包含 keyword, position, extracted_text。
    """
    return await asyncio.to_thread(
        _search_rule_sync,
        content,
        config,
        chunks,
        candidate_only=candidate_only,
        chunk_projections=chunk_projections,
    )


def _search_chunk_db_sync(
    file_id: str,
    config: Dict[str, Any],
    chunks: Sequence["ChunkRow"],
    *,
    candidate_only: bool = False,
    chunk_projections: Optional[Sequence[TextProjection]] = None,
) -> List[Dict[str, Any]]:
    # 统一优先读 keywords（数组），兼容旧 keyword_filter（逗号分隔字符串）
    keywords = config.get("keywords", [])
    if not keywords:
        keyword_filter = config.get("keyword_filter")
        if keyword_filter and isinstance(keyword_filter, str):
            keywords = [k.strip() for k in re.split(r"[,，]", keyword_filter) if k.strip()]
    # 兼容两种字段名：max_results（设计文档）和 top_k
    max_results = config.get("max_results") or config.get("top_k", 10)
    # 留空时允许每个关键词都拿满各自的 max_results；无关键词时按单组上限处理。
    max_total = config.get("max_total_results")
    if max_total is None:
        max_total = _default_max_total_results(max_results, keywords)
    sort_order = config.get("sort_order", "relevance")
    ignore_whitespace = bool(config.get("ignore_whitespace", False))

    # 快照是不可变元组，故用 sorted 而非原地 sort。这里恒按 chunk_index 升序，
    # 倒序/相关度由 rank_and_truncate 统一处理。
    has_cached_projections = (
        chunk_projections is not None and len(chunk_projections) == len(chunks)
    )
    if has_cached_projections:
        paired = sorted(
            zip(chunks, chunk_projections), key=lambda item: item[0].chunk_index
        )
        ordered_chunks = [c for c, _ in paired]
        ordered_projections: Optional[Sequence[TextProjection]] = [p for _, p in paired]
    else:
        ordered_chunks = sorted(chunks, key=lambda x: x.chunk_index)
        ordered_projections = None

    def _row(chunk, keyword: str = "") -> Dict[str, Any]:
        row = {
            "chunk_id": chunk.chunk_id,
            "chunk_index": chunk.chunk_index,
            "chunk_content": chunk.chunk_content,
            "start_pos": chunk.start_pos,
            "end_pos": chunk.end_pos,
            "page_num": chunk.page_num or "",
        }
        if keyword:
            row["keyword"] = keyword
        return row

    # 收集**全部**命中后再排序截断：早停会让相关度只能在前 N 条里排，等于没排
    results: List[Dict[str, Any]] = []
    proj_by_index: Optional[Dict[Any, TextProjection]] = None
    if keywords:
        # 只构建一次分块投影，跨过滤、compute_keyword_weights 与 score_segment 三处复用。
        if ordered_projections is None:
            ordered_projections = [
                TextProjection.build(c.chunk_content or "", ignore_whitespace)
                for c in ordered_chunks
            ]
        proj_by_index = {
            chunk.chunk_index: proj
            for chunk, proj in zip(ordered_chunks, ordered_projections)
        }
        for kw in keywords:
            for chunk, projection in zip(ordered_chunks, ordered_projections):
                if projection.has_match(kw, False):
                    results.append(_row(chunk, kw))
    else:
        # 无关键词时全部纳入候选，由截断层取前 max_results 个
        results = [_row(chunk) for chunk in ordered_chunks]

    return rank_and_truncate(
        results,
        weights=compute_keyword_weights(
            keywords,
            ordered_chunks,
            ignore_whitespace=ignore_whitespace,
            projections=ordered_projections,
        ),
        segment_key="chunk_content",
        ignore_whitespace=ignore_whitespace,
        order_key="chunk_index",
        max_results=max_results,
        max_total=0 if candidate_only else max_total,
        sort_order=sort_order,
        segment_projections=proj_by_index,
        projection_key="chunk_index",
    )


async def search_chunk_db(
    file_id: str,
    config: Dict[str, Any],
    chunks: Sequence["ChunkRow"],
    *,
    candidate_only: bool = False,
    chunk_projections: Optional[Sequence[TextProjection]] = None,
) -> List[Dict[str, Any]]:
    """关系数据库检索：从快照的分块集合按关键词过滤。

    Args:
        file_id: 文件 ID（仅用于日志）。
        config: search_config 配置，包含:
            - keyword_filter 或 keywords: 关键词（单个字符串或列表）
            - max_results 或 top_k: **每个关键词**返回条数（默认 10）
            - max_total_results: 总条数上限（缺省 = max_results × 关键词数；显式 0 = 不限）
            - sort_order: relevance（默认）/ asc / desc
        chunks: 快照中的分块集合（并发安全的只读快照）。
        chunk_projections: 可选的快照分块投影缓存，避免跨阶段/跨字段重复构建。

    Returns:
        检索结果列表，每项包含 chunk_id, chunk_index, chunk_content。
    """
    return await asyncio.to_thread(
        _search_chunk_db_sync,
        file_id,
        config,
        chunks,
        candidate_only=candidate_only,
        chunk_projections=chunk_projections,
    )


def needs_vector_index(fields: Iterable[Any]) -> bool:
    """该批字段里是否存在 vector_db 检索，决定快照要不要拉子块向量。

    进阶字段的 search_type 同样算——它解析引用后仍走同一套检索核心。
    """
    return any(
        getattr(f, "search_type", None) == "vector_db"
        or (getattr(f, "search_type", None) == "hybrid" and any(
            item.get("source_type") == "text" and item.get("method") == "vector_db"
            for item in (getattr(f, "search_config", None) or {}).get("items", [])
        ))
        for f in fields
    )


def normalize_query_texts(raw: Any) -> List[str]:
    """query_text 归一化：单串 / 数组 / None 一律收敛成去重后的非空字符串列表。

    存量配置是单串，归一后为单元素列表——占位符标签不变，老 prompt 照常生效。
    去首尾空白：占位符 label 匹配时会 strip，keyword 带空格会永远对不上。
    """
    if raw is None:
        return []

    items = raw if isinstance(raw, list) else [raw]
    out: List[str] = []
    seen = set()
    for item in items:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _parent_hit_row(parent: Any, keyword: str, score: float) -> Dict[str, Any]:
    """把父块投影成检索结果行。

    形态与 chunk_db 一致（segment_key='chunk_content'），故
    _build_text_source_refs / bbox / 页码链路全部无需改动。
    """
    return {
        "keyword": keyword,
        "chunk_id": parent.chunk_id,
        "chunk_index": parent.chunk_index,
        "chunk_content": parent.chunk_content,
        "start_pos": parent.start_pos,
        "end_pos": parent.end_pos,
        "page_num": parent.page_num,
        "score": score,
    }


async def search_vector_db(
    file_id: str,
    config: Dict[str, Any],
    index: Optional[FileVectorIndex] = None,
    *,
    candidate_only: bool = False,
) -> List[Dict[str, Any]]:
    """向量检索：多路 query 各自全量打分，命中子块映射回父块。

    **不走 ANN**：抽取链路的检索恒带 file_id 过滤，范围只有单文件几千个
    子块，IVF 先选簇再过滤只探 0.4% 的簇，会静默丢召回。改为对 index 里
    该文件的全部子块向量做内存点积。

    Args:
        file_id: 文件 ID。
        config: search_config，包含:
            - query_text: 查询文本，单串或数组。数组时多路检索，
              **每路结果挂自己的 keyword 作为独立占位符标签**。
            - top_k: 返回条数上限（可选）。不配则走阈值 + 相对分差，
              以 milvus.max_results 兜底。
            - score_threshold: 绝对相似度下限（可选）。
            - score_ratio: 相对分差系数（可选，默认 milvus.score_ratio）。
        index: 该文件的子块向量索引（来自 extraction_snapshot）。为 None
            表示未装载（存量文件未重跑 / Milvus 不可用），返回空。

    Returns:
        检索结果列表，每项是一个**父块**，含 keyword / chunk_id /
        chunk_index / chunk_content / start_pos / end_pos / page_num / score。
    """
    query_texts = normalize_query_texts(config.get("query_text"))
    if not query_texts:
        return []

    if index is None:
        logger.warning(
            "file_id={} 未装载子块向量，vector_db 检索无命中"
            "（存量文件需 POST /file/{}/retry/chunking 重跑）",
            file_id, file_id,
        )
        return []

    if index.degraded:
        logger.warning(
            "file_id={} 子块数超全量打分上限或已关闭精确路径，本次 vector_db 检索走 ANN",
            file_id,
        )
        return await _search_vector_db_ann(
            file_id, config, query_texts, index, candidate_only=candidate_only
        )

    if index.size == 0:
        logger.warning(
            "file_id={} 在当前 Milvus collection 中无任何子块向量，"
            "vector_db 检索无命中（存量文件需 POST /file/{}/retry/chunking 重跑）",
            file_id, file_id,
        )
        return []

    vectors = await get_embeddings(query_texts)
    if not vectors or len(vectors) != len(query_texts):
        logger.warning("query 向量化失败或数量不符，vector_db 检索放弃")
        return []

    milvus_cfg = get_config().milvus
    score_threshold = config.get("score_threshold")
    score_ratio = config.get("score_ratio", milvus_cfg.score_ratio)
    top_k = config.get("top_k")
    max_results = milvus_cfg.max_results
    candidate_max_results = max(len(index.parents), 1) if candidate_only else max_results

    results: List[Dict[str, Any]] = []
    for keyword, vector in zip(query_texts, vectors):
        hits = await asyncio.to_thread(
            select_parent_hits,
            index,
            np.asarray(vector, dtype=np.float32),
            score_threshold=score_threshold,
            score_ratio=score_ratio,
            top_k=None if candidate_only else top_k,
            max_results=candidate_max_results,
        )
        for parent_id, score in hits:
            parent = index.parents.get(parent_id)
            if parent is None:
                # Milvus 有向量但父块已不在 MySQL（删除竞态 / 孤儿向量）
                continue
            results.append(_parent_hit_row(parent, keyword, score))

    return results


def _supports_kwarg(func: Any, name: str) -> bool:
    """检查目标可调用对象是否接受指定关键字参数（含 **kwargs）。"""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.name == name or p.kind == inspect.Parameter.VAR_KEYWORD
        for p in params
    )


def _rank_ann_parent_hits(
    raw_hits: Iterable[Dict[str, Any]],
    parent_map: Mapping[str, Any],
    *,
    score_threshold: Optional[float],
    score_ratio: float,
    limit: Optional[int],
) -> List[Tuple[str, float]]:
    """将 ANN 子块命中对齐为精确路径口径的父块结果。

    处理顺序：过滤有效父块 → 按 parent_chunk_id 去重取最高子块分 →
    降序排序 → 绝对阈值 → 相对分差（score_ratio）→ 条数截断。
    """
    best: Dict[str, float] = {}
    for hit in raw_hits:
        parent_id = hit.get("parent_chunk_id")
        if not parent_id or parent_id not in parent_map:
            continue
        score = float(hit.get("score", 0.0))
        if parent_id not in best or score > best[parent_id]:
            best[parent_id] = score

    ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)

    if score_threshold is not None:
        ranked = [(p, s) for p, s in ranked if s >= score_threshold]

    if ranked and score_ratio and score_ratio > 0:
        floor = ranked[0][1] * score_ratio
        ranked = [(p, s) for p, s in ranked if s >= floor]

    if limit is not None:
        ranked = ranked[:limit]
    return ranked


async def _search_vector_db_ann(
    file_id: str,
    config: Dict[str, Any],
    query_texts: List[str],
    index: Optional[FileVectorIndex] = None,
    *,
    parents: Optional[Mapping[str, Any]] = None,
    candidate_only: bool = False,
) -> List[Dict[str, Any]]:
    """Milvus 过滤 ANN 路径（用于大文件降级与 Agent 多文件无常驻矩阵检索）。

    扩大子块候选拉取量后按 parent_chunk_id 去重取最高子块分，再依次应用
    绝对 score_threshold、相对 score_ratio 与 top_k/max_results 截断，
    与精确路径 select_parent_hits 语义保持一致。
    """
    vectors = await get_embeddings(query_texts)
    if not vectors or len(vectors) != len(query_texts):
        return []

    milvus_cfg = get_config().milvus
    explicit_top_k = config.get("top_k")
    max_results = getattr(milvus_cfg, "max_results", 20)
    final_limit = explicit_top_k if explicit_top_k else max_results
    subchunk_limit = min(max(final_limit * 8, 64), 2000)
    score_threshold = config.get("score_threshold")
    score_ratio = config.get("score_ratio", getattr(milvus_cfg, "score_ratio", 0.0))
    ann_nprobe = max(64, int(getattr(milvus_cfg, "ann_nprobe", 64)))
    parent_map = parents if parents is not None else (index.parents if index is not None else {})

    client = await run_in_milvus_executor(get_milvus_client)
    asearch = getattr(client, "asearch", None)
    asearch_candidates = getattr(client, "asearch_candidates", None)
    search_target = asearch if callable(asearch) else client.search
    search_accepts_nprobe = _supports_kwarg(search_target, "nprobe")

    results: List[Dict[str, Any]] = []
    for keyword, vector in zip(query_texts, vectors):
        if candidate_only:
            if callable(asearch_candidates):
                raw_hits = await asearch_candidates(
                    query_vector=vector,
                    file_id=file_id,
                    score_threshold=score_threshold,
                    score_ratio=score_ratio,
                )
            else:
                raw_hits = await run_in_milvus_executor(
                    client.search_candidates,
                    query_vector=vector,
                    file_id=file_id,
                    score_threshold=score_threshold,
                    score_ratio=score_ratio,
                )
            ranked = _rank_ann_parent_hits(
                raw_hits,
                parent_map,
                score_threshold=score_threshold,
                score_ratio=score_ratio,
                limit=None,
            )
        else:
            search_kwargs: Dict[str, Any] = {
                "query_vector": vector,
                "top_k": subchunk_limit,
                "file_id": file_id,
                "score_threshold": score_threshold,
            }
            if search_accepts_nprobe:
                search_kwargs["nprobe"] = ann_nprobe
            if callable(asearch):
                raw_hits = await asearch(**search_kwargs)
            else:
                raw_hits = await run_in_milvus_executor(client.search, **search_kwargs)
            ranked = _rank_ann_parent_hits(
                raw_hits,
                parent_map,
                score_threshold=score_threshold,
                score_ratio=score_ratio,
                limit=final_limit,
            )
        for parent_id, score in ranked:
            parent = parent_map.get(parent_id)
            if parent is None:
                continue
            results.append(_parent_hit_row(parent, keyword, score))

    return results


async def search_vector_db_ann(
    file_id: str,
    config: Dict[str, Any],
    *,
    parents: Mapping[str, Any],
    candidate_only: bool = False,
) -> List[Dict[str, Any]]:
    """无常驻向量矩阵的 Milvus 过滤 ANN 检索入口（供 Agent 等多文件场景调用）。"""
    query_texts = normalize_query_texts(config.get("query_text"))
    if not query_texts:
        return []
    return await _search_vector_db_ann(
        file_id,
        config,
        query_texts,
        index=None,
        parents=parents,
        candidate_only=candidate_only,
    )


# ── 提取主流程 ──────────────────────────────────────────────

# JSON 输出格式说明（附加到 prompt 末尾）
JSON_OUTPUT_INSTRUCTION = f"""

{REASON_FIRST_VALUE_CONSTRAINT}
请以 JSON 格式返回结果，字段顺序必须严格保持为 reason、value、pages：
{{"reason": "分步、可核验的分析和判定依据", "value": "提取的值", "pages": [3, 5]}}
只返回**一个** JSON 对象，**禁止**返回对象数组（不要用 [ ] 把多个 {{reason, value, ...}} 括起来）。若文中存在多个符合条件的内容，请按 system_prompt 的要求归并为单个 value（如无特别要求则用顿号/换行拼成一个字符串），不要拆成多条记录。
注意：value 本身的格式请严格遵循 system_prompt 中的要求（如有），可以是字符串、JSON数组或JSON对象——但最外层始终是上面那**一个**对象。
pages 为你得出该值时实际参考的页码列表（整数数组）。检索文本中每处【第X页】标记表示其后内容所在的页码，同一段落跨页时会出现多个标记；请以你引用内容之前**最近**的那个标记为准，不要跨标记推断。若无法确定则返回空数组 []。
重点关注：只要输出json结果不要带有```等标识,value和reason的值中不得含有英文标点符号。
**JSON 转义规范**：value 和 reason 中的特殊字符必须正确转义。反斜杠必须写成 \\\\（两个反斜杠），百分号等特殊字符前的反斜杠同样需要转义（如 \\% 应写成 \\\\%）。换行符、制表符等标准转义（\\n \\t \\" 等）保持不变。
"""


def _fit_prompt_result_texts(
    prompt_template: str,
    results_by_label: Dict[str, str],
    *,
    system_prompt: str = "",
    max_chars: int | None = None,
    max_tokens: int | None = None,
    encoding_name: str | None = None,
) -> Dict[str, str]:
    """裁剪注入证据；字符上限保持兼容，Token 上限按完整提示词核算。"""
    source = {label: text for label, text in results_by_label.items() if text}
    total_chars = sum(map(len, source.values()))
    if max_chars and total_chars > max_chars:
        remaining = max_chars
        bounded: Dict[str, str] = {}
        for index, (label, text) in enumerate(source.items()):
            allocation = (
                remaining if index == len(source) - 1
                else min(remaining, max_chars * len(text) // total_chars)
            )
            bounded[label] = text[:allocation]
            remaining -= allocation
        source = bounded

    def request_tokens(candidate: Dict[str, str]) -> int:
        user_prompt = replace_search_result_placeholders(
            prompt_template, candidate
        ) + JSON_OUTPUT_INSTRUCTION
        messages = ([{"role": "system", "content": system_prompt}] if system_prompt else [])
        messages.append({"role": "user", "content": user_prompt})
        return sum(_estimate_prompt_message_tokens(message, encoding_name) for message in messages)

    if not max_tokens or request_tokens(source) <= max_tokens:
        return source

    token_counts = {label: count_tokens(text, encoding_name) for label, text in source.items()}

    def scaled(ratio: int) -> Dict[str, str]:
        return {
            label: truncate_text_to_tokens(
                text, token_counts[label] * ratio // 1000, encoding_name=encoding_name
            )
            for label, text in source.items()
        }

    low, high = 0, 1000
    best = scaled(0)
    if request_tokens(best) > max_tokens:
        raise ValueError("字段提示词固定内容已超过 max_context_tokens，已停止发送请求")
    while low < high:
        middle = (low + high + 1) // 2
        candidate = scaled(middle)
        if request_tokens(candidate) <= max_tokens:
            low, best = middle, candidate
        else:
            high = middle - 1
    return best


def _estimate_prompt_message_tokens(message: Dict[str, str], encoding_name: str) -> int:
    return estimate_message_tokens(message, encoding_name)


def _fit_table_match_prompt(
    table_lines: List[str],
    query_desc: str,
    total_tables: int,
    custom_prompt: str | None,
    max_tokens: int,
    encoding_name: str,
) -> str:
    """按完整提示词预算保留尽可能多的完整表名行。"""
    low, high = 0, len(table_lines)
    best = build_table_match_prompt("", query_desc, total_tables, custom_prompt)
    if _estimate_prompt_message_tokens({"role": "user", "content": best}, encoding_name) > max_tokens:
        raise ValueError("表格匹配提示词固定内容超过 max_context_tokens，已停止发送请求")
    while low < high:
        middle = (low + high + 1) // 2
        candidate = build_table_match_prompt(
            "\n".join(table_lines[:middle]), query_desc, total_tables, custom_prompt
        )
        if _estimate_prompt_message_tokens(
            {"role": "user", "content": candidate}, encoding_name
        ) <= max_tokens:
            low, best = middle, candidate
        else:
            high = middle - 1
    if low < len(table_lines):
        logger.warning("表格匹配候选过多，按 max_context_tokens 保留前 {} / {} 项", low, len(table_lines))
    return best


def _fit_section_match_prompt(
    section_lines: List[str],
    query: str,
    max_results: int,
    custom_prompt: str | None,
    max_tokens: int,
    encoding_name: str,
) -> str:
    """在 Token 预算内保留尽可能多的章节标题。"""
    best = build_section_match_prompt("", query, max_results, custom_prompt)
    if _estimate_prompt_message_tokens({"role": "user", "content": best}, encoding_name) > max_tokens:
        raise ValueError("章节匹配提示词固定内容超过 max_context_tokens，已停止发送请求")

    low, high = 0, len(section_lines)
    while low < high:
        middle = (low + high + 1) // 2
        candidate = build_section_match_prompt(
            "\n".join(section_lines[:middle]), query, max_results, custom_prompt
        )
        if _estimate_prompt_message_tokens(
            {"role": "user", "content": candidate}, encoding_name
        ) <= max_tokens:
            low, best = middle, candidate
        else:
            high = middle - 1
    if low < len(section_lines):
        logger.warning("章节匹配候选过多，按 max_context_tokens 保留前 {} / {} 项", low, len(section_lines))
    return best


async def _extract_page_field(
    content: str,
    page_mapping: List[Dict[str, Any]],
    search_config: Dict[str, Any],
    field: ExtractionField,
    *,
    page_projection: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[str, str, Optional[Dict], List[int]]:
    """page 检索方式：按页码切 markdown 喂 LLM，区间内**逐页**注入。

    与其他 5 种 text 方法不同，page 不做关键词过滤，只用一个固定 label
    `page_content` 作为 prompt 占位符。优先采用 MinerU middle_json 的原生页段；
    区间（如 1-5 页）会被拆成若干页段，每段各带真实【第X页】标记后用
    `\\n---\\n` 拼接。只有 middle_json 缺失或损坏的存量记录才回退 page_mapping。

    Returns:
        (value, reason, source_refs, model_pages)。model_pages 是模型自报页码，
        use_llm=0 与各失败分支恒为 []。
    """
    page_range_raw = (search_config or {}).get("page_range", "")
    parsed = _parse_page_range(page_range_raw)
    if not parsed:
        mark_retry_failure(reason="deterministic_empty")
        return "", f"page_range 配置非法：{page_range_raw!r}", None, []
    start_page, end_page = parsed

    max_length = (search_config or {}).get("max_length", _DEFAULT_PAGE_MAX_LENGTH)
    if not isinstance(max_length, int) or max_length <= 0:
        mark_retry_failure(reason="deterministic_empty")
        return "", f"max_length 配置非法：{max_length!r}", None, []

    if page_projection is not None:
        projected_pages = select_page_projection(page_projection, start_page, end_page)
        if not projected_pages:
            mark_retry_failure(reason="deterministic_empty")
            return "", f"页码区间 {start_page}-{end_page} 无可提取文本", None, []

        page_refs: List[Dict[str, Any]] = []
        parts: List[str] = []
        used = 0
        truncated = False
        for pg in projected_pages:
            piece = _page_prefix(pg["page_num"]) + pg["content"]
            if used + len(piece) > max_length:
                piece = piece[: max_length - used]
                truncated = True
            ref: Dict[str, Any] = {
                "type": "page",
                "page_range": page_range_raw,
                "length": len(pg["content"]),
                "page_num": pg["page_num"],
                "source_pages": list(pg["source_pages"]),
                "text": pg["content"],
                "bboxes": list(pg.get("bboxes", [])),
                "mapping_quality": pg["mapping_quality"],
            }
            page_refs.append(ref)
            parts.append(piece)
            used += len(piece)
            if truncated:
                break

        injected = "\n---\n".join(parts)
        results_text_by_label = {"page_content": injected}
        source_refs: Dict[str, Any] = {
            "page_content": page_refs,
            "_texts": {"page_content": injected},
        }
    else:
        # 历史 mapping 无法为首锚点之前的文本断言单页归属。此时只保留一个
        # 低置信范围 ref，不能同时混入已切出的单页内容，否则会重复注入前导文本。
        legacy_sliced = slice_by_page_range(
            content, page_mapping, start_page, end_page, max_length
        )
        pages = (
            []
            if legacy_sliced.get("leading_unmapped")
            else slice_pages_in_range(content, page_mapping, start_page, end_page)
        )

        if pages:
            # 逐页构建：每页一条 ref（带真实 page_num + bbox），注入文本各带页码标记
            page_refs: List[Dict[str, Any]] = []
            parts: List[str] = []
            used = 0
            truncated = False
            for pg in pages:
                piece = _page_prefix(pg["page_num"]) + pg["content"]
                # 按累计长度截断，保留整页边界；超限则本页截断后停止
                if used + len(piece) > max_length:
                    piece = piece[: max_length - used]
                    truncated = True
                ref: Dict[str, Any] = {
                    "type": "page",
                    "page_range": page_range_raw,
                    "start_pos": pg["start_pos"],
                    "end_pos": pg["end_pos"],
                    "length": len(pg["content"]),
                    "page_num": pg["page_num"],
                    "text": pg["content"],
                }
                bboxes = lookup_bboxes(page_mapping, pg["start_pos"], pg["end_pos"])
                if bboxes:
                    ref["bboxes"] = bboxes
                page_refs.append(ref)
                parts.append(piece)
                used += len(piece)
                if truncated:
                    break

            injected = "\n---\n".join(parts)
            results_text_by_label = {"page_content": injected}
            source_refs = {
                "page_content": page_refs,
                "_texts": {"page_content": injected},
            }
        else:
            # 无 page_mapping 或未知前导区：回退整片切法（不逐页标注）。
            if not legacy_sliced["ok"]:
                mark_retry_failure(reason="deterministic_empty")
                return "", legacy_sliced["reason"], None, []
            legacy_ref: Dict[str, Any] = {
                "type": "page",
                "page_range": page_range_raw,
                "start_pos": legacy_sliced["start_pos"],
                "end_pos": legacy_sliced["end_pos"],
                "length": legacy_sliced["length"],
                "truncated": legacy_sliced["truncated"],
                "page_num": page_range_raw,
                "text": legacy_sliced["text"],
            }
            if legacy_sliced.get("leading_unmapped"):
                legacy_ref["leading_unmapped"] = True
            results_text_by_label = {"page_content": legacy_sliced["text"]}
            source_refs = {
                "page_content": [legacy_ref],
                "_texts": {"page_content": legacy_sliced["text"]},
            }

    # use_llm 关闭：直接返回切片原文，不校验占位符 / 不调 LLM
    if _is_llm_disabled(field):
        return results_text_by_label["page_content"], NO_LLM_REASON, source_refs, []

    prompt_template = field.text_extract_prompt or ""
    if not validate_prompt_has_placeholder(prompt_template):
        logger.warning("字段 {} 的 text_extract_prompt 缺少占位符", field.field_id)
        mark_retry_failure(reason="deterministic_empty")
        return "", "", None, []

    system_prompt = (field.text_system_prompt or "").strip()
    runtime_config = get_config()
    extraction_config = resolve_model_config(runtime_config).extraction
    results_text_by_label = _fit_prompt_result_texts(
        prompt_template,
        results_text_by_label,
        system_prompt=system_prompt,
        max_chars=extraction_config.max_context_length,
        max_tokens=extraction_config.max_context_tokens,
        encoding_name=encoding_name_for(runtime_config),
    )
    source_refs["_texts"] = results_text_by_label
    llm_input = replace_search_result_placeholders(prompt_template, results_text_by_label)
    llm_input += JSON_OUTPUT_INSTRUCTION

    return await _invoke_text_llm_with_empty_retry(
        field,
        llm_input=llm_input,
        system_prompt=system_prompt,
        source_refs=source_refs,
        error_label="LLM 文本提取失败 (page)",
    )


async def _invoke_text_llm_with_empty_retry(
    field: ExtractionField,
    *,
    llm_input: str,
    system_prompt: str,
    source_refs: Dict[str, Any],
    error_label: str,
) -> Tuple[str, str, Optional[Dict], List[int]]:
    """仅对最终 LLM 推理及 JSON 解析执行空值重试，不重跑前置检索/匹配/渲染。"""
    messages = (
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": llm_input},
        ]
        if system_prompt
        else None
    )

    async def _call_once() -> Tuple[str, str, Optional[Dict], List[int]]:
        try:
            if messages:
                response = await chat_completion("", messages=messages)
            else:
                response = await chat_completion(llm_input)
            value, reason, model_pages = parse_llm_json_response(response)
            return value, reason, source_refs, model_pages
        except Exception as e:
            logger.error("{}: {}", error_label, e)
            mark_retry_failure()
            return "", "", None, []

    return await run_with_empty_retry(
        field,
        _call_once,
        timeout_fallback=lambda: ("", f"{error_label}: 空值重试超过总超时预算", None, []),
    )


def _build_table_source_refs(
    matched_tables: List[FileTable],
    label: str,
    page_mapping: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """构建带表格原文的 source_refs 与拼接后的检索文本。

    每条 ref 的 text 含模型实际看到的 "表格名称: xxx\\n" 前缀；
    带全文坐标的 ref 另携带 bboxes（块级 PDF 框，老数据无 bbox 时不带该键）；
    source_refs["_texts"] = {label: 拼接后实际注入占位符的完整文本}。

    Returns:
        (source_refs, results_text_by_label) 元组。
    """
    table_refs = []
    parts = []
    for table in matched_tables:
        table_name = table.table_name or f"表格{table.table_index}"
        text = f"表格名称: {table_name}\n{table.table_content}"
        ref: Dict[str, Any] = {
            "type": "table",
            "table_index": table.table_index,
            "table_name": table.table_name,
            "start_pos": table.start_pos,
            "end_pos": table.end_pos,
            "page_num": table.page_num or "",
            "text": text,
        }
        if table.start_pos is not None and table.end_pos is not None:
            bboxes = lookup_bboxes(page_mapping, table.start_pos, table.end_pos)
            if bboxes:
                ref["bboxes"] = bboxes
        table_refs.append(ref)
        # 注入模型的文本加【第X页】标记，页码与 ref.page_num 一致
        parts.append(_page_prefix(table.page_num or "") + text)

    results_text_by_label: Dict[str, str] = {label: "\n---\n".join(parts)} if parts else {}
    source_refs: Dict[str, Any] = {
        "_tables": table_refs,
        "_texts": results_text_by_label,
    }
    return source_refs, results_text_by_label


_SEARCH_RESULT_PLACEHOLDER_RE = re.compile(
    r"<search_result>.*?</search_result>", re.IGNORECASE | re.DOTALL
)


def _text_rerank_query(field: ExtractionField) -> str:
    """用字段 system/user prompt 的检索意图构造 query，不注入候选原文。"""
    system_prompt = (getattr(field, "text_system_prompt", None) or "").strip()
    user_prompt = _SEARCH_RESULT_PLACEHOLDER_RE.sub(
        "", getattr(field, "text_extract_prompt", None) or ""
    ).strip()
    return "\n\n".join(part for part in (system_prompt, user_prompt) if part)


def _table_rerank_query(field: ExtractionField) -> str:
    title = (getattr(field, "table_name_pattern", None) or "").strip()
    if title:
        return title
    keywords = getattr(field, "table_match_keywords", None) or []
    return "、".join(str(keyword).strip() for keyword in keywords if str(keyword).strip())


async def _rerank_and_truncate(
    candidates: List[Any],
    *,
    query: str,
    limit: Optional[int],
    document_of,
    context: str,
) -> List[Any]:
    """候选超过最终上限时重排；未配置或失败时退回检索器原顺序。"""
    if limit is None:
        return candidates
    if limit <= 0:
        return []
    if len(candidates) <= limit:
        return candidates

    documents = [str(document_of(candidate) or "") for candidate in candidates]
    if not query.strip() or not any(documents):
        return candidates[:limit]
    try:
        indexes = await rerank_indices(query, documents, limit)
        reordered = [candidates[index] for index in indexes]
        selected = set(indexes)
        if len(reordered) < limit:
            reordered.extend(
                candidate for index, candidate in enumerate(candidates)
                if index not in selected
            )
        return reordered[:limit]
    except RerankNotConfiguredError as exc:
        logger.info("{} 超过上限但 Rerank 未配置，沿用原检索顺序", context)
        return candidates[:limit]
    except Exception as exc:
        logger.warning("{} Rerank 失败，沿用原检索顺序: {}", context, exc)
        return candidates[:limit]


def _keyword_total_limit(config: Dict[str, Any], default_max_results: int) -> Optional[int]:
    keywords = config.get("keywords") or []
    if not keywords:
        raw = config.get("keyword_filter")
        if isinstance(raw, str):
            keywords = [item.strip() for item in re.split(r"[,，]", raw) if item.strip()]
    max_results = config.get("max_results") or config.get("top_k") or default_max_results
    max_total = config.get("max_total_results")
    if max_total is None:
        max_total = _default_max_total_results(max_results, keywords)
    try:
        value = int(max_total)
    except (TypeError, ValueError):
        return _default_max_total_results(max_results, keywords)
    return None if value == 0 else max(0, value)


async def _rerank_text_candidates(
    field: ExtractionField,
    search_type: str,
    config: Dict[str, Any],
    candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not candidates:
        return candidates
    query = _text_rerank_query(field)
    text_key = _SEGMENT_TEXT_KEY.get(search_type, "chunk_content")

    if search_type == "section":
        title = str(config.get("section_pattern") or "").strip()
        try:
            limit = max(0, int(config.get("max_results", 3)))
        except (TypeError, ValueError):
            limit = 3
        return await _rerank_and_truncate(
            candidates,
            query=title,
            limit=limit,
            document_of=lambda item: item.get("section_title", ""),
            context=f"字段 {field.field_id} 章节候选",
        )

    if search_type in {"bm25", "vector_db"}:
        fallback_limit = 10 if search_type == "bm25" else get_config().milvus.max_results
        try:
            limit = int(config.get("top_k") or config.get("max_results") or fallback_limit)
        except (TypeError, ValueError):
            limit = fallback_limit
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for item in candidates:
            grouped.setdefault(str(item.get("keyword") or ""), []).append(item)
        selected: List[Dict[str, Any]] = []
        for keyword, items in grouped.items():
            selected.extend(await _rerank_and_truncate(
                items,
                query=query,
                limit=limit,
                document_of=lambda item: item.get(text_key, ""),
                context=f"字段 {field.field_id} {search_type} 候选 {keyword}",
            ))
        return selected

    default_per_keyword = 10 if search_type == "chunk_db" else 5
    limit = _keyword_total_limit(config, default_per_keyword)
    return await _rerank_and_truncate(
        candidates,
        query=query,
        limit=limit,
        document_of=lambda item: item.get(text_key, ""),
        context=f"字段 {field.field_id} {search_type} 候选",
    )


@with_field_extra_params("extraction")
async def extract_table_field(
    file_id: str, field: ExtractionField, snapshot: "FileExtractionSnapshot"
) -> Tuple[str, str, Optional[Dict], List[int]]:
    """表格类字段提取。

    Args:
        file_id: 文件 ID。
        field: ExtractionField ORM 对象。
        snapshot: 提取快照（并发安全，替代原先的实时 session 查询）。

    Returns:
        (extracted_value, reason, source_refs, model_pages) 元组。model_pages 是
        模型自报页码，use_llm=0 与各失败分支恒为 []。
    """
    tables = snapshot.tables

    if not tables:
        mark_retry_failure(reason="deterministic_empty")
        return "", "", None, []

    # 4 种表格匹配方式，使用 table_match_keywords 做匹配
    match_type = field.table_match_type or "contains"
    keywords = field.table_match_keywords or []
    # 兼容：如果没有 keywords 则回退到 table_name_pattern
    if not keywords and field.table_name_pattern:
        keywords = [field.table_name_pattern]

    matched_tables = []

    # LLM 匹配：一次性给出所有表格名列表，让模型返回匹配的序号
    if match_type == "llm" and keywords:
        query_desc = "、".join(keywords)
        table_lines = [
            f"{i + 1}. {table.table_name or f'表格{table.table_index}'}"
            for i, table in enumerate(tables)
        ]
        runtime_config = get_config()
        extraction_config = resolve_model_config(runtime_config).extraction
        custom_prompt = getattr(field, "table_match_prompt", None)
        try:
            prompt = _fit_table_match_prompt(
                table_lines,
                query_desc,
                len(tables),
                custom_prompt,
                extraction_config.max_context_tokens,
                encoding_name_for(runtime_config),
            )
            response = await chat_completion(prompt)
            # 解析序号：提取所有整数
            indices = [int(x) for x in re.findall(r"\d+", response)]
            # 序号从1开始，转为列表索引
            matched_tables = [
                tables[idx - 1] for idx in indices
                if 1 <= idx <= len(tables)
            ]
        except Exception as e:
            logger.warning("LLM 表格匹配失败: {}", e)
            mark_retry_failure()
            matched_tables = []
    elif match_type != "llm":
        # 非 LLM 匹配：逐关键词逐表格匹配
        for table in tables:
            matched = False
            for kw in keywords:
                matched = matches_text(table.table_name, kw, match_type=match_type,
                                       ignore_whitespace=(field.search_config or {}).get("ignore_whitespace", False))
                if matched:
                    break
            if matched:
                matched_tables.append(table)

    # 先按目标表名重排候选，再应用字段的最终条数上限。
    max_results = field.table_match_max_results or 0
    matched_tables = await _rerank_and_truncate(
        matched_tables,
        query=_table_rerank_query(field),
        limit=max_results or None,
        document_of=lambda table: table.table_name or f"表格{table.table_index}",
        context=f"字段 {field.field_id} 表格候选",
    )

    if not matched_tables:
        mark_retry_failure(reason="deterministic_empty")
        return "", "", None, []

    # 使用用户指定的表名作为统一 label
    label = field.table_name_pattern or "表格"

    # page_mapping 用于 bbox 定位（无 file_content 时为空列表，ref 不挂 bboxes）
    page_mapping = snapshot.page_mapping

    source_refs, results_text_by_label = _build_table_source_refs(
        matched_tables, label, page_mapping
    )

    # use_llm 关闭：直接返回拼接的表格原文，不校验占位符 / 不调 LLM
    if _is_llm_disabled(field):
        return _join_retrieved_text(results_text_by_label), NO_LLM_REASON, source_refs, []

    # 构建 LLM 输入
    prompt_template = field.table_extract_prompt or ""
    if not validate_prompt_has_placeholder(prompt_template):
        logger.warning("字段 {} 的 table_extract_prompt 缺少占位符", field.field_id)
        mark_retry_failure(reason="deterministic_empty")
        return "", "", None, []

    system_prompt = (field.table_system_prompt or "").strip()
    runtime_config = get_config()
    extraction_config = resolve_model_config(runtime_config).extraction
    results_text_by_label = _fit_prompt_result_texts(
        prompt_template,
        results_text_by_label,
        system_prompt=system_prompt,
        max_chars=extraction_config.max_context_length,
        max_tokens=extraction_config.max_context_tokens,
        encoding_name=encoding_name_for(runtime_config),
    )
    source_refs["_texts"] = results_text_by_label
    llm_input = replace_search_result_placeholders(prompt_template, results_text_by_label)
    llm_input += JSON_OUTPUT_INSTRUCTION

    # 仅对最终 LLM 推理及 JSON 解析做空值重试，不重跑表格匹配与重排。
    return await _invoke_text_llm_with_empty_retry(
        field,
        llm_input=llm_input,
        system_prompt=system_prompt,
        source_refs=source_refs,
        error_label="LLM 表格提取失败",
    )


# 各检索类型结果中"原文片段"的字段名
_SEGMENT_TEXT_KEY = {
    "context": "context",
    "section": "content",
    "rule": "extracted_text",
    "chunk_db": "chunk_content",
    "bm25": "chunk_content",
    "vector_db": "chunk_content",
}


def _build_text_source_refs(
    search_type: str,
    search_results: List[Dict[str, Any]],
    page_mapping: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """构建带检索原文的 source_refs 与按 label 拼接的检索文本。

    每条 ref 携带 text（该条命中的裸原文片段，不含页码标记）；跨页命中另带
    page_nums（逐页页码，单页不写该键）；
    带全文坐标的 ref 另携带 bboxes（块级 PDF 框，老数据无 bbox 时不带该键）；
    source_refs["_texts"] = {label: 拼接后实际注入占位符的完整文本}。

    Returns:
        (source_refs, results_text_by_label) 元组。
    """
    text_key = _SEGMENT_TEXT_KEY.get(search_type, "context")

    # 按关键词分组收集 source_refs
    source_refs: Dict[str, List[Dict]] = {}
    for r in search_results:
        keyword = r.get("keyword", "")
        # section 类型没有 keyword，用 section_title 作为 key
        if not keyword and "section_title" in r:
            keyword = r.get("section_title", "")

        ref: Dict[str, Any] = {
            "type": search_type,
            "start_pos": r.get("start_pos"),
            "end_pos": r.get("end_pos"),
            "text": r.get(text_key, ""),
        }
        if "chunk_id" in r:
            ref["chunk_id"] = r["chunk_id"]
            ref["chunk_index"] = r["chunk_index"]

        # 分块检索结果自带 page_num，其他类型通过 page_mapping 查找
        if "page_num" in r:
            ref["page_num"] = r["page_num"]
        elif r.get("start_pos") is not None and r.get("end_pos") is not None:
            ref["page_num"] = lookup_page_num(page_mapping, r["start_pos"], r["end_pos"])

        # 跨页命中额外记录逐页页码（单页不写该键，老消费者零影响）
        if isinstance(r.get("start_pos"), int) and isinstance(r.get("end_pos"), int):
            _segs = split_span_by_pages(page_mapping, r["start_pos"], r["end_pos"])
            if len(_segs) > 1:
                ref["page_nums"] = sorted({s["page_num"] for s in _segs})

        # 块级 bbox：所有带全文坐标的结果统一查 page_mapping；
        # 存量老 mapping 无 bbox 时返回空，不挂键（消费方容错）
        if r.get("start_pos") is not None and r.get("end_pos") is not None:
            bboxes = lookup_bboxes(page_mapping, r["start_pos"], r["end_pos"])
            if bboxes:
                ref["bboxes"] = bboxes

        source_refs.setdefault(keyword, []).append(ref)

    # 按关键词分组拼接检索文本（与注入 prompt 的内容完全一致；
    # section 无 keyword 用 section_title 兜底，vector_db 的 keyword 为 query_text）。
    # 每段前加【第X页】标记，页码取自与 source_refs 相同的计算，确保模型看到的
    # 页码与落库 source_refs 对得上。
    results_by_keyword: Dict[str, List[Dict]] = {}
    for r in search_results:
        kw = r.get("keyword", "") or r.get("section_title", "")
        if kw:
            results_by_keyword.setdefault(kw, []).append(r)

    results_text_by_label: Dict[str, str] = {
        kw: "\n---\n".join(
            _page_annotated_text(
                r.get(text_key, ""),
                page_mapping,
                r.get("start_pos"),
                r.get("end_pos"),
                _result_page_num(r, page_mapping),
            )
            for r in items
        )
        for kw, items in results_by_keyword.items()
    }
    source_refs["_texts"] = results_text_by_label
    return source_refs, results_text_by_label


@with_field_extra_params("extraction")
async def extract_text_field(
    file_id: str, field: ExtractionField, snapshot: "FileExtractionSnapshot"
) -> Tuple[str, str, Optional[Dict], List[int]]:
    """文本类字段提取。

    Args:
        file_id: 文件 ID。
        field: ExtractionField ORM 对象。
        snapshot: 提取快照（并发安全，替代原先的实时 session 查询）。

    Returns:
        (extracted_value, reason, source_refs, model_pages) 元组。model_pages 是
        模型自报页码，use_llm=0 与各失败分支恒为 []。
    """
    content = snapshot.content
    if not content:
        mark_retry_failure(reason="deterministic_empty")
        return "", "", None, []

    page_mapping = snapshot.page_mapping
    search_type = field.search_type or "context"
    search_config = field.search_config or {}

    # page 方法走独立路径（不经按 keyword 分组的通用流程）
    if search_type == "page":
        return await _extract_page_field(
            content,
            page_mapping,
            search_config,
            field,
            page_projection=snapshot.page_projection,
        )

    # 调用对应的检索方法
    search_results = []
    has_keywords = bool(search_config.get("keywords") or search_config.get("keyword_filter"))
    chunk_projections = (
        await asyncio.to_thread(
            snapshot.get_chunk_projections,
            bool(search_config.get("ignore_whitespace", False)),
        )
        if has_keywords and search_type in ("context", "rule", "chunk_db")
        else None
    )
    if search_type == "context":
        search_results = await search_context(
            content,
            search_config,
            snapshot.chunks,
            candidate_only=True,
            chunk_projections=chunk_projections,
        )
    elif search_type == "section":
        search_results = await search_section(
            content, search_config, candidate_only=True
        )
    elif search_type == "rule":
        search_results = await search_rule(
            content,
            search_config,
            snapshot.chunks,
            candidate_only=True,
            chunk_projections=chunk_projections,
        )
    elif search_type == "chunk_db":
        search_results = await search_chunk_db(
            file_id,
            search_config,
            snapshot.chunks,
            candidate_only=True,
            chunk_projections=chunk_projections,
        )
    elif search_type == "bm25":
        bm25_index = await asyncio.to_thread(snapshot.get_bm25_index)
        search_results = await asyncio.to_thread(
            search_bm25,
            file_id,
            search_config,
            snapshot.chunks,
            candidate_only=True,
            index=bm25_index,
        )
    elif search_type == "vector_db":
        search_results = await search_vector_db(
            file_id, search_config, snapshot.vector_index, candidate_only=True
        )

    search_results = await _rerank_text_candidates(
        field, search_type, search_config, search_results
    )

    if not search_results:
        mark_retry_failure(reason="deterministic_empty")
        return "", "", None, []

    source_refs, results_text_by_label = _build_text_source_refs(
        search_type, search_results, page_mapping
    )

    # use_llm 关闭：直接返回拼接的检索原文，不校验占位符 / 不调 LLM
    if _is_llm_disabled(field):
        return _join_retrieved_text(results_text_by_label), NO_LLM_REASON, source_refs, []

    # 构建 LLM 输入
    prompt_template = field.text_extract_prompt or ""
    if not validate_prompt_has_placeholder(prompt_template):
        logger.warning("字段 {} 的 text_extract_prompt 缺少占位符", field.field_id)
        mark_retry_failure(reason="deterministic_empty")
        return "", "", None, []

    system_prompt = (field.text_system_prompt or "").strip()
    runtime_config = get_config()
    extraction_config = resolve_model_config(runtime_config).extraction
    results_text_by_label = _fit_prompt_result_texts(
        prompt_template,
        results_text_by_label,
        system_prompt=system_prompt,
        max_chars=extraction_config.max_context_length,
        max_tokens=extraction_config.max_context_tokens,
        encoding_name=encoding_name_for(runtime_config),
    )
    source_refs["_texts"] = results_text_by_label
    llm_input = replace_search_result_placeholders(prompt_template, results_text_by_label)
    llm_input += JSON_OUTPUT_INSTRUCTION

    # 仅对最终 LLM 推理及 JSON 解析做空值重试，不重跑 Embedding/ANN/BM25/Rerank。
    return await _invoke_text_llm_with_empty_retry(
        field,
        llm_input=llm_input,
        system_prompt=system_prompt,
        source_refs=source_refs,
        error_label="LLM 文本提取失败",
    )


@with_field_extra_params("extraction")
async def extract_vl_field(
    file_id: str,
    field: ExtractionField,
    *,
    capture_final_prompt: bool = False,
) -> Tuple[str, str, Optional[Dict], List[int]]:
    """VL 类字段提取：基于 PDF 视觉模型直接产出 {reason, value}。

    Returns:
        (extracted_value, reason, source_refs, model_pages) 元组。source_refs 形如
        {"_vl": {...}}；VL 不走文本 LLM 的 {reason,value,pages} 解析，故 model_pages
        **恒为 []**——VL 的页码信息在 _vl.key_pages 里。
    """
    pdf_file = vl_client.pdf_path(file_id)
    if not pdf_file.exists():
        mark_retry_failure()
        return "", "PDF 原始文件不存在，无法 VL 抽取", None, []

    cfg = field.vl_config or {}
    fixed_vl_prompt = append_reason_first_output_instruction(field.vl_extract_prompt or "")
    method = field.vl_method
    default_max_pixels = resolve_model_config(get_config()).vl_model.default_max_pixels
    vl_retry_count = retry_budget(field, max_retries=MAX_VL_EMPTY_RETRY_COUNT)

    try:
        page_range = cfg.get("page_range", "all")
        max_pages = cfg.get("max_pages")
        if method == "vl_model":
            value, reason, refs = await vl_service.vl_model_extract(
                pdf_file,
                fixed_vl_prompt,
                field.vl_system_prompt,
                page_range=page_range,
                max_pages=max_pages,
                max_pixels=cfg.get("max_pixels", default_max_pixels),
                capture_final_prompt=capture_final_prompt,
                empty_retry_count=vl_retry_count,
            )
        elif method == "vl_progressive":
            value, reason, refs = await vl_service.vl_progressive_extract(
                pdf_file,
                fixed_vl_prompt,
                field.vl_system_prompt,
                field_hints=cfg.get("field_hints", ""),
                page_range=page_range,
                max_pages=max_pages,
                batch_size=cfg.get("batch_size", 2),
                max_batches=cfg.get("max_batches"),
                max_pixels=cfg.get("max_pixels", default_max_pixels),
                batch_prompt_template=cfg.get("batch_prompt_template"),
                capture_final_prompt=capture_final_prompt,
                empty_retry_count=vl_retry_count,
            )
        elif method == "vl_locate":
            value, reason, refs = await vl_service.vl_locate_extract(
                pdf_file,
                fixed_vl_prompt,
                field.vl_system_prompt,
                field_hints=cfg.get("field_hints", ""),
                page_range=page_range,
                max_pages=max_pages,
                grid_pages=cfg.get("grid_pages", 6),
                grid_cols=cfg.get("grid_cols", 3),
                max_concurrent=cfg.get("max_concurrent", 4),
                thumb_scale=cfg.get("thumb_scale", 0.75),
                key_pages_limit=cfg.get("key_pages_limit", 6),
                fallback_pages=cfg.get("fallback_pages", 3),
                max_pixels=cfg.get("max_pixels", default_max_pixels),
                locate_prompt_template=cfg.get("locate_prompt_template"),
                capture_final_prompt=capture_final_prompt,
                empty_retry_count=vl_retry_count,
            )
        else:
            mark_retry_failure()
            return "", f"未知 vl_method={method}", None, []
    except Exception as e:
        logger.error("VL 抽取失败 file_id={} method={} error={}", file_id, method, e)
        mark_retry_failure()
        return "", f"VL 抽取失败: {e}", None, []

    return value, reason, {"_vl": refs}, []


async def _vl_field_extraction_stream(
    file_id: str, field: ExtractionField
) -> AsyncIterator[Dict[str, Any]]:
    """VL 字段调试流式生成器：暴露 vl_service 内部进度事件 + 4 步骤事件。

    事件序列：
      pdf_loaded → progressive_batch×N | locate_locate×M + locate_extract
      → prompt → result → done
    或失败时 → error → return
    """
    import asyncio as _asyncio

    from utils.pdf_process_pool import run_pdf_task, worker_get_page_count

    pdf_file = vl_client.pdf_path(file_id)
    if not pdf_file.exists():
        mark_retry_failure()
        yield {"event": "error", "data": {"step": "pdf_load", "message": "PDF 原始文件不存在"}}
        return

    try:
        total_pages = await run_pdf_task(worker_get_page_count, str(pdf_file))
    except OSError as e:
        mark_retry_failure()
        yield {"event": "error", "data": {"step": "pdf_load", "message": f"PDF 读取失败: {e}"}}
        return
    except Exception as e:
        mark_retry_failure()
        yield {"event": "error", "data": {"step": "pdf_load", "message": f"PDF 打开失败: {e}"}}
        return

    cfg = field.vl_config or {}
    fixed_vl_prompt = append_reason_first_output_instruction(field.vl_extract_prompt or "")
    default_max_pixels = resolve_model_config(get_config()).vl_model.default_max_pixels
    method = field.vl_method
    vl_retry_count = retry_budget(field, max_retries=MAX_VL_EMPTY_RETRY_COUNT)
    page_range = cfg.get("page_range", "all")
    max_pages = cfg.get("max_pages")
    preview_max_pages = max_pages
    if method == "vl_model" and preview_max_pages is None:
        from service.vl_service.model import DEFAULT_MAX_PAGES

        preview_max_pages = DEFAULT_MAX_PAGES
    target_pages_0idx, pages_capped = vl_client.resolve_target_pages(
        page_range, total_pages, preview_max_pages
    )

    yield {
        "event": "pdf_loaded",
        "data": {
            "total_pages": total_pages,
            "vl_method": field.vl_method,
            "target_pages": [p + 1 for p in target_pages_0idx],
            "pages_capped": pages_capped,
        },
    }

    progress_queue: _asyncio.Queue = _asyncio.Queue()
    SENTINEL = object()

    async def progress_cb(evt: dict):
        if "phase" in evt:
            await progress_queue.put({"event": f"locate_{evt['phase']}", "data": evt})
        else:
            await progress_queue.put({"event": "progressive_batch", "data": evt})

    async def run_vl():
        try:
            if method == "vl_model":
                return await vl_service.vl_model_extract(
                    pdf_file,
                    fixed_vl_prompt,
                    field.vl_system_prompt,
                    page_range=page_range,
                    max_pages=max_pages,
                    max_pixels=cfg.get("max_pixels", default_max_pixels),
                    capture_final_prompt=True,
                    empty_retry_count=vl_retry_count,
                )
            elif method == "vl_progressive":
                return await vl_service.vl_progressive_extract(
                    pdf_file,
                    fixed_vl_prompt,
                    field.vl_system_prompt,
                    field_hints=cfg.get("field_hints", ""),
                    page_range=page_range,
                    max_pages=max_pages,
                    batch_size=cfg.get("batch_size", 2),
                    max_batches=cfg.get("max_batches"),
                    max_pixels=cfg.get("max_pixels", default_max_pixels),
                    batch_prompt_template=cfg.get("batch_prompt_template"),
                    progress_cb=progress_cb,
                    capture_final_prompt=True,
                    empty_retry_count=vl_retry_count,
                )
            elif method == "vl_locate":
                return await vl_service.vl_locate_extract(
                    pdf_file,
                    fixed_vl_prompt,
                    field.vl_system_prompt,
                    field_hints=cfg.get("field_hints", ""),
                    page_range=page_range,
                    max_pages=max_pages,
                    grid_pages=cfg.get("grid_pages", 6),
                    grid_cols=cfg.get("grid_cols", 3),
                    max_concurrent=cfg.get("max_concurrent", 4),
                    thumb_scale=cfg.get("thumb_scale", 0.75),
                    key_pages_limit=cfg.get("key_pages_limit", 6),
                    fallback_pages=cfg.get("fallback_pages", 3),
                    max_pixels=cfg.get("max_pixels", default_max_pixels),
                    locate_prompt_template=cfg.get("locate_prompt_template"),
                    progress_cb=progress_cb,
                    capture_final_prompt=True,
                    empty_retry_count=vl_retry_count,
                )
            else:
                raise ValueError(f"未知 vl_method={method}")
        finally:
            await progress_queue.put(SENTINEL)

    vl_task = _asyncio.create_task(run_vl())

    try:
        while True:
            evt = await progress_queue.get()
            if evt is SENTINEL:
                break
            yield evt
        try:
            value, reason, refs = await vl_task
        except Exception as e:
            yield {"event": "error", "data": {"step": "vl_extract", "message": str(e)}}
            return
    finally:
        # 关闭调试流时一并取消尚未完成的模型任务，避免请求在后台继续运行。
        if not vl_task.done():
            vl_task.cancel()
        await _asyncio.gather(vl_task, return_exceptions=True)

    debug_user_prompt = fixed_vl_prompt
    if "final_prompt" in refs:
        debug_user_prompt = refs["final_prompt"] or ""
    elif method in {"vl_model", "vl_locate"} and not target_pages_0idx:
        # 这些方法在空 page_range 时直接返回，不会发最终提取请求。
        debug_user_prompt = ""

    debug_refs = dict(refs)
    debug_refs.pop("final_prompt", None)

    yield {
        "event": "prompt",
        "data": {
            "system_prompt": field.vl_system_prompt or "",
            "user_prompt": debug_user_prompt,
        },
    }
    yield {
        "event": "result",
        "data": {
            "extracted_value": value,
            "reason": reason,
            "source_refs": {"_vl": debug_refs},
        },
    }
    yield {"event": "done", "data": {}}


async def _extract_field_result(
    file_id: str,
    field: ExtractionField,
    snapshot: "FileExtractionSnapshot",
    field_values: Dict[str, str],
    field_source_pages: Dict[str, Optional[List[int]]],
    pages_from: Optional[Dict[str, str]] = None,
) -> Tuple[str, str, Optional[Dict], List[int]]:
    """按字段层级分派抽取。进阶字段先解析引用/页码，再走现有抽取核心。

    普通字段（is_advanced=0）走原有分派；进阶字段（is_advanced=1）经
    resolve_advanced_field 解析占位符与 page 联动后，用等价普通字段抽取，
    最后把 provenance（_resolved_refs / _page_link）合并进 source_refs。

    并发段内调用：只读 snapshot，不碰 session。

    Returns:
        (value, reason, source_refs, model_pages)。model_pages 是模型自报页码，
        vl 类与 use_llm=0 恒为 []。
    """
    # 参数渲染恒先于字段引用渲染：两次独立 re.sub 意味着第二趟会扫到第一趟替换
    # 出来的文本。字段抽取值来自模型输出与文档原文、完全不可控，若含 <param>
    # 字面量会被误当占位符；参数值来自配置方与上游系统，可控得多。让不可信的
    # 一方后进场且不再被扫描。
    from service.type_params import render_field_params

    run_field, param_provenance = render_field_params(field, snapshot.params)

    if getattr(field, "is_advanced", 0):
        run_field, provenance = resolve_advanced_field(
            run_field, field_values, field_source_pages, pages_from
        )
    else:
        provenance = {}
    provenance = {**param_provenance, **provenance}

    if run_field.search_type == "hybrid":
        value, reason, source_refs, model_pages = await extract_hybrid_field(file_id, run_field, snapshot)
    elif run_field.source_type == "table":
        value, reason, source_refs, model_pages = await extract_table_field(file_id, run_field, snapshot)
    elif run_field.source_type == "vl":
        value, reason, source_refs, model_pages = await extract_vl_field(file_id, run_field)
    else:
        value, reason, source_refs, model_pages = await extract_text_field(file_id, run_field, snapshot)

    if provenance:
        source_refs = source_refs or {}
        source_refs.update(provenance)

    # 进阶字段抽空时补一句可排查的 reason：多数情况是上游字段没抽到值，
    # 引用被替换成空串后检索必然落空，只报「未提取到结果」会让用户查错方向
    if provenance.get("_empty_refs") and not _is_extraction_success(value, source_refs):
        empty = "、".join(provenance["_empty_refs"])
        hint = f"引用的字段 {empty} 未取到值，进阶字段无法据此检索"
        reason = f"{reason}；{hint}" if reason else hint

    return value, reason, source_refs, model_pages


def _hybrid_item_field(field: ExtractionField, item: Dict[str, Any]) -> ExtractionField:
    """把混合项的局部配置映射为现有字段执行器可消费的临时字段。"""
    run = copy.copy(field)
    cfg = item.get("config") or {}
    source = item.get("source_type")
    run.source_type = source
    run.use_llm = 0
    if source == "text":
        run.search_type = item.get("method")
        run.search_config = cfg
    elif source == "table":
        run.table_name_pattern = cfg.get("table_name_pattern", getattr(field, "table_name_pattern", None))
        run.table_match_type = cfg.get("table_match_type", cfg.get("match_type", "contains"))
        run.table_match_keywords = cfg.get("table_match_keywords", cfg.get("keywords", []))
        run.table_match_max_results = cfg.get("table_match_max_results", cfg.get("max_results"))
        run.table_match_prompt = cfg.get("table_match_prompt", getattr(field, "table_match_prompt", None))
        run.search_config = cfg
    elif source == "vl":
        run.vl_method = item.get("method")
        run.vl_config = cfg.get("vl_config", cfg)
        run.vl_system_prompt = cfg.get("vl_system_prompt", getattr(field, "vl_system_prompt", None))
        run.vl_extract_prompt = cfg.get("vl_extract_prompt", getattr(field, "vl_extract_prompt", None))
    return run


def _hybrid_ref_keys(ref: Dict[str, Any]) -> Tuple[Tuple[Any, ...], ...]:
    """返回 ref 的稳定 ID 与原文坐标别名，用于跨通道去重。"""
    keys = []
    if ref.get("chunk_id"):
        keys.append(("chunk", ref["chunk_id"]))
    if ref.get("table_index") is not None:
        keys.append(("table", ref["table_index"]))
    if ref.get("start_pos") is not None or ref.get("end_pos") is not None:
        keys.append(("span", ref.get("start_pos"), ref.get("end_pos")))
    if not keys:
        text = str(ref.get("text") or "").strip()
        keys.append(("text", hash(text)))
    return tuple(keys)


def _hybrid_evidence(
    value: str, refs: Optional[Dict[str, Any]], seen: set[Tuple[Any, ...]],
    page_mapping: List[Dict[str, Any]],
    max_length: Optional[int] = None,
) -> List[Tuple[str, Optional[str], Optional[Dict[str, Any]]]]:
    """按 source_refs 中的原子命中提取证据，并跨通道去重。"""
    pieces = []
    has_text_refs = False
    refs = refs or {}
    for key, items in refs.items():
        if (str(key).startswith("_") and key != "_tables") or not isinstance(items, list):
            continue
        for ref in items:
            if not isinstance(ref, dict):
                continue
            text = str(ref.get("text") or "").strip()
            if not text:
                continue
            has_text_refs = True
            dedupe_keys = _hybrid_ref_keys(ref)
            if any(key in seen for key in dedupe_keys):
                continue
            annotated = _page_annotated_text(
                str(ref["text"]), page_mapping, ref.get("start_pos"),
                ref.get("end_pos"), ref.get("page_num"),
            )
            partial_key = None
            if max_length is not None:
                if max_length <= 0:
                    continue
                if len(annotated) > max_length:
                    annotated = annotated[:max_length]
                    # 只消费实际保留的片段；较长的后续通道仍可补充本页剩余证据。
                    partial_key = ("partial", dedupe_keys, annotated)
                if partial_key is not None and partial_key in seen:
                    continue
                max_length -= len(annotated) + len("\n---\n")
            if partial_key is not None:
                seen.add(partial_key)
            else:
                seen.update(dedupe_keys)
            pieces.append((annotated, key, ref))
    # 某些自定义检索器只返回 value；保留它作为回退证据。
    if not has_text_refs and value and str(value).strip():
        text = str(value).strip()
        if max_length is not None:
            text = text[:max(0, max_length)]
        dedupe_key = ("text", hash(text))
        if text and dedupe_key not in seen:
            seen.add(dedupe_key)
            pieces.append((text, None, None))
    return pieces


def _hybrid_metadata(strategy: str, entries: List[Dict[str, Any]], selected: Optional[str] = None) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {"strategy": strategy, "items": entries}
    if selected is not None:
        metadata["selected_item"] = selected
    return metadata


def _hybrid_wrap_refs(refs: Optional[Dict[str, Any]], metadata: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(refs or {})
    result["_hybrid"] = metadata
    return result


async def _hybrid_run_search_item(
    file_id: str,
    field: ExtractionField,
    item: Dict[str, Any],
    snapshot: "FileExtractionSnapshot",
) -> Tuple[str, str, Optional[Dict], List[int]]:
    run = _hybrid_item_field(field, item)
    if item.get("source_type") == "table":
        return await extract_table_field(file_id, run, snapshot)
    return await extract_text_field(file_id, run, snapshot)


@with_field_extra_params("extraction")
async def extract_hybrid_field(
    file_id: str, field: ExtractionField, snapshot: "FileExtractionSnapshot",
    *, debug_events: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, str, Optional[Dict], List[int]]:
    """正式与同步调试共用执行器；仅调试时收集中间事件。"""
    result = None
    async for event in _iter_hybrid_extraction(
        file_id, field, snapshot, capture_debug=debug_events is not None,
    ):
        if debug_events is not None:
            debug_events.append(event)
        if event["event"] == "result":
            data = event["data"]
            result = (data["extracted_value"], data["reason"], data["source_refs"], data["pages"])
    if result is None:
        raise RuntimeError("混合检索未产生终态结果")
    return result


def _hybrid_result_event(value, reason, refs, pages) -> Dict[str, Any]:
    return {"event": "result", "data": {
        "extracted_value": value, "reason": reason, "source_refs": refs,
        "pages": pages, "source_pages": derive_source_pages(pages, refs),
    }}


def _hybrid_search_event(refs: Dict[str, Any]) -> Dict[str, Any]:
    """从同一份来源记录输出实际证据，保留表格和逐通道状态。"""
    results = [ref for key, values in refs.items()
               if (key == "_tables" or not str(key).startswith("_")) and isinstance(values, list)
               for ref in values if isinstance(ref, dict)]
    return {"event": "search_results", "data": {
        "source_type": "hybrid", "search_type": "hybrid", "results": results,
        "matched_tables": refs.get("_tables", []),
        "results_by_label": refs.get("_texts", {}),
        "hybrid": refs.get("_hybrid", {}),
    }}


async def _hybrid_extract_evidence(
    field: ExtractionField, evidence: str, refs: Dict[str, Any], *, capture_debug: bool = False,
) -> AsyncIterator[Dict[str, Any]]:
    """统一证据注入和模型请求，事件中的提示词就是实际请求内容。"""
    if not evidence or _is_llm_disabled(field):
        if not evidence:
            mark_retry_failure(reason="deterministic_empty")
        refs["_texts"] = {"混合检索结果": evidence} if evidence else {}
        yield _hybrid_search_event(refs)
        yield _hybrid_result_event(evidence, NO_LLM_REASON if evidence else "", refs, [])
        return
    prompt = field.text_extract_prompt or field.table_extract_prompt or ""
    system_prompt = (field.text_system_prompt or field.table_system_prompt or "").strip()
    runtime_config = get_config()
    extraction_config = resolve_model_config(runtime_config).extraction
    refs["_texts"] = _fit_prompt_result_texts(
        prompt,
        {"混合检索结果": evidence},
        system_prompt=system_prompt,
        max_chars=extraction_config.max_context_length,
        max_tokens=extraction_config.max_context_tokens,
        encoding_name=encoding_name_for(runtime_config),
    )
    evidence = refs["_texts"].get("混合检索结果", "")
    yield _hybrid_search_event(refs)
    user_prompt = replace_search_result_placeholders(prompt, refs["_texts"]) + JSON_OUTPUT_INSTRUCTION
    yield {"event": "prompt", "data": {"system_prompt": system_prompt, "user_prompt": user_prompt}}
    messages = (
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        if system_prompt
        else None
    )

    # 仅对最终 LLM 推理及 JSON 解析执行空值重试，不重跑前置检索/VL 通道。
    budget = retry_budget(field)
    loop = asyncio.get_running_loop()
    deadline = (
        loop.time() + DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS
        if budget
        else None
    )
    last_value, last_reason, last_pages = "", "", []
    has_result = False
    timed_out = False

    for attempt in range(budget + 1):
        state = {"failed": False, "stop_retry": False}
        try:
            if capture_debug:
                parts: List[str] = []
                async with aclosing(
                    chat_completion_stream_events(
                        "" if messages else user_prompt, messages=messages
                    )
                ) as stream:
                    while True:
                        try:
                            with empty_retry_scope(attempt, state):
                                if deadline is not None:
                                    async with asyncio.timeout_at(deadline):
                                        part = await anext(stream)
                                else:
                                    part = await anext(stream)
                        except StopAsyncIteration:
                            break
                        if part["type"] == "reasoning":
                            yield {"event": "llm_reasoning_delta", "data": {"content": part["content"]}}
                        else:
                            parts.append(part["content"])
                            yield {"event": "llm_delta", "data": {"content": part["content"]}}
                response = "".join(parts)
            else:
                with empty_retry_scope(attempt, state):
                    if deadline is not None:
                        async with asyncio.timeout_at(deadline):
                            if messages:
                                response = await chat_completion("", messages=messages)
                            else:
                                response = await chat_completion(user_prompt)
                    elif messages:
                        response = await chat_completion("", messages=messages)
                    else:
                        response = await chat_completion(user_prompt)
            yield {"event": "llm_response", "data": {"raw_response": response}}
            value, reason, pages = parse_llm_json_response(response)
            last_value, last_reason, last_pages = value, reason, pages
            has_result = True
        except TimeoutError:
            if has_result:
                timed_out = True
                break
            logger.error("混合检索 LLM 提取超过总超时预算: {}s", DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS)
            mark_retry_failure()
            raise
        except Exception as exc:
            logger.error("混合检索 LLM 提取失败: {}", exc)
            mark_retry_failure()
            # 模型请求失败必须让字段失败，不能保留真实引用后伪装成有效空结果。
            raise

        if (
            state["failed"]
            or state.get("stop_retry")
            or not is_empty_value(value)
            or attempt >= budget
        ):
            break

        if deadline is not None and loop.time() >= deadline:
            timed_out = True
            break

        delay = retry_backoff_delay(attempt + 1, DEFAULT_EMPTY_RETRY_BACKOFF_BASE)
        logger.info(
            "字段空值重试(hybrid): field_id={}, retry={}/{}, backoff={:.3f}s",
            getattr(field, "field_id", None), attempt + 1, budget, delay,
        )
        if capture_debug:
            yield {"event": "retry", "data": {"attempt": attempt + 1, "total": budget}}
        if delay > 0:
            try:
                if deadline is not None:
                    async with asyncio.timeout_at(deadline):
                        await asyncio.sleep(delay)
                else:
                    await asyncio.sleep(delay)
            except TimeoutError:
                timed_out = True
                break

    if timed_out:
        logger.warning(
            "混合检索空值重试超过总超时预算: field_id={}, timeout={}s",
            getattr(field, "field_id", None), DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
        )
    yield _hybrid_result_event(last_value, last_reason, refs, last_pages)


async def _iter_hybrid_extraction(
    file_id: str, field: ExtractionField, snapshot: "FileExtractionSnapshot",
    *, capture_debug: bool = False,
) -> AsyncIterator[Dict[str, Any]]:
    """同源执行组合检索；调试时实时报告每个通道及其 VL 子步骤。"""
    cfg = field.search_config or {}
    strategy = cfg.get("strategy", "union")
    items = cfg.get("items") or []
    if strategy not in {"union", "fallback"}:
        raise ValueError("hybrid strategy 必须是 union 或 fallback")
    if not isinstance(items, list):
        raise ValueError("hybrid items 必须是数组")
    if strategy == "union" and any(i.get("source_type") == "vl" for i in items):
        raise ValueError("union 模式不允许 VL 通道")
    if strategy == "fallback" and sum(i.get("source_type") == "vl" for i in items) > 1:
        raise ValueError("fallback 模式最多允许一个 VL 通道")
    try:
        max_length = max(1, int(cfg.get("max_length", cfg.get("max_total_length", 100000))))
    except (TypeError, ValueError):
        max_length = 100000

    entries = [{
        "id": item["id"], "index": index, "source_type": item.get("source_type"),
        "method": item.get("method"), "status": "pending", "matched": False,
        "adopted": False, "hit_count": 0, "adopted_count": 0, "elapsed_ms": 0,
        "source_pages": [], "preview": "", "message": "", "error": None,
    } for index, item in enumerate(items, 1)]
    if capture_debug:
        yield {"event": "hybrid_start", "data": {
            "strategy": strategy, "items": copy.deepcopy(entries),
        }}

    selected = None
    selected_result = None
    selected_prompt = None
    merged_text = []
    merged_refs: Dict[str, Any] = {}
    seen: set[Tuple[Any, ...]] = set()
    used = 0

    for item, entry in zip(items, entries):
        if selected is not None:
            entry.update(status="skipped", message="前序通道已采用，跳过此配置")
            if capture_debug:
                yield {"event": "hybrid_item_done", "data": copy.deepcopy(entry)}
            continue
        entry["status"] = "running"
        if capture_debug:
            yield {"event": "hybrid_item_start", "data": copy.deepcopy(entry)}
        started = perf_counter()
        item_prompt = None
        try:
            if item.get("source_type") == "vl":
                run = _hybrid_item_field(field, item)
                if capture_debug:
                    vl_result = None
                    async with aclosing(_vl_field_extraction_stream(file_id, run)) as vl_stream:
                        async for event in vl_stream:
                            event_type, data = event["event"], event["data"]
                            if event_type == "result":
                                vl_result = (data.get("extracted_value", ""), data.get("reason", ""),
                                             data.get("source_refs"), data.get("pages", []))
                            elif event_type == "error":
                                raise ValueError(data.get("message") or "VL 抽取失败")
                            elif event_type == "prompt":
                                item_prompt = event
                            elif event_type != "done":
                                yield {"event": "hybrid_item_progress", "data": {
                                    "id": entry["id"], "event": event_type, "data": data,
                                }}
                    if vl_result is None:
                        raise ValueError("VL 未返回提取结果")
                    value, reason, refs, pages = vl_result
                else:
                    with retry_failure_boundary() as branch:
                        value, reason, refs, pages = await extract_vl_field(file_id, run)
                    if branch["failed"]:
                        raise ValueError(reason)
            else:
                with retry_failure_boundary() as branch:
                    value, reason, refs, pages = await _hybrid_run_search_item(file_id, field, item, snapshot)
                if branch["failed"]:
                    raise ValueError(reason)

            hits = _hybrid_search_event(refs or {})["data"]["results"]
            source_pages = derive_source_pages(pages, refs)
            matched = bool(value or hits or (item.get("source_type") == "vl" and refs))
            hit_count = len(hits) or int(matched)
            if item.get("source_type") == "vl":
                hit_count = len(source_pages) or int(matched)
            entry.update(
                matched=matched, status="matched" if matched else "empty",
                hit_count=hit_count, source_pages=source_pages,
                preview=str(value or "")[:1000], message=reason if not matched else "",
            )
            if strategy == "fallback" and matched:
                entry.update(adopted=True, adopted_count=hit_count, message="已选用此通道")
                selected = entry["id"]
                selected_result = (value, reason, refs, pages)
                selected_prompt = item_prompt
            elif strategy == "union":
                page_limit = ((item.get("config") or {}).get("max_length", _DEFAULT_PAGE_MAX_LENGTH)
                              if item.get("source_type") == "text" and item.get("method") == "page" else None)
                pieces = _hybrid_evidence(value, refs, seen, getattr(snapshot, "page_mapping", []), page_limit)
                for text, ref_key, ref in pieces:
                    separator_length = len("\n---\n") if merged_text else 0
                    room = max_length - used - separator_length
                    if room <= 0:
                        break
                    kept = text[:room]
                    if not kept:
                        continue
                    merged_text.append(kept)
                    used += separator_length + len(kept)
                    entry["adopted_count"] += 1
                    if ref is not None:
                        key = "_tables" if ref_key == "_tables" else f"{entry['id']}:{ref_key}"
                        merged_refs.setdefault(key, []).append(ref)
                entry["adopted"] = bool(entry["adopted_count"])
                if matched and not entry["adopted"]:
                    entry["message"] = "已达到组合证据字符上限" if pieces else "命中内容重复，未重复合并"
                elif entry["adopted"]:
                    entry["message"] = "已加入组合证据"
        except Exception as exc:
            entry.update(status="error", matched=False, error=str(exc), message="此通道失败，继续后续配置")
            logger.warning("混合检索通道 {} 执行失败，继续后续通道: {}", entry["id"], exc)
        entry["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
        if capture_debug:
            yield {"event": "hybrid_item_done", "data": copy.deepcopy(entry)}

    metadata = _hybrid_metadata(strategy, entries, selected)
    if capture_debug:
        yield {"event": "hybrid_done", "data": {
            **copy.deepcopy(metadata), "selected_item": selected,
        }}
    if selected_result is not None:
        value, reason, refs, pages = selected_result
        refs = _hybrid_wrap_refs(refs, metadata)
        selected_entry = next(entry for entry in entries if entry["id"] == selected)
        if selected_entry["source_type"] == "vl":
            yield _hybrid_search_event(refs)
            if selected_prompt is not None:
                yield selected_prompt
            yield _hybrid_result_event(value, reason, refs, pages)
            return
        evidence = value
    else:
        evidence = "\n---\n".join(merged_text)
        refs = _hybrid_wrap_refs(merged_refs, metadata)
    # 选定证据后的模型失败由字段级处理，不应再启动检索回退。
    async with aclosing(_hybrid_extract_evidence(
        field, evidence, refs, capture_debug=capture_debug
    )) as extraction:
        async for event in extraction:
            yield event


@dataclass
class FieldComputation:
    """单个字段的并发计算结果。

    并发段只产出它、不碰 session；写库与回调由主协程按此结果串行执行。
    形状对齐 analysis_service.FileRuleComputation。
    """

    index: int  # 配置序号（1-based），即对外 field_done.index
    field: Any
    success: bool
    value: str
    reason: str
    source_refs: Optional[Dict]
    model_pages: List[int]
    token_usage: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class TemporaryExtractionPlan:
    """规则调试使用的只读临时抽取计划。"""

    file_id: str
    direct_field_ids: Tuple[str, ...]
    ordered_fields: Tuple[Any, ...]
    basic_count: int
    snapshot: FileExtractionSnapshot


_EXTRACTION_FIELD_COLUMNS = tuple(c.name for c in ExtractionField.__table__.columns)


def _detach_field(field: Any) -> Any:
    """将 ORM ExtractionField 拷贝为脱离会话的纯 SimpleNamespace。

    expire_on_commit=False 不能阻止 rollback() 过期 ORM 属性；
    转成纯对象后再释放只读事务，避免并发段或调试流触发 DetachedInstanceError / MissingGreenlet。
    """
    if not hasattr(field, "_sa_instance_state"):
        return field
    data = {
        name: copy.deepcopy(getattr(field, name, None))
        for name in _EXTRACTION_FIELD_COLUMNS
    }
    if hasattr(field, "version"):
        data["version"] = getattr(field, "version")
    return SimpleNamespace(**data)


async def build_temporary_extraction_plan(
    file_id: str,
    direct_field_ids: Sequence[str],
    session: AsyncSession,
) -> TemporaryExtractionPlan:
    """按文件类型加载规则依赖链，并预取一次只读抽取快照。"""
    file_row = (
        await session.execute(select(File).where(File.file_id == file_id))
    ).scalar_one_or_none()
    if not file_row:
        raise ValueError(f"文件不存在: {file_id}")

    type_id = file_row.type_id or "default"
    input_params = copy.deepcopy(dict(getattr(file_row, "input_params", None) or {}))
    unique_direct = tuple(dict.fromkeys(direct_field_ids))
    fields = (
        await session.execute(
            select(ExtractionField)
            .where(ExtractionField.type_id == type_id)
            .order_by(ExtractionField.priority, ExtractionField.field_id)
        )
    ).scalars().all()
    fields_by_id = {field.field_id: field for field in fields}

    missing = [field_id for field_id in unique_direct if field_id not in fields_by_id]
    if missing:
        raise ValueError(f"依赖字段配置不存在: {', '.join(missing)}")

    selected_ids = set(unique_direct)
    for field_id in unique_direct:
        field = fields_by_id[field_id]
        if getattr(field, "is_advanced", 0):
            selected_ids.update(field.depend_fields or [])

    missing_predecessors = sorted(
        field_id for field_id in selected_ids if field_id not in fields_by_id
    )
    if missing_predecessors:
        raise ValueError(
            f"进阶字段前置配置不存在: {', '.join(missing_predecessors)}"
        )

    invalid_predecessors = sorted(
        field_id
        for field_id in selected_ids - set(unique_direct)
        if getattr(fields_by_id[field_id], "is_advanced", 0)
    )
    if invalid_predecessors:
        raise ValueError(
            f"进阶字段只能引用普通字段: {', '.join(invalid_predecessors)}"
        )

    selected = [field for field in fields if field.field_id in selected_ids]
    order_key = lambda field: (field.priority or 0, field.field_id)
    basic_fields = sorted(
        (field for field in selected if not getattr(field, "is_advanced", 0)),
        key=order_key,
    )
    advanced_fields = sorted(
        (field for field in selected if getattr(field, "is_advanced", 0)),
        key=order_key,
    )
    ordered_fields = tuple(_detach_field(f) for f in (basic_fields + advanced_fields))
    reqs = resolve_snapshot_requirements(ordered_fields)
    snapshot = await load_extraction_snapshot(
        file_id,
        session,
        type_id,
        need_vectors=reqs.need_vectors,
        params=input_params,
        requirements=reqs,
        release_transaction=True,
    )
    await release_read_transaction(session)
    return TemporaryExtractionPlan(
        file_id=file_id,
        direct_field_ids=unique_direct,
        ordered_fields=ordered_fields,
        basic_count=len(basic_fields),
        snapshot=snapshot,
    )


async def _iter_field_group(
    file_id: str,
    fields: Sequence[Any],
    snapshot: Optional["FileExtractionSnapshot"],
    field_values: Dict[str, str],
    field_source_pages: Dict[str, Optional[List[int]]],
    field_pages_from: Dict[str, str],
    task_limit: int,
    global_limit: int,
    start_index: int,
    *,
    limiter_instance_id: Optional[str] = None,
) -> AsyncIterator[FieldComputation]:
    """并发执行一组字段，**按完成顺序**产出结果。

    完成即产出：慢字段不会阻塞已经算完的字段落库与推送。若改成整组
    await 再逐个产出，实时性就退化回串行时代的观感。

    并发段内不做任何 DB 访问：读走 snapshot，写留给主协程。单字段异常在
    worker 内部收敛成 success=False 的结果，不连坐同批其他字段。

    Args:
        file_id: 文件 ID。
        fields: 同一层级的字段列表（普通组或进阶组），按 priority 排好序。
        snapshot: 提取快照。
        field_values: 普通字段值映射，供进阶字段解析引用。
        field_source_pages: 普通字段可用页码映射。
        field_pages_from: 页码来源标记（model/refs）。
        task_limit: 单文件并发上限（concurrency.task_extraction）。
        global_limit: 全局字段并发上限（concurrency.global_extraction）。
        start_index: 本组首个字段的配置序号偏移（普通组为 0，进阶组为普通字段数）。

    Yields:
        FieldComputation，其 index 恒为配置序号，与产出顺序无关。
    """
    if not fields:
        return

    instance_id = limiter_instance_id if limiter_instance_id is not None else file_id
    global_semaphore = get_limiter("global_extraction", global_limit)

    async with task_limiter_scope(
        "task_extraction",
        instance_id,
        task_limit,
        {"file_id": file_id, "stage": "extracting"},
    ) as task_semaphore:
        async def _worker(offset: int, field: Any) -> FieldComputation:
            index = start_index + offset + 1
            context = {
                "file_id": file_id,
                "stage": "extracting",
                "field_id": field.field_id,
            }
            async with token_usage_scope("field", field_id=field.field_id) as usage:
                try:
                    with work_item():
                        async with task_semaphore.context(context):
                            async with global_semaphore.context(context):
                                value, reason, source_refs, model_pages = await _extract_field_result(
                                    file_id, field, snapshot, field_values, field_source_pages, field_pages_from
                                )
                    _ensure_valid_extraction_result(field, value, reason, source_refs)
                    return FieldComputation(
                        index=index, field=field, success=True, value=value,
                        reason=reason, source_refs=source_refs, model_pages=model_pages,
                        token_usage=usage.snapshot(),
                    )
                except asyncio.CancelledError:
                    # 取消必须外抛：吞掉会让上层以为任务正常结束
                    raise
                except Exception as e:
                    _log_field_extraction_failure(field.field_id, e)
                    return FieldComputation(
                        index=index, field=field, success=False, value="",
                        reason=format_exception(e), source_refs=None, model_pages=[],
                        token_usage=usage.snapshot(),
                    )

        tasks = [asyncio.create_task(_worker(i, f)) for i, f in enumerate(fields)]
        try:
            for completed in asyncio.as_completed(tasks):
                yield await completed
        finally:
            pending = [task for task in tasks if not task.done()]
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)


async def _run_field_group(
    file_id: str,
    fields: Sequence[Any],
    snapshot: Optional["FileExtractionSnapshot"],
    field_values: Dict[str, str],
    field_source_pages: Dict[str, Optional[List[int]]],
    field_pages_from: Dict[str, str],
    task_limit: int,
    global_limit: int,
    start_index: int,
) -> List[FieldComputation]:
    """并发执行一组字段，返回**按配置顺序**排列的结果。

    _iter_field_group 的收集封装，供需要整组结果的调用方使用。
    """
    async with aclosing(
        _iter_field_group(
            file_id, fields, snapshot, field_values, field_source_pages,
            field_pages_from, task_limit, global_limit, start_index,
        )
    ) as group_iter:
        results = [computation async for computation in group_iter]
    results.sort(key=lambda c: c.index)
    return results


async def _iter_extraction_results(
    file_id: str,
    session: AsyncSession,
    snapshot: Optional["FileExtractionSnapshot"],
    ordered_fields: Sequence[Any],
    basic_count: int,
    task_limit: int,
    global_limit: int,
    *,
    run_version: Optional[int] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """两阶段并发执行字段提取，按完成顺序产出统一的结果 item。

    普通字段组整体完成 → 屏障处聚合引用映射 → 进阶字段组并发执行。
    进阶字段引用普通字段的结果，没有屏障就会读到空值。

    并发只发生在组内，写库与产出都在主协程，因此 session 无竞争。

    产出的 item 用统一 key（value / index），由调用方按各自对外契约改写：
    run_extraction 直接用，run_extraction_stream 映射成 extracted_value / current。

    Args:
        file_id: 文件 ID。
        session: 数据库会话，仅在主协程用于写 extraction_result。
        snapshot: 提取快照。
        ordered_fields: 普通字段在前、进阶字段在后的完整字段列表。
        basic_count: 普通字段数量，即两组的切分点。
        task_limit: 单文件并发上限。
        global_limit: 全局并发上限。

    Yields:
        {field_id, field_name, value, reason, pages, source_pages, source_refs,
         success, index, total}
    """
    total = len(ordered_fields)
    field_values: Dict[str, str] = {}
    field_source_pages: Dict[str, Optional[List[int]]] = {}
    field_pages_from: Dict[str, str] = {}

    basic_fields = list(ordered_fields[:basic_count])
    advanced_fields = list(ordered_fields[basic_count:])

    async with task_limiter_scope(
        "task_extraction",
        file_id,
        task_limit,
        {"file_id": file_id, "stage": "extracting"},
    ):
        for group, start_index in ((basic_fields, 0), (advanced_fields, basic_count)):
            if not group:
                continue
            # 组内完成即产出；组间是屏障——进阶组必须等普通组全部落库后才启动
            async with aclosing(
                _iter_field_group(
                    file_id, group, snapshot, field_values, field_source_pages,
                    field_pages_from, task_limit, global_limit, start_index,
                )
            ) as group_iter:
                async for computation in group_iter:
                    item = await _persist_field_computation(
                        file_id, session, computation, snapshot, total,
                        field_values, field_source_pages, field_pages_from,
                        run_version=run_version,
                    )
                    yield item


def _format_field_computation(
    computation: FieldComputation,
    snapshot: Optional["FileExtractionSnapshot"],
    total: int,
    field_values: Dict[str, str],
    field_source_pages: Dict[str, Optional[List[int]]],
    field_pages_from: Dict[str, str],
    *,
    is_direct_dependency: Optional[bool] = None,
) -> Dict[str, Any]:
    """整理字段计算结果，并更新进阶字段所需的请求内映射。"""
    field = computation.field
    value = computation.value
    reason = computation.reason
    source_refs = computation.source_refs
    model_pages = computation.model_pages

    if computation.success:
        # 按「抽取值 ↔ 命中页内容」包含相似度对各 label 分组内 ref 排序
        page_contents = snapshot.page_contents if snapshot else {}
        _sort_source_refs_by_page_containment(source_refs, value, page_contents)

    # 对外页码：pages = 模型自报（可能空）；source_pages = 兜底后必定存在。
    # 排序后再算，让 source_pages 与最终 source_refs 顺序一致。
    source_pages = derive_source_pages(model_pages, source_refs)

    # 仅普通字段进入引用映射（进阶字段不可被引用）。存 source_pages 而非
    # 纯模型页——进阶字段联动据此兜底，不再因模型没自报页码而失败。
    if not getattr(field, "is_advanced", 0):
        field_values[field.field_id] = value
        field_source_pages[field.field_id] = source_pages or None
        field_pages_from[field.field_id] = "model" if model_pages else "refs"

    item = {
        "field_id": field.field_id,
        "version": int(getattr(field, "version", 1) or 1),
        "field_name": field.field_name,
        "value": value,
        "reason": reason,
        "pages": model_pages,
        "source_pages": source_pages,
        "source_refs": source_refs,
        "token_usage": computation.token_usage,
        "success": computation.success,
        "index": computation.index,
        "total": total,
    }
    if is_direct_dependency is not None:
        item["is_direct_dependency"] = is_direct_dependency
    return item


async def upsert_extraction_result(
    session: AsyncSession,
    *,
    file_id: str,
    field_id: str,
    field_version: Optional[int],
    extracted_value: Optional[str],
    reason: Optional[str],
    source_refs: Optional[Dict[str, Any]],
    model_pages: Optional[List[int]],
    token_usage: Optional[Dict[str, Any]],
    run_version: int = 0,
    is_failure: bool = False,
) -> None:
    """使用 MySQL 原子 Upsert 写入 extraction_result。

    守卫语义：
    - ``is_failure=False``：``inserted.run_version >= ExtractionResult.run_version`` 可更新；
    - ``is_failure=True``：严格 ``inserted.run_version > ExtractionResult.run_version`` 才更新，
      确保失败结果绝不覆盖同轮成功，同时允许高版本重试覆盖旧版本。
    ``run_version`` 必须位于 UPDATE 子句末尾，防止 MySQL 从左到右求值提前改写旧版本号。
    """
    safe_reason = (
        truncate_utf8_bytes(reason, MAX_TEXT_BYTES) if reason is not None else None
    )
    eff_run_version = int(run_version or 0)
    stmt = mysql_insert(ExtractionResult).values(
        file_id=file_id,
        field_id=field_id,
        field_version=field_version,
        extracted_value="" if extracted_value is None else extracted_value,
        reason=safe_reason,
        source_refs=source_refs,
        model_pages=model_pages,
        token_usage=token_usage,
        run_version=eff_run_version,
    )
    guard = (
        stmt.inserted.run_version > ExtractionResult.run_version
        if is_failure
        else stmt.inserted.run_version >= ExtractionResult.run_version
    )
    stmt = stmt.on_duplicate_key_update(
        field_version=func.if_(
            guard, stmt.inserted.field_version, ExtractionResult.field_version
        ),
        extracted_value=func.if_(
            guard, stmt.inserted.extracted_value, ExtractionResult.extracted_value
        ),
        reason=func.if_(guard, stmt.inserted.reason, ExtractionResult.reason),
        source_refs=func.if_(
            guard, stmt.inserted.source_refs, ExtractionResult.source_refs
        ),
        model_pages=func.if_(
            guard, stmt.inserted.model_pages, ExtractionResult.model_pages
        ),
        token_usage=func.if_(
            guard, stmt.inserted.token_usage, ExtractionResult.token_usage
        ),
        # 必须放在最后一个赋值位置：MySQL 从左到右求值 ON DUPLICATE KEY UPDATE
        run_version=func.greatest(
            ExtractionResult.run_version, stmt.inserted.run_version
        ),
    )
    await session.execute(stmt)


async def _persist_field_computation(
    file_id: str,
    session: AsyncSession,
    computation: FieldComputation,
    snapshot: Optional["FileExtractionSnapshot"],
    total: int,
    field_values: Dict[str, str],
    field_source_pages: Dict[str, Optional[List[int]]],
    field_pages_from: Dict[str, str],
    *,
    run_version: Optional[int] = None,
) -> Dict[str, Any]:
    """把一个字段的计算结果原子落库，并组装对外 item。仅在主协程调用。"""
    if not computation.success:
        # 落库失败会把会话打成 DEACTIVE，不修复则下面的 execute 必抛
        # PendingRollbackError，把单字段失败放大成整个文件卡死（2026-07-28 线上事故）。
        await rollback_if_broken(session)

    item = _format_field_computation(
        computation,
        snapshot,
        total,
        field_values,
        field_source_pages,
        field_pages_from,
    )
    field = computation.field
    field_version = int(getattr(field, "version", 1) or 1)
    effective_run_version = int(run_version) if run_version is not None else 0
    try:
        # 在同一写事务内锁定并校验执行版本，防止删除或新任务接管后回写孤儿/旧结果
        await assert_run_active(session, file_id, run_version, for_update=True)
        await upsert_extraction_result(
            session,
            file_id=file_id,
            field_id=field.field_id,
            field_version=field_version,
            extracted_value=computation.value,
            reason=computation.reason,
            source_refs=computation.source_refs,
            model_pages=computation.model_pages or None,
            token_usage=computation.token_usage,
            run_version=effective_run_version,
            is_failure=not computation.success,
        )
        await session.commit()
    except StaleRunError:
        await rollback_if_broken(session)
        raise
    except Exception as exc:
        logger.error("字段结果落库失败: field_id={}, error={}", field.field_id, exc)
        await rollback_if_broken(session)
        # 单字段落库失败绝不连坐整文件，也不再二次覆写失败空值；
        # 同步清理内存映射，避免后续进阶字段误引用未成功落库的结果。
        if not getattr(field, "is_advanced", 0):
            field_values[field.field_id] = ""
            field_source_pages[field.field_id] = None
            field_pages_from[field.field_id] = "refs"
        item["success"] = False
        item["value"] = ""
        item["reason"] = format_exception(exc)
        item["source_refs"] = None
        item["pages"] = []
        item["source_pages"] = []
        return item

    if computation.success:
        logger.info(
            "字段提取成功: field_id={}, value={}",
            field.field_id,
            computation.value[:100] if computation.value else "",
        )
    return item


async def iter_temporary_extraction_results(
    plan: TemporaryExtractionPlan,
) -> AsyncIterator[Dict[str, Any]]:
    """执行调试依赖链并只返回请求内结果，不接收会话也不落库。"""
    field_values: Dict[str, str] = {}
    field_source_pages: Dict[str, Optional[List[int]]] = {}
    field_pages_from: Dict[str, str] = {}
    direct_ids = set(plan.direct_field_ids)
    app_cfg = get_config()
    groups = (
        (plan.ordered_fields[:plan.basic_count], 0),
        (plan.ordered_fields[plan.basic_count:], plan.basic_count),
    )

    # 调试重抽使用独立 instance_id，避免与正式管线共享并互相干扰局部池
    debug_instance_id = f"debug:{plan.file_id}:{uuid4().hex[:8]}"
    async with task_limiter_scope(
        "task_extraction",
        debug_instance_id,
        app_cfg.concurrency.task_extraction,
        {"file_id": plan.file_id, "stage": "extracting"},
    ):
        for fields, start_index in groups:
            if not fields:
                continue
            async with aclosing(
                _iter_field_group(
                    plan.file_id,
                    fields,
                    plan.snapshot,
                    field_values,
                    field_source_pages,
                    field_pages_from,
                    app_cfg.concurrency.task_extraction,
                    app_cfg.concurrency.global_extraction,
                    start_index,
                    limiter_instance_id=debug_instance_id,
                )
            ) as group_iter:
                async for computation in group_iter:
                    yield _format_field_computation(
                        computation,
                        plan.snapshot,
                        len(plan.ordered_fields),
                        field_values,
                        field_source_pages,
                        field_pages_from,
                        is_direct_dependency=computation.field.field_id in direct_ids,
                    )


async def run_extraction(
    file_id: str,
    session: AsyncSession,
    callback_url: Optional[str] = None,
    callback_mode: Optional[str] = None,
    *,
    config_snapshot: Optional[Dict[str, Any]] = None,
    run_version: Optional[int] = None,
    emit_stage_done: bool = True,
) -> Dict[str, Any]:
    """执行文件的完整字段提取流程。

    1. 获取所有 enabled=1 的 extraction_field，按 priority 排序
    2. 普通字段组并发提取 → 屏障 → 进阶字段组并发提取
    3. 结果写入 extraction_result 表（写库在主协程串行执行）
    4. 单字段失败跳过继续

    并发上限由 concurrency.task_extraction（单文件）与
    concurrency.global_extraction（全局）双重限制。

    Args:
        file_id: 文件 ID。
        session: 数据库会话。
        callback_url: 可选回调地址。每完成一个字段会推 field_done；阶段终态推 stage_done。
        callback_mode: 回调粒度。`simple` 跳过全部 field_done，只发一次 stage_done。
    """
    logger.info("开始字段提取: {}", file_id)

    # 读取文件归属类型
    file_row = (await session.execute(select(File).where(File.file_id == file_id))).scalar_one_or_none()
    if run_version is not None:
        if file_row is None:
            raise StaleRunError(file_id, int(run_version), None)
        actual_ver = getattr(file_row, "run_version", None)
        if actual_ver is not None and int(actual_ver) != int(run_version):
            raise StaleRunError(file_id, int(run_version), int(actual_ver))
    type_id = (file_row.type_id if file_row else None) or "default"
    input_params = copy.deepcopy(dict(getattr(file_row, "input_params", None) or {}))

    effective_snapshot = (
        config_snapshot
        if config_snapshot is not None
        else (getattr(file_row, "config_snapshot", None) if file_row else None)
    )
    if effective_snapshot is not None and "fields" in effective_snapshot:
        all_fields = [
            SimpleNamespace(**copy.deepcopy(item))
            for item in effective_snapshot.get("fields", [])
            if item.get("enabled", 1) == 1
        ]
        all_fields.sort(key=lambda item: (item.priority or 0, item.field_id))
    else:
        stmt = (
            select(ExtractionField)
            .where(ExtractionField.enabled == 1, ExtractionField.type_id == type_id)
            .order_by(ExtractionField.priority)
        )
        result = await session.execute(stmt)
        all_fields = [_detach_field(f) for f in result.scalars().all()]
    basic_fields = [f for f in all_fields if not getattr(f, "is_advanced", 0)]
    advanced_fields = [f for f in all_fields if getattr(f, "is_advanced", 0)]
    ordered_fields = basic_fields + advanced_fields

    # 并发开始前按字段需求一次性取出只读快照并立即释放只读事务，
    # 避免跨 LLM/VL/Milvus/Rerank 等待长期占用数据库连接。
    reqs = resolve_snapshot_requirements(all_fields)
    snapshot = await load_extraction_snapshot(
        file_id,
        session,
        type_id,
        need_vectors=reqs.need_vectors,
        params=input_params,
        requirements=reqs,
        release_transaction=True,
    )
    # 兜底：若无启用字段或快照函数被桩替换，进入计算/回调前仍确保只读事务已释放
    await release_read_transaction(session)

    total = len(ordered_fields)
    succeeded = 0
    failed = 0
    aggregated: List[Dict[str, Any]] = []
    simple_cb = is_simple_callback(callback_mode)

    app_cfg = get_config()
    async for item in _iter_extraction_results(
        file_id,
        session,
        snapshot,
        ordered_fields,
        len(basic_fields),
        app_cfg.concurrency.task_extraction,
        app_cfg.concurrency.global_extraction,
        run_version=run_version,
    ):
        if item["success"]:
            succeeded += 1
        else:
            failed += 1
        aggregated.append(item)
        if not simple_cb:
            await notify_callback(callback_url, file_id, "extracting", event="field_done", data=item)

    # field_done 按完成序推送，stage_done.results 按配置序回填，聚合口径与串行时代一致
    aggregated.sort(key=lambda i: i["index"])

    summary: Dict[str, Any] = {
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "results": aggregated,
    }
    if emit_stage_done:
        await notify_callback(
            callback_url,
            file_id,
            "extracting",
            event="stage_done",
            data=summary,
        )

    logger.info("字段提取完成: {}", file_id)
    return summary


async def run_extraction_stream(
    file_id: str,
    session: AsyncSession,
    *,
    config_snapshot: Optional[Dict[str, Any]] = None,
    run_version: Optional[int] = None,
    emit_stage_done: bool = True,
):
    """流式执行文件的完整字段提取流程，每提取完一个字段 yield 一次结果。

    1. 获取所有 enabled=1 的 extraction_field，按 priority 排序
    2. 普通字段组并发提取 → 屏障 → 进阶字段组并发提取，每完成一个立即 yield
    3. 结果写入 extraction_result 表（写库在主协程串行执行）
    4. 单字段失败跳过继续

    Args:
        file_id: 文件 ID。
        session: 数据库会话。

    Yields:
        Dict: 每个字段的提取结果，包含 field_id, field_name, extracted_value, reason, source_refs, success
    """
    logger.info("开始流式字段提取: {}", file_id)

    # 读取文件归属类型
    file_row = (await session.execute(select(File).where(File.file_id == file_id))).scalar_one_or_none()
    if run_version is not None:
        if file_row is None:
            raise StaleRunError(file_id, int(run_version), None)
        actual_ver = getattr(file_row, "run_version", None)
        if actual_ver is not None and int(actual_ver) != int(run_version):
            raise StaleRunError(file_id, int(run_version), int(actual_ver))
    type_id = (file_row.type_id if file_row else None) or "default"
    input_params = copy.deepcopy(dict(getattr(file_row, "input_params", None) or {}))

    effective_snapshot = (
        config_snapshot
        if config_snapshot is not None
        else (getattr(file_row, "config_snapshot", None) if file_row else None)
    )
    if effective_snapshot is not None and "fields" in effective_snapshot:
        all_fields = [
            SimpleNamespace(**copy.deepcopy(item))
            for item in effective_snapshot.get("fields", [])
            if item.get("enabled", 1) == 1
        ]
        all_fields.sort(key=lambda item: (item.priority or 0, item.field_id))
    else:
        stmt = (
            select(ExtractionField)
            .where(ExtractionField.enabled == 1, ExtractionField.type_id == type_id)
            .order_by(ExtractionField.priority)
        )
        result = await session.execute(stmt)
        all_fields = [_detach_field(f) for f in result.scalars().all()]
    basic_fields = [f for f in all_fields if not getattr(f, "is_advanced", 0)]
    advanced_fields = [f for f in all_fields if getattr(f, "is_advanced", 0)]
    ordered_fields = basic_fields + advanced_fields

    # 并发开始前按字段需求一次性取出只读快照并立即释放只读事务，
    # 避免跨 LLM/VL/Milvus/Rerank 等待长期占用数据库连接。
    reqs = resolve_snapshot_requirements(all_fields)
    snapshot = await load_extraction_snapshot(
        file_id,
        session,
        type_id,
        need_vectors=reqs.need_vectors,
        params=input_params,
        requirements=reqs,
        release_transaction=True,
    )
    await release_read_transaction(session)

    app_cfg = get_config()
    async for item in _iter_extraction_results(
        file_id,
        session,
        snapshot,
        ordered_fields,
        len(basic_fields),
        app_cfg.concurrency.task_extraction,
        app_cfg.concurrency.global_extraction,
        run_version=run_version,
    ):
        # 流式对外契约用 extracted_value / current，与 run_extraction 的
        # value / index 不同，此处做键名映射，不改变语义
        yield {
            "field_id": item["field_id"],
            "version": item["version"],
            "field_name": item["field_name"],
            "extracted_value": item["value"],
            "reason": item["reason"],
            "pages": item["pages"],
            "source_pages": item["source_pages"],
            "source_refs": item["source_refs"],
            "success": item["success"],
            "current": item["index"],
            "total": item["total"],
        }

    logger.info("流式字段提取完成: {}", file_id)


@with_field_extra_params("extraction")
@with_model_config
async def test_field_extraction_stream(
    file_id: str, field: ExtractionField, session: AsyncSession
) -> AsyncIterator[Dict[str, Any]]:
    """单字段提取调试流式生成器，分 4 步 yield 中间结果。

    Args:
        file_id: 文件 ID。
        field: ExtractionField ORM 对象（可以是临时构建的）。
        session: 数据库会话。

    Yields:
        Dict: 每步包含 event 和 data 两个键。
    """
    try:
        source_type = field.source_type or "text"

        # ── 进阶字段：先载入同类型普通字段结果，解析引用/页码联动 ──
        if getattr(field, "is_advanced", 0):
            try:
                field, prov = await resolve_advanced_field_from_db(file_id, field, session)
            except ValueError as e:
                await release_read_transaction(session)
                yield {"event": "error", "data": {"message": str(e)}}
                return
            yield {"event": "resolved_refs", "data": prov}

        # 脱离 ORM 会话，确保后续释放只读事务不会使字段属性过期
        field = _detach_field(field)

        # ── VL 模式：单独走通 4 步骤，结束后直接 return ───────
        if source_type == "vl":
            await release_read_transaction(session)
            async for evt in _vl_field_extraction_stream(file_id, field):
                yield evt
            return

        if getattr(field, "search_type", None) == "hybrid":
            try:
                hybrid_reqs = resolve_snapshot_requirements([field])
                debug_snapshot = await load_extraction_snapshot(
                    file_id,
                    session,
                    need_vectors=hybrid_reqs.need_vectors,
                    requirements=hybrid_reqs,
                    release_transaction=True,
                )
                await release_read_transaction(session)
                async with aclosing(_iter_hybrid_extraction(file_id, field, debug_snapshot, capture_debug=True)) as hybrid_stream:
                    async for event in hybrid_stream:
                        yield event
                yield {"event": "done", "data": {}}
            except Exception as e:
                yield {"event": "error", "data": {"message": f"混合检索失败: {e}"}}
            return

        # ── Step 1: 检索 ──────────────────────────────────────
        search_results: List[Dict[str, Any]] = []
        matched_tables: List[Dict[str, Any]] = []
        results_by_label: Dict[str, str] = {}

        try:
            if source_type == "table":
                # 表格检索：列投影转纯对象后再释放读事务，避免跨 LLM/SSE 长持连接
                stmt = select(
                    FileTable.table_index,
                    FileTable.table_name,
                    FileTable.table_content,
                    FileTable.page_num,
                ).where(FileTable.file_id == file_id)
                result = await session.execute(stmt)
                tables = [
                    SimpleNamespace(
                        table_index=tb.table_index,
                        table_name=tb.table_name,
                        table_content=tb.table_content or "",
                        page_num=tb.page_num or "",
                    )
                    for tb in _read_all_rows(result)
                ]
                await release_read_transaction(session)

                match_type = field.table_match_type or "contains"
                keywords = field.table_match_keywords or []
                if not keywords and field.table_name_pattern:
                    keywords = [field.table_name_pattern]

                # LLM 匹配：一次性给出所有表格名列表，让模型返回匹配的序号
                if match_type == "llm" and keywords:
                    query_desc = "、".join(keywords)
                    table_lines = [
                        f"{i + 1}. {table.table_name or f'表格{table.table_index}'}"
                        for i, table in enumerate(tables)
                    ]
                    runtime_config = get_config()
                    extraction_config = resolve_model_config(runtime_config).extraction
                    try:
                        llm_match_prompt = _fit_table_match_prompt(
                            table_lines,
                            query_desc,
                            len(tables),
                            getattr(field, "table_match_prompt", None),
                            extraction_config.max_context_tokens,
                            encoding_name_for(runtime_config),
                        )
                        yield {
                            "event": "match_llm",
                            "data": {
                                "step": "prompt",
                                "prompt": llm_match_prompt,
                            },
                        }
                        match_parts = []
                        async with aclosing(
                            chat_completion_stream_events(llm_match_prompt)
                        ) as stream:
                            async for part in stream:
                                step = "reasoning_delta" if part["type"] == "reasoning" else "delta"
                                if part["type"] == "content":
                                    match_parts.append(part["content"])
                                yield {
                                    "event": "match_llm",
                                    "data": {"step": step, "content": part["content"]},
                                }
                        resp = "".join(match_parts)
                        indices = [int(x) for x in re.findall(r"\d+", resp)]
                        yield {
                            "event": "match_llm",
                            "data": {
                                "step": "response",
                                "llm_response": resp,
                                "matched_indices": indices,
                            },
                        }
                        matched_tables = [
                            {
                                "table_index": tables[idx - 1].table_index,
                                "table_name": tables[idx - 1].table_name,
                                "table_content": tables[idx - 1].table_content[:500] + "..." if len(tables[idx - 1].table_content) > 500 else tables[idx - 1].table_content,
                                "page_num": tables[idx - 1].page_num or "",
                            }
                            for idx in indices
                            if 1 <= idx <= len(tables)
                        ]
                    except Exception as e:
                        logger.warning("LLM 表格匹配失败: {}", e)
                        mark_retry_failure()
                        yield {
                            "event": "match_llm",
                            "data": {
                                "step": "error",
                                "error": str(e),
                            },
                        }
                        matched_tables = []
                elif match_type != "llm":
                    # 非 LLM 匹配：逐关键词逐表格匹配
                    for table in tables:
                        matched = False
                        for kw in keywords:
                            matched = matches_text(table.table_name, kw, match_type=match_type,
                                                   ignore_whitespace=(field.search_config or {}).get("ignore_whitespace", False))
                            if matched:
                                break

                        if matched:
                            matched_tables.append({
                                "table_index": table.table_index,
                                "table_name": table.table_name,
                                "table_content": table.table_content[:500] + "..." if len(table.table_content) > 500 else table.table_content,
                                "page_num": table.page_num or "",
                            })

                max_results = field.table_match_max_results or 0
                matched_tables = await _rerank_and_truncate(
                    matched_tables,
                    query=_table_rerank_query(field),
                    limit=max_results or None,
                    document_of=lambda table: table.get("table_name") or f"表格{table['table_index']}",
                    context=f"字段 {field.field_id} 调试表格候选",
                )

                # 使用用户指定的表名作为统一 label
                label = field.table_name_pattern or "表格"
                parts = []
                for t in matched_tables:
                    table_name = t["table_name"] or f"表格{t['table_index']}"
                    # 调试用截断内容
                    full_table = next((tb for tb in tables if tb.table_index == t["table_index"]), None)
                    content_text = full_table.table_content if full_table else t["table_content"]
                    content = f"表格名称: {table_name}\n{content_text}"
                    parts.append(_page_prefix(t.get("page_num") or "") + content)
                if parts:
                    results_by_label[label] = "\n---\n".join(parts)

                yield {
                    "event": "search_results",
                    "data": {
                        "source_type": "table",
                        "search_type": match_type,
                        "results": [],
                        "matched_tables": matched_tables,
                        "results_by_label": {k: v[:500] for k, v in results_by_label.items()},
                    },
                }

            else:
                # 文本检索
                search_type = field.search_type or "context"
                search_config = field.search_config or {}

                # 按需列投影获取文件内容：仅 page 检索才拉取 middle_json
                if search_type == "page":
                    stmt = select(
                        FileContent.file_content,
                        FileContent.page_mapping,
                        FileContent.middle_json,
                    ).where(FileContent.file_id == file_id)
                else:
                    stmt = select(
                        FileContent.file_content,
                        FileContent.page_mapping,
                    ).where(FileContent.file_id == file_id)
                result = await session.execute(stmt)
                file_content = _read_single_row(result)

                if not file_content:
                    await release_read_transaction(session)
                    yield {"event": "error", "data": {"message": "文件内容不存在"}}
                    return

                content = file_content.file_content
                raw_pm = file_content.page_mapping
                page_mapping = (
                    copy.deepcopy(raw_pm)
                    if isinstance(raw_pm, list)
                    else (list(raw_pm) if raw_pm else [])
                )
                middle_json = (
                    getattr(file_content, "middle_json", None)
                    if search_type == "page"
                    else None
                )

                _chunk_only_reqs = SnapshotRequirements(
                    need_content=False,
                    need_page_mapping=False,
                    need_page_projection=False,
                    need_tables=False,
                    need_chunks=True,
                    need_vectors=False,
                )
                search_results = []
                if search_type == "page":
                    await release_read_transaction(session)
                    # page 方法不走通用按 keyword 分组流程；预览与实际注入一致：区间
                    # 逐页拆分、每页各带【第X页】标记
                    page_range_raw = (search_config or {}).get("page_range", "")
                    parsed = _parse_page_range(page_range_raw)
                    if parsed:
                        start_p, end_p = parsed
                        max_len = (search_config or {}).get("max_length", _DEFAULT_PAGE_MAX_LENGTH)
                        if not isinstance(max_len, int) or max_len <= 0:
                            max_len = _DEFAULT_PAGE_MAX_LENGTH
                        page_projection = (
                            await asyncio.to_thread(build_page_projection, middle_json)
                            if middle_json is not None
                            else None
                        )
                        legacy_sliced = None
                        if page_projection is not None:
                            pages = select_page_projection(
                                page_projection, start_p, end_p
                            )
                        else:
                            legacy_sliced = slice_by_page_range(
                                content, page_mapping, start_p, end_p, max_len
                            )
                            pages = (
                                []
                                if legacy_sliced.get("leading_unmapped")
                                else slice_pages_in_range(
                                    content, page_mapping, start_p, end_p
                                )
                            )
                        if pages:
                            parts_pg = []
                            used = 0
                            for pg in pages:
                                piece = _page_prefix(pg["page_num"]) + pg["content"]
                                if used + len(piece) > max_len:
                                    piece = piece[: max_len - used]
                                    parts_pg.append(piece)
                                    break
                                parts_pg.append(piece)
                                used += len(piece)
                            results_by_label["page_content"] = "\n---\n".join(parts_pg)
                        elif page_projection is None and legacy_sliced["ok"]:
                            results_by_label["page_content"] = legacy_sliced["text"]
                elif search_type == "context":
                    # 调试流是串行路径，这里现取快照分块，与并发链路共用同一份检索语义
                    debug_snapshot = await load_extraction_snapshot(
                        file_id,
                        session,
                        requirements=_chunk_only_reqs,
                        release_transaction=True,
                    )
                    await release_read_transaction(session)
                    chunk_projections = (
                        await asyncio.to_thread(
                            debug_snapshot.get_chunk_projections,
                            bool(search_config.get("ignore_whitespace", False)),
                        )
                        if (search_config.get("keywords") or search_config.get("keyword_filter"))
                        else None
                    )
                    search_results = await search_context(
                        content, search_config, debug_snapshot.chunks,
                        candidate_only=True,
                        chunk_projections=chunk_projections,
                    )
                elif search_type == "section":
                    await release_read_transaction(session)
                    search_results = await search_section(
                        content, search_config, candidate_only=True
                    )
                elif search_type == "rule":
                    debug_snapshot = await load_extraction_snapshot(
                        file_id,
                        session,
                        requirements=_chunk_only_reqs,
                        release_transaction=True,
                    )
                    await release_read_transaction(session)
                    chunk_projections = (
                        await asyncio.to_thread(
                            debug_snapshot.get_chunk_projections,
                            bool(search_config.get("ignore_whitespace", False)),
                        )
                        if (search_config.get("keywords") or search_config.get("keyword_filter"))
                        else None
                    )
                    search_results = await search_rule(
                        content, search_config, debug_snapshot.chunks,
                        candidate_only=True,
                        chunk_projections=chunk_projections,
                    )
                elif search_type == "chunk_db":
                    debug_snapshot = await load_extraction_snapshot(
                        file_id,
                        session,
                        requirements=_chunk_only_reqs,
                        release_transaction=True,
                    )
                    await release_read_transaction(session)
                    chunk_projections = (
                        await asyncio.to_thread(
                            debug_snapshot.get_chunk_projections,
                            bool(search_config.get("ignore_whitespace", False)),
                        )
                        if (search_config.get("keywords") or search_config.get("keyword_filter"))
                        else None
                    )
                    search_results = await search_chunk_db(
                        file_id, search_config, debug_snapshot.chunks,
                        candidate_only=True,
                        chunk_projections=chunk_projections,
                    )
                elif search_type == "bm25":
                    debug_snapshot = await load_extraction_snapshot(
                        file_id,
                        session,
                        requirements=_chunk_only_reqs,
                        release_transaction=True,
                    )
                    await release_read_transaction(session)
                    bm25_index = await asyncio.to_thread(debug_snapshot.get_bm25_index)
                    search_results = await asyncio.to_thread(
                        search_bm25,
                        file_id,
                        search_config,
                        debug_snapshot.chunks,
                        candidate_only=True,
                        index=bm25_index,
                    )
                elif search_type == "vector_db":
                    _vector_reqs = SnapshotRequirements(
                        need_content=False,
                        need_page_mapping=False,
                        need_page_projection=False,
                        need_tables=False,
                        need_chunks=True,
                        need_vectors=True,
                    )
                    debug_snapshot = await load_extraction_snapshot(
                        file_id,
                        session,
                        need_vectors=True,
                        requirements=_vector_reqs,
                        release_transaction=True,
                    )
                    await release_read_transaction(session)
                    search_results = await search_vector_db(
                        file_id, search_config, debug_snapshot.vector_index,
                        candidate_only=True,
                    )
                else:
                    await release_read_transaction(session)

                search_results = await _rerank_text_candidates(
                    field, search_type, search_config, search_results
                )

                # 按关键词分组构建 results_by_label
                results_by_keyword: Dict[str, List[Dict]] = {}
                for r in search_results:
                    kw = r.get("keyword", "") or r.get("section_title", "")
                    if kw:
                        if kw not in results_by_keyword:
                            results_by_keyword[kw] = []
                        results_by_keyword[kw].append(r)

                # 每段带【第X页】标记（跨页逐页标注），与实际注入 prompt 的文本一致
                _seg_key = {"context": "context", "section": "content",
                            "rule": "extracted_text", "chunk_db": "chunk_content",
                            "bm25": "chunk_content", "vector_db": "chunk_content"}.get(search_type)
                if _seg_key:
                    for keyword, items in results_by_keyword.items():
                        results_by_label[keyword] = "\n---\n".join(
                            _page_annotated_text(
                                r.get(_seg_key, ""),
                                page_mapping,
                                r.get("start_pos"),
                                r.get("end_pos"),
                                _result_page_num(r, page_mapping),
                            )
                            for r in items
                        )

                yield {
                    "event": "search_results",
                    "data": {
                        "source_type": "text",
                        "search_type": search_type,
                        "results": search_results,
                        "matched_tables": [],
                        "results_by_label": {k: v[:1000] for k, v in results_by_label.items()},
                    },
                }

        except Exception as e:
            logger.error("调试检索步骤失败: {}", e)
            yield {"event": "error", "data": {"message": f"检索失败: {str(e)}"}}
            return

        # ── use_llm 关闭：跳过提示词/LLM，直接返回拼接的检索原文 ──
        if _is_llm_disabled(field):
            value = "\n---\n".join(v for v in results_by_label.values() if v)
            yield {
                "event": "result",
                # pages 恒带上（哪怕为空），与 LLM 分支的 result 事件形态保持一致
                "data": {"extracted_value": value, "reason": NO_LLM_REASON, "pages": []},
            }
            yield {"event": "done", "data": {}}
            return

        # ── Step 2: 构建提示词 ──────────────────────────────────
        try:
            if source_type == "table":
                prompt_template = field.table_extract_prompt or ""
                system_prompt = (field.table_system_prompt or "").strip()
            else:
                prompt_template = field.text_extract_prompt or ""
                system_prompt = (field.text_system_prompt or "").strip()

            if not validate_prompt_has_placeholder(prompt_template):
                yield {"event": "error", "data": {"message": "提示词模板缺少 <search_result>...</search_result> 占位符"}}
                return

            runtime_config = get_config()
            extraction_config = resolve_model_config(runtime_config).extraction
            results_by_label = _fit_prompt_result_texts(
                prompt_template,
                results_by_label,
                system_prompt=system_prompt,
                max_chars=extraction_config.max_context_length,
                max_tokens=extraction_config.max_context_tokens,
                encoding_name=encoding_name_for(runtime_config),
            )
            user_prompt = replace_search_result_placeholders(prompt_template, results_by_label)
            user_prompt += JSON_OUTPUT_INSTRUCTION

            yield {
                "event": "prompt",
                "data": {
                    "system_prompt": system_prompt,
                    "user_prompt": user_prompt,
                },
            }

        except Exception as e:
            logger.error("调试提示词构建失败: {}", e)
            yield {"event": "error", "data": {"message": f"提示词构建失败: {str(e)}"}}
            return

        # ── Step 3 & 4: 调用 LLM + 解析结果（空值重试仅下沉到此层） ──
        no_hit = (source_type == "table" and not matched_tables) or (
            source_type != "table" and not results_by_label
        )
        if no_hit:
            mark_retry_failure(reason="deterministic_empty")
        budget = 0 if no_hit else retry_budget(field)
        loop = asyncio.get_running_loop()
        deadline = (
            loop.time() + DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS
            if budget
            else None
        )
        messages = (
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if system_prompt
            else None
        )
        last_result: Optional[Tuple[str, str, List[int]]] = None

        for attempt in range(budget + 1):
            state = {"failed": False, "stop_retry": False}
            try:
                parts: List[str] = []
                async with aclosing(
                    chat_completion_stream_events(
                        "" if messages else user_prompt, messages=messages
                    )
                ) as stream:
                    while True:
                        # 不跨 yield 持有 ContextVar 或 timeout。
                        try:
                            with empty_retry_scope(attempt, state):
                                if deadline is not None:
                                    async with asyncio.timeout_at(deadline):
                                        part = await anext(stream)
                                else:
                                    part = await anext(stream)
                        except StopAsyncIteration:
                            break
                        if part["type"] == "reasoning":
                            yield {"event": "llm_reasoning_delta", "data": {"content": part["content"]}}
                        else:
                            parts.append(part["content"])
                            yield {"event": "llm_delta", "data": {"content": part["content"]}}
                raw_response = "".join(parts)

                yield {
                    "event": "llm_response",
                    "data": {"raw_response": raw_response},
                }

            except TimeoutError:
                if last_result is not None:
                    logger.warning(
                        "调试流空值重试超过总超时预算: field_id={}, timeout={}s",
                        getattr(field, "field_id", None),
                        DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
                    )
                    break
                logger.error("调试 LLM 调用超时: {}s", DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS)
                yield {"event": "error", "data": {"message": "LLM 调用超时"}}
                return
            except Exception as e:
                logger.error("调试 LLM 调用失败: {}", e)
                yield {"event": "error", "data": {"message": f"LLM 调用失败: {str(e)}"}}
                return

            try:
                value, reason, pages = parse_llm_json_response(raw_response)
                last_result = (value, reason, pages)
            except Exception as e:
                logger.error("调试结果解析失败: {}", e)
                yield {"event": "error", "data": {"message": f"结果解析失败: {str(e)}"}}
                return

            if (
                state["failed"]
                or state.get("stop_retry")
                or not is_empty_value(value)
                or attempt >= budget
            ):
                break

            if deadline is not None and loop.time() >= deadline:
                logger.warning(
                    "调试流空值重试已达总超时预算: field_id={}, timeout={}s",
                    getattr(field, "field_id", None),
                    DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
                )
                break

            delay = retry_backoff_delay(attempt + 1, DEFAULT_EMPTY_RETRY_BACKOFF_BASE)
            logger.info(
                "字段空值重试(debug_stream): field_id={}, retry={}/{}, backoff={:.3f}s",
                getattr(field, "field_id", None), attempt + 1, budget, delay,
            )
            yield {"event": "retry", "data": {"attempt": attempt + 1, "total": budget}}
            if delay > 0:
                try:
                    if deadline is not None:
                        async with asyncio.timeout_at(deadline):
                            await asyncio.sleep(delay)
                    else:
                        await asyncio.sleep(delay)
                except TimeoutError:
                    logger.warning(
                        "调试流空值重试退避期间超过总超时预算: field_id={}, timeout={}s",
                        getattr(field, "field_id", None),
                        DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
                    )
                    break

        if last_result is not None:
            value, reason, pages = last_result
            yield {
                "event": "result",
                "data": {
                    "extracted_value": value,
                    "reason": reason,
                    "pages": pages,
                },
            }

        # ── 完成 ──────────────────────────────────────────────
        yield {"event": "done", "data": {}}

    except Exception as e:
        logger.error("调试流式提取意外错误: {}", e)
        yield {"event": "error", "data": {"message": f"意外错误: {str(e)}"}}
