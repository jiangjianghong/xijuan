"""Bug 51：Agent 断连关流保序、GeneratorExit 取消 title_task、aclosing/close 取消传播、标题防覆盖与追问防击穿测试。"""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from model.database import build_mysql_url
from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
    Base,
)
from service import agent_conversation_service as store
from utils.concurrency import clear_limiters, get_limiter, runtime_snapshot
from utils.config import AgentConfig, ConcurrencyConfig
from utils.token_usage import record_token_usage
from xijuan_agent import agent, router as router_module
from xijuan_agent.context import ContextWindow


def _fake_file_session():
    class FileResult:
        def scalars(self):
            return self

        def all(self):
            return [SimpleNamespace(file_id="file-a", file_name="合同.pdf", progress="complete")]

    class FileSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            return FileResult()

    return FileSession


def _make_runtime_cfg(*, global_agent: int = 8, global_agent_helper: int = 4, global_llm: int = 16):
    return SimpleNamespace(
        agent=AgentConfig(
            base_url="http://agent.test/v1",
            model="test-model",
            turn_lock_ttl_seconds=60,
            max_active_sessions=20,
        ),
        concurrency=ConcurrencyConfig(
            global_agent=global_agent,
            global_agent_helper=global_agent_helper,
            global_llm=global_llm,
        ),
    )


@pytest.fixture(autouse=True)
def reset_runtime_state():
    clear_limiters()
    store._SUGGESTION_NEG_CACHE.clear()
    store._SUGGESTION_INFLIGHT.clear()
    router_module._BACKGROUND_TITLE_TASKS.clear()
    yield
    store._SUGGESTION_NEG_CACHE.clear()
    store._SUGGESTION_INFLIGHT.clear()
    router_module._BACKGROUND_TITLE_TASKS.clear()
    clear_limiters()


@pytest.fixture
def sqlite_conv_db(monkeypatch):
    engine = create_engine("sqlite://")
    AgentConversation.__table__.create(engine)
    AgentConversationEvent.__table__.create(engine)
    AgentConversationAttachment.__table__.create(engine)

    class SessionAdapter:
        async def __aenter__(self):
            self.session = Session(engine)
            return self

        async def __aexit__(self, *_args):
            self.session.close()

        def add(self, row):
            self.session.add(row)

        async def flush(self):
            self.session.flush()

        async def execute(self, statement):
            return self.session.execute(statement)

        async def scalar(self, statement):
            return self.session.scalar(statement)

        async def get(self, model, key):
            return self.session.get(model, key)

        async def commit(self):
            self.session.commit()

        async def rollback(self):
            self.session.rollback()

    monkeypatch.setattr(store, "get_session_factory", lambda: SessionAdapter)
    monkeypatch.setattr(router_module, "get_session_factory", lambda: _fake_file_session())
    yield SessionAdapter
    engine.dispose()


async def _seed_done_turn(cid_question: str = "分析付款条款"):
    turn = await store.begin_turn(None, cid_question)
    cid = turn["conversation_id"]
    tid = turn["turn_id"]
    await store.append_event(
        cid, tid, "message",
        {"role": "user", "text": cid_question, "files": [{"file_id": "f1", "file_name": "合同.pdf"}]},
    )
    await store.append_event(cid, tid, "token", {"round": 1, "text": "付款期限为验收后 30 日。"})
    await store.append_event(cid, tid, "done", {"turn_id": tid, "rounds": 1})
    return cid, tid


