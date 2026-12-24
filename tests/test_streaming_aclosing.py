"""Bug 16 回归测试：流式管线生成器 aclosing 清理、ClosingStreamingResponse 与 ContextVar 修复。"""

from __future__ import annotations

import asyncio
import contextvars
import random
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from service import invocation_log_service, pipeline_service
from service.pipeline_gate import pipeline_slot
from service.stage_status import StaleRunError
from utils.concurrency import clear_limiters, runtime_snapshot
from utils.streaming import ClosingStreamingResponse, bind_context_stream
from utils.token_usage import (
    bind_token_usage_scope,
    current_token_usage,
    record_token_usage,
)


@pytest.fixture(autouse=True)
def _reset_limiters():
    clear_limiters()
    yield
    clear_limiters()


class _FakeSession:
    """最小异步会话桩。"""

    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def execute(self, *args, **kwargs):
        return SimpleNamespace(scalar_one_or_none=lambda: None, rowcount=1)


# ---------------------------------------------------------------------------
# 1. ClosingStreamingResponse ASGI 集成测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_closing_streaming_response_closes_on_http_disconnect():
    """ASGI 2.3 下收到第 2 个 SSE 事件后立刻发 http.disconnect，body_iterator.aclose() 须立即执行 1 次。"""
    cv: contextvars.ContextVar[str] = contextvars.ContextVar("sse_cv", default="none")
    close_calls = 0
    errors: list[BaseException] = []
    sent_events: list[bytes] = []
    disconnect_event = asyncio.Event()
    closed_event = asyncio.Event()

    async def _gen():
        nonlocal close_calls
        try:
            for i in range(10):
                tok = cv.set(f"step-{i}")
                try:
                    yield f"event: msg\ndata: {i}\n\n"
                finally:
                    try:
                        cv.reset(tok)
                    except BaseException as exc:
                        errors.append(exc)
                        raise
                await asyncio.sleep(0.01 if i < 2 else 10)
        finally:
            close_calls += 1
            closed_event.set()

    gen = _gen()
    resp = ClosingStreamingResponse(gen, media_type="text/event-stream")

    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.3", "version": "3.0"},
        "method": "POST",
        "path": "/file/parse",
        "headers": [],
    }

    async def receive():
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            sent_events.append(message["body"])
            if len(sent_events) == 2:
                disconnect_event.set()

    await asyncio.wait_for(resp(scope, receive, send), timeout=2.0)

    assert len(sent_events) >= 2
    assert closed_event.is_set(), "断开后必须立即关闭 body_iterator，不得等待 GC"
    assert close_calls == 1
    assert errors == []


@pytest.mark.asyncio
async def test_closing_streaming_response_closes_on_normal_end():
    """正常流结束时同样调用 1 次 aclose()。"""
    close_count = 0

    class _TrackedAsyncIter:
        def __init__(self):
            self._items = iter(["event: a\ndata: 1\n\n", "event: b\ndata: 2\n\n"])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._items)
            except StopIteration:
                raise StopAsyncIteration

        async def aclose(self):
            nonlocal close_count
            close_count += 1

    resp = ClosingStreamingResponse(_TrackedAsyncIter(), media_type="text/event-stream")
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.3", "version": "3.0"},
        "method": "GET",
        "path": "/test",
        "headers": [],
    }
    bodies: list[bytes] = []

    async def receive():
        await asyncio.sleep(10)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            bodies.append(message["body"])

    await asyncio.wait_for(resp(scope, receive, send), timeout=2.0)
    assert len(bodies) == 2
    assert close_count == 1


