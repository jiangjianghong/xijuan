"""Bug 52：Agent 过期清理同序防死锁、复合索引迁移、详情游标分页、model_state 裁剪与删除接口测试。"""

from __future__ import annotations

import asyncio
import secrets
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from model.database import build_mysql_url
from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
    Base,
)
from service import agent_conversation_retention_service as retention
from service import agent_conversation_service as store
from service import init_service
from utils.config import get_config
from xijuan_agent import router as router_module


def _build_sqlite_session_factory(engine):
    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    AgentConversation.__table__.create(engine)
    AgentConversationEvent.__table__.create(engine)
    AgentConversationAttachment.__table__.create(engine)

    class SessionAdapter:
        def __init__(self):
            self.session = None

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

        async def flush(self):
            self.session.flush()

        async def commit(self):
            self.session.commit()

        async def rollback(self):
            self.session.rollback()

    return SessionAdapter


@pytest.fixture
def sqlite_fk_db(monkeypatch):
    engine = create_engine("sqlite://")
    factory = _build_sqlite_session_factory(engine)
    monkeypatch.setattr(store, "get_session_factory", lambda: factory)
    monkeypatch.setattr(retention, "get_session_factory", lambda: factory)
    store._LOCAL_ACTIVE_LEASES.clear()
    yield factory, engine
    store._LOCAL_ACTIVE_LEASES.clear()
    engine.dispose()


def _make_conv(
    cid: str,
    updated_at: datetime,
    *,
    turn_lock_expires_at: datetime | None = None,
    active_turn_id: str | None = None,
    turn_lock_owner: str | None = None,
    messages: list | None = None,
) -> AgentConversation:
    return AgentConversation(
        conversation_id=cid,
        title=f"会话-{cid[:8]}",
        title_edited=False,
        title_generation_count=0,
        question_count=1,
        questions=["q"],
        messages=messages if messages is not None else [],
        file_ids=[],
        context_usage=None,
        active_turn_id=active_turn_id,
        turn_lock_owner=turn_lock_owner,
        turn_lock_expires_at=turn_lock_expires_at,
        created_at=updated_at,
        updated_at=updated_at,
    )


@pytest.mark.asyncio
async def test_cleanup_batches_250_expired_with_sleep_and_cascade(sqlite_fk_db, monkeypatch):
    """预置 250 条过期会话：单批最多删 100 条、执行 3 批独立事务并触发级联删除。"""
    factory, _engine = sqlite_fk_db
    now = datetime.now()
    expired_at = now - timedelta(days=35)
    active_at = now - timedelta(days=35)

    async with factory() as session:
        rows = [
            _make_conv(f"exp-{i:04d}", expired_at)
            for i in range(250)
        ]
        # 1 条时间已过期但持有未过期租约，绝不能被误删
        rows.append(
            _make_conv(
                "locked-exp",
                active_at,
                active_turn_id="turn-live",
                turn_lock_owner="inst-live",
                turn_lock_expires_at=now + timedelta(seconds=120),
            )
        )
        session.session.add_all(rows)
        session.session.add(
            AgentConversationEvent(
                conversation_id="exp-0001",
                turn_id="t1",
                event_type="message",
                payload={"role": "user", "text": "old"},
                created_at=expired_at,
            )
        )
        session.session.add(
            AgentConversationAttachment(
                conversation_id="exp-0001",
                turn_id="t1",
                tool_call_id="c1",
                file_id="f1",
                page_num=1,
                mime_type="image/png",
                image_bytes=b"png-bytes",
                created_at=expired_at,
            )
        )
        await session.commit()

    commits = 0
    sleeps: list[float] = []

    class _CountingFactory:
        def __call__(self):
            inner = factory()

            class _Wrap:
                async def __aenter__(self_inner):
                    self_inner._s = await inner.__aenter__()
                    self_inner.session = self_inner._s.session
                    return self_inner

                async def __aexit__(self_inner, *args):
                    return await inner.__aexit__(*args)

                async def execute(self_inner, stmt):
                    return await self_inner._s.execute(stmt)

                async def commit(self_inner):
                    nonlocal commits
                    commits += 1
                    return await self_inner._s.commit()

                async def rollback(self_inner):
                    return await self_inner._s.rollback()

            return _Wrap()

    async def _fake_sleep(seconds: float):
        sleeps.append(seconds)

    monkeypatch.setattr(retention, "get_session_factory", lambda: _CountingFactory())
    monkeypatch.setattr(retention.asyncio, "sleep", _fake_sleep)

    deleted = await retention.cleanup_expired_agent_conversations(now=now)
    assert deleted == 250
    assert commits == 3
    assert sleeps == [0.05, 0.05]

    async with factory() as session:
        remaining = (
            await session.execute(select(AgentConversation.conversation_id))
        ).scalars().all()
        events = (await session.execute(select(AgentConversationEvent))).scalars().all()
        attachments = (
            await session.execute(select(AgentConversationAttachment))
        ).scalars().all()
    assert remaining == ["locked-exp"]
    assert events == []
    assert attachments == []