@pytest.mark.asyncio
async def test_disconnect_cleanup_order_and_blocks_followup_until_lease_released(
    sqlite_conv_db, monkeypatch,
):
    """断连后严格保序：source.aclose -> flush_deltas -> cancelled 落库 -> release_turn_lease，落库前并发续聊返回 409。"""
    monkeypatch.setattr(router_module, "get_config", lambda: _make_runtime_cfg())
    turn = await store.begin_turn(None, "初始问题")
    cid = turn["conversation_id"]

    order: list[str] = []
    cancel_persist_entered = asyncio.Event()
    orig_append_event = store.append_event
    orig_append_batch = store.append_events_batch
    orig_release = store.release_turn_lease

    async def tracked_append_event(conv_id, tid, event_type, payload):
        if event_type == "cancelled":
            cancel_persist_entered.set()
            order.append("persist_cancelled_start")
            await asyncio.sleep(0.2)
            result = await orig_append_event(conv_id, tid, event_type, payload)
            order.append("persist_cancelled_done")
            return result
        return await orig_append_event(conv_id, tid, event_type, payload)

    async def tracked_append_batch(conv_id, tid, events):
        order.append("flush_deltas")
        return await orig_append_batch(conv_id, tid, events)

    async def tracked_release(conv_id, tid):
        order.append("release_turn_lease")
        return await orig_release(conv_id, tid)

    monkeypatch.setattr(store, "append_event", tracked_append_event)
    monkeypatch.setattr(store, "append_events_batch", tracked_append_batch)
    monkeypatch.setattr(store, "release_turn_lease", tracked_release)

    async def blocking_stream(*_args):
        try:
            yield {"type": "token", "round": 1, "text": "未刷盘缓冲"}
            await asyncio.Event().wait()
        finally:
            order.append("source_aclose")

    monkeypatch.setattr(router_module, "stream_agent", blocking_stream)
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(
            file_ids=["file-a"], question="断连测试", conversation_id=cid,
        )
    )
    iterator = response.body_iterator
    assert router_module._parse_sse_event(await iterator.__anext__())["type"] == "conversation"
    assert router_module._parse_sse_event(await iterator.__anext__())["type"] == "token"

    close_task = asyncio.create_task(iterator.aclose())
    await asyncio.wait_for(cancel_persist_entered.wait(), timeout=1.0)

    # 在 persist_cancelled_turn 完成前发起新续聊，必须被租约锁拦截返回 409
    with pytest.raises(HTTPException) as exc_info:
        await router_module.run_agent_stream(
            router_module.AgentRunRequest(
                file_ids=["file-a"], question="抢跑续聊", conversation_id=cid,
            )
        )
    assert exc_info.value.status_code == 409

    await asyncio.wait_for(close_task, timeout=2.0)
    assert order == [
        "source_aclose",
        "flush_deltas",
        "persist_cancelled_start",
        "persist_cancelled_done",
        "release_turn_lease",
    ]

    # 租约释放后可正常发起后续轮次
    async def fast_stream(*_args):
        yield {"type": "done", "rounds": 0}

    monkeypatch.setattr(router_module, "stream_agent", fast_stream)
    followup = await router_module.run_agent_stream(
        router_module.AgentRunRequest(
            file_ids=["file-a"], question="正常续聊", conversation_id=cid,
        )
    )
    _ = [chunk async for chunk in followup.body_iterator]


@pytest.mark.asyncio
async def test_disconnect_timeout_fallback_still_releases_lease(sqlite_conv_db, monkeypatch):
    """source.aclose() 卡死超过 3s 超时（缩减为 0.15s 测试）时仍能退出并释放租约防僵尸锁。"""
    monkeypatch.setattr(router_module, "get_config", lambda: _make_runtime_cfg())
    monkeypatch.setattr(router_module, "CANCEL_CLEANUP_TIMEOUT_SEC", 0.15)
    turn = await store.begin_turn(None, "超时兜底")
    cid = turn["conversation_id"]
    hang_release = asyncio.Event()

    async def hung_close_stream(*_args):
        try:
            yield {"type": "token", "round": 1, "text": "开始"}
            await asyncio.Event().wait()
        finally:
            await hang_release.wait()

    monkeypatch.setattr(router_module, "stream_agent", hung_close_stream)
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(
            file_ids=["file-a"], question="卡死关流", conversation_id=cid,
        )
    )
    iterator = response.body_iterator
    _ = await iterator.__anext__()
    _ = await iterator.__anext__()

    await asyncio.wait_for(iterator.aclose(), timeout=1.5)
    hang_release.set()
    await asyncio.sleep(0.05)

    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, cid)
        assert row.active_turn_id is None
        assert row.turn_lock_owner is None


