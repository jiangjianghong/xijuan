"""Bug 48：Agent 多实例 MySQL 原子租约锁、UUID 归一化、心跳 fencing 与全局会话限流测试。"""

from __future__ import annotations

import asyncio
import multiprocessing
import secrets
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, text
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
from service import init_service
from utils.config import AgentConfig, get_config
from xijuan_agent import router as router_module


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

        async def execute(self, statement):
            return self.session.execute(statement)

        async def scalar(self, statement):
            return self.session.scalar(statement)

        async def get(self, model, key):
            return self.session.get(model, key)

        async def commit(self):
            self.session.commit()

    monkeypatch.setattr(store, "get_session_factory", lambda: SessionAdapter)
    monkeypatch.setattr(router_module, "get_session_factory", lambda: _fake_file_session())
    yield SessionAdapter
    engine.dispose()


def _make_agent_config(*, ttl: int = 60, max_active_sessions: int = 20):
    return SimpleNamespace(
        agent=AgentConfig(
            base_url="http://agent.test/v1",
            model="test-model",
            turn_lock_ttl_seconds=ttl,
            max_active_sessions=max_active_sessions,
        )
    )


def test_agent_config_turn_lease_defaults_and_bounds():
    cfg = AgentConfig()
    assert cfg.turn_lock_ttl_seconds == 60
    assert cfg.max_active_sessions == 20

    assert AgentConfig(turn_lock_ttl_seconds=20, max_active_sessions=1).turn_lock_ttl_seconds == 20
    assert AgentConfig(turn_lock_ttl_seconds=300, max_active_sessions=500).max_active_sessions == 500

    with pytest.raises(ValidationError):
        AgentConfig(turn_lock_ttl_seconds=19)
    with pytest.raises(ValidationError):
        AgentConfig(turn_lock_ttl_seconds=301)
    with pytest.raises(ValidationError):
        AgentConfig(max_active_sessions=0)
    with pytest.raises(ValidationError):
        AgentConfig(max_active_sessions=501)


def test_agent_run_request_validates_and_normalizes_uuid():
    raw_uuid = str(uuid4())
    req = router_module.AgentRunRequest(
        file_ids=["file-a"],
        question="测试归一化",
        conversation_id=f"  {raw_uuid.upper()}  ",
    )
    assert req.conversation_id == raw_uuid.lower()

    # 32 位无连字符 UUID 也归一化为小写 36 位标准形式
    compact = raw_uuid.replace("-", "").upper()
    req_compact = router_module.AgentRunRequest(
        file_ids=["file-a"], question="无连字符", conversation_id=compact,
    )
    assert req_compact.conversation_id == raw_uuid.lower()

    # None 合法（首轮）
    assert router_module.AgentRunRequest(file_ids=["file-a"], question="首轮").conversation_id is None

    for bad_id in ("conversation-1", "", "   ", "not-a-uuid", 12345):
        with pytest.raises(ValidationError):
            router_module.AgentRunRequest(
                file_ids=["file-a"], question="非法 ID", conversation_id=bad_id,
            )


@pytest.mark.asyncio
async def test_e17_first_turn_acquires_lease_before_sse_and_blocks_followup(
    sqlite_conv_db, monkeypatch,
):
    """回归 E17：首轮未结束时立刻拿着首帧 SSE 的 conversation_id 续聊必返回 HTTP 409。"""
    monkeypatch.setattr(router_module, "get_config", lambda: _make_agent_config())
    release_first_turn = asyncio.Event()

    async def slow_stream(*_args):
        yield 'data: {"type":"token","text":"首轮进行中"}\n\n'
        await release_first_turn.wait()
        yield 'data: {"type":"history_state","messages":[],"enabled_skills":[]}\n\n'
        yield 'data: {"type":"done","rounds":1}\n\n'

    monkeypatch.setattr(router_module, "stream_agent", slow_stream)

    first_resp = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="首轮提问")
    )
    iterator = first_resp.body_iterator
    first_chunk = await iterator.__anext__()
    first_event = router_module._parse_sse_event(first_chunk)
    assert first_event["type"] == "conversation"
    cid = first_event["conversation_id"]
    assert cid == cid.lower()

    # 首帧返回时数据库里必须已带租约
    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, cid)
        assert row.active_turn_id is not None
        assert row.turn_lock_owner == store.INSTANCE_ID
        assert row.turn_lock_expires_at is not None

    # 立刻携带该 conversation_id 续聊应返回 409
    with pytest.raises(HTTPException) as exc_info:
        await router_module.run_agent_stream(
            router_module.AgentRunRequest(
                file_ids=["file-a"], question="抢跑续聊", conversation_id=cid,
            )
        )
    assert exc_info.value.status_code == 409

    # 首轮结束后租约清零，续聊恢复 200
    release_first_turn.set()
    _ = [chunk async for chunk in iterator]

    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, cid)
        assert row.active_turn_id is None
        assert row.turn_lock_owner is None
        assert row.turn_lock_expires_at is None

    async def fast_stream(*_args):
        yield 'data: {"type":"done","rounds":0}\n\n'

    monkeypatch.setattr(router_module, "stream_agent", fast_stream)
    followup_resp = await router_module.run_agent_stream(
        router_module.AgentRunRequest(
            file_ids=["file-a"], question="正常续聊", conversation_id=cid,
        )
    )
    _ = [chunk async for chunk in followup_resp.body_iterator]


