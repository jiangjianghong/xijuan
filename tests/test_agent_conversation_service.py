"""智能体对话时间线持久化与标题生成测试。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import pytest

from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
)


@pytest.fixture
def conversation_db(monkeypatch):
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

    from service import agent_conversation_service as store
    from xijuan_agent import router as agent_router_module

    monkeypatch.setattr(store, "get_session_factory", lambda: SessionAdapter)
    monkeypatch.setattr(agent_router_module, "get_session_factory", lambda: SessionAdapter)
    yield SessionAdapter
    engine.dispose()


async def _seed_conversation(conversation_db, conversation_id, created_at=None):
    created_at = created_at or datetime(2026, 12, 4, 9, 0)
    async with conversation_db() as session:
        session.add(AgentConversation(
            conversation_id=conversation_id,
            title="测试会话",
            title_edited=False,
            title_generation_count=0,
            question_count=0,
            questions=[],
            messages=[],
            file_ids=[],
            context_usage=None,
            created_at=created_at,
            updated_at=created_at,
        ))
        await session.commit()


@pytest.mark.asyncio
async def test_legacy_migration_preserves_events_and_clears_legacy_fields(conversation_db):
    from sqlalchemy import select

    from service.agent_conversation_service import migrate_legacy_agent_conversations

    created_at = datetime(2026, 12, 4, 10, 30)
    async with conversation_db() as session:
        session.add(AgentConversation(
            conversation_id="legacy-with-content",
            title="旧会话",
            title_edited=False,
            title_generation_count=0,
            question_count=1,
            questions=["第一问"],
            messages=[
                {"role": "user", "text": "第一问"},
                {"role": "assistant", "text": "第一答", "outcome": "complete"},
            ],
            file_ids=["file-a", "file-b"],
            context_usage={"estimated_tokens": 17},
            created_at=created_at,
            updated_at=created_at,
        ))
        await session.commit()

        assert await migrate_legacy_agent_conversations(session) == 1
        events = (await session.execute(
            select(AgentConversationEvent).order_by(AgentConversationEvent.event_id)
        )).scalars().all()
        messages = [event for event in events if event.event_type == "message"]
        assert [event.payload["text"] for event in messages] == ["第一问", "第一答"]
        assert all(event.payload["source"] == "legacy_migration" for event in messages)
        assert messages[0].turn_id == messages[1].turn_id == "legacy-1"
        assert messages[0].created_at == created_at
        assert messages[1].payload == {
            "role": "assistant",
            "text": "第一答",
            "outcome": "complete",
            "source": "legacy_migration",
        }

        references = next(event for event in events if event.event_type == "file_references")
        assert references.turn_id == "legacy-references"
        assert references.payload == {
            "file_ids": ["file-a", "file-b"],
            "source": "legacy_migration",
        }
        usage = next(event for event in events if event.event_type == "context_usage")
        assert usage.turn_id == "legacy-context"
        assert usage.payload == {
            "usage": {"estimated_tokens": 17},
            "source": "legacy_migration",
        }

        row = await session.get(AgentConversation, "legacy-with-content")
        assert row.messages == []
        assert row.file_ids == []
        assert row.context_usage is None
        event_count = len(events)
        assert await migrate_legacy_agent_conversations(session) == 0
        events_after_retry = (await session.execute(
            select(AgentConversationEvent).order_by(AgentConversationEvent.event_id)
        )).scalars().all()
        assert len(events_after_retry) == event_count


@pytest.mark.asyncio
async def test_legacy_migration_leaves_empty_legacy_row_unchanged(conversation_db):
    from service.agent_conversation_service import migrate_legacy_agent_conversations

    from sqlalchemy import select

    created_at = datetime(2026, 12, 4, 11, 0)
    async with conversation_db() as session:
        session.add(AgentConversation(
            conversation_id="legacy-empty",
            title="空会话",
            title_edited=False,
            title_generation_count=0,
            question_count=0,
            questions=[],
            messages=[],
            file_ids=[],
            context_usage=None,
            created_at=created_at,
            updated_at=created_at,
        ))
        await session.commit()

        assert await migrate_legacy_agent_conversations(session) == 0
        row = await session.get(AgentConversation, "legacy-empty")
        assert row.messages == []
        assert row.file_ids == []
        assert row.context_usage is None
        assert (await session.execute(select(AgentConversationEvent))).scalars().all() == []


@pytest.mark.asyncio
async def test_agent_conversation_event_and_attachment_models_support_sqlite(conversation_db):
    from sqlalchemy import select

    async with conversation_db() as session:
        session.add(AgentConversationEvent(
            conversation_id="conversation-a",
            turn_id="turn-a",
            event_type="tool_result",
            payload={"ok": True},
            created_at=datetime(2026, 12, 4, 12, 0),
        ))
        session.add(AgentConversationAttachment(
            conversation_id="conversation-a",
            turn_id="turn-a",
            tool_call_id="tool-a",
            file_id="file-a",
            page_num=2,
            mime_type="image/png",
            image_bytes=b"\x89PNG\r\n",
            created_at=datetime(2026, 12, 4, 12, 0),
        ))
        await session.commit()

        event = (await session.execute(select(AgentConversationEvent))).scalar_one()
        attachment = (await session.execute(select(AgentConversationAttachment))).scalar_one()
        assert event.event_id == 1
        assert event.payload == {"ok": True}
        assert attachment.attachment_id == 1
        assert attachment.conversation_id == "conversation-a"
        assert attachment.image_bytes == b"\x89PNG\r\n"


@pytest.mark.asyncio
async def test_append_event_returns_ordered_envelopes_and_updates_activity_time(
    conversation_db, monkeypatch,
):
    from service import agent_conversation_service as store

    fixed_at = datetime(2026, 12, 4, 12, 30)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_at

    monkeypatch.setattr(store, "datetime", FixedDateTime)
    await _seed_conversation(
        conversation_db, "event-order", datetime(2020, 1, 1, 0, 0),
    )

    first = await store.append_event(
        "event-order", "turn-a", "tool_call", {"name": "search_bm25"},
    )
    second = await store.append_event(
        "event-order", "turn-a", "tool_result", {"ok": True},
    )

    assert {"event_id", "turn_id", "type", "created_at", "payload"} <= first.keys()
    assert first["type"] == "tool_call"
    assert first["payload"] == {"name": "search_bm25"}
    assert first["created_at"] == second["created_at"]
    assert first["event_id"] < second["event_id"]

    detail = await store.get_conversation("event-order")
    assert [event["event_id"] for event in detail["history"]] == [
        first["event_id"], second["event_id"],
    ]
    async with conversation_db() as session:
        row = await session.get(AgentConversation, "event-order")
        assert row.updated_at == fixed_at


@pytest.mark.asyncio
async def test_get_model_state_returns_newest_snapshot(conversation_db):
    from service import agent_conversation_service as store

    await _seed_conversation(conversation_db, "model-state")
    await store.append_event(
        "model-state", "turn-a", "model_state",
        {"messages": [{"role": "user", "content": "old"}], "enabled_skills": []},
    )
    latest = {
        "messages": [{"role": "user", "content": "new"}],
        "enabled_skills": [{"name": "document-research"}],
    }
    await store.append_event("model-state", "turn-b", "model_state", latest)

    assert await store.get_model_state("model-state") == latest
    assert await store.get_model_state("missing") is None


@pytest.mark.asyncio
async def test_attachment_reads_are_scoped_to_the_owning_conversation(conversation_db):
    from service import agent_conversation_service as store

    await _seed_conversation(conversation_db, "attachment-owner")
    await _seed_conversation(conversation_db, "attachment-other")
    attachment = await store.append_attachment(
        "attachment-owner", "turn-a", "tool-call-a", "file-a", 3,
        "image/png", b"page-image-bytes",
    )

    owned = await store.get_attachment("attachment-owner", attachment["attachment_id"])
    assert owned["image_bytes"] == b"page-image-bytes"
    assert owned["conversation_id"] == "attachment-owner"
    assert await store.get_attachment(
        "attachment-other", attachment["attachment_id"],
    ) is None


@pytest.mark.asyncio
async def test_event_history_has_ordered_entries_and_file_snapshots(conversation_db):
    from service import agent_conversation_service as store

    await _seed_conversation(conversation_db, "conversation-history")
    user_one = await store.append_event(
        "conversation-history", "turn-a", "message",
        {
            "role": "user",
            "text": "首轮问题",
            "files": [{"file_id": "file-a", "file_name": "合同.pdf"}],
        },
    )
    tool = await store.append_event(
        "conversation-history", "turn-a", "tool_call", {"name": "search_bm25"},
    )
    user_two = await store.append_event(
        "conversation-history", "turn-b", "message",
        {
            "role": "user",
            "text": "追问",
            "files": [
                {"file_id": "file-a", "file_name": "合同.pdf"},
                {"file_id": "file-b", "file_name": "附件.pdf"},
            ],
        },
    )

    detail = await store.get_conversation("conversation-history")
    assert "messages" not in detail
    assert "file_ids" not in detail
    assert [event["event_id"] for event in detail["history"]] == [
        user_one["event_id"], tool["event_id"], user_two["event_id"],
    ]
    assert detail["files"] == [
        {"file_id": "file-a", "file_name": "合同.pdf"},
        {"file_id": "file-b", "file_name": "附件.pdf"},
    ]


@pytest.mark.asyncio
async def test_title_milestones_use_questions_and_manual_title_is_sticky(conversation_db, monkeypatch):
    from service import agent_conversation_service as store

    questions_sent_to_model = []

    async def fake_request_title(questions):
        questions_sent_to_model.append(list(questions))
        return "模型生成的标题"

    monkeypatch.setattr(store, "_request_title", fake_request_title)
    first = await store.begin_turn(None, "第一轮问题")
    assert first["title"] == "第一轮问题"
    assert first["generate_title"] is True
    assert first["question_count"] == 1

    second = await store.begin_turn(first["conversation_id"], "第二轮问题")
    assert second["generate_title"] is False
    third = await store.begin_turn(first["conversation_id"], "第三轮问题")
    assert third["generate_title"] is True
    assert third["title_questions"] == ["第一轮问题", "第二轮问题", "第三轮问题"]
    assert await store.generate_title(first["conversation_id"], 3, third["title_questions"]) == "模型生成的标题"
    assert questions_sent_to_model == [third["title_questions"]]

    edited = await store.update_conversation(
        first["conversation_id"], title="手动标题", title_was_provided=True,
    )
    assert edited["title"] == "手动标题"
    assert edited["title_edited"] is True
    fifth = await store.begin_turn(first["conversation_id"], "第四轮问题")
    fifth = await store.begin_turn(first["conversation_id"], "第五轮问题")
    assert fifth["question_count"] == 5
    assert fifth["generate_title"] is False
    assert await store.generate_title(first["conversation_id"], 3, third["title_questions"]) is None
    assert questions_sent_to_model == [third["title_questions"]]


@pytest.mark.asyncio
async def test_auto_title_is_scheduled_for_first_third_and_fifth_questions(conversation_db):
    from service import agent_conversation_service as store

    turn = await store.begin_turn(None, "第 1 个问题")
    assert turn["generate_title"] is True
    assert turn["title_questions"] == ["第 1 个问题"]

    for number in range(2, 6):
        turn = await store.begin_turn(turn["conversation_id"], f"第 {number} 个问题")
        assert turn["generate_title"] is (number in {3, 5})
        if turn["generate_title"]:
            assert turn["title_questions"] == [f"第 {index} 个问题" for index in range(1, number + 1)]


@pytest.mark.asyncio
async def test_late_title_result_cannot_overwrite_a_later_milestone(conversation_db, monkeypatch):
    from service import agent_conversation_service as store

    first = await store.begin_turn(None, "首问")
    await store.begin_turn(first["conversation_id"], "第二问")
    third = await store.begin_turn(first["conversation_id"], "第三问")
    monkeypatch.setattr(store, "_request_title", _fixed_title)

    assert await store.generate_title(first["conversation_id"], 1, ["首问"]) is None
    assert await store.generate_title(first["conversation_id"], 3, third["title_questions"]) == "更新后的标题"

    detail = await store.get_conversation(first["conversation_id"])
    assert detail["title"] == "更新后的标题"
    assert detail["history"] == []
    assert "messages" not in detail


async def _fixed_title(_questions):
    return "更新后的标题"


def test_fallback_title_uses_first_question_prefix():
    from service.agent_conversation_service import fallback_title

    question = "核对 " + "费用" * 20
    title = fallback_title(question)
    assert title.startswith("核对 费用")
    assert title.endswith("…")
    assert len(title) == 33


@pytest.mark.asyncio
async def test_title_only_update_preserves_history_and_file_snapshots(conversation_db):
    from service import agent_conversation_service as store

    created = await store.begin_turn(None, "提取付款期限")
    await store.append_event(
        created["conversation_id"], created["turn_id"], "message",
        {
            "role": "user",
            "text": "提取付款期限",
            "files": [{"file_id": "file-a", "file_name": "合同.pdf"}],
        },
    )
    before = await store.get_conversation(created["conversation_id"])

    updated = await store.update_conversation(
        created["conversation_id"], title="付款期限核对", title_was_provided=True,
    )
    after = await store.get_conversation(created["conversation_id"])

    assert updated["title"] == "付款期限核对"
    assert updated["title_edited"] is True
    assert after["history"] == before["history"]
    assert after["files"] == before["files"]
    with pytest.raises(TypeError):
        await store.update_conversation(
            created["conversation_id"], messages=[], messages_were_provided=True,
        )


@pytest.mark.asyncio
async def test_title_only_metadata_begin_turn_does_not_write_legacy_history(conversation_db):
    from service import agent_conversation_service as store

    first = await store.begin_turn(None, "首轮问题")
    second = await store.begin_turn(first["conversation_id"], "后续问题")

    assert first["turn_id"] != second["turn_id"]
    assert second["question_count"] == 2
    detail = await store.get_conversation(first["conversation_id"])
    assert detail["history"] == []
    assert detail["files"] == []
    async with conversation_db() as session:
        row = await session.get(AgentConversation, first["conversation_id"])
        assert row.messages == []
        assert row.file_ids == []


def test_agent_conversation_api_is_in_openapi():
    from scripts.gen_openapi import build_app

    paths = build_app().openapi()["paths"]
    assert "/agent/conversations" in paths
    assert set(paths["/agent/conversations"]) == {"get"}
    assert set(paths["/agent/conversations/{conversation_id}"]) == {"get", "patch"}