@pytest.mark.asyncio
async def test_streaming_response_closes_body_iterator_before_finalize():
    """AgentStreamingResponse 捕获断连异常时，严格先完成 body_iterator.aclose() 再调用 finalize()。"""
    seq: list[str] = []

    async def source():
        try:
            yield b"data: hello\n\n"
            await asyncio.Event().wait()
        finally:
            seq.append("aclose_start")
            await asyncio.sleep(0.08)
            seq.append("aclose_end")

    async def finalize():
        seq.append("finalize")

    resp = router_module.AgentStreamingResponse(source(), finalize=finalize)

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            raise OSError("client gone")

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "method": "POST", "path": "/agent/stream", "headers": []}
    with pytest.raises(OSError, match="client gone"):
        await resp(scope, receive, send)
    assert seq == ["aclose_start", "aclose_end", "finalize"]


@pytest.mark.asyncio
async def test_generator_exit_cancels_title_task_and_releases_llm_tokens(
    sqlite_conv_db, monkeypatch,
):
    """SSE 刚创建 title_task 后调用 aclose()（注入 GeneratorExit），必须取消 title_task 并归零 global_llm 令牌。"""
    cfg = _make_runtime_cfg(global_agent=2, global_agent_helper=2, global_llm=4)
    monkeypatch.setattr(router_module, "get_config", lambda: cfg)
    monkeypatch.setattr(store, "get_config", lambda: cfg)

    title_started = asyncio.Event()
    title_cancelled = asyncio.Event()
    captured_title_tasks: list[asyncio.Task] = []

    async def slow_generate_title(_cid, _qcount, _questions):
        captured_title_tasks.append(asyncio.current_task())
        helper_limiter = get_limiter("global_agent_helper", 2)
        llm_limiter = get_limiter("global_llm", 4)
        async with helper_limiter.context({"stage": "agent_title"}):
            async with llm_limiter.context({"stage": "agent_title"}):
                title_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    title_cancelled.set()
                    raise

    monkeypatch.setattr(store, "generate_title", slow_generate_title)

    async def waiting_stream(*_args):
        await asyncio.Event().wait()
        yield {"type": "done", "rounds": 0}

    monkeypatch.setattr(router_module, "stream_agent", waiting_stream)
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="首轮触发标题生成")
    )
    iterator = response.body_iterator
    first = router_module._parse_sse_event(await iterator.__anext__())
    assert first["type"] == "conversation" and first["title_generation_due"] is True

    await asyncio.wait_for(title_started.wait(), timeout=1.0)
    assert runtime_snapshot()["pools"]["global_llm"]["active"] == 1
    assert runtime_snapshot()["pools"]["global_agent_helper"]["active"] == 1

    await asyncio.wait_for(iterator.aclose(), timeout=2.0)
    assert title_cancelled.is_set()
    assert len(captured_title_tasks) == 1
    assert captured_title_tasks[0].cancelled()
    assert runtime_snapshot()["pools"]["global_llm"]["active"] == 0
    assert runtime_snapshot()["pools"]["global_agent_helper"]["active"] == 0
    assert not router_module._BACKGROUND_TITLE_TASKS


