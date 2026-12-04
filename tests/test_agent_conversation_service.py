"""智能体对话持久化、标题里程碑及 HTTP 契约。"""

from __future__ import annotations

import json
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
async def test_title_milestones_use_questions_and_manual_title_is_sticky(conversation_db, monkeypatch):
    from service import agent_conversation_service as store

    questions_sent_to_model = []

    async def fake_request_title(questions):
        questions_sent_to_model.append(list(questions))
        return "模型生成的标题"

    monkeypatch.setattr(store, "_request_title", fake_request_title)
    first = await store.begin_turn(None, "第一轮问题", ["file-a"])
    assert first["title"] == "第一轮问题"
    assert first["generate_title"] is True
    assert first["question_count"] == 1

    second = await store.begin_turn(first["conversation_id"], "第二轮问题", ["file-a"])
    assert second["generate_title"] is False
    third = await store.begin_turn(first["conversation_id"], "第三轮问题", ["file-a"])
    assert third["generate_title"] is True
    assert third["title_questions"] == ["第一轮问题", "第二轮问题", "第三轮问题"]
    assert await store.generate_title(first["conversation_id"], 3, third["title_questions"]) == "模型生成的标题"
    assert questions_sent_to_model == [third["title_questions"]]

    edited = await store.update_conversation(
        first["conversation_id"], title="手动标题", title_was_provided=True,
    )
    assert edited["title"] == "手动标题"
    assert edited["title_edited"] is True
    fifth = await store.begin_turn(first["conversation_id"], "第四轮问题", ["file-a"])
    fifth = await store.begin_turn(first["conversation_id"], "第五轮问题", ["file-a"])
    assert fifth["question_count"] == 5
    assert fifth["generate_title"] is False
    assert await store.generate_title(first["conversation_id"], 3, third["title_questions"]) is None
    assert questions_sent_to_model == [third["title_questions"]]


@pytest.mark.asyncio
async def test_auto_title_is_scheduled_for_first_third_and_fifth_questions(conversation_db):
    from service import agent_conversation_service as store

    turn = await store.begin_turn(None, "第 1 个问题", [])
    assert turn["generate_title"] is True
    assert turn["title_questions"] == ["第 1 个问题"]

    for number in range(2, 6):
        turn = await store.begin_turn(turn["conversation_id"], f"第 {number} 个问题", [])
        assert turn["generate_title"] is (number in {3, 5})
        if turn["generate_title"]:
            assert turn["title_questions"] == [f"第 {index} 个问题" for index in range(1, number + 1)]


@pytest.mark.asyncio
async def test_late_title_result_cannot_overwrite_a_later_milestone(conversation_db, monkeypatch):
    from service import agent_conversation_service as store

    first = await store.begin_turn(None, "首问", ["file-a"])
    await store.begin_turn(first["conversation_id"], "第二问", ["file-a"])
    third = await store.begin_turn(first["conversation_id"], "第三问", ["file-a"])
    monkeypatch.setattr(store, "_request_title", _fixed_title)

    assert await store.generate_title(first["conversation_id"], 1, ["首问"]) is None
    assert await store.generate_title(first["conversation_id"], 3, third["title_questions"]) == "更新后的标题"

    detail = await store.get_conversation(first["conversation_id"])
    assert detail["title"] == "更新后的标题"
    assert detail["messages"] == [
        {"role": "user", "text": "首问"},
        {"role": "user", "text": "第二问"},
        {"role": "user", "text": "第三问"},
    ]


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
async def test_conversation_list_detail_and_patch_endpoints(conversation_db):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from service import agent_conversation_service as store
    from xijuan_agent.router import router

    created = await store.begin_turn(None, "提取付款期限", [])
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/agent/conversations")
        assert response.status_code == 200
        listing = response.json()
        assert listing["total"] == 1
        assert listing["items"][0]["conversation_id"] == created["conversation_id"]
        assert listing["items"][0]["title"] == "提取付款期限"
        assert listing["items"][0]["created_at"]
        assert listing["items"][0]["updated_at"]

        detail = await client.get(f"/agent/conversations/{created['conversation_id']}")
        assert detail.status_code == 200
        assert detail.json()["messages"] == [{"role": "user", "text": "提取付款期限"}]
        assert detail.json()["file_ids"] == []
        assert detail.json()["context_usage"] is None

        usage = {
            "estimated_tokens": 220,
            "estimated_request_tokens": 250,
            "max_tokens": 1000,
        }
        assert await store.save_context_usage(created["conversation_id"], usage) is True
        detail = await client.get(f"/agent/conversations/{created['conversation_id']}")
        assert detail.json()["context_usage"] == usage

        updated = await client.patch(
            f"/agent/conversations/{created['conversation_id']}",
            json={
                "title": "付款期限核对",
                "messages": [
                    {"role": "user", "text": "提取付款期限"},
                    {"role": "assistant", "text": "期限为 30 天。"},
                ],
            },
        )
        assert updated.status_code == 200
        assert updated.json()["title"] == "付款期限核对"
        assert updated.json()["title_edited"] is True
        assert updated.json()["messages"][-1]["text"] == "期限为 30 天。"

        missing = await client.get("/agent/conversations/not-found")
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_agent_stream_persists_answer_before_sending_terminal_event(conversation_db, monkeypatch):
    from types import SimpleNamespace

    import importlib

    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")

    class FileQueryResult:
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
            return FileQueryResult()

    monkeypatch.setattr(router_module, "get_session_factory", lambda: FileSession)
    monkeypatch.setattr(
        router_module,
        "get_config",
        lambda: SimpleNamespace(
            agent=SimpleNamespace(base_url="http://agent.test/v1", model="test-model")
        ),
    )

    async def fake_generate_title(*_args):
        from utils.token_usage import record_token_usage

        record_token_usage("agent_title", {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10})
        return "合同期限核对"

    async def fake_stream_agent(*_args):
        yield 'data: {"type":"context_window","estimated_tokens":180,"estimated_request_tokens":220,"max_tokens":1000}\n\n'
        yield 'data: {"type":"token","text":"付款期限为 30 天。"}\n\n'
        yield 'data: {"type":"done"}\n\n'

    monkeypatch.setattr(store, "generate_title", fake_generate_title)
    monkeypatch.setattr(router_module, "stream_agent", fake_stream_agent)

    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=["file-a"], question="付款期限是多少？")
    )
    chunks = [chunk async for chunk in response.body_iterator]
    conversation_event = json.loads(chunks[0].split("data: ", 1)[1])
    conversation = await store.get_conversation(conversation_event["conversation_id"])

    assert [message["role"] for message in conversation["messages"]] == ["user", "assistant"]
    assert conversation["messages"][-1]["text"] == "付款期限为 30 天。"
    assert conversation["context_usage"]["estimated_tokens"] == 180
    assert conversation["context_usage"]["estimated_request_tokens"] == 220
    assert conversation["context_usage"]["max_tokens"] == 1000
    assert conversation["context_usage"]["token_usage"]["actual"]["total_tokens"] == 10
    terminal = json.loads(chunks[-1].split("data: ", 1)[1])
    assert terminal["token_usage"]["by_category"]["agent_title"]["actual_calls"] == 1
    assert '"type":"done"' in chunks[-1]


def test_agent_conversation_api_is_in_openapi():
    from scripts.gen_openapi import build_app

    paths = build_app().openapi()["paths"]
    assert "/agent/conversations" in paths
    assert set(paths["/agent/conversations"]) == {"get"}
    assert set(paths["/agent/conversations/{conversation_id}"]) == {"get", "patch"}
