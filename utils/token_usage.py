"""Model token usage collection with explicit provider and local-estimate totals."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from typing import Any, AsyncIterator, Iterator, Mapping


_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
_SCOPES: ContextVar[tuple["TokenUsageScope", ...]] = ContextVar("token_usage_scopes", default=())


def _counter() -> dict[str, int]:
    return {field: 0 for field in _TOKEN_FIELDS}


def _bucket() -> dict[str, Any]:
    return {
        "actual": _counter(), "estimated": _counter(),
        "actual_calls": 0, "estimated_calls": 0,
        "actual_total_known_calls": 0, "estimated_total_known_calls": 0,
    }


class TokenUsageScope:
    """A nested accumulator; child asyncio tasks inherit its parent scope."""

    def __init__(self, kind: str, metadata: Mapping[str, Any]):
        self.kind = kind
        self.metadata = dict(metadata)
        self._data: dict[str, Any] = {
            **_bucket(),
            "by_category": {},
        }

    def snapshot(self) -> dict[str, Any] | None:
        return deepcopy({"kind": self.kind, **self.metadata, **self._data})

    def _record(self, category: str, values: Mapping[str, int], estimated: bool) -> None:
        source = "estimated" if estimated else "actual"
        call_key = f"{source}_calls"
        self._data[call_key] += 1
        if "total_tokens" in values:
            self._data[f"{source}_total_known_calls"] += 1
        for field, value in values.items():
            self._data[source][field] += value
        category_bucket = self._data["by_category"].setdefault(category, _bucket())
        category_bucket[call_key] += 1
        if "total_tokens" in values:
            category_bucket[f"{source}_total_known_calls"] += 1
        for field, value in values.items():
            category_bucket[source][field] += value


@contextmanager
def bind_token_usage_scope(scope: TokenUsageScope) -> Iterator[TokenUsageScope]:
    """临时绑定既有 TokenUsageScope，适合流式生成器逐 anext() 绑定而不跨 yield 持有。"""
    token = _SCOPES.set((*_SCOPES.get(), scope))
    try:
        yield scope
    finally:
        _SCOPES.reset(token)


@asynccontextmanager
async def token_usage_scope(kind: str, **metadata: Any) -> AsyncIterator[TokenUsageScope]:
    """Collect model requests in this scope and any active parent scopes."""
    scope = TokenUsageScope(kind, metadata)
    token = _SCOPES.set((*_SCOPES.get(), scope))
    try:
        yield scope
    finally:
        _SCOPES.reset(token)


def current_token_usage() -> dict[str, Any] | None:
    """Return the innermost active scope snapshot, if any."""
    scopes = _SCOPES.get()
    return scopes[-1].snapshot() if scopes else None


def has_token_usage_scope() -> bool:
    """Whether this request currently has a usage accumulator."""
    return bool(_SCOPES.get())


def _valid_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return count if count >= 0 else None


def _extract_actual_usage(usage: Mapping[str, Any] | None) -> dict[str, int]:
    """从上游 usage 字典提取规范化实际 token 字段（兼容 input/output_tokens 别名）。"""
    raw = usage if isinstance(usage, Mapping) else {}
    actual: dict[str, int] = {}
    aliases = {
        "prompt_tokens": ("prompt_tokens", "input_tokens"),
        "completion_tokens": ("completion_tokens", "output_tokens"),
        "total_tokens": ("total_tokens",),
    }
    for field, candidates in aliases.items():
        value = next(
            (_valid_count(raw.get(key)) for key in candidates if _valid_count(raw.get(key)) is not None),
            None,
        )
        if value is not None:
            actual[field] = value
    if "total_tokens" not in actual and all(
        key in actual for key in ("prompt_tokens", "completion_tokens")
    ):
        actual["total_tokens"] = actual["prompt_tokens"] + actual["completion_tokens"]
    return actual


def has_complete_usage(usage: Mapping[str, Any] | None) -> bool:
    """判断上游 usage 是否已包含完整真实统计，用于调用点惰性跳过本地 token 估算。"""
    actual = _extract_actual_usage(usage)
    return bool(actual) and all(
        key in actual for key in ("prompt_tokens", "completion_tokens", "total_tokens")
    )


def record_token_usage(
    category: str,
    usage: Mapping[str, Any] | None = None,
    *,
    estimated_prompt_tokens: int | None = None,
    estimated_completion_tokens: int | None = None,
) -> None:
    """Record provider-reported usage, or a separate estimate when usage is absent."""
    scopes = _SCOPES.get()
    if not scopes:
        return

    actual = _extract_actual_usage(usage)

    if actual:
        values = actual
        estimated = False
    else:
        prompt = _valid_count(estimated_prompt_tokens)
        completion = _valid_count(estimated_completion_tokens)
        if prompt is None and completion is None:
            return
        values = {}
        if prompt is not None:
            values["prompt_tokens"] = prompt
        if completion is not None:
            values["completion_tokens"] = completion
        if prompt is not None and completion is not None:
            values["total_tokens"] = prompt + completion
        estimated = True

    category = (category or "other").strip().lower() or "other"
    for scope in scopes:
        scope._record(category, values, estimated)


def estimate_messages_tokens(messages: list[dict[str, Any]], encoding_name: str | None = None) -> int:
    """Estimate serialized chat messages with the project's configured tokenizer."""
    from utils.tokenizer import estimate_message_tokens

    return sum(estimate_message_tokens(message, encoding_name) for message in messages)


def estimate_multimodal_messages_tokens(
    messages: list[dict[str, Any]], encoding_name: str | None = None, *, image_tokens: int = 1536
) -> int:
    """Estimate visible message text and a fixed image allowance without counting base64."""
    sanitized: list[dict[str, Any]] = []
    image_count = 0
    for message in messages:
        item = dict(message)
        content = item.get("content")
        if isinstance(content, list):
            safe_content = []
            for part in content:
                if not isinstance(part, Mapping):
                    safe_content.append(part)
                    continue
                part_type = str(part.get("type") or "").lower()
                if part_type in {"image", "image_url", "input_image"}:
                    image_count += 1
                    safe_content.append({"type": part_type, "image": "[image]"})
                else:
                    safe_content.append(dict(part))
            item["content"] = safe_content
        sanitized.append(item)
    return estimate_messages_tokens(sanitized, encoding_name) + image_count * max(0, int(image_tokens))


def with_token_usage_response(kind: str):
    """Wrap a JSON endpoint and attach its request-scoped usage to dict data."""
    def decorate(handler):
        @wraps(handler)
        async def wrapped(*args, **kwargs):
            async with token_usage_scope(kind) as usage:
                response = await handler(*args, **kwargs)
            data = getattr(response, "data", None)
            if isinstance(data, dict):
                data["token_usage"] = usage.snapshot()
            return response
        return wrapped
    return decorate