@pytest.mark.asyncio
async def test_n12_case_variants_cannot_bypass_lease_lock(sqlite_conv_db, monkeypatch):
    """回归 N12：大小写 UUID 变体经归一化后互斥（1 个成功、1 个 409）。"""
    monkeypatch.setattr(router_module, "get_config", lambda: _make_agent_config())
    turn = await store.begin_turn(None, "初始会话")
    cid_lower = turn["conversation_id"].lower()
    cid_upper = cid_lower.upper()

    # 直接调用 service 层也归一化互斥
    assert await store.try_acquire_turn_lease(cid_lower, "t1", "owner-a", 60) is True
    assert await store.try_acquire_turn_lease(cid_upper, "t2", "owner-b", 60) is False
    assert await store.release_turn_lease(cid_upper, "t1") is True

    # 路由层大小写变体互斥
    block = asyncio.Event()

    async def slow_stream(*_args):
        yield 'data: {"type":"token","text":"running"}\n\n'
        await block.wait()
        yield 'data: {"type":"done","rounds":1}\n\n'

    monkeypatch.setattr(router_module, "stream_agent", slow_stream)

    req_lower = router_module.AgentRunRequest(
        file_ids=["file-a"], question="小写", conversation_id=cid_lower,
    )
    req_upper = router_module.AgentRunRequest(
        file_ids=["file-a"], question="大写", conversation_id=cid_upper,
    )

    resp1 = await router_module.run_agent_stream(req_lower)
    with pytest.raises(HTTPException) as exc_info:
        await router_module.run_agent_stream(req_upper)
    assert exc_info.value.status_code == 409

    block.set()
    _ = [chunk async for chunk in resp1.body_iterator]


@pytest.mark.asyncio
async def test_global_max_active_sessions_returns_429(sqlite_conv_db, monkeypatch):
    """设 max_active_sessions=2 时，第 3 路活跃请求返回 HTTP 429；过期租约不计入。"""
    monkeypatch.setattr(
        router_module, "get_config", lambda: _make_agent_config(max_active_sessions=2),
    )

    # 先种一条已过期租约，不应占用并发额度
    expired = await store.begin_turn(None, "已过期会话")
    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, expired["conversation_id"])
        row.active_turn_id = "old-turn"
        row.turn_lock_owner = "dead-worker"
        row.turn_lock_expires_at = datetime.now() - timedelta(seconds=10)
        await session.commit()

    gate = asyncio.Event()

    async def slow_stream(*_args):
        yield 'data: {"type":"token","text":"ok"}\n\n'
        await gate.wait()
        yield 'data: {"type":"done","rounds":0}\n\n'

    monkeypatch.setattr(router_module, "stream_agent", slow_stream)

    resp1 = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="会话1")
    )
    resp2 = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="会话2")
    )
    assert await store.count_active_sessions() == 2

    with pytest.raises(HTTPException) as exc_info:
        await router_module.run_agent_stream(
            router_module.AgentRunRequest(file_ids=["file-a"], question="会话3")
        )
    assert exc_info.value.status_code == 429

    # 释放一个会话后恢复允许受理
    gate.set()
    _ = [chunk async for chunk in resp1.body_iterator]
    assert await store.count_active_sessions() == 1
    resp3 = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="会话3重试")
    )
    _ = [chunk async for chunk in resp2.body_iterator]
    _ = [chunk async for chunk in resp3.body_iterator]
    assert await store.count_active_sessions() == 0