@pytest.mark.asyncio
async def test_cleanup_double_checks_local_active_lease_and_avoids_infinite_loop(sqlite_fk_db):
    """DB 租约虽过期但本进程内存租约活跃时跳过，且满批全跳过时游标推进不死循环。"""
    factory, _engine = sqlite_fk_db
    now = datetime(2026, 12, 24, 12, 0)
    expired_at = now - timedelta(days=40)
    db_expired_lease = now - timedelta(seconds=10)

    async with factory() as session:
        session.session.add_all(
            [
                _make_conv(
                    f"local-{i:04d}",
                    expired_at,
                    active_turn_id=f"turn-{i}",
                    turn_lock_owner=store.INSTANCE_ID,
                    turn_lock_expires_at=db_expired_lease,
                )
                for i in range(100)
            ]
            + [_make_conv("zzz-free", expired_at)]
        )
        await session.commit()

    for i in range(100):
        store.register_local_active_lease(f"local-{i:04d}", f"turn-{i}", 60)

    deleted = await retention.cleanup_expired_agent_conversations(now=now)
    assert deleted == 1

    async with factory() as session:
        remaining = (
            await session.execute(select(AgentConversation.conversation_id))
        ).scalars().all()
    assert "zzz-free" not in remaining
    assert len(remaining) == 100

    # 释放本进程租约后可正常清理
    for i in range(100):
        store.unregister_local_active_lease(f"local-{i:04d}", f"turn-{i}")
    assert await retention.cleanup_expired_agent_conversations(now=now) == 100


@pytest.mark.asyncio
async def test_model_state_keeps_only_latest_and_detail_pagination_filters_state(sqlite_fk_db):
    """20 轮对话仅保留最新 1 份 model_state，详情接口过滤 model_state 且支持游标分页。"""
    factory, _engine = sqlite_fk_db
    turn = await store.begin_turn(None, "初始化会话")
    cid = turn["conversation_id"]

    event_ids: list[int] = []
    for round_idx in range(1, 21):
        tid = f"turn-{round_idx:02d}"
        user_ev = await store.append_event(
            cid, tid, "message", {"role": "user", "text": f"问题{round_idx}"},
        )
        event_ids.append(user_ev["event_id"])
        await store.append_event(
            cid,
            tid,
            "model_state",
            {
                "messages": [{"role": "user", "content": f"state-{round_idx}"}],
                "enabled_skills": [{"name": "skill-a"}],
            },
        )
        ans_ev = await store.append_event(
            cid, tid, "token", {"round": 1, "text": f"回答{round_idx}"},
        )
        event_ids.append(ans_ev["event_id"])

    # DB 内仅保留最新 1 份 model_state
    async with factory() as session:
        state_rows = (
            await session.execute(
                select(AgentConversationEvent).where(
                    AgentConversationEvent.conversation_id == cid,
                    AgentConversationEvent.event_type == "model_state",
                )
            )
        ).scalars().all()
    assert len(state_rows) == 1
    assert state_rows[0].payload["messages"][0]["content"] == "state-20"
    assert (await store.get_model_state(cid))["messages"][0]["content"] == "state-20"

    # 默认详情不包含任何 model_state
    detail = await store.get_conversation(cid)
    assert all(ev["type"] != "model_state" for ev in detail["history"])
    assert [ev["event_id"] for ev in detail["history"]] == event_ids
    assert detail["has_more"] is False
    assert detail["next_cursor"] is None

    # 游标分页：每页 15 条，从后往前翻完 40 条展示事件
    collected: list[int] = []
    cursor = None
    pages = 0
    while True:
        page = await router_module.get_agent_conversation(
            cid, before_event_id=cursor, limit=15,
        )
        pages += 1
        assert all(ev["type"] != "model_state" for ev in page["history"])
        page_ids = [ev["event_id"] for ev in page["history"]]
        assert page_ids == sorted(page_ids)
        collected = page_ids + collected
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        cursor = page["next_cursor"]

    assert pages == 3
    assert collected == event_ids