@pytest.mark.asyncio
async def test_slow_title_detaches_without_blocking_done_and_fast_title_bills_usage(
    sqlite_conv_db, monkeypatch,
):
    """慢标题脱钩后台运行不阻塞 done 与租约释放，停机可 cancel/drain；快标题纳入 token_usage_scope 计费。"""
    monkeypatch.setattr(router_module, "get_config", lambda: _make_runtime_cfg())

    # 1) 慢标题：不阻塞 done，登记至 _BACKGROUND_TITLE_TASKS，停机阶段可统一取消收敛
    title_started = asyncio.Event()
    title_cancelled = asyncio.Event()

    async def slow_title(_cid, _qcount, _questions):
        title_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            title_cancelled.set()
            raise

    monkeypatch.setattr(store, "generate_title", slow_title)

    async def fast_done_stream(*_args):
        await asyncio.wait_for(title_started.wait(), timeout=1.0)
        yield {"type": "token", "round": 1, "text": "主回答完成"}
        yield {"type": "done", "rounds": 1}

    monkeypatch.setattr(router_module, "stream_agent", fast_done_stream)
    resp_slow = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="慢标题测试")
    )
    events = [
        router_module._parse_sse_event(chunk)
        for chunk in await asyncio.wait_for(_collect_async(resp_slow.body_iterator), timeout=1.5)
    ]
    conv_event = next(ev for ev in events if ev and ev["type"] == "conversation")
    assert any(ev and ev["type"] == "done" for ev in events)
    assert not any(ev and ev["type"] == "conversation_title" for ev in events)

    # done 完成后租约已立即释放，而慢标题任务仍登记在后台集合中等待停机 drain
    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, conv_event["conversation_id"])
        assert row.active_turn_id is None
    assert len(router_module._BACKGROUND_TITLE_TASKS) == 1

    await router_module.shutdown_background_title_tasks(timeout=1.0)
    assert title_cancelled.is_set()
    assert not router_module._BACKGROUND_TITLE_TASKS

    # 2) 快标题：在 token_usage_scope("agent_run") 内生成，done 中含 agent_title 计费并下发 conversation_title
    async def fast_billed_title(_cid, _qcount, _questions):
        record_token_usage(
            "agent_title",
            {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        )
        return "计费标题"

    monkeypatch.setattr(store, "generate_title", fast_billed_title)

    async def slightly_later_done(*_args):
        await asyncio.sleep(0.05)
        yield {"type": "done", "rounds": 1}

    monkeypatch.setattr(router_module, "stream_agent", slightly_later_done)
    resp_fast = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="快标题计费测试")
    )
    fast_events = [
        router_module._parse_sse_event(chunk)
        for chunk in await _collect_async(resp_fast.body_iterator)
    ]
    title_ev = next(ev for ev in fast_events if ev and ev["type"] == "conversation_title")
    done_ev = next(ev for ev in fast_events if ev and ev["type"] == "done")
    assert title_ev["title"] == "计费标题"
    assert done_ev["token_usage"]["by_category"]["agent_title"]["actual"]["total_tokens"] == 25


async def _collect_async(async_iter):
    return [item async for item in async_iter]


@pytest.mark.asyncio
async def test_agent_stream_turn_aclosing_and_context_window_close_propagates_cancel(monkeypatch):
    """_stream_turn 提前 aclose 立即关闭 aiter_lines 并释放令牌；ContextWindow.close() 传播外部取消语义。"""
    cfg = _make_runtime_cfg(global_agent=2, global_llm=2)
    monkeypatch.setattr(agent, "get_config", lambda: cfg)
    lines_closed = asyncio.Event()

    class FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            try:
                yield 'data: {"choices":[{"delta":{"content":"首段"}}]}'
                await asyncio.Event().wait()
            finally:
                lines_closed.set()

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(agent.httpx, "AsyncClient", FakeClient)
    turn_gen = agent._stream_turn(
        [{"role": "user", "content": "测试"}],
        cfg.agent,
        round_number=1,
        tool_schemas=[],
    )
    first_ev = await turn_gen.__anext__()
    assert first_ev["type"] == "token"
    await turn_gen.aclose()
    assert lines_closed.is_set()
    assert runtime_snapshot()["pools"]["global_agent"]["active"] == 0
    assert runtime_snapshot()["pools"]["global_llm"]["active"] == 0

    # ContextWindow.close()：当调用方正被外部取消时，清理后必须继续传播 CancelledError
    async def noop_summarize(_text):
        return ""

    win = ContextWindow(threshold_tokens=10, max_tokens=1000, recent_tool_rounds=1, summarize=noop_summarize)
    summary_started = asyncio.Event()
    summary_cancelled = asyncio.Event()

    async def slow_summary():
        summary_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            summary_cancelled.set()
            raise

    win.task = asyncio.create_task(slow_summary())
    await summary_started.wait()

    async def cancelled_closer():
        asyncio.current_task().cancel()
        await win.close()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(cancelled_closer())
    assert summary_cancelled.is_set()
    assert win.task is None

    # ContextWindow.close()：收到 GeneratorExit 时清空状态且继续传播 GeneratorExit
    win2 = ContextWindow(threshold_tokens=10, max_tokens=1000, recent_tool_rounds=1, summarize=noop_summarize)
    cleanup_hold = asyncio.Event()

    async def hold_summary():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await cleanup_hold.wait()
            raise

    win2.task = asyncio.create_task(hold_summary())
    await asyncio.sleep(0)

    async def close_in_gen():
        try:
            yield 1
        finally:
            await win2.close()

    gen = close_in_gen()
    assert await gen.__anext__() == 1
    gen_close = asyncio.create_task(gen.aclose())
    await asyncio.sleep(0.02)
    cleanup_hold.set()
    await asyncio.wait_for(gen_close, timeout=1.0)
    assert win2.task is None