@pytest.mark.asyncio
async def test_missing_uuid_followup_returns_404(sqlite_conv_db, monkeypatch):
    monkeypatch.setattr(router_module, "get_config", lambda: _make_agent_config())
    with pytest.raises(HTTPException) as exc_info:
        await router_module.run_agent_stream(
            router_module.AgentRunRequest(
                file_ids=["file-a"], question="不存在的会话", conversation_id=str(uuid4()),
            )
        )
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_first_frame_unexpected_exception_releases_lease(sqlite_conv_db, monkeypatch):
    """首帧 send 抛任意非 OSError/CancelledError 异常时，finally 仍须释放租约。"""
    monkeypatch.setattr(router_module, "get_config", lambda: _make_agent_config())
    turn = await store.begin_turn(None, "首帧异常测试")
    cid = turn["conversation_id"]

    async def fake_stream(*_args):
        yield 'data: {"type":"done","rounds":0}\n\n'

    monkeypatch.setattr(router_module, "stream_agent", fake_stream)
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="触发异常", conversation_id=cid)
    )

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def broken_send(message):
        if message["type"] == "http.response.start":
            raise RuntimeError("unexpected transport failure")

    scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "method": "POST", "path": "/agent/stream", "headers": []}
    with pytest.raises(RuntimeError, match="unexpected transport failure"):
        await response(scope, receive, broken_send)

    # 租约必须已被释放，新轮次可立即抢占
    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, cid)
        assert row.active_turn_id is None
        assert row.turn_lock_owner is None
        assert row.turn_lock_expires_at is None

    assert await store.try_acquire_turn_lease(cid, "new-turn", "owner-next", 60) is True
    assert await store.release_turn_lease(cid, "new-turn") is True


@pytest.mark.asyncio
async def test_heartbeat_cancels_stream_when_lease_lost_without_clobbering_new_owner(
    sqlite_conv_db, monkeypatch,
):
    """后台心跳续约发现 rowcount==0 时主动取消当前轮，且不误释新持有者的租约。"""
    monkeypatch.setattr(router_module, "get_config", lambda: _make_agent_config(ttl=60))
    orig_heartbeat = store.turn_lease_heartbeat

    async def fast_heartbeat(cid, tid, owner, ttl, on_lost, **_kw):
        return await orig_heartbeat(cid, tid, owner, ttl, on_lost, interval_seconds=0.05)

    monkeypatch.setattr(store, "turn_lease_heartbeat", fast_heartbeat)

    turn = await store.begin_turn(None, "心跳丢锁测试")
    cid = turn["conversation_id"]
    stream_started = asyncio.Event()

    async def never_ending_stream(*_args):
        yield 'data: {"type":"token","text":"running"}\n\n'
        stream_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(router_module, "stream_agent", never_ending_stream)
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="长任务", conversation_id=cid)
    )

    async def consume():
        return [chunk async for chunk in response.body_iterator]

    consumer = asyncio.create_task(consume())
    await stream_started.wait()

    # 模拟租约被其他实例接管（替换为新的 active_turn_id 与 owner）
    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, cid)
        row.active_turn_id = "new-owner-turn"
        row.turn_lock_owner = "other-instance"
        row.turn_lock_expires_at = datetime.now() + timedelta(seconds=60)
        await session.commit()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=3.0)

    # 确认旧轮取消收尾没有误删新持有者的租约
    async with sqlite_conv_db() as session:
        row = await session.get(AgentConversation, cid)
        assert row.active_turn_id == "new-owner-turn"
        assert row.turn_lock_owner == "other-instance"


