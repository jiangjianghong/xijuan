"""智能体会话 30 天保留策略测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
)


@pytest.fixture
def retention_db(monkeypatch):
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fk(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    AgentConversation.__table__.create(engine)
    AgentConversationEvent.__table__.create(engine)
    AgentConversationAttachment.__table__.create(engine)

    class SessionAdapter:
        async def __aenter__(self):
            self.session = Session(engine)
            return self

        async def __aexit__(self, *_args):
            self.session.close()

        async def execute(self, statement):
            return self.session.execute(statement)

        async def commit(self):
            self.session.commit()

        async def rollback(self):
            self.session.rollback()

    from service import agent_conversation_retention_service as retention

    monkeypatch.setattr(retention, "get_session_factory", lambda: SessionAdapter)
    yield SessionAdapter
    engine.dispose()


def _conversation(conversation_id: str, updated_at: datetime) -> AgentConversation:
    return AgentConversation(
        conversation_id=conversation_id,
        title=conversation_id,
        title_edited=False,
        title_generation_count=0,
        question_count=0,
        questions=[],
        messages=[],
        file_ids=[],
        context_usage=None,
        created_at=updated_at,
        updated_at=updated_at,
    )


@pytest.mark.asyncio
async def test_cleanup_deletes_only_conversations_older_than_30_days_and_dependents(retention_db):
    from service.agent_conversation_retention_service import cleanup_expired_agent_conversations

    now = datetime(2026, 12, 7, 12, 0)
    expired_at = now - timedelta(days=31)
    boundary_at = now - timedelta(days=30)
    recent_at = now - timedelta(days=2)
    async with retention_db() as session:
        session.session.add_all([
            _conversation("expired", expired_at),
            _conversation("boundary", boundary_at),
            _conversation("recent", recent_at),
        ])
        session.session.add(AgentConversationEvent(
            conversation_id="expired", turn_id="turn-1", event_type="message",
            payload={"role": "user", "text": "old"}, created_at=expired_at,
        ))
        session.session.add(AgentConversationAttachment(
            conversation_id="expired", turn_id="turn-1", tool_call_id="call-1",
            file_id="file-a", page_num=1, mime_type="image/jpeg",
            image_bytes=b"old-image", created_at=expired_at,
        ))
        await session.commit()

        assert await cleanup_expired_agent_conversations(session, now=now) == 1
        assert await cleanup_expired_agent_conversations(session, now=now) == 0
        remaining = (await session.execute(
            select(AgentConversation.conversation_id).order_by(AgentConversation.conversation_id)
        )).scalars().all()
        events = (await session.execute(select(AgentConversationEvent))).scalars().all()
        attachments = (await session.execute(select(AgentConversationAttachment))).scalars().all()

    assert remaining == ["boundary", "recent"]
    assert events == []
    assert attachments == []


@pytest.mark.asyncio
async def test_retention_loop_retries_failures_after_hour_and_propagates_cancellation(monkeypatch):
    from service import agent_conversation_retention_service as retention

    sleeps = []
    calls = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    class SessionContext:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return None

    async def cleanup(_session):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("temporary database error")
        return 0

    monkeypatch.setattr(retention.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(retention, "get_session_factory", lambda: SessionContext)
    monkeypatch.setattr(retention, "cleanup_expired_agent_conversations", cleanup)

    with pytest.raises(asyncio.CancelledError):
        await retention.agent_conversation_retention_loop()

    assert sleeps == [3600, 3600, 3600]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_lifespan_starts_and_cancels_agent_retention_task(monkeypatch):
    import app as app_module

    started = {"agent": False}
    cancelled = {"agent": False}

    async def fake_loop():
        started["agent"] = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled["agent"] = True
            raise

    async def noop():
        return None

    class FakeAccessControl:
        def migrate_admin_password(self):
            return None

    monkeypatch.setattr(app_module, "AccessControlService", FakeAccessControl)
    monkeypatch.setattr(app_module, "_log_startup_banner", lambda: None)
    monkeypatch.setattr(app_module, "run_init", noop)
    monkeypatch.setattr(app_module, "agent_conversation_retention_loop", fake_loop)
    monkeypatch.setattr(app_module, "retention_loop", noop)
    monkeypatch.setattr(app_module, "sampler_loop", noop)

    async with app_module.lifespan(app_module.app):
        await asyncio.sleep(0)
        assert started["agent"]

    assert cancelled["agent"]