@pytest.mark.asyncio
async def test_title_conditional_update_prevents_overwrite_and_truncates_prompt(
    sqlite_conv_db, monkeypatch,
):
    """并发手动改名原子防覆盖；超长 10,000 字问题截断到 <= 500 字；MySQL SQL 含条件与 updated_at 保值。"""
    original_updated_at = datetime(2025, 1, 1, 8, 0, 0)
    long_question = "超长合同条款内容" * 1500  # > 10,000 字
    turn = await store.begin_turn(None, long_question)
    cid = turn["conversation_id"]
    async with sqlite_conv_db() as session:
        await session.execute(
            update(AgentConversation)
            .where(AgentConversation.conversation_id == cid)
            .values(updated_at=original_updated_at)
        )
        await session.commit()

    seen_prompts: list[list[str]] = []
    llm_entered = asyncio.Event()
    release_llm = asyncio.Event()

    async def slow_request_title(questions):
        seen_prompts.append(list(questions))
        llm_entered.set()
        await release_llm.wait()
        return "AI标题"

    monkeypatch.setattr(store, "_request_title", slow_request_title)

    # 1) generate_title 在途期间并发调用手动改名，AI 返回后不得覆写手动标题
    ai_task = asyncio.create_task(store.generate_title(cid, 1, [long_question]))
    await asyncio.wait_for(llm_entered.wait(), timeout=1.0)
    assert len(seen_prompts) == 1
    assert len(seen_prompts[0]) == 1
    assert len(seen_prompts[0][0]) <= store.TITLE_PROMPT_MAX_CHARS == 500

    # 多轮超长输入也应被截断且总长 <= 500
    clipped_multi = store._truncate_title_questions(["甲" * 10000, "乙" * 10000, "丙" * 10000])
    assert len(clipped_multi) == 1 and len(clipped_multi[0]) == 500

    updated = await store.update_conversation(cid, title="手动标题", title_was_provided=True)
    assert updated["title"] == "手动标题"
    assert updated["title_edited"] is True

    release_llm.set()
    assert await ai_task is None
    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, cid)
        assert row.title == "手动标题"
        assert row.title_edited is True
        assert row.title_generation_count == 2

    # 2) 未改名场景下，自动标题回写成功且不抬高 updated_at
    turn2 = await store.begin_turn(None, "简短问题")
    cid2 = turn2["conversation_id"]
    async with sqlite_conv_db() as session:
        await session.execute(
            update(AgentConversation)
            .where(AgentConversation.conversation_id == cid2)
            .values(updated_at=original_updated_at)
        )
        await session.commit()

    async def fast_title(_questions):
        return "自动生成标题"

    monkeypatch.setattr(store, "_request_title", fast_title)
    assert await store.generate_title(cid2, 1, ["简短问题"]) == "自动生成标题"
    async with sqlite_conv_db() as session:
        row2 = await session.get(AgentConversation, cid2)
        assert row2.title == "自动生成标题"
        assert row2.title_generation_count == 2
        assert row2.updated_at == original_updated_at

    # 3) 校验 MySQL 方言 SQL 严格包含 updated_at=agent_conversation.updated_at 与条件守卫
    compiled = str(
        update(AgentConversation)
        .where(
            AgentConversation.conversation_id == cid2,
            AgentConversation.title_edited == False,  # noqa: E712
            AgentConversation.title_generation_count == 1,
        )
        .values(
            title="t",
            title_generation_count=store.func.coalesce(AgentConversation.title_generation_count, 0) + 1,
            updated_at=AgentConversation.updated_at,
        )
        .compile(dialect=mysql.dialect())
    )
    compiled_compact = compiled.lower().replace(" ", "")
    assert "updated_at=agent_conversation.updated_at" in compiled_compact
    assert ("title_edited=false" in compiled_compact or "title_edited=0" in compiled_compact)
    assert "title_generation_count=" in compiled_compact