@pytest.mark.asyncio
async def test_closing_streaming_response_timeout_and_error_isolation():
    """aclose 超时不挂死；主流程抛异常时 aclose 异常不得覆盖原始异常。"""

    async def _slow_close_gen():
        try:
            yield "event: a\ndata: 1\n\n"
            yield "event: b\ndata: 2\n\n"
        finally:
            await asyncio.sleep(10)

    resp = ClosingStreamingResponse(
        _slow_close_gen(), media_type="text/event-stream", close_timeout=0.05
    )

    async def send_boom(message):
        if message["type"] == "http.response.body" and message.get("body"):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await asyncio.wait_for(resp.stream_response(send_boom), timeout=2.0)

    async def _broken_close_gen():
        try:
            yield "event: a\ndata: 1\n\n"
            yield "event: b\ndata: 2\n\n"
        finally:
            raise ValueError("close-failed")

    resp2 = ClosingStreamingResponse(
        _broken_close_gen(), media_type="text/event-stream", close_timeout=1.0
    )

    async def send_origin(message):
        if message["type"] == "http.response.body" and message.get("body"):
            raise RuntimeError("origin")

    with pytest.raises(RuntimeError, match="origin"):
        await asyncio.wait_for(resp2.stream_response(send_origin), timeout=2.0)


# ---------------------------------------------------------------------------
# 2. bind_context_stream 跨 yield ContextVar 安全测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_context_stream_does_not_leak_or_fail_on_cross_task_aclose():
    """yield 期间 ContextVar 必须已复位；在 yield 处跨 Task 强关零 ValueError。"""
    cv: contextvars.ContextVar[str] = contextvars.ContextVar("bind_cv", default="outside")
    inner_closed = False
    seen_inside: list[str] = []
    seen_outside: list[str] = []

    @contextmanager
    def _ctx():
        tok = cv.set("inside")
        try:
            yield
        finally:
            cv.reset(tok)

    async def _inner():
        nonlocal inner_closed
        try:
            for i in range(5):
                seen_inside.append(cv.get())
                yield i
        finally:
            inner_closed = True

    stream = bind_context_stream(_inner(), _ctx)
    first = await anext(stream)
    seen_outside.append(cv.get())
    assert first == 0
    assert seen_inside == ["inside"]
    assert seen_outside == ["outside"]

    # 模拟 GC 在另一个 Task 中调用 aclose()
    await asyncio.create_task(stream.aclose())
    assert inner_closed is True
    assert cv.get() == "outside"


# ---------------------------------------------------------------------------
# 3. pipeline_slot 跨 yield 强关与槽位不泄漏测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_slot_cross_task_aclose_zero_contextvar_error():
    """pipeline_slot 不跨 yield 持有 limiter_context，跨 Task 强关零 ValueError 且释放槽位。"""

    async def _gen():
        async with pipeline_slot("f-slot", limit=1, file_name="demo.pdf"):
            yield "started"
            yield "next"

    gen = _gen()
    assert await anext(gen) == "started"
    assert runtime_snapshot()["pools"]["global_pipeline"]["active"] == 1

    # 在另一 Task 上下文关闭挂起的生成器
    await asyncio.create_task(gen.aclose())
    assert runtime_snapshot()["pools"]["global_pipeline"]["active"] == 0


# ---------------------------------------------------------------------------
# 4. invocation_log_service BaseException 与 bind_scope=False 测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_track_file_call_handles_generator_exit_and_bind_scope_false(monkeypatch):
    """track_file_call 捕 GeneratorExit 不吞异常；bind_scope=False 配合 bind_context_stream 正常累计用量。"""
    recorded: dict = {}

    async def _fake_safe_update_log(log_id, **values):
        recorded.setdefault("updates", []).append((log_id, values))

    async def _fake_finalize(log_id, file_id, error=None, *, token_usage=None):
        recorded["finalize"] = {
            "log_id": log_id,
            "file_id": file_id,
            "error": error,
            "token_usage": token_usage,
        }

    monkeypatch.setattr(invocation_log_service, "safe_update_log", _fake_safe_update_log)
    monkeypatch.setattr(invocation_log_service, "finalize_file_log", _fake_finalize)

    session = _FakeSession()

    async def _stream_with_track():
        async with invocation_log_service.track_file_call(
            "log-1", "file-1", session, bind_scope=False
        ) as usage:
            async def _inner():
                record_token_usage("llm", {"prompt_tokens": 10, "completion_tokens": 5})
                yield "ev-1"
                record_token_usage("llm", {"prompt_tokens": 20, "completion_tokens": 10})
                yield "ev-2"

            wrapped = bind_context_stream(
                _inner(), lambda: bind_token_usage_scope(usage)
            )
            async for item in wrapped:
                # yield 给消费者时 _SCOPES 必须已复位
                assert current_token_usage() is None
                yield item

    gen = _stream_with_track()
    assert await anext(gen) == "ev-1"
    assert current_token_usage() is None
    await asyncio.create_task(gen.aclose())

    assert "finalize" in recorded
    assert recorded["finalize"]["error"] == "流式连接关闭，文件处理已中断"
    assert recorded["finalize"]["token_usage"]["actual"]["total_tokens"] == 15
    assert session.rollbacks == 0


