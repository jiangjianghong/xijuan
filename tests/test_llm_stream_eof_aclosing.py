"""Bug 33 回归测试：LLM 流式 EOF 防重放、observed 禁重试、总超时与全调用方 aclosing 防令牌泄漏。"""

from __future__ import annotations

import ast
import asyncio
import json
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from service import analysis_service, extraction_service
from utils import llm_client
from utils.concurrency import get_limiter
from utils.config import AppConfig
from utils.token_usage import token_usage_scope


def _make_config(retry_count: int = 3) -> AppConfig:
    return AppConfig.model_validate(
        {
            "extraction": {
                "base_url": "http://model.test/v1",
                "model": "debug-model",
                "api_key": "test-key",
                "timeout": 30,
                "retry_count": retry_count,
            },
            "analysis": {
                "base_url": "http://model.test/v1",
                "model": "analysis-model",
                "api_key": "test-key",
                "judge_timeout": 30,
                "retry_count": retry_count,
            },
        }
    )


def _sse_bytes(chunks: list[dict], *, with_done: bool = False) -> bytes:
    body = "".join(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks)
    if with_done:
        body += "data: [DONE]\n\n"
    return body.encode("utf-8")


# ── E10：正常 EOF 防重放 ──────────────────────────────────────────


async def test_eof_without_done_does_not_replay(monkeypatch):
    """返回 1 个 content chunk 后直接 EOF（无 [DONE]），仅请求 1 次不重放。"""
    config = _make_config(retry_count=3)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    requests = 0

    def handler(_request):
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_bytes(
                [{"choices": [{"delta": {"content": "A"}}]}],
                with_done=False,
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    try:
        async with token_usage_scope("request") as usage:
            async with aclosing(llm_client.chat_completion_stream_events("prompt")) as stream:
                events = [event async for event in stream]
    finally:
        await client.aclose()

    assert requests == 1
    assert events == [{"type": "content", "content": "A"}]
    assert usage.snapshot()["estimated_calls"] == 1


async def test_empty_200_eof_returns_empty_without_replay(monkeypatch):
    """上游返回 200 空 body（零 chunk、无 [DONE]），直接 return 空结果不重放。"""
    config = _make_config(retry_count=3)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    requests = 0

    def handler(_request):
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"",
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    try:
        async with token_usage_scope("request") as usage:
            async with aclosing(llm_client.chat_completion_stream_events("prompt")) as stream:
                events = [event async for event in stream]
    finally:
        await client.aclose()

    assert requests == 1
    assert events == []
    assert usage.snapshot()["estimated_calls"] == 0
    assert usage.snapshot()["actual"]["total_tokens"] == 0


async def test_usage_only_eof_without_done_records_usage_once(monkeypatch):
    """仅返回 usage chunk 后直接 EOF，仅请求 1 次且记录真实 usage。"""
    config = _make_config(retry_count=3)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    requests = 0

    def handler(_request):
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_bytes(
                [{"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}],
                with_done=False,
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    try:
        async with token_usage_scope("request") as usage:
            async with aclosing(llm_client.chat_completion_stream_events("prompt")) as stream:
                events = [event async for event in stream]
    finally:
        await client.aclose()

    assert requests == 1
    assert events == []
    assert usage.snapshot()["actual"]["total_tokens"] == 7


# ── observed 防重试 ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "first_chunk",
    [
        {"choices": [{"delta": {"content": "partial"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1"}]}}]},
    ],
)
async def test_observed_stream_never_retries_on_request_error(monkeypatch, first_chunk):
    """已收到 content 或 tool_calls 有效 chunk 后抛 RequestError，禁止重试。"""
    config = _make_config(retry_count=3)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    requests = 0

    class _BreakAfterFirstChunk(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_bytes([first_chunk], with_done=False)
            raise httpx.ReadError("connection reset mid-stream")

        async def aclose(self):
            pass

    def handler(_request):
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_BreakAfterFirstChunk(),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    try:
        with pytest.raises(httpx.ReadError):
            async with aclosing(llm_client.chat_completion_stream_events("prompt")) as stream:
                async for _ in stream:
                    pass
    finally:
        await client.aclose()

    assert requests == 1


async def test_unobserved_503_still_retries_and_succeeds(monkeypatch):
    """未产出任何有效 chunk 时遭遇 503，仍按重试策略恢复成功。"""
    config = _make_config(retry_count=2)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    monkeypatch.setattr(llm_client, "compute_retry_delay", lambda *_args, **_kwargs: 0.0)
    requests = 0

    def handler(_request):
        nonlocal requests
        requests += 1
        if requests == 1:
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_bytes(
                [{"choices": [{"delta": {"content": "ok"}}]}],
                with_done=True,
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    try:
        async with aclosing(llm_client.chat_completion_stream_events("prompt")) as stream:
            events = [event async for event in stream]
    finally:
        await client.aclose()

    assert requests == 2
    assert events == [{"type": "content", "content": "ok"}]


# ── N09：令牌释放与流关闭 ─────────────────────────────────────────


class _SlowInfiniteSSEStream(httpx.AsyncByteStream):
    def __init__(self, delay: float = 0.01):
        self.delay = delay
        self.closed = False

    async def __aiter__(self):
        idx = 0
        while True:
            yield _sse_bytes([{"choices": [{"delta": {"content": f"t{idx}"}}]}], with_done=False)
            idx += 1
            await asyncio.sleep(self.delay)

    async def aclose(self):
        self.closed = True


async def test_chat_completion_stream_break_closes_http_and_releases_limiter(monkeypatch):
    """chat_completion_stream 中途 break 后立即关闭底层 HTTP 流并归还 global_llm 令牌。"""
    config = _make_config(retry_count=1)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    body_stream = _SlowInfiniteSSEStream(delay=0.01)

    def handler(_request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=body_stream,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    limiter = get_limiter("global_llm", config.concurrency.global_llm)
    before = limiter._active

    try:
        async with aclosing(llm_client.chat_completion_stream("prompt")) as stream:
            async for delta in stream:
                assert delta == "t0"
                break
        assert body_stream.closed is True
        assert limiter._active == before
    finally:
        await client.aclose()


async def test_chat_completion_stream_cancel_closes_http_and_releases_limiter(monkeypatch):
    """消费任务被取消时，aclosing 立即关闭底层 HTTP 流并归还 global_llm 令牌。"""
    config = _make_config(retry_count=1)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    body_stream = _SlowInfiniteSSEStream(delay=10.0)
    entered = asyncio.Event()

    def handler(_request):
        entered.set()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=body_stream,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    limiter = get_limiter("global_llm", config.concurrency.global_llm)
    before = limiter._active

    async def consumer():
        async with aclosing(llm_client.chat_completion_stream("prompt")) as stream:
            async for _ in stream:
                pass

    try:
        task = asyncio.create_task(consumer())
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert body_stream.closed is True
        assert limiter._active == before
    finally:
        await client.aclose()


# ── 总墙钟超时（默认 None） ───────────────────────────────────────


async def test_total_stream_timeout_aborts_drip_stream_and_releases_limiter(monkeypatch):
    """显式传入 total_stream_timeout 时，持续滴流超时抛 TimeoutError 并释放槽位。"""
    config = _make_config(retry_count=1)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)
    body_stream = _SlowInfiniteSSEStream(delay=0.01)

    def handler(_request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=body_stream,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    limiter = get_limiter("global_llm", config.concurrency.global_llm)
    before = limiter._active

    try:
        with pytest.raises(TimeoutError):
            async with aclosing(
                llm_client.chat_completion_stream_events(
                    "prompt", total_stream_timeout=0.05
                )
            ) as stream:
                async for _ in stream:
                    pass
        assert body_stream.closed is True
        assert limiter._active == before
    finally:
        await client.aclose()


async def test_default_total_stream_timeout_is_none(monkeypatch):
    """默认不传 total_stream_timeout 时不设固定总超时，较慢流可完整完成。"""
    config = _make_config(retry_count=1)
    monkeypatch.setattr(llm_client, "get_config", lambda: config)

    class _SlowFiniteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for idx in range(3):
                yield _sse_bytes([{"choices": [{"delta": {"content": str(idx)}}]}])
                await asyncio.sleep(0.03)
            yield b"data: [DONE]\n\n"

        async def aclose(self):
            pass

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SlowFiniteStream(),
            )
        )
    )
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)
    try:
        async with aclosing(llm_client.chat_completion_stream_events("prompt")) as stream:
            events = [event async for event in stream]
    finally:
        await client.aclose()

    assert [e["content"] for e in events] == ["0", "1", "2"]


# ── AST 静态契约：全仓业务调用方均包裹 aclosing ────────────────────


def test_all_business_stream_event_callers_use_aclosing():
    """扫描业务代码，确保所有 chat_completion_stream_events 调用均被 aclosing 包裹。"""
    repo_root = Path(__file__).resolve().parent.parent
    scan_dirs = ("utils", "service", "blue_print", "xijuan_agent")
    violations: list[str] = []
    call_count = 0

    for rel_dir in scan_dirs:
        base = repo_root / rel_dir
        if not base.exists():
            continue
        for py_file in sorted(base.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            parent_map: dict[ast.AST, ast.AST] = {}
            for node in ast.walk(tree):
                for child in ast.iter_child_nodes(node):
                    parent_map[child] = node
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "chat_completion_stream_events"
                ):
                    call_count += 1
                    parent = parent_map.get(node)
                    is_wrapped = (
                        isinstance(parent, ast.Call)
                        and isinstance(parent.func, ast.Name)
                        and parent.func.id == "aclosing"
                    )
                    if not is_wrapped:
                        violations.append(f"{py_file.relative_to(repo_root)}:{node.lineno}")

    assert call_count == 6
    assert violations == [], f"发现未包裹 aclosing() 的调用点: {violations}"


# ── 全部业务调用方提前 break 立即关闭底层生成器 ────────────────────


def _make_tracked_stream(state: dict):
    async def _fake_stream(*_args, **_kwargs):
        state["entered"] = True
        try:
            yield {"type": "content", "content": "chunk-1"}
            yield {"type": "content", "content": "chunk-2"}
        finally:
            state["closed"] = True

    return _fake_stream


@pytest.mark.parametrize("rule_type", ["judge", "custom"])
async def test_analysis_debug_stream_early_break_closes_stream(monkeypatch, rule_type):
    config = _make_config(retry_count=1)
    monkeypatch.setattr(analysis_service, "get_config", lambda: config)
    state = {"entered": False, "closed": False}
    monkeypatch.setattr(
        analysis_service, "chat_completion_stream_events", _make_tracked_stream(state)
    )

    class _FakeResult:
        def scalars(self):
            return SimpleNamespace(
                all=lambda: [SimpleNamespace(field_id="f1", extracted_value="示例值")]
            )

    class _FakeSession:
        async def execute(self, *_args, **_kwargs):
            return _FakeResult()

        async def rollback(self):
            pass

    gen = analysis_service.test_rule_analysis_stream(
        file_id="file-1",
        rule_type=rule_type,
        expression="检查 <field_result>f1</field_result>",
        depend_fields=["f1"],
        system_prompt="sys",
        session=_FakeSession(),
    )
    async with aclosing(gen) as stream:
        async for event in stream:
            if event["event"] == "llm_delta":
                break

    assert state == {"entered": True, "closed": True}


async def test_hybrid_extract_evidence_early_break_closes_stream(monkeypatch):
    config = _make_config(retry_count=1)
    monkeypatch.setattr(extraction_service, "get_config", lambda: config)
    state = {"entered": False, "closed": False}
    monkeypatch.setattr(
        extraction_service, "chat_completion_stream_events", _make_tracked_stream(state)
    )

    field = SimpleNamespace(
        text_extract_prompt="提取：<search_result>混合检索结果</search_result>",
        table_extract_prompt="",
        text_system_prompt="sys",
        table_system_prompt="",
        use_llm=1,
        extra_params=None,
    )
    gen = extraction_service._hybrid_extract_evidence(
        field, "证据文本", {"_hybrid": {}}, capture_debug=True
    )
    async with aclosing(gen) as stream:
        async for event in stream:
            if event["event"] == "llm_delta":
                break

    assert state == {"entered": True, "closed": True}


async def test_extraction_debug_stream_main_and_match_llm_early_break_closes_stream(monkeypatch):
    config = _make_config(retry_count=1)
    monkeypatch.setattr(extraction_service, "get_config", lambda: config)
    states: list[dict] = []

    def _fake_factory(*_args, **_kwargs):
        st = {"entered": False, "closed": False}
        states.append(st)
        return _make_tracked_stream(st)()

    monkeypatch.setattr(extraction_service, "chat_completion_stream_events", _fake_factory)

    table_row = SimpleNamespace(
        table_index=1,
        table_name="财务报表",
        table_content="<table><tr><td>金额</td><td>100</td></tr></table>",
        page_num="1",
    )

    class _FakeExecResult:
        def __init__(self, rows):
            self._rows = rows

        def scalars(self):
            return SimpleNamespace(all=lambda: self._rows)

    class _FakeSession:
        async def execute(self, *_args, **_kwargs):
            return _FakeExecResult([table_row])

        async def rollback(self):
            pass

    field = SimpleNamespace(
        field_id="f1",
        field_name="金额",
        source_type="table",
        table_match_type="llm",
        table_match_keywords=["财务报表"],
        table_name_pattern="财务报表",
        table_match_max_results=0,
        table_match_prompt="匹配表格：{table_list}\n目标：{query}",
        table_extract_prompt="提取：<search_result>财务报表</search_result>",
        table_system_prompt="sys",
        text_extract_prompt="",
        text_system_prompt="",
        search_config={"ignore_whitespace": False},
        use_llm=1,
        is_advanced=0,
        extra_params=None,
    )

    # 1) 在 match_llm 增量处提前 break
    gen_match = extraction_service.test_field_extraction_stream("file-1", field, _FakeSession())
    async with aclosing(gen_match) as stream:
        async for event in stream:
            if event["event"] == "match_llm" and event["data"].get("step") == "delta":
                break
    assert len(states) == 1
    assert states[0] == {"entered": True, "closed": True}

    # 2) 改用 exact 匹配进入主抽取流，在 llm_delta 处提前 break
    field.table_match_type = "exact"
    gen_main = extraction_service.test_field_extraction_stream("file-1", field, _FakeSession())
    async with aclosing(gen_main) as stream:
        async for event in stream:
            if event["event"] == "llm_delta":
                break
    assert len(states) == 2
    assert states[1] == {"entered": True, "closed": True}