@pytest.mark.asyncio
async def test_suggestions_single_flight_and_distinguished_bounded_negative_cache(
    sqlite_conv_db, monkeypatch,
):
    """5 路并发仅调 1 次 LLM；区分空结果（60s）与瞬态失败（15s）；取消单个等待者不打断共享任务；上限 1024。"""
    cid, tid = await _seed_done_turn()
    now_clock = [1000.0]
    monkeypatch.setattr(store.time, "monotonic", lambda: now_clock[0])

    # 1) 5 路并发 single-flight 合并，同时取消第 1 路不影响其余 4 路
    call_count = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_suggestions(_q, _a, _f, _s):
        nonlocal call_count
        call_count += 1
        started.set()
        await release.wait()
        return ["追问一？", "追问二？", "追问三？"]

    monkeypatch.setattr(store, "_request_follow_up_questions", slow_suggestions)
    tasks = [
        asyncio.create_task(store.generate_follow_up_questions(cid, tid))
        for _ in range(5)
    ]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    release.set()
    results = await asyncio.gather(*tasks[1:])
    assert call_count == 1
    assert all(r == {"turn_id": tid, "questions": ["追问一？", "追问二？", "追问三？"]} for r in results)

    # 2) 空结果负缓存 60s
    cid_empty, tid_empty = await _seed_done_turn("空结果会话")
    empty_calls = 0

    async def empty_suggestions(_q, _a, _f, _s):
        nonlocal empty_calls
        empty_calls += 1
        return []

    monkeypatch.setattr(store, "_request_follow_up_questions", empty_suggestions)
    r0 = await store.generate_follow_up_questions(cid_empty, tid_empty)
    assert r0 == {"turn_id": tid_empty, "questions": [], "status": "empty"}
    for _ in range(3):
        rn = await store.generate_follow_up_questions(cid_empty, tid_empty)
        assert rn == {"turn_id": tid_empty, "questions": [], "status": "empty"}
    assert empty_calls == 1

    now_clock[0] += 59.0
    _ = await store.generate_follow_up_questions(cid_empty, tid_empty)
    assert empty_calls == 1
    now_clock[0] += 2.0  # 累计 61s，已过空结果冷却
    _ = await store.generate_follow_up_questions(cid_empty, tid_empty)
    assert empty_calls == 2

    # 3) 瞬态失败短冷却 15s，冷却期后可恢复
    cid_err, tid_err = await _seed_done_turn("瞬态失败会话")
    err_calls = 0

    async def flaky_suggestions(_q, _a, _f, _s):
        nonlocal err_calls
        err_calls += 1
        if err_calls == 1:
            raise RuntimeError("upstream 502")
        return ["恢复后的追问？"]

    monkeypatch.setattr(store, "_request_follow_up_questions", flaky_suggestions)
    e0 = await store.generate_follow_up_questions(cid_err, tid_err)
    assert e0 == {"turn_id": tid_err, "questions": [], "status": "transient_error"}
    now_clock[0] += 10.0
    e1 = await store.generate_follow_up_questions(cid_err, tid_err)
    assert e1 == {"turn_id": tid_err, "questions": [], "status": "transient_error"}
    assert err_calls == 1

    now_clock[0] += 6.0  # 累计 16s，超过 15s 短冷却后恢复
    recovered = await store.generate_follow_up_questions(cid_err, tid_err)
    assert recovered == {"turn_id": tid_err, "questions": ["恢复后的追问？"]}
    assert err_calls == 2

    # 4) 有界容量上限 1024
    for idx in range(store.SUGGESTION_NEG_CACHE_MAX_SIZE + 80):
        store._set_suggestion_neg_cache((f"c-{idx}", "t-1"), "empty")
    assert len(store._SUGGESTION_NEG_CACHE) == store.SUGGESTION_NEG_CACHE_MAX_SIZE
    assert ("c-0", "t-1") not in store._SUGGESTION_NEG_CACHE