@pytest.mark.asyncio
async def test_track_analysis_call_handles_generator_exit(monkeypatch):
    """track_analysis_call 在 yield 处注入 GeneratorExit 时须标记 failed 且不吞异常。"""
    updates: list[dict] = []

    async def _fake_safe_update_log(log_id, **values):
        updates.append({"log_id": log_id, **values})

    monkeypatch.setattr(invocation_log_service, "safe_update_log", _fake_safe_update_log)

    async def _gen():
        async with invocation_log_service.track_analysis_call("alog-1"):
            yield "item-1"
            yield "item-2"

    gen = _gen()
    assert await anext(gen) == "item-1"
    await gen.aclose()

    assert any(u.get("status") == "failed" for u in updates)
    assert any("中断" in str(u.get("error", "")) for u in updates)


# ---------------------------------------------------------------------------
# 5. _parse_file_with_stream_progress 跨 yield 强关与取消测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_mode", ["aclose", "cancel"])
async def test_parse_progress_stream_stops_inner_task(monkeypatch, stop_mode):
    """在 _parse_file_with_stream_progress yield 处强关或取消时，内层子任务必须完成。"""
    inner_task_ref: dict[str, asyncio.Task] = {}
    inner_cancelled = asyncio.Event()

    async def _fake_parse_file(
        file_path, file_content_bytes, file_id, session, parser=None, on_progress=None, **kwargs
    ):
        inner_task_ref["task"] = asyncio.current_task()
        await on_progress("t-1", "running")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            inner_cancelled.set()
            raise
        return "md", "{}"

    monkeypatch.setattr(pipeline_service, "parse_file", _fake_parse_file)

    gen = pipeline_service._parse_file_with_stream_progress(
        "a.pdf", b"%PDF", "f-parse", _FakeSession()
    )

    if stop_mode == "aclose":
        kind, _ = await anext(gen)
        assert kind == "event"
        await gen.aclose()
    else:
        async def _consume():
            async for kind, _ in gen:
                if kind == "event":
                    await asyncio.sleep(10)

        t = asyncio.create_task(_consume())
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        await gen.aclose()

    assert inner_cancelled.is_set()
    assert inner_task_ref["task"].done()


# ---------------------------------------------------------------------------
# 6. run_pipeline_stream / run_from_stage_stream 完整收尾与 100 次随机中断压测
# ---------------------------------------------------------------------------