def _multiprocess_acquire_worker(temp_db: str, cid: str, turn_id: str, owner: str, barrier, queue):
    """独立子进程：不共享任何进程内存，直连同一临时 MySQL 库执行原子抢锁。"""
    import asyncio as _asyncio

    async def _run():
        engine = create_async_engine(
            build_mysql_url(database=temp_db),
            pool_size=2,
            max_overflow=0,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        from service import agent_conversation_service as _store

        _store.get_session_factory = lambda: factory
        try:
            barrier.wait(timeout=15)
            acquired = await _store.try_acquire_turn_lease(cid, turn_id, owner, 60)
            queue.put((owner, turn_id, acquired))
        finally:
            await engine.dispose()

    _asyncio.run(_run())


@pytest.mark.anyio
async def test_mysql_migration_multiprocess_mutex_and_fencing(monkeypatch):
    """真实临时隔离 MySQL 库：schema v7 迁移、跨进程抢锁互斥、崩溃过期接管与 fencing 防误删。"""
    temp_db = f"xijuan_test_agent_lease_{secrets.token_hex(4)}"
    cfg = deepcopy(get_config())
    cfg.mysql.database = temp_db
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)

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
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False,
        )
        monkeypatch.setattr(init_service, "get_engine", lambda: temp_engine)
        monkeypatch.setattr(init_service, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(store, "get_session_factory", lambda: temp_factory)

        # 模拟旧版 schema v6（删掉 3 列与索引，schema_meta 设为 6:00000000）
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP INDEX `ix_agent_conv_lock_exp` ON `agent_conversation`"))
            await conn.execute(
                text(
                    "ALTER TABLE `agent_conversation` "
                    "DROP COLUMN `active_turn_id`, "
                    "DROP COLUMN `turn_lock_owner`, "
                    "DROP COLUMN `turn_lock_expires_at`"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO `schema_meta` (`meta_key`, `meta_value`) "
                    "VALUES ('schema_version', '6:00000000')"
                )
            )

        assert init_service.CURRENT_SCHEMA_VERSION == 7
        await init_service.init_database()

        async with temp_engine.begin() as conn:
            meta_ver = (
                await conn.execute(
                    text("SELECT `meta_value` FROM `schema_meta` WHERE `meta_key` = 'schema_version'")
                )
            ).scalar()
            assert meta_ver == init_service.build_schema_version_tag()
            assert int(str(meta_ver).split(":", 1)[0]) == 7

            cols = {
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = :db AND TABLE_NAME = 'agent_conversation'"
                        ),
                        {"db": temp_db},
                    )
                ).fetchall()
            }
            assert {"active_turn_id", "turn_lock_owner", "turn_lock_expires_at"} <= cols

            indexes = {
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT INDEX_NAME FROM information_schema.STATISTICS "
                            "WHERE TABLE_SCHEMA = :db AND TABLE_NAME = 'agent_conversation'"
                        ),
                        {"db": temp_db},
                    )
                ).fetchall()
            }
            assert "ix_agent_conv_lock_exp" in indexes

        # 1) 首轮带租约 INSERT（验证 MySQL DATE_ADD(NOW(), INTERVAL :ttl SECOND) 正常工作）
        preset_cid = str(uuid4())
        preset_tid = str(uuid4())
        created = await store.begin_turn(
            None,
            "MySQL 首轮带租约",
            new_conversation_id=preset_cid,
            turn_id=preset_tid,
            lease_owner="inst-init",
            lease_ttl_seconds=60,
        )
        assert created["conversation_id"] == preset_cid
        assert created["turn_id"] == preset_tid
        assert await store.count_active_sessions() == 1
        assert await store.release_turn_lease(preset_cid, preset_tid) is True
        assert await store.count_active_sessions() == 0

        # 2) 跨进程多实例同时抢同一 conversation_id：恰好 1 成功、1 失败
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        queue = ctx.Queue()
        p1 = ctx.Process(
            target=_multiprocess_acquire_worker,
            args=(temp_db, preset_cid, "proc-turn-1", "proc-1", barrier, queue),
        )
        p2 = ctx.Process(
            target=_multiprocess_acquire_worker,
            args=(temp_db, preset_cid, "proc-turn-2", "proc-2", barrier, queue),
        )
        p1.start()
        p2.start()
        p1.join(timeout=30)
        p2.join(timeout=30)
        assert p1.exitcode == 0 and p2.exitcode == 0
        results = [queue.get(timeout=5), queue.get(timeout=5)]
        winners = [item for item in results if item[2] is True]
        losers = [item for item in results if item[2] is False]
        assert len(winners) == 1
        assert len(losers) == 1
        winner_owner, winner_tid, _ = winners[0]

        # 3) 崩溃过期自动恢复 + fencing 防旧轮误删新锁
        async with temp_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE agent_conversation "
                    "SET turn_lock_expires_at = DATE_SUB(NOW(), INTERVAL 5 SECOND) "
                    "WHERE conversation_id = :cid"
                ),
                {"cid": preset_cid},
            )
        assert await store.count_active_sessions() == 0
        assert await store.try_acquire_turn_lease(preset_cid, "new-turn", "inst-new", 60) is True
        # 旧 turn_id 尝试释放必须返回 False 且不得清掉新锁
        assert await store.release_turn_lease(preset_cid, winner_tid) is False
        assert await store.renew_turn_lease(preset_cid, winner_tid, winner_owner, 60) is False
        # 新 turn_id 续约与释放均成功
        assert await store.renew_turn_lease(preset_cid, "new-turn", "inst-new", 60) is True
        assert await store.release_turn_lease(preset_cid, "new-turn") is True
        assert await store.count_active_sessions() == 0
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()
