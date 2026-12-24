"""Bug 49：Agent 流式 Delta 批量聚合落库、子池隔离、整流总超时与慢客户端背压测试。"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select, text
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
from utils.concurrency import (
    AGENT_POOL_NAMES,
    clear_limiters,
    ensure_agent_limiters,
    get_limiter,
    replace_limiters,
    runtime_snapshot,
)
from utils.config import AgentConfig, ConcurrencyConfig
from xijuan_agent import agent, router as router_module
from xijuan_agent.context import ContextWindow, agent_helper_slot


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


@pytest.fixture(autouse=True)
def reset_limiters():
    clear_limiters()
    yield
    clear_limiters()


@pytest.fixture
def sqlite_conv_db(monkeypatch):
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fk(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    AgentConversation.__table__.create(engine)
    AgentConversationEvent.__table__.create(engine)
    AgentConversationAttachment.__table__.create(engine)

    sql_log: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
        sql_log.append(statement)

    class SessionAdapter:
        async def __aenter__(self):
            self.session = Session(engine)
            return self

        async def __aexit__(self, *_args):
            self.session.close()

        def add(self, row):
            self.session.add(row)

        def add_all(self, rows):
            self.session.add_all(rows)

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
    yield SessionAdapter, sql_log
    engine.dispose()


def _make_runtime_cfg(
    *,
    global_agent: int = 8,
    global_agent_helper: int = 4,
    global_llm: int = 16,
    stream_total_timeout_seconds: int = 300,
    event_flush_interval_ms: int = 300,
    event_flush_max_chars: int = 2048,
):
    return SimpleNamespace(
        agent=AgentConfig(
            base_url="http://agent.test/v1",
            model="test-model",
            stream_total_timeout_seconds=stream_total_timeout_seconds,
            event_flush_interval_ms=event_flush_interval_ms,
            event_flush_max_chars=event_flush_max_chars,
        ),
        concurrency=ConcurrencyConfig(
            global_agent=global_agent,
            global_agent_helper=global_agent_helper,
            global_llm=global_llm,
        ),
    )


def test_config_defaults_and_bounds():
    c_cfg = ConcurrencyConfig()
    assert c_cfg.global_agent == 8
    assert c_cfg.global_agent_helper == 4
    with pytest.raises(ValidationError):
        ConcurrencyConfig(global_agent=0)
    with pytest.raises(ValidationError):
        ConcurrencyConfig(global_agent_helper=0)

    a_cfg = AgentConfig()
    assert a_cfg.stream_total_timeout_seconds == 300
    assert a_cfg.event_flush_interval_ms == 300
    assert a_cfg.event_flush_max_chars == 2048
    assert AgentConfig(
        stream_total_timeout_seconds=30,
        event_flush_interval_ms=50,
        event_flush_max_chars=256,
    ).event_flush_max_chars == 256
    assert AgentConfig(
        stream_total_timeout_seconds=1800,
        event_flush_interval_ms=2000,
        event_flush_max_chars=16384,
    ).stream_total_timeout_seconds == 1800

    for bad_kwargs in (
        {"stream_total_timeout_seconds": 29},
        {"stream_total_timeout_seconds": 1801},
        {"event_flush_interval_ms": 49},
        {"event_flush_interval_ms": 2001},
        {"event_flush_max_chars": 255},
        {"event_flush_max_chars": 16385},
    ):
        with pytest.raises(ValidationError):
            AgentConfig(**bad_kwargs)


@pytest.mark.asyncio
async def test_agent_limiters_register_and_hot_reload():
    assert AGENT_POOL_NAMES == {"global_agent", "global_agent_helper"}
    pools = ensure_agent_limiters(global_agent=5, global_agent_helper=2)
    assert pools["global_agent"].limit == 5
    assert pools["global_agent_helper"].limit == 2

    await pools["global_agent"].acquire()
    replace_limiters({"global_agent": 3, "global_agent_helper": 6})
    assert get_limiter("global_agent", 8) is pools["global_agent"]
    assert get_limiter("global_agent_helper", 4) is pools["global_agent_helper"]
    assert pools["global_agent"].limit == 3
    assert pools["global_agent_helper"].limit == 6
    assert runtime_snapshot()["pools"]["global_agent"]["active"] == 1
    pools["global_agent"].release()


def test_delta_event_buffer_merges_contiguous_keys_and_isolates_tool_indexes():
    buf = router_module.DeltaEventBuffer(flush_interval_ms=300, flush_max_chars=100)
    buf.add("thinking", {"round": 1, "text": "思考1"}, now=10.0)
    buf.add("thinking", {"round": 1, "text": "思考2"}, now=10.1)
    assert buf.pending_count == 1
    assert not buf.should_flush(now=10.2)
    assert buf.should_flush(now=10.31)

    # 切换事件类型保留原始顺序
    buf.add("token", {"round": 1, "text": "A"}, now=10.1)
    buf.add("token", {"round": 2, "text": "B"}, now=10.1)

    # 不同 tool_call index 绝对不可拼混，同一 index 的 id 覆盖而非拼接
    buf.add(
        "tool_call_delta",
        {"round": 2, "index": 0, "id": "call_0", "name_delta": "search_", "arguments_delta": '{"q":'},
        now=10.1,
    )
    buf.add(
        "tool_call_delta",
        {"round": 2, "index": 0, "id": "call_0", "name_delta": "bm25", "arguments_delta": '"合同"}'},
        now=10.1,
    )
    buf.add(
        "tool_call_delta",
        {"round": 2, "index": 1, "id": "call_1", "name_delta": "read_table", "arguments_delta": '{"table_index":0}'},
        now=10.1,
    )
    assert buf.pending_count == 5

    batch = buf.drain()
    assert not buf.has_pending
    assert batch == [
        ("thinking", {"round": 1, "text": "思考1思考2"}),
        ("token", {"round": 1, "text": "A"}),
        ("token", {"round": 2, "text": "B"}),
        ("tool_call_delta", {"round": 2, "index": 0, "id": "call_0", "name_delta": "search_bm25", "arguments_delta": '{"q":"合同"}'}),
        ("tool_call_delta", {"round": 2, "index": 1, "id": "call_1", "name_delta": "read_table", "arguments_delta": '{"table_index":0}'}),
    ]

    # 字符阈值触发 flush
    buf.add("token", {"round": 1, "text": "x" * 100}, now=20.0)
    assert buf.should_flush(now=20.0)


@pytest.mark.asyncio
async def test_append_event_and_batch_skip_for_update_and_use_fk_check(sqlite_conv_db):
    _session_adapter, sql_log = sqlite_conv_db
    turn = await store.begin_turn(None, "无锁追加测试")
    cid = turn["conversation_id"]
    sql_log.clear()

    await store.append_event(cid, turn["turn_id"], "status", {"message": "ok"})
    await store.append_events_batch(
        cid,
        turn["turn_id"],
        [("thinking", {"round": 1, "text": "ab"}), ("token", {"round": 1, "text": "cd"})],
    )
    assert all("FOR UPDATE" not in sql.upper() for sql in sql_log)
    assert all("UPDATE AGENT_CONVERSATION" not in sql.upper() for sql in sql_log)

    # 不存在的会话触发外键约束并转换为 LookupError
    with pytest.raises(LookupError):
        await store.append_event(str(uuid4()), turn["turn_id"], "status", {"message": "miss"})
    with pytest.raises(LookupError):
        await store.append_events_batch(str(uuid4()), turn["turn_id"], [("token", {"text": "miss"})])


@pytest.mark.asyncio
async def test_subpool_isolation_keeps_global_llm_available_for_pipeline(monkeypatch):
    cfg = _make_runtime_cfg(global_agent=4, global_llm=16)
    monkeypatch.setattr(agent, "get_config", lambda: cfg)

    active_agent = 0
    max_active_agent = 0
    four_entered = asyncio.Event()
    release_all = asyncio.Event()

    class HoldingStreamResponse:
        async def __aenter__(self):
            nonlocal active_agent, max_active_agent
            active_agent += 1
            max_active_agent = max(max_active_agent, active_agent)
            if active_agent == 4:
                four_entered.set()
            await release_all.wait()
            return self

        async def __aexit__(self, *_args):
            nonlocal active_agent
            active_agent -= 1

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"ok"}}]}'

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return HoldingStreamResponse()

    monkeypatch.setattr(agent.httpx, "AsyncClient", FakeClient)

    async def run_one():
        return [
            ev async for ev in agent._stream_turn(
                [{"role": "user", "content": "hi"}],
                cfg.agent,
                round_number=1,
                tool_schemas=[],
            )
        ]

    tasks = [asyncio.create_task(run_one()) for _ in range(16)]
    try:
        await asyncio.wait_for(four_entered.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        assert max_active_agent == 4
        snap = runtime_snapshot()["pools"]
        assert snap["global_agent"]["active"] == 4
        assert snap["global_agent"]["queued"] == 12
        assert snap["global_llm"]["active"] == 4
        assert snap["global_llm"]["limit"] == 16

        # 剩余 12 个 global_llm 槽位仍可被管线抽取/分析立即获取
        llm_limiter = get_limiter("global_llm", 16)
        tokens = [await asyncio.wait_for(llm_limiter.acquire(), timeout=1.0) for _ in range(12)]
        assert llm_limiter.snapshot()["active"] == 16
        for token in tokens:
            llm_limiter.release(token)
    finally:
        release_all.set()
        results = await asyncio.gather(*tasks)
    assert all(any(item["type"] == "turn_complete" for item in r) for r in results)
    assert runtime_snapshot()["pools"]["global_agent"]["active"] == 0
    assert runtime_snapshot()["pools"]["global_llm"]["active"] == 0


@pytest.mark.asyncio
async def test_helper_subpool_ordering_and_no_self_deadlock(monkeypatch):
    cfg = _make_runtime_cfg(global_agent=2, global_agent_helper=1, global_llm=1)
    monkeypatch.setattr(agent, "get_config", lambda: cfg)
    monkeypatch.setattr(store, "get_config", lambda: cfg)

    order_log: list[str] = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    class FakePostClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url, json=None, headers=None):
            snap = runtime_snapshot()["pools"]
            order_log.append(f"helper={snap['global_agent_helper']['active']},llm={snap['global_llm']['active']}")
            return FakeResp({"choices": [{"message": {"content": "精简标题"}}]})

    monkeypatch.setattr(store.httpx, "AsyncClient", FakePostClient)
    title = await store._request_title(["测试标题"])
    assert title == "精简标题"
    assert order_log == ["helper=1,llm=1"]

    # L3 后台摘要：global_agent_helper=1 且嵌套 _stream_turn，绝不自死锁
    class FakeSummaryStream:
        async def __aenter__(self):
            snap = runtime_snapshot()["pools"]
            assert snap["global_agent_helper"]["active"] == 1
            assert snap["global_llm"]["active"] == 1
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"台账摘要"}}]}'

    class FakeStreamClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return FakeSummaryStream()

    monkeypatch.setattr(agent.httpx, "AsyncClient", FakeStreamClient)

    async def summarize_via_helper(_existing, _delta, _target):
        text_parts = []
        with agent._stream_pool_scope("global_agent_helper", "agent_summary"):
            async for ev in agent._stream_turn(
                [{"role": "user", "content": "总结"}],
                cfg.agent,
                round_number=0,
                tool_schemas=[],
            ):
                if ev["type"] == "token":
                    text_parts.append(ev["text"])
        return "".join(text_parts)

    async with agent_helper_slot("agent_summary"):
        out = await asyncio.wait_for(summarize_via_helper("", "old", 100), timeout=2.0)
    assert out == "台账摘要"

    # 通过 ContextWindow 驱动 L3 后台任务同样无自死锁且释放全部槽位
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "read_section", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "EVIDENCE " + "文" * 800},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "function": {"name": "read_section", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "LATEST"},
    ]
    win = ContextWindow(threshold_tokens=50, max_tokens=20000, recent_tool_rounds=1, summarize=summarize_via_helper)
    async for _ in win.prepare(messages):
        pass
    assert win.task is not None
    result = await asyncio.wait_for(win.task, timeout=2.0)
    assert result == "台账摘要"
    await win.close()
    assert runtime_snapshot()["pools"]["global_agent_helper"]["active"] == 0
    assert runtime_snapshot()["pools"]["global_llm"]["active"] == 0


@pytest.mark.asyncio
async def test_stream_total_timeout_interrupts_drip_and_releases_slots(monkeypatch):
    cfg = _make_runtime_cfg(global_agent=2, global_llm=2)
    cfg.agent = cfg.agent.model_copy(update={"stream_total_timeout_seconds": 30})
    monkeypatch.setattr(agent, "get_config", lambda: cfg)

    # 通过 monkeypatch 把 asyncio.timeout 缩短为 0.15s，精准验证总超时路径
    real_timeout = asyncio.timeout
    monkeypatch.setattr(agent.asyncio, "timeout", lambda _secs: real_timeout(0.15))

    class DripResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            while True:
                yield 'data: {"choices":[{"delta":{"content":"滴"}}]}'
                await asyncio.sleep(0.04)

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return DripResponse()

    monkeypatch.setattr(agent.httpx, "AsyncClient", FakeClient)

    events = [
        ev async for ev in agent._stream_turn(
            [{"role": "user", "content": "滴流测试"}],
            cfg.agent,
            round_number=1,
            tool_schemas=[],
        )
    ]
    assert events[-1]["type"] == "turn_error"
    assert "超时" in events[-1]["message"]
    assert runtime_snapshot()["pools"]["global_agent"]["active"] == 0
    assert runtime_snapshot()["pools"]["global_llm"]["active"] == 0


@pytest.mark.asyncio
async def test_iter_agent_events_yields_dicts_and_stream_agent_wraps_sse(monkeypatch):
    monkeypatch.setattr(agent, "get_config", lambda: _make_runtime_cfg())

    dict_events = [ev async for ev in agent.iter_agent_events([], "问题")]
    assert isinstance(dict_events[0], dict)
    assert dict_events[0]["type"] == "error"

    sse_chunks = [chunk async for chunk in agent.stream_agent([], "问题")]
    assert isinstance(sse_chunks[0], str)
    assert sse_chunks[0].startswith("data: ")
    assert json.loads(sse_chunks[0][6:]) == dict_events[0]


@pytest.mark.asyncio
async def test_slow_client_backpressure_never_drops_and_disconnects_on_timeout(
    sqlite_conv_db, monkeypatch,
):
    monkeypatch.setattr(router_module, "get_config", lambda: _make_runtime_cfg())
    monkeypatch.setattr(router_module, "_SSE_QUEUE_MAXSIZE", 4)
    monkeypatch.setattr(router_module, "_SLOW_CLIENT_PUT_TIMEOUT_SECONDS", 0.04)
    monkeypatch.setattr(router_module, "_SLOW_CLIENT_MAX_CONSECUTIVE_TIMEOUTS", 2)

    turn = await store.begin_turn(None, "慢客户端背压")
    cid = turn["conversation_id"]
    upstream_closed = asyncio.Event()

    async def fast_producer_stream(*_args):
        try:
            for idx in range(100):
                yield {"type": "token", "round": 1, "text": f"段{idx}|"}
            yield {"type": "done", "rounds": 1}
        finally:
            upstream_closed.set()

    monkeypatch.setattr(router_module, "stream_agent", fast_producer_stream)
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(
            file_ids=["file-a"], question="背压", conversation_id=cid,
        )
    )
    iterator = response.body_iterator
    first_chunk = await iterator.__anext__()
    assert router_module._parse_sse_event(first_chunk)["type"] == "conversation"

    # 客户端彻底停滞读取，等待队列满连续超时触发主动断连与上游流关闭
    await asyncio.wait_for(upstream_closed.wait(), timeout=2.0)
    await asyncio.sleep(0.05)

    # 租约必须已释放，且已产出的 delta 完整落库（无静默丢失）+ 终态为 cancelled
    async with sqlite_conv_db[0]() as session:
        row = await session.get(AgentConversation, cid)
        assert row.active_turn_id is None
    detail = await store.get_conversation(cid)
    types = [ev["type"] for ev in detail["history"]]
    assert "cancelled" in types
    saved_tokens = "".join(ev["payload"].get("text", "") for ev in detail["history"] if ev["type"] == "token")
    assert saved_tokens.startswith("段0|段1|")


@pytest.mark.asyncio
async def test_client_send_timeout_releases_lease_and_flushes_pending_delta(
    sqlite_conv_db, monkeypatch,
):
    monkeypatch.setattr(router_module, "get_config", lambda: _make_runtime_cfg())
    monkeypatch.setattr(router_module, "_CLIENT_SEND_TIMEOUT_SECONDS", 0.08)

    turn = await store.begin_turn(None, "send超时测试")
    cid = turn["conversation_id"]

    async def slow_stream(*_args):
        yield {"type": "token", "round": 1, "text": "未刷盘缓冲文本"}
        await asyncio.Event().wait()

    monkeypatch.setattr(router_module, "stream_agent", slow_stream)
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(
            file_ids=["file-a"], question="卡住send", conversation_id=cid,
        )
    )

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def hanging_send(message):
        if message["type"] == "http.response.body" and b'"type":"token"' in message["body"]:
            await asyncio.sleep(1.0)

    scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "method": "POST", "path": "/agent/stream", "headers": []}
    with pytest.raises(ConnectionError, match="接收超时"):
        await response(scope, receive, hanging_send)

    async with sqlite_conv_db[0]() as session:
        row = await session.get(AgentConversation, cid)
        assert row.active_turn_id is None
    detail = await store.get_conversation(cid)
    assert "".join(ev["payload"].get("text", "") for ev in detail["history"] if ev["type"] == "token") == "未刷盘缓冲文本"
    assert any(ev["type"] == "cancelled" for ev in detail["history"])


@pytest.mark.anyio
async def test_mysql_delta_batch_reduces_tx_count_and_eliminates_for_update(monkeypatch):
    """真实临时隔离 MySQL 库：2,000 thinking + 1,000 token 事务次数 <= 25、零 FOR UPDATE、文本 100% 一致。"""
    temp_db = f"xijuan_test_agent_batch_{secrets.token_hex(4)}"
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
            pool_size=6,
            max_overflow=2,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        sql_statements: list[str] = []
        insert_tx_count = 0

        @event.listens_for(temp_engine.sync_engine, "before_cursor_execute")
        def _capture_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
            nonlocal insert_tx_count
            sql_statements.append(statement)
            if statement.lstrip().upper().startswith("INSERT INTO AGENT_CONVERSATION_EVENT"):
                insert_tx_count += 1

        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False,
        )
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        monkeypatch.setattr(store, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(router_module, "get_session_factory", lambda: _fake_file_session())

        async def _no_title(_questions):
            return None

        monkeypatch.setattr(store, "_request_title", _no_title)
        monkeypatch.setattr(
            router_module,
            "get_config",
            lambda: _make_runtime_cfg(
                event_flush_interval_ms=300,
                event_flush_max_chars=2048,
            ),
        )

        expected_thinking = "".join(f"思{i}" for i in range(2000))
        expected_token = "".join(f"答{i}" for i in range(1000))

        async def bulk_dict_stream(*_args, **_kwargs):
            # 模拟约 3 秒内产出 2,000 thinking + 1,000 token（约 1ms/条，共 3,000 条）
            started = time.monotonic()
            for i in range(2000):
                yield {"type": "thinking", "round": 1, "text": f"思{i}"}
                if i % 100 == 99:
                    await asyncio.sleep(0.1)
            for i in range(1000):
                yield {"type": "token", "round": 1, "text": f"答{i}"}
                if i % 100 == 99:
                    await asyncio.sleep(0.1)
            assert time.monotonic() - started >= 2.5
            yield {"type": "history_state", "messages": [], "enabled_skills": []}
            yield {"type": "done", "rounds": 1}

        monkeypatch.setattr(router_module, "iter_agent_events", bulk_dict_stream)

        response = await router_module.run_agent_stream(
            router_module.AgentRunRequest(file_ids=["file-a"], question="压测批量落库")
        )
        # 校验真实 MySQL 上缺失父行时外键 1452 转 LookupError
        with pytest.raises(LookupError):
            await store.append_event(str(uuid4()), "t-miss", "token", {"text": "x"})

        sql_statements.clear()
        insert_tx_count = 0

        sse_events = [
            router_module._parse_sse_event(chunk)
            async for chunk in response.body_iterator
        ]
        sse_events = [ev for ev in sse_events if ev]
        conv_event = next(ev for ev in sse_events if ev["type"] == "conversation")
        cid = conv_event["conversation_id"]

        # 实时 SSE 仍逐条推送全部 2,000 thinking + 1,000 token
        assert sum(1 for ev in sse_events if ev["type"] == "thinking") == 2000
        assert sum(1 for ev in sse_events if ev["type"] == "token") == 1000
        assert any(ev["type"] == "done" for ev in sse_events)

        # DB 中 delta 批量落库：INSERT 执行/事务次数从 3,000 降至 <= 25（降幅 >= 99%）
        async with temp_factory() as session:
            event_rows = (
                await session.execute(
                    select(AgentConversationEvent)
                    .where(AgentConversationEvent.conversation_id == cid)
                    .order_by(AgentConversationEvent.event_id)
                )
            ).scalars().all()

        thinking_rows = [r for r in event_rows if r.event_type == "thinking"]
        token_rows = [r for r in event_rows if r.event_type == "token"]
        assert "".join(r.payload["text"] for r in thinking_rows) == expected_thinking
        assert "".join(r.payload["text"] for r in token_rows) == expected_token
        assert len(thinking_rows) + len(token_rows) <= 25
        assert insert_tx_count <= 25

        # 核对整个流式过程中没有任何 SELECT ... FOR UPDATE；updated_at 仅在轮末更新一次
        assert all("FOR UPDATE" not in sql.upper() for sql in sql_statements)
        conv_updates = [
            sql for sql in sql_statements
            if sql.lstrip().upper().startswith("UPDATE AGENT_CONVERSATION SET UPDATED_AT")
        ]
        assert len(conv_updates) == 1, conv_updates + [sql for sql in sql_statements if "AGENT_CONVERSATION" in sql.upper()]
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()