def _patch_fast_pipeline_stages(monkeypatch, *, inner_closed_flags: list[str], mark_failed_calls: list[dict], commit_complete_hook=None):
    async def _fake_resolve(session, file_id, run_version, snapshot):
        return 1, {}

    async def _fake_prepare(session, file_id, stage, run_version, snapshot, *args, **kwargs):
        return 1, {}, SimpleNamespace(file_content="md", page_mapping=[]), [], "demo.pdf"

    async def _fake_parse_stream(*args, **kwargs):
        try:
            yield ("event", "event: parsing_progress\ndata: {}\n\n")
            yield ("result", ("# doc", "{}"))
        finally:
            inner_closed_flags.append("parse")

    async def _fake_save_content(*args, **kwargs):
        return None

    async def _fake_update_for_run(*args, **kwargs):
        return None

    async def _fake_parse_tables(*args, **kwargs):
        return []

    async def _fake_save_tables(*args, **kwargs):
        return None

    async def _fake_chunk_content(*args, **kwargs):
        return []

    async def _fake_save_chunks(*args, **kwargs):
        return None

    async def _fake_type_cfg(*args, **kwargs):
        return SimpleNamespace(enable_embedding=False, type_id="default")

    async def _fake_extract_stream(*args, **kwargs):
        try:
            yield {"field_id": "f1", "field_name": "字段1", "success": True, "current": 1, "total": 2}
            await asyncio.sleep(0.01)
            yield {"field_id": "f2", "field_name": "字段2", "success": True, "current": 2, "total": 2}
        finally:
            inner_closed_flags.append("extract")

    async def _fake_analysis_stream(*args, **kwargs):
        try:
            yield {"rule_id": "r1", "rule_name": "规则1", "rule_type": "judge", "success": True, "current": 1, "total": 2}
            await asyncio.sleep(0.01)
            yield {"rule_id": "r2", "rule_name": "规则2", "rule_type": "judge", "success": True, "current": 2, "total": 2}
        finally:
            inner_closed_flags.append("analysis")

    async def _fake_commit_complete(*args, **kwargs):
        if commit_complete_hook:
            commit_complete_hook()

    async def _fake_mark_failed_shielded(file_id, progress, exc, *, run_version=None, **extra):
        mark_failed_calls.append({"file_id": file_id, "progress": progress, "run_version": run_version})
        return True

    monkeypatch.setattr(pipeline_service, "_resolve_initial_run_state", _fake_resolve)
    monkeypatch.setattr(pipeline_service, "_prepare_retry_transaction", _fake_prepare)
    monkeypatch.setattr(pipeline_service, "_cleanup_milvus_after_prepare", AsyncMock())
    monkeypatch.setattr(pipeline_service, "_parse_file_with_stream_progress", _fake_parse_stream)
    monkeypatch.setattr(pipeline_service, "_build_page_mapping_with_metrics", lambda *a, **kw: [])
    monkeypatch.setattr(pipeline_service, "save_file_content", _fake_save_content)
    monkeypatch.setattr(pipeline_service, "_update_file_for_run", _fake_update_for_run)
    monkeypatch.setattr(pipeline_service, "parse_tables", _fake_parse_tables)
    monkeypatch.setattr(pipeline_service, "save_tables", _fake_save_tables)
    monkeypatch.setattr(pipeline_service, "chunk_content", _fake_chunk_content)
    monkeypatch.setattr(pipeline_service, "save_chunks", _fake_save_chunks)
    monkeypatch.setattr(pipeline_service, "get_file_type_runtime_config", _fake_type_cfg)
    monkeypatch.setattr(pipeline_service, "run_extraction_stream", _fake_extract_stream)
    monkeypatch.setattr(pipeline_service, "run_analysis_stream", _fake_analysis_stream)
    monkeypatch.setattr(pipeline_service, "_commit_pipeline_complete", _fake_commit_complete)
    monkeypatch.setattr(pipeline_service, "mark_file_failed_shielded", _fake_mark_failed_shielded)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["pipeline", "retry"])
@pytest.mark.parametrize("target_event", ["field_extracted", "rule_analyzed", "analysis"])
async def test_stream_aclose_at_yield_handles_generator_exit_cleanly(monkeypatch, entry, target_event):
    """停在 extract/analysis/completed 后 yield 处调用 aclose()，零 RuntimeError 且已完成态不标失败。"""
    inner_closed: list[str] = []
    failed_calls: list[dict] = []
    _patch_fast_pipeline_stages(
        monkeypatch, inner_closed_flags=inner_closed, mark_failed_calls=failed_calls
    )

    session = _FakeSession()
    if entry == "pipeline":
        gen = pipeline_service.run_pipeline_stream("f-1", "a.pdf", b"%PDF", session)
    else:
        gen = pipeline_service.run_from_stage_stream("f-1", "extracting", session)

    async for event in gen:
        if event.startswith(f"event: {target_event}\n"):
            break

    # 停在 yield 处强关（注入 GeneratorExit），绝不抛 RuntimeError: async generator ignored GeneratorExit
    await gen.aclose()

    if target_event == "field_extracted":
        assert "extract" in inner_closed
        assert len(failed_calls) == 1
        assert failed_calls[0]["progress"] == "extracting_failed"
    elif target_event == "rule_analyzed":
        assert "analysis" in inner_closed
        assert len(failed_calls) == 1
        assert failed_calls[0]["progress"] == "analyzing_failed"
    else:
        # completed=True 之后断开，绝不将已完成文件降级为失败
        assert failed_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["pipeline", "retry"])