@pytest.mark.anyio
async def test_mysql_title_conditional_update_and_preserves_updated_at(monkeypatch):
    """真实临时隔离 MySQL 库：验证手动改名防覆盖与异步回写不触发 ON UPDATE CURRENT_TIMESTAMP。"""
    temp_db = f"xijuan_test_bug51_{secrets.token_hex(4)}"
    server_engine = create_async_engine(
        build_mysql_url(include_database=False),
        echo=False,
        connect_args={"connect_timeout": 5},
    )
    temp_engine = None
    try:
        async with server_engine.begin() as conn:
            await conn.execute(
                text(
                    f"CREATE DATABASE `{temp_db}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            )
        temp_engine = create_async_engine(
            build_mysql_url(database=temp_db),
            pool_size=4,
            max_overflow=2,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(temp_engine, class_=AsyncSession, expire_on_commit=False)
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text(
                    "ALTER TABLE `agent_conversation` "
                    "MODIFY COLUMN `updated_at` DATETIME NOT NULL "
                    "DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
                )
            )

        monkeypatch.setattr(store, "get_session_factory", lambda: temp_factory)

        # 验证异步标题回写不改变 updated_at
        old_ts = datetime(2024, 6, 1, 12, 0, 0)
        created = await store.begin_turn(None, "MySQL 保值测试")
        cid = created["conversation_id"]
        async with temp_engine.begin() as conn:
            await conn.execute(
                text("UPDATE `agent_conversation` SET `updated_at` = :ts WHERE `conversation_id` = :cid"),
                {"ts": old_ts, "cid": cid},
            )

        async def fast_title(_q):
            return "MySQL AI 标题"

        monkeypatch.setattr(store, "_request_title", fast_title)
        assert await store.generate_title(cid, 1, ["MySQL 保值测试"]) == "MySQL AI 标题"
        async with temp_factory() as session:
            row = await session.get(AgentConversation, cid)
            assert row.title == "MySQL AI 标题"
            assert row.updated_at == old_ts
            assert row.title_generation_count == 2

        # 验证并发手动改名原子防覆盖
        created2 = await store.begin_turn(None, "MySQL 并发改名测试")
        cid2 = created2["conversation_id"]
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_ai(_q):
            entered.set()
            await release.wait()
            return "晚到 AI 标题"

        monkeypatch.setattr(store, "_request_title", slow_ai)
        ai_task = asyncio.create_task(store.generate_title(cid2, 1, ["MySQL 并发改名测试"]))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        await store.update_conversation(cid2, title="用户手动标题", title_was_provided=True)
        release.set()
        assert await ai_task is None
        async with temp_factory() as session:
            row2 = await session.get(AgentConversation, cid2)
            assert row2.title == "用户手动标题"
            assert row2.title_edited is True
            assert row2.title_generation_count == 2
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()
