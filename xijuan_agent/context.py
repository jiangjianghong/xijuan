"""智能体对话上下文的估算、分级压缩（视觉卸载 / 观察遮蔽 / 增量证据台账）与滑动窗口处理。"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import hashlib
import inspect
import json
import threading
from collections import OrderedDict
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

from utils.concurrency import get_limiter
from utils.config import get_config
from utils.tokenizer import count_tokens, truncate_text_to_tokens


# Bug 49：标记当前协程是否已持有 global_agent_helper，确保 L3 摘要 -> _stream_turn 严格单向且不自死锁
_agent_helper_held: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "agent_helper_pool_held", default=False
)


def is_agent_helper_held() -> bool:
    """判断当前协程是否已持有 global_agent_helper 子池令牌。"""
    return _agent_helper_held.get()


def _resolve_agent_helper_limit() -> int:
    concurrency = getattr(get_config(), "concurrency", None)
    value = getattr(concurrency, "global_agent_helper", None)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return 4


@asynccontextmanager
async def agent_helper_slot(stage: str = "agent_summary") -> AsyncIterator[None]:
    """获取 Agent 辅助子池 global_agent_helper（偏序先于 global_llm）。"""
    if _agent_helper_held.get():
        yield
        return
    limiter = get_limiter("global_agent_helper", _resolve_agent_helper_limit())
    async with limiter.context({"stage": stage}):
        token = _agent_helper_held.set(True)
        try:
            yield
        finally:
            _agent_helper_held.reset(token)


MEMORY_MARKER = "[xijuan_agent_memory]"
_MEMORY_HEADER = "较早对话与工具证据台账（结构化增量记忆，需以当前原文证据核对）："
_LEGACY_MEMORY_HEADER = "较早对话与工具证据摘要（需以当前证据核对）："
_IMAGE_PREFIX = "以下是 pdf_reader 返回的原始 PDF 页图"
_NEVER_MASK_TOOLS = frozenset({"activate_skill", "calculator"})
_MIN_MASK_TOKENS = 350
_MIN_MASK_CHARS = 500
_WEB_SEARCH_MIN_MASK_TOKENS = 1500


_MESSAGE_TOKEN_CACHE_MAX_SIZE = 4096
_message_token_cache_lock = threading.Lock()
_message_token_cache: OrderedDict[tuple[Any, ...], int] = OrderedDict()


def clear_message_token_cache() -> None:
    """清空旁路消息级 token 估算缓存。"""
    with _message_token_cache_lock:
        _message_token_cache.clear()


def _text_cache_key(text: str) -> tuple[Any, ...]:
    if len(text) < 256:
        return ("s", text)
    digest = hashlib.blake2b(
        text.encode("utf-8", errors="surrogatepass"), digest_size=16
    ).digest()
    return ("h", len(text), digest)


def _public_message(message: dict[str, Any]) -> dict[str, Any]:
    """返回发往模型及用于 token 估算的公开消息视图，剥离 `_agent_*` 内部字段。"""
    return {
        key: value
        for key, value in message.items()
        if not key.startswith("_agent_")
    }


def _summarize_data_image_url(url: str) -> str:
    if url.startswith("data:image/") and ";base64," in url:
        header, _, b64_data = url.partition(";base64,")
        if len(b64_data) > 64:
            return f"{header};base64,len={len(b64_data)},head={b64_data[:16]},tail={b64_data[-16:]}"
    return url


def _fingerprint_message(message: dict[str, Any]) -> dict[str, Any]:
    """构造用于快照指纹哈希的消息视图：剥离 `_agent_*` 并将大 base64 页图转为摘要。"""
    normalized = _public_message(message)
    content = normalized.get("content")
    if isinstance(content, list):
        safe_content = []
        changed = False
        for item in content:
            if isinstance(item, dict) and item.get("type") == "image_url":
                img_obj = item.get("image_url")
                if isinstance(img_obj, dict) and isinstance(img_obj.get("url"), str):
                    summarized = _summarize_data_image_url(img_obj["url"])
                    if summarized != img_obj["url"]:
                        safe_content.append({
                            **item,
                            "image_url": {**img_obj, "url": summarized},
                        })
                        changed = True
                        continue
            safe_content.append(item)
        if changed:
            normalized["content"] = safe_content
    return normalized


def _clone_json_value(value: Any) -> Any:
    """轻量克隆消息字典/列表容器，避免 copy.deepcopy 的递归反射开销。"""
    if isinstance(value, dict):
        return {k: _clone_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_json_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_clone_json_value(item) for item in value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return copy.deepcopy(value)


def _clone_message_list(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_clone_json_value(msg) for msg in messages]


def estimate_single_message_tokens(
    message: dict[str, Any], encoding_name: str | None = None
) -> int:
    """估算单条消息 token（使用旁路 LRU 缓存，绝不向消息字典写入私有字段）。"""
    image_count = 0
    normalized = _public_message(message)
    content = normalized.get("content")
    if isinstance(content, list):
        safe_content = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "image_url":
                image_count += 1
                safe_content.append({"type": "image_url", "image_url": {"url": "[PDF page image]"}})
            else:
                safe_content.append(item)
        normalized["content"] = safe_content
    try:
        encoded = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        encoded = str(normalized)

    counter_fn = count_tokens
    cache_key = (encoding_name, id(counter_fn), _text_cache_key(encoded))
    with _message_token_cache_lock:
        encoded_tokens = _message_token_cache.get(cache_key)
        if encoded_tokens is not None:
            _message_token_cache.move_to_end(cache_key)
    if encoded_tokens is None:
        encoded_tokens = counter_fn(encoded, encoding_name)
        with _message_token_cache_lock:
            _message_token_cache[cache_key] = encoded_tokens
            _message_token_cache.move_to_end(cache_key)
            while len(_message_token_cache) > _MESSAGE_TOKEN_CACHE_MAX_SIZE:
                _message_token_cache.popitem(last=False)
    return encoded_tokens + image_count * 1536


def estimate_tokens(messages: list[dict[str, Any]], encoding_name: str | None = None) -> int:
    """用选定编码统计序列化消息，并粗估图片 token 开销。

    消息 framing 与图片消耗仍需估算；图片按每页 1536 tokens 计，实际值取决于模型及分辨率。
    `_agent_*` 内部辅助字段不会发往模型，因此不计入 token 估算。
    """
    total = 0
    for message in messages:
        total += estimate_single_message_tokens(message, encoding_name)
    return max(1, total)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif item.get("type") == "image_url":
                parts.append("[PDF 页图已提供给视觉模型]")
        return "\n".join(parts)
    return str(content or "")


def _is_image_message(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(item, dict) and item.get("type") == "image_url" for item in content
    )


def _is_image_related_user_message(message: dict[str, Any]) -> bool:
    return _is_image_message(message) or (
        message.get("role") == "user"
        and (
            bool(message.get("_agent_image_offloaded"))
            or _content_text(message.get("content")).startswith(_IMAGE_PREFIX)
        )
    )


def _is_memory(message: dict[str, Any]) -> bool:
    return message.get("role") == "system" and str(message.get("content") or "").startswith(MEMORY_MARKER)


def _is_question(message: dict[str, Any]) -> bool:
    return (
        message.get("role") == "user"
        and not _is_image_related_user_message(message)
    )


def _extract_memory_body(message: dict[str, Any]) -> str:
    """从 memory system 消息中提取纯台账正文，剥离固定标记头。"""
    text = str(message.get("content") or "").strip()
    if not text.startswith(MEMORY_MARKER):
        return text
    body = text[len(MEMORY_MARKER):].lstrip("\r\n ")
    for header in (_MEMORY_HEADER, _LEGACY_MEMORY_HEADER):
        if body.startswith(header):
            body = body[len(header):].lstrip("\r\n ")
            break
    return body.strip()


def _truncate_markdown_to_tokens(
    text: str,
    max_tokens: int,
    encoding_name: str | None = None,
) -> str:
    """按行边界尽量完整保留 Markdown 台账，不从数值或条目中间腰斩。"""
    text = (text or "").strip()
    if max_tokens <= 0 or not text:
        return ""
    if count_tokens(text, encoding_name) <= max_tokens:
        return text
    suffix = "\n[台账超长，末尾部分已截断]"
    suffix_tokens = count_tokens(suffix, encoding_name)
    budget = max_tokens - suffix_tokens
    if budget <= 0:
        return truncate_text_to_tokens(text, max_tokens, encoding_name=encoding_name)

    lines = text.splitlines()
    low, high = 0, len(lines)
    while low < high:
        mid = (low + high + 1) // 2
        candidate = "\n".join(lines[:mid])
        if count_tokens(candidate, encoding_name) <= budget:
            low = mid
        else:
            high = mid - 1
    while low > 0 and count_tokens("\n".join(lines[:low]) + suffix, encoding_name) > max_tokens:
        low -= 1
    if low > 0:
        return "\n".join(lines[:low]) + suffix
    return truncate_text_to_tokens(text, budget, encoding_name=encoding_name) + suffix


def _format_summary_line(message: dict[str, Any]) -> str:
    """将单条消息格式化为供 L3 台账摘要提炼的文本行。"""
    role = str(message.get("role") or "unknown")
    if role == "assistant" and message.get("tool_calls"):
        calls = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            calls.append(
                f"{function.get('name') or 'unknown'}({function.get('arguments') or '{}'})"
            )
        assistant_text = _content_text(message.get("content")).strip()
        call_text = "调用工具：" + "; ".join(calls)
        text = f"{assistant_text}\n{call_text}" if assistant_text else call_text
    elif role == "tool":
        call_id = message.get("tool_call_id") or ""
        raw_content = message.get("_agent_raw_content")
        if message.get("_agent_skill_inline"):
            skill_name = str(message.get("_agent_skill_inline"))
            body = json.dumps({"activated": skill_name}, ensure_ascii=False)
        elif isinstance(raw_content, str) and raw_content:
            body = raw_content
        else:
            body = _content_text(message.get("content"))
        text = f"工具结果 {call_id}：{body}"
    else:
        text = _content_text(message.get("content"))
    return f"{role}: {text}"


def _finalize_summary_text(
    lines: list[str],
    max_chars: int = 50000,
    *,
    max_tokens: int = 16000,
    encoding_name: str | None = None,
) -> str:
    text = "\n".join(lines)
    if len(text) > max_chars:
        marker = "\n[中间部分因摘要输入预算省略]\n"
        half = max(0, (max_chars - len(marker)) // 2)
        text = text[:half] + marker + (text[-half:] if half else "")
    if max_tokens > 0 and count_tokens(text, encoding_name) > max_tokens:
        marker = "\n[中间部分因摘要输入预算省略]\n"
        marker_tokens = count_tokens(marker, encoding_name)
        side_budget = max(0, (max_tokens - marker_tokens) // 2)
        while side_budget > 0:
            clipped = (
                truncate_text_to_tokens(text, side_budget, encoding_name=encoding_name)
                + marker
                + truncate_text_to_tokens(
                    text, side_budget, side="end", encoding_name=encoding_name
                )
            )
            if count_tokens(clipped, encoding_name) <= max_tokens:
                text = clipped
                break
            side_budget = max(0, side_budget - max(1, side_budget // 50))
        else:
            text = truncate_text_to_tokens(text, max_tokens, encoding_name=encoding_name)
    return text


def serialize_for_summary(
    messages: list[dict[str, Any]],
    max_chars: int = 50000,
    *,
    max_tokens: int = 16000,
    encoding_name: str | None = None,
) -> str:
    """序列化历史摘要，并同时受字符安全上限和 Token 预算约束。

    若工具消息已被 L2 观察遮蔽，优先使用 `_agent_raw_content` 无损原文供 L3 台账提炼。
    """
    lines = [_format_summary_line(message) for message in messages]
    return _finalize_summary_text(
        lines,
        max_chars=max_chars,
        max_tokens=max_tokens,
        encoding_name=encoding_name,
    )


def remove_image_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """导出可持久化的模型续聊状态：移除图片 data URL、内部 `_agent_*` 字段及重复的内联 Skill 正文。"""
    result: list[dict[str, Any]] = []
    for message in messages:
        cleaned = _public_message(message)
        skill_name = message.get("_agent_skill_inline")
        if skill_name and cleaned.get("role") == "tool":
            cleaned["content"] = json.dumps(
                {"activated": str(skill_name), "loaded_in_system_context": True},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            result.append(cleaned)
            continue
        content = cleaned.get("content")
        if isinstance(content, list) and any(
            isinstance(item, dict) and item.get("type") == "image_url" for item in content
        ):
            text = _content_text(content)
            result.append({"role": cleaned.get("role", "user"), "content": text})
        else:
            result.append(cleaned)
    return result


def strip_stale_reasoning(
    messages: list[dict[str, Any]],
    *,
    start_index: int = 0,
) -> int:
    """剥离历史轮次中已过期的 `reasoning_content`，避免长工具循环重复回传思考链。

    仅保留末尾最近一条处于进行中工具循环里的 `assistant(tool_calls)` 思考链（如存在），
    更早的 `assistant` 思考链会从工作内存中移除（完整思考过程已由 SSE 独立持久化展示）。
    """
    last_tool_assistant = -1
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if msg.get("role") == "assistant":
            if msg.get("tool_calls"):
                last_tool_assistant = idx
            break

    stripped = 0
    for idx in range(max(0, start_index), len(messages)):
        msg = messages[idx]
        if msg.get("role") != "assistant" or "reasoning_content" not in msg:
            continue
        if idx == last_tool_assistant:
            continue
        updated = dict(msg)
        updated.pop("reasoning_content", None)
        messages[idx] = updated
        stripped += 1
    return stripped


def _tool_groups(messages: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """只在完整工具调用组边界切分，同时带走其后的 PDF 视觉输入或已卸载页图占位。"""
    groups = []
    for start, message in enumerate(messages):
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if not calls:
            continue
        end = start + 1
        replies = set()
        while end < len(messages) and messages[end].get("role") == "tool":
            replies.add(messages[end].get("tool_call_id"))
            end += 1
        if not all(call.get("id") in replies for call in calls):
            continue
        while end < len(messages) and _is_image_related_user_message(messages[end]):
            end += 1
        groups.append((start, end))
    return groups


def _last_assistant_index(messages: list[dict[str, Any]]) -> int:
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx].get("role") == "assistant":
            return idx
    return -1


def _has_following_assistant(messages: list[dict[str, Any]], index_after: int) -> bool:
    return any(msg.get("role") == "assistant" for msg in messages[index_after:])


def _format_page_list(pages: list[int]) -> str:
    clean = sorted({p for p in pages if isinstance(p, int) and not isinstance(p, bool)})
    if not clean:
        return ""
    if len(clean) == 1:
        return str(clean[0])
    if clean == list(range(clean[0], clean[-1] + 1)):
        return f"{clean[0]}-{clean[-1]}"
    return ",".join(str(p) for p in clean)


def offload_consumed_images(
    messages: list[dict[str, Any]],
    *,
    start_index: int = 0,
) -> int:
    """L1 视觉观察遮蔽：将已被模型消费过的 PDF 页图立即卸载为可回查坐标占位符。

    红线保护：若页图之后尚未出现任何 `assistant` 回复，说明视觉模型尚未读取该页图，
    绝不卸载。
    """
    offloaded = 0
    last_assistant_idx = _last_assistant_index(messages)
    for idx in range(max(0, start_index), len(messages)):
        message = messages[idx]
        if not _is_image_message(message):
            continue
        if idx >= last_assistant_idx:
            continue
        content = message.get("content")
        image_count = sum(
            1 for item in content
            if isinstance(item, dict) and item.get("type") == "image_url"
        ) if isinstance(content, list) else 1
        meta = message.get("_agent_image_meta")
        if isinstance(meta, dict) and meta.get("file_id"):
            file_id = str(meta.get("file_id"))
            file_name = str(meta.get("file_name") or file_id)
            pages = meta.get("pages") if isinstance(meta.get("pages"), list) else []
            page_desc = _format_page_list(pages)
            page_part = f"第 {page_desc} 页（共 {image_count} 页）" if page_desc else f"共 {image_count} 页"
            placeholder = (
                f"[已核验的 PDF 页图已卸载：文件 {file_name}（file_id={file_id}）{page_part}。"
                "如需再次查看原页图像细节，可按该 file_id 与页码重新调用 pdf_reader。]"
            )
        else:
            placeholder = (
                f"[已核验的 PDF 页图已卸载（共 {image_count} 页）。"
                "如需再次查看原页图像细节，可重新调用 pdf_reader。]"
            )
        replacement: dict[str, Any] = {
            "role": message.get("role", "user"),
            "content": placeholder,
            "_agent_image_offloaded": True,
        }
        if isinstance(meta, dict):
            replacement["_agent_image_meta"] = meta
        messages[idx] = replacement
        offloaded += 1
    return offloaded


def _safe_json_loads(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _summarize_file_hits(rows: list[Any]) -> tuple[list[dict[str, Any]], str]:
    by_file: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    preview = ""
    for row in rows:
        if not isinstance(row, dict):
            continue
        file_id = str(row.get("file_id") or "")
        file_name = str(row.get("file_name") or "")
        key = file_id or file_name or "_default"
        if key not in by_file:
            entry: dict[str, Any] = {"hits": 0, "pages": set()}
            if file_id:
                entry["file_id"] = file_id
            if file_name:
                entry["file_name"] = file_name
            by_file[key] = entry
            order.append(key)
        by_file[key]["hits"] += 1
        page = row.get("page_num")
        if isinstance(page, int) and not isinstance(page, bool):
            by_file[key]["pages"].add(page)
        elif isinstance(page, str) and page.strip():
            by_file[key]["pages"].add(page.strip())
        if not preview:
            for field_name in ("content", "text", "chunk_content", "context", "matched_text", "snippet"):
                candidate = row.get(field_name)
                if isinstance(candidate, str) and candidate.strip():
                    preview = " ".join(candidate.split())[:120]
                    break
    summary = []
    for key in order:
        item = by_file[key]
        out: dict[str, Any] = {"hits": item["hits"]}
        if item.get("file_id"):
            out["file_id"] = item["file_id"]
        if item.get("file_name"):
            out["file_name"] = item["file_name"]
        pages = item["pages"]
        if pages:
            int_pages = sorted(p for p in pages if isinstance(p, int))
            str_pages = sorted(p for p in pages if isinstance(p, str))
            out["pages"] = (int_pages + str_pages)[:15]
        summary.append(out)
    return summary, preview


def _build_masked_tool_content(
    tool_name: str,
    raw_args: str,
    raw_content: str,
    encoding_name: str | None = None,
) -> str | None:
    """按工具类型生成带原生定位坐标的可逆观察遮蔽信封；豁免或不划算时返回 None。"""
    if tool_name in _NEVER_MASK_TOOLS:
        return None
    if not isinstance(raw_content, str) or not raw_content:
        return None

    min_tokens = _WEB_SEARCH_MIN_MASK_TOKENS if tool_name == "web_search" else _MIN_MASK_TOKENS
    raw_tokens = count_tokens(raw_content, encoding_name)
    if raw_tokens <= min_tokens and (tool_name == "web_search" or len(raw_content) <= _MIN_MASK_CHARS):
        return None

    parsed = _safe_json_loads(raw_content)
    args = _safe_json_loads(raw_args)
    if not isinstance(args, dict):
        args = {}

    if isinstance(parsed, dict):
        if parsed.get("masked") is True:
            return None
        if parsed.get("error"):
            return None

    envelope: dict[str, Any]
    if tool_name == "read_section" and isinstance(parsed, dict):
        envelope = {
            "masked": True,
            "tool": "read_section",
            **{k: parsed[k] for k in ("file_id", "file_name", "section_index", "number", "title", "level", "truncated") if k in parsed},
            "original_chars": len(raw_content),
            "hint": "章节原文已折叠，如需复核细节可按 file_id 与 section_index 重新调用 read_section。",
        }
    elif tool_name == "read_table" and isinstance(parsed, dict):
        envelope = {
            "masked": True,
            "tool": "read_table",
            **{k: parsed[k] for k in ("file_id", "file_name", "table_index", "table_name", "page_num", "truncated") if k in parsed},
            "original_chars": len(raw_content),
            "hint": "表格原文已折叠，如需复核单元格可按 file_id 与 table_index 重新调用 read_table。",
        }
    elif tool_name == "search_page" and isinstance(parsed, dict):
        pages_rows = parsed.get("pages") if isinstance(parsed.get("pages"), list) else []
        files_summary, preview = _summarize_file_hits(pages_rows)
        envelope = {
            "masked": True,
            "tool": "search_page",
            **({"page_range": args["page_range"]} if "page_range" in args else {}),
            "files": files_summary,
            "original_chars": len(raw_content),
            **({"preview": preview} if preview else {}),
            "hint": "逐页正文已折叠，如需复核可按 file_id 与 page_range 重新调用 search_page。",
        }
    elif tool_name in {"list_sections", "list_tables"} and isinstance(parsed, list):
        files_summary, _ = _summarize_file_hits(parsed)
        envelope = {
            "masked": True,
            "tool": tool_name,
            "total_items": len(parsed),
            "files": files_summary,
            "original_chars": len(raw_content),
            "hint": f"完整目录列表已折叠，如需重新查阅索引可再次调用 {tool_name}。",
        }
    elif tool_name in {"search_context", "search_rule", "search_chunk_db", "search_bm25", "search_vector_db"}:
        rows: list[Any] = []
        if isinstance(parsed, list):
            rows = parsed
        elif isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
            rows = parsed["results"]
        files_summary, preview = _summarize_file_hits(rows)
        envelope = {
            "masked": True,
            "tool": tool_name,
            **{k: args[k] for k in ("keywords", "query_text") if k in args},
            "total_hits": len(rows),
            "files": files_summary,
            "original_chars": len(raw_content),
            **({"preview": preview} if preview else {}),
            "hint": f"检索正文已折叠，如需复核可按相同参数重调 {tool_name} 或按页码/索引精读。",
        }
        if isinstance(parsed, dict) and parsed.get("errors"):
            envelope["errors"] = parsed["errors"]
    elif tool_name == "web_search" and isinstance(parsed, dict):
        results = parsed.get("results") if isinstance(parsed.get("results"), list) else []
        compact_results = []
        for item in results[:8]:
            if not isinstance(item, dict):
                continue
            entry = {
                k: item[k]
                for k in ("title", "url", "siteName", "datePublished")
                if item.get(k)
            }
            snippet = item.get("summary") or item.get("snippet") or ""
            if isinstance(snippet, str) and snippet.strip():
                entry["snippet"] = " ".join(snippet.split())[:80]
            if entry:
                compact_results.append(entry)
        envelope = {
            "masked": True,
            "tool": "web_search",
            **({"query": args["query"]} if "query" in args else {}),
            "results": compact_results,
            "original_chars": len(raw_content),
            "hint": "网页搜索详细正文已折叠，保留标题与来源 URL。",
        }
    else:
        envelope = {
            "masked": True,
            "tool": tool_name or "tool",
            "original_chars": len(raw_content),
            "preview": " ".join(raw_content.split())[:120],
            "hint": "旧工具输出已折叠，如需完整内容可按原参数重新调用。",
        }

    masked_text = _compact_json(envelope)
    masked_tokens = count_tokens(masked_text, encoding_name)
    if masked_tokens >= int(raw_tokens * 0.75):
        return None
    return masked_text


def _tool_call_lookup(messages: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    lookup: dict[str, tuple[str, str]] = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            call_id = call.get("id")
            function = call.get("function") or {}
            if call_id:
                lookup[str(call_id)] = (
                    str(function.get("name") or ""),
                    str(function.get("arguments") or "{}"),
                )
    return lookup


def _apply_calibration(
    msg_tokens: int,
    *,
    overhead_tokens: int = 0,
    tool_schema_tokens: int = 0,
    reserved_output_tokens: int = 0,
    calibration_ratio: float = 1.0,
) -> int:
    safe_msg_tokens = max(1, msg_tokens)
    if tool_schema_tokens > 0 or reserved_output_tokens > 0:
        prompt_tokens = max(1, round((safe_msg_tokens + tool_schema_tokens) * calibration_ratio))
        return prompt_tokens + reserved_output_tokens
    prompt_tokens = max(1, round(safe_msg_tokens * calibration_ratio))
    return prompt_tokens + overhead_tokens


def _calibrated_total_tokens(
    messages: list[dict[str, Any]],
    *,
    overhead_tokens: int = 0,
    tool_schema_tokens: int = 0,
    reserved_output_tokens: int = 0,
    calibration_ratio: float = 1.0,
    encoding_name: str | None = None,
) -> int:
    msg_tokens = estimate_tokens(messages, encoding_name)
    return _apply_calibration(
        msg_tokens,
        overhead_tokens=overhead_tokens,
        tool_schema_tokens=tool_schema_tokens,
        reserved_output_tokens=reserved_output_tokens,
        calibration_ratio=calibration_ratio,
    )


def _plan_observation_masks(
    messages: list[dict[str, Any]],
    *,
    keep_recent_groups: int,
    trigger_tokens: int,
    target_tokens: int,
    overhead_tokens: int = 0,
    tool_schema_tokens: int = 0,
    reserved_output_tokens: int = 0,
    start_index: int = 0,
    calibration_ratio: float = 1.0,
    encoding_name: str | None = None,
    force: bool = False,
) -> tuple[int, dict[int, dict[str, Any]]]:
    """线性复杂度计算 L2 观察遮蔽替换表（纯读不改写输入列表，便于线程化安全执行）。"""
    per_msg_tokens = [estimate_single_message_tokens(msg, encoding_name) for msg in messages]
    total_msg_tokens = sum(per_msg_tokens)
    current_tokens = _apply_calibration(
        total_msg_tokens,
        overhead_tokens=overhead_tokens,
        tool_schema_tokens=tool_schema_tokens,
        reserved_output_tokens=reserved_output_tokens,
        calibration_ratio=calibration_ratio,
    )
    if not force and current_tokens <= trigger_tokens:
        return 0, {}

    groups = _tool_groups(messages)
    eligible_count = max(0, len(groups) - max(1, keep_recent_groups))
    if eligible_count <= 0:
        return 0, {}

    last_assistant_idx = _last_assistant_index(messages)
    call_lookup = _tool_call_lookup(messages)
    replacements: dict[int, dict[str, Any]] = {}
    masked_count = 0
    for start, end in groups[:eligible_count]:
        if start < start_index:
            continue
        if end > last_assistant_idx:
            continue
        group_changed = False
        for idx in range(start + 1, end):
            msg = messages[idx]
            if msg.get("role") != "tool":
                continue
            if msg.get("_agent_masked") or msg.get("_agent_skill_inline"):
                continue
            raw_content = msg.get("content")
            if not isinstance(raw_content, str):
                continue
            tool_name, raw_args = call_lookup.get(str(msg.get("tool_call_id") or ""), ("", "{}"))
            masked_text = _build_masked_tool_content(tool_name, raw_args, raw_content, encoding_name)
            if masked_text is None:
                continue
            updated = dict(msg)
            updated["_agent_raw_content"] = raw_content
            updated["_agent_masked"] = True
            updated["content"] = masked_text
            old_tok = per_msg_tokens[idx]
            new_tok = estimate_single_message_tokens(updated, encoding_name)
            total_msg_tokens += new_tok - old_tok
            per_msg_tokens[idx] = new_tok
            replacements[idx] = updated
            masked_count += 1
            group_changed = True
        if group_changed:
            current_tokens = _apply_calibration(
                total_msg_tokens,
                overhead_tokens=overhead_tokens,
                tool_schema_tokens=tool_schema_tokens,
                reserved_output_tokens=reserved_output_tokens,
                calibration_ratio=calibration_ratio,
            )
            if current_tokens <= target_tokens:
                break
    return masked_count, replacements


def mask_old_observations(
    messages: list[dict[str, Any]],
    *,
    keep_recent_groups: int,
    trigger_tokens: int,
    target_tokens: int,
    overhead_tokens: int = 0,
    tool_schema_tokens: int = 0,
    reserved_output_tokens: int = 0,
    start_index: int = 0,
    calibration_ratio: float = 1.0,
    encoding_name: str | None = None,
    force: bool = False,
) -> int:
    """L2 零成本确定性观察遮蔽：滞回分批折叠较早的已消费工具结果，保留可回查坐标信封。

    - 未达到 `trigger_tokens` 时不改写历史，最大限度保持前缀 KV Cache 命中率；
    - 达到后批量遮蔽至 `target_tokens`（或无可遮蔽项），进入下一段纯 Append-Only 缓存窗口；
    - 绝不遮蔽尚未被模型消费的工具组（其后必须已有 `assistant` 消息）；
    - 原文暂存在 `_agent_raw_content`，供后续 L3 台账摘要提炼无损事实。
    """
    masked_count, replacements = _plan_observation_masks(
        messages,
        keep_recent_groups=keep_recent_groups,
        trigger_tokens=trigger_tokens,
        target_tokens=target_tokens,
        overhead_tokens=overhead_tokens,
        tool_schema_tokens=tool_schema_tokens,
        reserved_output_tokens=reserved_output_tokens,
        start_index=start_index,
        calibration_ratio=calibration_ratio,
        encoding_name=encoding_name,
        force=force,
    )
    for idx, updated in replacements.items():
        messages[idx] = updated
    return masked_count


def mask_completed_turns(
    messages: list[dict[str, Any]],
    *,
    target_tokens: int,
    overhead_tokens: int = 0,
    encoding_name: str | None = None,
) -> int:
    """跨用户追问时自动折叠已完成旧回合的中间工具正文，保留旧问题、工具骨架与最终回答。"""
    if estimate_tokens(messages, encoding_name) + overhead_tokens <= target_tokens:
        return 0
    questions = [idx for idx, msg in enumerate(messages) if _is_question(msg)]
    if len(questions) < 2:
        return 0
    latest_question_idx = questions[-1]
    last_final_answer_idx = -1
    for idx in range(latest_question_idx - 1, -1, -1):
        msg = messages[idx]
        if msg.get("role") == "assistant" and not msg.get("tool_calls"):
            last_final_answer_idx = idx
            break
    if last_final_answer_idx <= 0:
        return 0

    call_lookup = _tool_call_lookup(messages)
    masked_count = 0
    for start, end in _tool_groups(messages):
        if end > last_final_answer_idx:
            continue
        for idx in range(start + 1, end):
            msg = messages[idx]
            if msg.get("role") != "tool" or msg.get("_agent_masked") or msg.get("_agent_skill_inline"):
                continue
            raw_content = msg.get("content")
            if not isinstance(raw_content, str):
                continue
            tool_name, raw_args = call_lookup.get(str(msg.get("tool_call_id") or ""), ("", "{}"))
            masked_text = _build_masked_tool_content(tool_name, raw_args, raw_content, encoding_name)
            if masked_text is None:
                continue
            updated = dict(msg)
            updated["_agent_raw_content"] = raw_content
            updated["_agent_masked"] = True
            updated["content"] = masked_text
            messages[idx] = updated
            masked_count += 1
    return masked_count


def _accepts_incremental_args(summarize: Callable[..., Awaitable[str]]) -> bool:
    try:
        params = [
            param for param in inspect.signature(summarize).parameters.values()
            if param.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
    except (TypeError, ValueError):
        return False
    return len(params) >= 2


async def _safe_summary(
    summarize: Callable[..., Awaitable[str]],
    existing_ledger: str,
    delta_transcript: str,
    target_tokens: int,
    *,
    fallback_transcript: str,
    encoding_name: str | None = None,
) -> str:
    try:
        async with agent_helper_slot("agent_summary"):
            if _accepts_incremental_args(summarize):
                summary = (await summarize(existing_ledger, delta_transcript, target_tokens)).strip()
            else:
                summary = (await summarize(fallback_transcript)).strip()
    except Exception:
        summary = ""
    if summary:
        return summary
    # 摘要服务不可用时仍能继续研究；保留已有台账与较新的证据片段，并明确其为回退摘要。
    if existing_ledger:
        excerpt_budget = max(300, min(900, target_tokens // 2))
        excerpt = truncate_text_to_tokens(delta_transcript, excerpt_budget, side="end", encoding_name=encoding_name)
        return f"{existing_ledger}\n\n[模型摘要不可用，追加较近证据片段]\n{excerpt}"
    excerpt = truncate_text_to_tokens(
        delta_transcript or fallback_transcript,
        max(400, min(1500, target_tokens)),
        side="end",
        encoding_name=encoding_name,
    )
    return "[模型摘要不可用，保留较近的旧证据片段]\n" + excerpt


def _inline_skill_names_in(messages: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for msg in messages:
        name = msg.get("_agent_skill_inline")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


@dataclass(frozen=True)
class CompactionPlan:
    prefix: list[dict[str, Any]]
    retained: list[dict[str, Any]]
    transcript: str
    fingerprint: str
    summary_tokens: int
    existing_ledger: str = ""
    delta_transcript: str = ""
    promoted_skills: tuple[str, ...] = ()
    encoding_name: str | None = None
    resolve_skill_message: Callable[[str], dict[str, str] | None] | None = field(default=None, repr=False, compare=False)

    def apply(self, messages: list[dict[str, Any]], summary: str) -> bool:
        """仅替换创建任务时的前缀，保留后台任务运行期间新增的所有消息。

        布局遵循：稳定前缀（主 System + 已归位 Skill）→ 动态台账 `[xijuan_agent_memory]` → 活跃对话，
        避免改写头部稳定前缀造成 KV Cache 穿透。
        """
        if messages[:len(self.prefix)] != self.prefix:
            return False

        soft_limit = max(self.summary_tokens, int(self.summary_tokens * 1.15))
        body = _truncate_markdown_to_tokens(summary, soft_limit, encoding_name=self.encoding_name)
        memory = {
            "role": "system",
            "content": f"{MEMORY_MARKER}\n{_MEMORY_HEADER}\n{body}",
        }

        retained = _clone_message_list(self.retained)
        # 若前缀中包含本轮内联激活的 Skill，在合并重建时顺带升格为顶部稳定 Skill system 消息。
        if self.promoted_skills and self.resolve_skill_message is not None:
            existing_system_contents = {
                str(msg.get("content") or "")
                for msg in retained
                if msg.get("role") == "system"
            }
            stable_insert_at = 0
            while stable_insert_at < len(retained) and retained[stable_insert_at].get("role") == "system":
                stable_insert_at += 1
            for skill_name in self.promoted_skills:
                skill_msg = self.resolve_skill_message(skill_name)
                if skill_msg and str(skill_msg.get("content") or "") not in existing_system_contents:
                    retained.insert(stable_insert_at, dict(skill_msg))
                    existing_system_contents.add(str(skill_msg.get("content") or ""))
                    stable_insert_at += 1

        # 将 memory 插入所有稳定 system（主提示词 + 稳定 Skill）之后，保护头部 KV Cache。
        insert_at = 0
        while insert_at < len(retained) and retained[insert_at].get("role") == "system":
            insert_at += 1
        retained.insert(insert_at, memory)

        tail = messages[len(self.prefix):]
        result = retained + tail
        if estimate_tokens(result, self.encoding_name) >= estimate_tokens(messages, self.encoding_name):
            return False
        messages[:] = result
        return True


def _compute_ledger_budget(
    *,
    max_tokens: int | None,
    existing_ledger: str,
    removed_new_tokens: int,
    removed_total_tokens: int,
    encoding_name: str | None,
) -> int:
    window_cap = min(6000, max(1500, int(max_tokens * 0.12))) if max_tokens and max_tokens > 0 else 1500
    if existing_ledger:
        existing_tokens = count_tokens(existing_ledger, encoding_name)
        # 锚定增量合并允许台账在 window_cap 内稳健增长，同时确保低于被移除总量。
        growth_cap = existing_tokens + max(200, removed_new_tokens // 2)
        strict_shrink_cap = max(200, removed_total_tokens - 120)
        return max(120, min(window_cap, growth_cap, strict_shrink_cap))
    return max(120, min(window_cap, max(200, removed_total_tokens // 2)))


def _select_force_cutoff(
    messages: list[dict[str, Any]],
    groups: list[tuple[int, int]],
    *,
    latest_question: int,
    max_tokens: int | None,
    target_tokens: int | None,
    overhead_tokens: int,
    tool_schema_tokens: int,
    reserved_output_tokens: int,
    calibration_ratio: float,
    encoding_name: str | None,
) -> int | None:
    """批量计算 `force=True` 的最小切分组数，一次性腾出目标余量，避免多次串行阻塞。

    保护原则：
    1. 绝不切掉包含未消费 PDF 页图的末尾组；
    2. 优先在 `groups[:-1]`（较早组）内批量切分以保住最后一组新鲜证据；
       若切完 `groups[:-1]` 后已满足 `<= max_tokens`，立即停手保留最后一组；
    3. 仅当保住最后一组仍严格超过 `max_tokens`（且最后一组不含未读页图）时，才将最后一组纳入切分。
    """
    if not groups:
        return None

    # 保护尚未被模型消费的末尾 PDF 页图组。
    last_assistant_idx = _last_assistant_index(messages)
    last_start, last_end = groups[-1]
    last_has_unread_image = (
        any(_is_image_message(item) for item in messages[last_start:last_end])
        and last_end > last_assistant_idx
    )
    eligible_groups = groups[:-1] if last_has_unread_image else groups
    if not eligible_groups:
        return None

    if max_tokens is None or max_tokens <= 0:
        return eligible_groups[0][1]

    goal = target_tokens if target_tokens is not None else int(max_tokens * 0.72)
    per_msg_tokens = [estimate_single_message_tokens(msg, encoding_name) for msg in messages]
    total_msg_tokens = sum(per_msg_tokens)
    current_total = _apply_calibration(
        total_msg_tokens,
        overhead_tokens=overhead_tokens,
        tool_schema_tokens=tool_schema_tokens,
        reserved_output_tokens=reserved_output_tokens,
        calibration_ratio=calibration_ratio,
    )
    if current_total <= goal:
        return eligible_groups[0][1]

    # 第一阶段：用单调前缀累加 O(N) 扫描较早组，找到满足 goal 的最小切点。
    older_groups = eligible_groups[:-1] if len(eligible_groups) > 1 else []
    if older_groups:
        ledger_ratio_cap = min(2000, max(120, int(max_tokens * 0.12)))
        removed_tokens = 0
        cursor = 0
        last_projected = current_total
        for group_idx in range(len(older_groups)):
            cutoff = older_groups[group_idx][1]
            for idx in range(cursor, cutoff):
                msg = messages[idx]
                if idx != latest_question and (msg.get("role") != "system" or _is_memory(msg)):
                    removed_tokens += per_msg_tokens[idx]
            cursor = cutoff
            est_ledger = min(ledger_ratio_cap, max(80, removed_tokens // 3))
            last_projected = _apply_calibration(
                total_msg_tokens - removed_tokens,
                overhead_tokens=overhead_tokens,
                tool_schema_tokens=tool_schema_tokens,
                reserved_output_tokens=reserved_output_tokens,
                calibration_ratio=calibration_ratio,
            ) + round(est_ledger * calibration_ratio)
            if last_projected <= goal:
                return cutoff
        # 若切掉全部较早组已能满足硬上限 max_tokens，仍优先保住最后一组新鲜工具结果。
        if last_projected <= max_tokens:
            return older_groups[-1][1]

    # 第二阶段：单靠较早组无法满足硬上限（或只有 1 组且不含未读页图），纳入全部可选组。
    return eligible_groups[-1][1]


def plan_compaction(
    messages: list[dict[str, Any]],
    *,
    recent_tool_rounds: int,
    force: bool = False,
    max_tokens: int | None = None,
    target_tokens: int | None = None,
    overhead_tokens: int = 0,
    tool_schema_tokens: int = 0,
    reserved_output_tokens: int = 0,
    calibration_ratio: float = 1.0,
    encoding_name: str | None = None,
    resolve_skill_message: Callable[[str], dict[str, str] | None] | None = None,
) -> CompactionPlan | None:
    groups = _tool_groups(messages)
    questions = [index for index, message in enumerate(messages) if _is_question(message)]
    latest_question = questions[-1] if questions else -1
    if force and groups:
        cutoff = _select_force_cutoff(
            messages,
            groups,
            latest_question=latest_question,
            max_tokens=max_tokens,
            target_tokens=target_tokens,
            overhead_tokens=overhead_tokens,
            tool_schema_tokens=tool_schema_tokens,
            reserved_output_tokens=reserved_output_tokens,
            calibration_ratio=calibration_ratio,
            encoding_name=encoding_name,
        )
        if cutoff is None:
            return None
    elif groups:
        cutoff = groups[max(0, len(groups) - max(1, recent_tool_rounds))][0]
    else:
        cutoff = max(0, latest_question)

    prefix = messages[:cutoff]
    retained_indices: list[int] = []
    removed_indices: list[int] = []
    memory_flags: list[bool] = []
    for index, message in enumerate(prefix):
        is_mem = _is_memory(message)
        memory_flags.append(is_mem)
        if index == latest_question or (message.get("role") == "system" and not is_mem):
            retained_indices.append(index)
        else:
            removed_indices.append(index)
    # 只有记忆或当前问题时不能继续摘要自己，否则会每轮重复整理。
    if not any(not memory_flags[index] for index in removed_indices):
        return None

    retained = [prefix[index] for index in retained_indices]
    existing_memories = [
        _extract_memory_body(prefix[index])
        for index in range(len(prefix))
        if memory_flags[index]
    ]
    existing_ledger = "\n\n".join(part for part in existing_memories if part).strip()

    # 单次格式化全部前缀消息行，并按索引子集复用序列化文本与 token 计数
    summary_lines = [_format_summary_line(msg) for msg in prefix]
    delta_indices = tuple(
        index for index, msg in enumerate(prefix) if msg.get("role") != "system"
    )
    full_indices = tuple(
        index
        for index, msg in enumerate(prefix)
        if msg.get("role") != "system" or memory_flags[index]
    )
    removed_new_indices = tuple(
        index for index in removed_indices if not memory_flags[index]
    )
    removed_total_indices = tuple(removed_indices)

    transcript_cache: dict[tuple[int, ...], tuple[str, int]] = {}

    def _build_transcript(indices: tuple[int, ...], *, need_tokens: bool) -> tuple[str, int]:
        cached = transcript_cache.get(indices)
        if cached is not None:
            text_val, tok_val = cached
            if not need_tokens or tok_val >= 0:
                return text_val, tok_val
            tok_val = count_tokens(text_val, encoding_name)
            transcript_cache[indices] = (text_val, tok_val)
            return text_val, tok_val
        text_val = _finalize_summary_text(
            [summary_lines[index] for index in indices],
            encoding_name=encoding_name,
        )
        tok_val = count_tokens(text_val, encoding_name) if need_tokens else -1
        transcript_cache[indices] = (text_val, tok_val)
        return text_val, tok_val

    delta_transcript, _ = _build_transcript(delta_indices, need_tokens=False)
    full_transcript, _ = _build_transcript(full_indices, need_tokens=False)
    _, removed_new_tokens = _build_transcript(removed_new_indices, need_tokens=True)
    _, removed_total_tokens = _build_transcript(removed_total_indices, need_tokens=True)

    summary_tokens = _compute_ledger_budget(
        max_tokens=max_tokens,
        existing_ledger=existing_ledger,
        removed_new_tokens=removed_new_tokens,
        removed_total_tokens=removed_total_tokens,
        encoding_name=encoding_name,
    )
    promoted_skills = tuple(_inline_skill_names_in(prefix))
    fingerprint = hashlib.sha256(
        json.dumps(
            [_fingerprint_message(m) for m in prefix],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return CompactionPlan(
        prefix=_clone_message_list(prefix),
        retained=_clone_message_list(retained),
        transcript=full_transcript,
        fingerprint=fingerprint,
        summary_tokens=summary_tokens,
        existing_ledger=existing_ledger,
        delta_transcript=delta_transcript,
        promoted_skills=promoted_skills,
        encoding_name=encoding_name,
        resolve_skill_message=resolve_skill_message,
    )


class ContextWindow:
    """分级上下文管理器：L1 视觉即时卸载 -> L2 滞回观察遮蔽 -> L3 异步锚定增量证据台账。"""

    def __init__(
        self,
        *,
        threshold_tokens: int,
        max_tokens: int,
        recent_tool_rounds: int,
        summarize: Callable[..., Awaitable[str]],
        encoding_name: str | None = None,
        mask_threshold_tokens: int | None = None,
        mask_target_tokens: int | None = None,
        mask_recent_tool_rounds: int | None = None,
        enable_image_offload: bool = True,
        enable_observation_masking: bool = True,
        resolve_skill_message: Callable[[str], dict[str, str] | None] | None = None,
    ) -> None:
        self.threshold_tokens = threshold_tokens
        self.max_tokens = max_tokens
        self.recent_tool_rounds = recent_tool_rounds
        self.summarize = summarize
        self.encoding_name = encoding_name
        self.enable_image_offload = enable_image_offload
        self.enable_observation_masking = enable_observation_masking
        self.resolve_skill_message = resolve_skill_message

        # L2 观察遮蔽滞回水位：高水位触发、一次批量压回低水位，减少前缀改写频次以保护 KV Cache。
        default_mask_trigger = min(int(max_tokens * 0.65), max(1, int(threshold_tokens * 0.85)))
        self.mask_threshold_tokens = (
            mask_threshold_tokens if mask_threshold_tokens is not None else default_mask_trigger
        )
        default_mask_target = min(int(max_tokens * 0.45), max(1, int(self.mask_threshold_tokens * 0.72)))
        self.mask_target_tokens = (
            mask_target_tokens if mask_target_tokens is not None else default_mask_target
        )
        self.mask_recent_tool_rounds = (
            mask_recent_tool_rounds if mask_recent_tool_rounds is not None else max(1, recent_tool_rounds)
        )

        self.calibration_ratio: float = 1.0
        self._calibrated: bool = False
        self.task: asyncio.Task[str] | None = None
        self.plan: CompactionPlan | None = None
        self.attempted: set[str] = set()
        self.sequence = 0
        self.mutation_version = 0

    def record_actual_usage(
        self,
        estimated_prompt_tokens: int,
        actual_prompt_tokens: int | None,
    ) -> float:
        """根据远端模型返回的真实 prompt_tokens 动态校准本地估算误差。"""
        if (
            estimated_prompt_tokens < 200
            or not isinstance(actual_prompt_tokens, int)
            or isinstance(actual_prompt_tokens, bool)
            or actual_prompt_tokens <= 0
        ):
            return self.calibration_ratio
        observed = actual_prompt_tokens / estimated_prompt_tokens
        clamped = max(0.75, min(1.50, observed))
        if not self._calibrated:
            self.calibration_ratio = clamped
            self._calibrated = True
        else:
            self.calibration_ratio = 0.65 * self.calibration_ratio + 0.35 * clamped
        return self.calibration_ratio

    def estimate_request_tokens(
        self,
        messages: list[dict[str, Any]],
        *,
        overhead_tokens: int = 0,
        tool_schema_tokens: int = 0,
        reserved_output_tokens: int = 0,
    ) -> int:
        return _calibrated_total_tokens(
            messages,
            overhead_tokens=overhead_tokens,
            tool_schema_tokens=tool_schema_tokens,
            reserved_output_tokens=reserved_output_tokens,
            calibration_ratio=self.calibration_ratio,
            encoding_name=self.encoding_name,
        )

    def _apply_ready(self, messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        if self.task is None or not self.task.done():
            return None
        summary = self.task.result()
        changed = self.plan.apply(messages, summary) if self.plan else False
        if changed:
            self.mutation_version += 1
        self.task = None
        self.plan = None
        return {
            "type": "context_compact",
            "state": "completed" if changed else "skipped",
            "task_id": self.sequence,
            "estimated_tokens": estimate_tokens(messages, self.encoding_name),
        }

    async def prepare(
        self,
        messages: list[dict[str, Any]],
        *,
        overhead_tokens: int = 0,
        tool_schema_tokens: int = 0,
        reserved_output_tokens: int = 0,
    ) -> AsyncIterator[dict[str, Any]]:
        """分级压缩调度：先做 L1/L2 零成本减负；仍超 L3 阈值才后台异步增量汇总，超硬上限才等待。"""
        while True:
            completed = self._apply_ready(messages)
            if completed:
                yield completed

            # 在途 L3 任务锁定了 messages[:prefix_len]，L1/L2 与推理链清理仅操作其后区间，避免误伤快照匹配。
            locked_prefix_len = len(self.plan.prefix) if (self.task is not None and self.plan is not None) else 0

            if strip_stale_reasoning(messages, start_index=locked_prefix_len) > 0:
                self.mutation_version += 1

            if self.enable_image_offload:
                if offload_consumed_images(messages, start_index=locked_prefix_len) > 0:
                    self.mutation_version += 1

            tokens = await asyncio.to_thread(
                self.estimate_request_tokens,
                list(messages),
                overhead_tokens=overhead_tokens,
                tool_schema_tokens=tool_schema_tokens,
                reserved_output_tokens=reserved_output_tokens,
            )
            over_budget = tokens > self.max_tokens

            if self.enable_observation_masking:
                keep_groups = 1 if over_budget else self.mask_recent_tool_rounds
                masked, replacements = await asyncio.to_thread(
                    _plan_observation_masks,
                    list(messages),
                    keep_recent_groups=keep_groups,
                    trigger_tokens=self.mask_threshold_tokens,
                    target_tokens=self.mask_target_tokens,
                    overhead_tokens=overhead_tokens,
                    tool_schema_tokens=tool_schema_tokens,
                    reserved_output_tokens=reserved_output_tokens,
                    start_index=locked_prefix_len,
                    calibration_ratio=self.calibration_ratio,
                    encoding_name=self.encoding_name,
                    force=over_budget,
                )
                if masked > 0:
                    for idx, updated in replacements.items():
                        messages[idx] = updated
                    self.mutation_version += 1
                    tokens = await asyncio.to_thread(
                        self.estimate_request_tokens,
                        list(messages),
                        overhead_tokens=overhead_tokens,
                        tool_schema_tokens=tool_schema_tokens,
                        reserved_output_tokens=reserved_output_tokens,
                    )
                    over_budget = tokens > self.max_tokens

            if self.task is not None:
                if not over_budget:
                    return
                yield {"type": "context_compact", "state": "waiting", "task_id": self.sequence}
                await self.task
                continue
            if tokens <= self.threshold_tokens and not over_budget:
                return
            plan = await asyncio.to_thread(
                plan_compaction,
                list(messages),
                recent_tool_rounds=self.recent_tool_rounds,
                max_tokens=self.max_tokens,
                overhead_tokens=overhead_tokens,
                tool_schema_tokens=tool_schema_tokens,
                reserved_output_tokens=reserved_output_tokens,
                calibration_ratio=self.calibration_ratio,
                encoding_name=self.encoding_name,
                resolve_skill_message=self.resolve_skill_message,
            )
            if over_budget and (plan is None or plan.fingerprint in self.attempted):
                plan = await asyncio.to_thread(
                    plan_compaction,
                    list(messages),
                    recent_tool_rounds=self.recent_tool_rounds,
                    force=True,
                    max_tokens=self.max_tokens,
                    target_tokens=int(self.max_tokens * 0.72),
                    overhead_tokens=overhead_tokens,
                    tool_schema_tokens=tool_schema_tokens,
                    reserved_output_tokens=reserved_output_tokens,
                    calibration_ratio=self.calibration_ratio,
                    encoding_name=self.encoding_name,
                    resolve_skill_message=self.resolve_skill_message,
                )
            if plan is None or plan.fingerprint in self.attempted:
                if over_budget:
                    raise ValueError(
                        "整理后预计请求仍超过 Agent 上下文上限，已停止发送；"
                        "请调高上下文上限，或减少单次工具结果、PDF 页数及输出 Token。"
                    )
                return
            self.attempted.add(plan.fingerprint)
            self.plan = plan
            self.sequence += 1
            self.task = asyncio.create_task(
                _safe_summary(
                    self.summarize,
                    plan.existing_ledger,
                    plan.delta_transcript,
                    plan.summary_tokens,
                    fallback_transcript=plan.transcript,
                    encoding_name=self.encoding_name,
                )
            )
            yield {"type": "context_compact", "state": "started", "task_id": self.sequence}
            if not over_budget:
                return

    async def finish(self, messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        completed = self._apply_ready(messages)
        if self.task is not None:
            await self.close()
            return {"type": "context_compact", "state": "cancelled", "task_id": self.sequence}
        return completed

    @staticmethod
    def _consume_cancelled_task(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        with suppress(BaseException):
            task.exception()

    async def close(self) -> None:
        task = self.task
        if task is None:
            return
        self.task = None
        self.plan = None
        task.cancel()
        current = asyncio.current_task()
        cancelling_before = current.cancelling() if current is not None else 0
        try:
            await task
        except asyncio.CancelledError:
            # 仅吞掉由本方法 cancel() 触发的子任务取消；若当前任务处于取消状态或并非子任务被取消则继续传播
            if (
                current is not None
                and (current.cancelling() > cancelling_before or current.cancelling() > 0)
            ) or not task.cancelled():
                if not task.done():
                    task.add_done_callback(self._consume_cancelled_task)
                raise
        except BaseException:
            if not task.done():
                task.add_done_callback(self._consume_cancelled_task)
            raise


async def compact_messages(
    messages: list[dict[str, Any]],
    *,
    threshold_tokens: int,
    max_tokens: int,
    recent_tool_rounds: int,
    summarize: Callable[..., Awaitable[str]],
    encoding_name: str | None = None,
) -> tuple[list[dict[str, Any]], bool, int]:
    """压缩旧工具结果并返回 `(messages, changed, estimated_tokens)`。

    最近若干个工具调用组完整保留；更早的消息通过分级压缩（观察遮蔽 + 结构化证据台账）
    整理为 system memory 消息。
    """
    result = copy.deepcopy(messages)
    window = ContextWindow(
        threshold_tokens=threshold_tokens,
        max_tokens=max_tokens,
        recent_tool_rounds=recent_tool_rounds,
        summarize=summarize,
        encoding_name=encoding_name,
    )
    try:
        async for _event in window.prepare(result):
            pass
        if window.task is not None:
            await window.task
            window._apply_ready(result)
        return result, result != messages, estimate_tokens(result, encoding_name)
    finally:
        await window.close()


def sanitize_history(history: Any, *, max_messages: int = 240) -> list[dict[str, Any]]:
    """校验持久化模型消息，避免把任意 role 或超大结构直接转发。"""
    if not isinstance(history, list):
        return []
    result: list[dict[str, Any]] = []
    for raw in history:
        if not isinstance(raw, dict):
            continue
        role = raw.get("role")
        if role not in {"user", "assistant", "tool", "system"}:
            continue
        item: dict[str, Any] = {"role": role}
        # 工具结果须覆盖设置允许的最大值，避免下次提问又被旧的 60000 字符限制静默截断。
        content_limit = 200000 if role == "tool" else 60000
        if role == "assistant" and raw.get("tool_calls"):
            calls = raw.get("tool_calls")
            if isinstance(calls, list):
                item["tool_calls"] = calls[:20]
            item["content"] = raw.get("content") if isinstance(raw.get("content"), str) else None
        else:
            content = raw.get("content")
            if isinstance(content, str):
                item["content"] = content[:content_limit]
            elif isinstance(content, list):
                text = _content_text(content)
                item["content"] = text[:content_limit]
            else:
                item["content"] = str(content or "")[:content_limit]
        if role == "tool" and raw.get("tool_call_id"):
            item["tool_call_id"] = str(raw["tool_call_id"])[:160]
        result.append(item)
    while len(result) > max_messages:
        users = [index for index, item in enumerate(result) if item.get("role") == "user"]
        if len(users) < 2:
            break
        result = [item for item in result if item.get("role") == "system"] + result[users[1]:]
    return result