@pytest.mark.asyncio
async def test_migrate_legacy_agent_conversations_cursor_batches_200(sqlite_fk_db):
    """存量迁移按主键游标 LIMIT 200 分批提交（205 条旧会话分 2 批）。"""
    factory, _engine = sqlite_fk_db
    base_time = datetime(2026, 12, 1, 9, 0)
    async with factory() as session:
        session.session.add_all(
            [
                _make_conv(
                    f"legacy-{i:04d}",
                    base_time,
                    messages=[{"role": "user", "text": f"Q{i}"}],
                )
                for i in range(205)
            ]
        )
        await session.commit()

    commits = 0
    async with factory() as session:
        orig_commit = session.commit

        async def _count_commit():
            nonlocal commits
            commits += 1
            return await orig_commit()

        session.commit = _count_commit
        migrated = await store.migrate_legacy_agent_conversations(session)
        assert migrated == 205
        assert commits == 2
        assert await store.migrate_legacy_agent_conversations(session) == 0


@pytest.mark.asyncio
async def test_delete_conversation_endpoint_handles_409_404_and_cascade_200(sqlite_fk_db):
    """DELETE /agent/conversations/{id}：活跃返 409、不存在返 404、空闲级联删除返 200。"""
    factory, _engine = sqlite_fk_db
    created = await store.begin_turn(None, "待删除会话")
    cid = created["conversation_id"]
    tid = created["turn_id"]
    await store.append_event(cid, tid, "message", {"role": "user", "text": "hello"})
    await store.append_attachment(cid, tid, "c1", "f1", 1, "image/png", b"img")

    # 1) 不存在返回 404
    with pytest.raises(HTTPException) as not_found_exc:
        await router_module.delete_agent_conversation(str(uuid4()))
    assert not_found_exc.value.status_code == 404

    # 2) 持有活跃未过期租约返回 409，数据完整保留
    assert await store.try_acquire_turn_lease(cid, "active-turn", "inst-1", 60) is True
    with pytest.raises(HTTPException) as busy_exc:
        await router_module.delete_agent_conversation(cid.upper())
    assert busy_exc.value.status_code == 409
    assert "正在生成" in busy_exc.value.detail
    assert await store.conversation_exists(cid) is True

    # 3) 释放租约后允许删除并级联清除子表
    assert await store.release_turn_lease(cid, "active-turn") is True
    res = await router_module.delete_agent_conversation(cid.upper())
    assert res == {"deleted": True, "conversation_id": cid}

    async with factory() as session:
        assert await session.get(AgentConversation, cid) is None
        assert (await session.execute(select(AgentConversationEvent))).scalars().all() == []
        assert (
            await session.execute(select(AgentConversationAttachment))
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_run_init_does_not_call_retention_cleanup_synchronously(monkeypatch):
    """run_init 不再同步阻塞执行过期会话清理。"""
    called = {"cleanup": False}

    async def _noop(*_args, **_kwargs):
        return None

    async def _forbidden_cleanup(*_args, **_kwargs):
        called["cleanup"] = True
        raise AssertionError("启动时不应同步执行 cleanup_expired_agent_conversations")

    class _DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(init_service, "init_database", _noop)
    monkeypatch.setattr(init_service, "run_in_milvus_executor", _noop)
    monkeypatch.setattr(init_service, "get_session_factory", lambda: _DummySession)
    monkeypatch.setattr(init_service, "recover_abnormal_status", _noop)
    monkeypatch.setattr(init_service, "cleanup_garbage_data", _noop)
    monkeypatch.setattr(init_service, "cleanup_orphan_pdfs", _noop)
    monkeypatch.setattr(retention, "cleanup_expired_agent_conversations", _forbidden_cleanup)

    import service.analysis_task_store as ats
    import service.invocation_log_service as ils
    import service.retention_service as pdf_ret

    monkeypatch.setattr(ats, "recover_interrupted_tasks", _noop)
    monkeypatch.setattr(ils, "recover_interrupted_logs", _noop)
    monkeypatch.setattr(pdf_ret, "enforce_pdf_retention", _noop)

    await init_service.run_init()
    assert called["cleanup"] is False


@pytest.mark.anyio
async def test_mysql_v8_indexes_explain_and_deadlock_stress(monkeypatch):
    """真实隔离临时 MySQL 库：v8 三索引迁移、EXPLAIN 命中、CASCADE 外键与并发清理零 1213 死锁。"""
    temp_db = f"xijuan_test_agent_ret_{secrets.token_hex(4)}"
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
            pool_size=16,
            max_overflow=8,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False,
        )
        monkeypatch.setattr(init_service, "get_engine", lambda: temp_engine)
        monkeypatch.setattr(init_service, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(store, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(retention, "get_session_factory", lambda: temp_factory)

        # 模拟旧 schema v7（删除 3 个新复合索引并把 schema_meta 置为 7:00000000）
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP INDEX `idx_ac_updated_created_id` ON `agent_conversation`"))
            await conn.execute(text("DROP INDEX `idx_ace_conv_type_event` ON `agent_conversation_event`"))
            await conn.execute(text("DROP INDEX `idx_ace_conv_turn_type` ON `agent_conversation_event`"))
            await conn.execute(
                text(
                    "INSERT INTO `schema_meta` (`meta_key`, `meta_value`) "
                    "VALUES ('schema_version', '7:00000000')"
                )
            )

        assert init_service.CURRENT_SCHEMA_VERSION == 8
        await init_service.init_database()

        async with temp_engine.begin() as conn:
            meta_ver = (
                await conn.execute(
                    text("SELECT `meta_value` FROM `schema_meta` WHERE `meta_key` = 'schema_version'")
                )
            ).scalar()
            assert meta_ver == init_service.build_schema_version_tag()
            assert int(str(meta_ver).split(":", 1)[0]) == 8

            # 校验 3 个复合索引存在且列顺序准确
            rows = (
                await conn.execute(
                    text(
                        "SELECT TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX, COLUMN_NAME "
                        "FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = :db "
                        "  AND TABLE_NAME IN ('agent_conversation', 'agent_conversation_event') "
                        "ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"
                    ),
                    {"db": temp_db},
                )
            ).fetchall()
            actual_indexes: dict[tuple[str, str], list[str]] = {}
            for tbl, idx, _seq, col in rows:
                actual_indexes.setdefault((tbl, idx), []).append(col)
            assert actual_indexes[("agent_conversation", "idx_ac_updated_created_id")] == [
                "updated_at", "created_at", "conversation_id",
            ]
            assert actual_indexes[("agent_conversation_event", "idx_ace_conv_type_event")] == [
                "conversation_id", "event_type", "event_id",
            ]
            assert actual_indexes[("agent_conversation_event", "idx_ace_conv_turn_type")] == [
                "conversation_id", "turn_id", "event_type",
            ]

            # 校验 ON DELETE CASCADE 外键存在
            fk_rows = (
                await conn.execute(
                    text(
                        "SELECT TABLE_NAME, DELETE_RULE "
                        "FROM information_schema.REFERENTIAL_CONSTRAINTS "
                        "WHERE CONSTRAINT_SCHEMA = :db "
                        "  AND TABLE_NAME IN ('agent_conversation_event', 'agent_conversation_attachment') "
                        "  AND REFERENCED_TABLE_NAME = 'agent_conversation'"
                    ),
                    {"db": temp_db},
                )
            ).fetchall()
            fk_map = {tbl: rule for tbl, rule in fk_rows}
            assert fk_map == {
                "agent_conversation_event": "CASCADE",
                "agent_conversation_attachment": "CASCADE",
            }

            # 写入 10,000 行合成数据（与 test_file_queries_and_indexes.py 同规模）供 EXPLAIN 验证
            now_dt = datetime.now()
            for start in range(0, 10000, 1000):
                conv_params = [
                    {
                        "cid": f"explain-cid-{i:04d}",
                        "title": f"标题{i}",
                        "ts": now_dt - timedelta(minutes=i),
                    }
                    for i in range(start, start + 1000)
                ]
                await conn.execute(
                    text(
                        "INSERT INTO agent_conversation "
                        "(conversation_id, title, title_edited, title_generation_count, "
                        "question_count, questions, messages, file_ids, created_at, updated_at) "
                        "VALUES (:cid, :title, 0, 0, 1, JSON_ARRAY('q'), JSON_ARRAY(), JSON_ARRAY(), :ts, :ts)"
                    ),
                    conv_params,
                )
            ev_params = []
            # 多会话事件分布，模拟真实生产数据（避免单会话 100% 选择率导致优化器选聚簇主键）
            for cid_i in range(1, 21):
                cid_val = f"explain-cid-{cid_i:04d}"
                for turn_i in range(40):
                    tid = f"turn-{turn_i:03d}"
                    for ev_type in ("message", "token", "tool_call", "done", "model_state"):
                        ev_params.append(
                            {
                                "cid": cid_val,
                                "tid": tid,
                                "etype": ev_type,
                                "ts": now_dt,
                            }
                        )
            await conn.execute(
                text(
                    "INSERT INTO agent_conversation_event "
                    "(conversation_id, turn_id, event_type, payload, created_at) "
                    "VALUES (:cid, :tid, :etype, JSON_OBJECT('k', 'v'), :ts)"
                ),
                ev_params,
            )
            await conn.execute(text("ANALYZE TABLE agent_conversation, agent_conversation_event"))

            exp_list = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT conversation_id, title, created_at, updated_at "
                        "FROM agent_conversation "
                        "ORDER BY updated_at DESC, created_at DESC, conversation_id DESC LIMIT 30"
                    )
                )
            ).mappings().all()
            assert exp_list[0]["key"] == "idx_ac_updated_created_id", exp_list
            assert "filesort" not in (exp_list[0]["Extra"] or "").lower(), exp_list

            exp_state = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT * FROM agent_conversation_event "
                        "WHERE conversation_id = 'explain-cid-0001' AND event_type = 'model_state' "
                        "ORDER BY event_id DESC LIMIT 1"
                    )
                )
            ).mappings().all()
            assert exp_state[0]["key"] == "idx_ace_conv_type_event", exp_state
            assert "filesort" not in (exp_state[0]["Extra"] or "").lower(), exp_state

            exp_turn = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT * FROM agent_conversation_event "
                        "WHERE conversation_id = 'explain-cid-0001' "
                        "AND turn_id = 'turn-010' AND event_type = 'done' LIMIT 1"
                    )
                )
            ).mappings().all()
            assert exp_turn[0]["key"] == "idx_ace_conv_turn_type", exp_turn

            exp_detail = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT * FROM agent_conversation_event "
                        "WHERE conversation_id = 'explain-cid-0001' "
                        "AND event_type != 'model_state' "
                        "ORDER BY event_id DESC LIMIT 201"
                    )
                )
            ).mappings().all()
            assert exp_detail[0]["key"] in {
                "ix_agent_conversation_event_order",
                "idx_ace_conv_type_event",
            }, exp_detail
            assert "filesort" not in (exp_detail[0]["Extra"] or "").lower(), exp_detail

        # 反向锁序死锁压测：50 条临界过期会话，2 个清理协程 + 10 个续聊写入协程交叉并发
        stress_now = datetime.now()
        cutoff_expired = stress_now - timedelta(days=31)
        stress_cids = [f"stress-{i:03d}" for i in range(50)]
        protected_by_lease: set[str] = set()
        protected_by_update: set[str] = set()
        deadlock_errors: list[Exception] = []

        async with temp_factory() as session:
            for cid in stress_cids:
                session.add(_make_conv(cid, cutoff_expired))
            await session.flush()
            for cid in stress_cids:
                session.add(
                    AgentConversationEvent(
                        conversation_id=cid,
                        turn_id="seed",
                        event_type="message",
                        payload={"role": "user", "text": "seed"},
                        created_at=cutoff_expired,
                    )
                )
                session.add(
                    AgentConversationAttachment(
                        conversation_id=cid,
                        turn_id="seed",
                        tool_call_id="c0",
                        file_id="f0",
                        page_num=1,
                        mime_type="image/png",
                        image_bytes=b"seed-img",
                        created_at=cutoff_expired,
                    )
                )
            await session.commit()

        # 先预热前 10 条持有活跃租约，确保压测中既有稳态保护行又有临界竞争行
        for cid in stress_cids[:10]:
            tid = f"prewarm-{cid}"
            assert await store.try_acquire_turn_lease(cid, tid, "prewarm", 60) is True
            protected_by_lease.add(cid)

        start_gate = asyncio.Event()

        async def _cleaner_worker():
            await start_gate.wait()
            for _ in range(3):
                try:
                    await retention.cleanup_expired_agent_conversations(now=stress_now)
                except OperationalError as exc:
                    if getattr(getattr(exc, "orig", None), "args", (None,))[0] == 1213:
                        deadlock_errors.append(exc)
                    raise
                await asyncio.sleep(0.01)

        async def _writer_worker(worker_idx: int):
            await start_gate.wait()
            targets = stress_cids[worker_idx::10]
            for cid in targets:
                tid = f"live-{worker_idx}-{cid}"
                try:
                    acquired = await store.try_acquire_turn_lease(
                        cid, tid, f"w-{worker_idx}", 60
                    )
                    if not acquired:
                        continue
                    protected_by_lease.add(cid)
                    try:
                        await store.begin_turn(cid, "临期续聊", turn_id=tid)
                        protected_by_update.add(cid)
                        await store.append_event(
                            cid, tid, "message", {"role": "user", "text": "临期续聊"}
                        )
                        await store.append_attachment(
                            cid, tid, "tc", "f1", 1, "image/png", b"new-img"
                        )
                    except LookupError:
                        # 仅当在 begin_turn 前就被删才可能，但已持 lease 绝不应发生
                        raise
                    finally:
                        await store.release_turn_lease(cid, tid)
                except OperationalError as exc:
                    if getattr(getattr(exc, "orig", None), "args", (None,))[0] == 1213:
                        deadlock_errors.append(exc)
                    raise

        tasks = [
            asyncio.create_task(_writer_worker(i)) for i in range(10)
        ] + [
            asyncio.create_task(_cleaner_worker()),
            asyncio.create_task(_cleaner_worker()),
        ]
        await asyncio.sleep(0)
        start_gate.set()
        await asyncio.gather(*tasks)

        assert deadlock_errors == [], f"检测到 MySQL 1213 死锁: {deadlock_errors}"

        # 所有成功抢占租约或完成续聊更新 updated_at >= cutoff 的会话必须 0 条误删
        async with temp_factory() as session:
            alive_ids = set(
                (
                    await session.execute(
                        select(AgentConversation.conversation_id).where(
                            AgentConversation.conversation_id.in_(stress_cids)
                        )
                    )
                ).scalars().all()
            )
        must_survive = protected_by_lease | protected_by_update
        assert must_survive <= alive_ids, f"被误删的活跃会话: {must_survive - alive_ids}"
        assert len(must_survive) > 0
    finally:
        store._LOCAL_ACTIVE_LEASES.clear()
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()