async def test_stream_stale_run_error_never_marks_failed(monkeypatch, entry):
    """StaleRunError 退出流式管线时绝不标记失败。"""
    inner_closed: list[str] = []
    failed_calls: list[dict] = []
    _patch_fast_pipeline_stages(
        monkeypatch, inner_closed_flags=inner_closed, mark_failed_calls=failed_calls
    )

    async def _raise_stale(*args, **kwargs):
        raise StaleRunError("f-stale", 1, 2)

    monkeypatch.setattr(pipeline_service, "_resolve_initial_run_state", _raise_stale)
    monkeypatch.setattr(pipeline_service, "_prepare_retry_transaction", _raise_stale)

    session = _FakeSession()
    if entry == "pipeline":
        gen = pipeline_service.run_pipeline_stream("f-stale", "a.pdf", b"%PDF", session, run_version=1)
    else:
        gen = pipeline_service.run_from_stage_stream("f-stale", "extracting", session, run_version=1)

    events = [ev async for ev in gen]
    assert failed_calls == []
    assert all("event: error" not in ev for ev in events)


@pytest.mark.asyncio
async def test_100_random_stream_interrupts_zero_leaks(monkeypatch):
    """量化验收红线：100 次流式随机中断零 ContextVar 错误、零槽位泄漏、零 RuntimeError。"""
    inner_closed: list[str] = []
    failed_calls: list[dict] = []
    _patch_fast_pipeline_stages(
        monkeypatch, inner_closed_flags=inner_closed, mark_failed_calls=failed_calls
    )

    rng = random.Random(16)
    for idx in range(100):
        stop_after = rng.randint(1, 10)
        mode = rng.choice(["aclose", "cancel"])
        entry = rng.choice(["pipeline", "retry"])
        session = _FakeSession()

        async def _outer():
            from contextlib import ExitStack, aclosing
            from logs import log_context
            from utils.concurrency import limiter_context

            async with pipeline_slot(f"f-{idx}", limit=4, file_name="bench.pdf"):
                raw = (
                    pipeline_service.run_pipeline_stream(
                        f"f-{idx}", "bench.pdf", b"%PDF", session
                    )
                    if entry == "pipeline"
                    else pipeline_service.run_from_stage_stream(
                        f"f-{idx}", "extracting", session
                    )
                )

                def _ctx():
                    stack = ExitStack()
                    stack.enter_context(log_context(file_id=f"f-{idx}", type_id="default"))
                    stack.enter_context(limiter_context(file_id=f"f-{idx}", file_name="bench.pdf"))
                    return stack

                async with aclosing(bind_context_stream(raw, _ctx)) as stream:
                    count = 0
                    async for ev in stream:
                        count += 1
                        yield ev
                        if count >= stop_after:
                            return

        gen = _outer()
        if mode == "aclose":
            seen = 0
            async for _ in gen:
                seen += 1
                if seen >= stop_after:
                    break
            await asyncio.create_task(gen.aclose())
        else:
            async def _drain():
                seen = 0
                async for _ in gen:
                    seen += 1
                    if seen == stop_after:
                        await asyncio.sleep(10)

            task = asyncio.create_task(_drain())
            await asyncio.sleep(0)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await gen.aclose()

        assert runtime_snapshot()["pools"]["global_pipeline"]["active"] == 0
