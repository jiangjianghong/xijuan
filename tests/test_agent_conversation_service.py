"""智能体对话时间线持久化与标题生成测试。"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import pytest

from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
)


def test_attachment_bytes_use_mediumblob_on_mysql():
    from sqlalchemy.dialects import mysql
    from sqlalchemy.schema import CreateTable

    ddl = str(CreateTable(AgentConversationAttachment.__table__).compile(dialect=mysql.dialect()))
    assert "image_bytes MEDIUMBLOB NOT NULL" in ddl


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
    initial_updated_at = datetime(2020, 1, 1, 0, 0)
    await _seed_conversation(
        conversation_db, "event-order", initial_updated_at,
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
    # Bug 49：append_event 不再逐条 UPDATE updated_at，改由轮末 touch_conversation_updated_at 更新
    async with conversation_db() as session:
        row = await session.get(AgentConversation, "event-order")
        assert row.updated_at == initial_updated_at
    await store.touch_conversation_updated_at("event-order")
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
async def test_conversation_turn_lock_rejects_overlap_and_releases():
    from service import agent_conversation_service as store

    acquire = getattr(store, "try_acquire_conversation_turn_lock", None)
    assert callable(acquire)
    first = await acquire("serialized-conversation")
    assert first is not None
    assert await acquire("serialized-conversation") is None

    first.release()
    second = await acquire("serialized-conversation")
    assert second is first
    second.release()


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
    assert set(paths["/agent/conversations/{conversation_id}"]) == {"get", "patch", "delete"}


def test_agent_skill_and_attachment_routes_are_in_openapi():
    from scripts.gen_openapi import build_app

    paths = build_app().openapi()["paths"]
    assert set(paths["/agent/skills"]) == {"get"}
    assert set(paths["/agent/conversations/{conversation_id}/attachments/{attachment_id}"]) == {"get"}


def test_agent_openapi_documents_server_owned_history_contract():
    from scripts.gen_openapi import build_app
    from utils.openapi_enrich import enrich

    schema = enrich(build_app().openapi())
    paths = schema["paths"]
    components = schema["components"]["schemas"]
    stream = paths["/agent/stream"]["post"]
    stream_ref = stream["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    stream_request = components[stream_ref.rsplit("/", 1)[-1]]
    assert set(stream_request["properties"]) == {"file_ids", "question", "conversation_id", "reasoning_effort"}
    assert "reasoning_effort" not in stream_request["required"]
    assert "file_ids" in stream_request["required"]
    assert stream_request["properties"]["file_ids"]["minItems"] == 1
    assert "409" in stream["responses"]
    assert "文件尚未处理完成" in stream["responses"]["409"]["description"]
    assert "已有研究轮次" in stream["responses"]["409"]["description"]
    assert "服务端持久化" in paths["/agent/stream"]["post"]["description"]
    assert "浏览器内存维护" not in paths["/agent/stream"]["post"]["description"]

    update = paths["/agent/conversations/{conversation_id}"]["patch"]
    update_ref = update["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    update_request = components[update_ref.rsplit("/", 1)[-1]]
    assert set(update_request["properties"]) == {"title"}
    assert "仅更新手动标题" in update["description"]
    assert "完整事件历史" in paths["/agent/conversations/{conversation_id}"]["get"]["description"]
    assert "动态返回" in paths["/agent/skills"]["get"]["description"]
    attachment_path = "/agent/conversations/{conversation_id}/attachments/{attachment_id}"
    assert "二进制内容" in paths[attachment_path]["get"]["description"]
    attachment_response = paths[attachment_path]["get"]["responses"]["200"]["content"]
    assert "application/json" not in attachment_response
    for media_type in ("image/jpeg", "image/png", "image/webp"):
        assert attachment_response[media_type]["schema"] == {"type": "string", "format": "binary"}


@pytest.mark.asyncio
async def test_conversation_detail_and_title_patch_use_unified_history(conversation_db):
    import importlib
    from pydantic import ValidationError

    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")
    turn = await store.begin_turn(None, "查合同付款期限")
    await store.append_event(
        turn["conversation_id"], turn["turn_id"], "message",
        {"role": "user", "text": "查合同付款期限", "files": [
            {"file_id": "file-a", "file_name": "合同.pdf"},
        ]},
    )

    detail = await router_module.get_agent_conversation(turn["conversation_id"])
    assert "messages" not in detail and "file_ids" not in detail
    assert detail["files"] == [{"file_id": "file-a", "file_name": "合同.pdf"}]
    assert [item["type"] for item in detail["history"]] == ["message"]

    updated = await router_module.update_agent_conversation(
        turn["conversation_id"],
        router_module.AgentConversationUpdateRequest(title="付款期限"),
    )
    assert updated["title"] == "付款期限"
    with pytest.raises(ValidationError):
        router_module.AgentConversationUpdateRequest(title="标题", messages=[])


@pytest.mark.asyncio
async def test_skill_catalog_and_attachment_route_are_conversation_scoped(conversation_db, monkeypatch):
    import importlib

    from service import agent_conversation_service as store
    from xijuan_agent import skills

    router_module = importlib.import_module("xijuan_agent.router")
    turn = await store.begin_turn(None, "读 PDF 页图")
    attachment = await store.append_attachment(
        turn["conversation_id"], turn["turn_id"], "call-1", "file-a", 2,
        "image/jpeg", b"jpeg-bytes",
    )
    monkeypatch.setattr(
        skills, "discover_skills",
        lambda: [SimpleNamespace(name="document-research", description="检索并引用文档证据")],
    )

    catalog = await router_module.list_agent_skills()
    assert catalog == [{"name": "document-research", "description": "检索并引用文档证据"}]
    response = await router_module.get_agent_attachment(
        turn["conversation_id"], str(attachment["attachment_id"]),
    )
    assert response.body == b"jpeg-bytes"
    assert response.media_type == "image/jpeg"
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        await router_module.get_agent_attachment("other-conversation", str(attachment["attachment_id"]))
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("include_history_state", [True, False])
async def test_agent_stream_restores_server_state_and_persists_public_events_before_yield(
    conversation_db, monkeypatch, include_history_state,
):
    import importlib

    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")
    turn = await store.begin_turn(None, "首轮问题")
    previous_messages = [{"role": "user", "content": "旧问题"}]
    enabled_skills = [{
        "name": "document-research", "description": "检索文档证据", "body": "先搜索再引用",
        "allowed_tools": ["search_bm25"], "content_hash": "skill-hash",
    }]
    await store.append_event(
        turn["conversation_id"], turn["turn_id"], "model_state",
        {"messages": previous_messages, "enabled_skills": enabled_skills},
    )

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

    monkeypatch.setattr(router_module, "get_session_factory", lambda: FileSession)
    monkeypatch.setattr(router_module, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(base_url="http://agent.test/v1", model="test-model"),
    ))
    captured = {}
    image_data = base64.b64encode(b"jpeg-page-data").decode("ascii")

    async def fake_stream(file_ids, question, history, skills):
        captured.update(file_ids=file_ids, question=question, history=history, skills=skills)
        events = [
            {"type": "thinking", "text": "分析证据"},
            {"type": "token", "text": "答案"},
            {"type": "tool_call", "tool_call_id": "call-1", "name": "pdf_reader", "arguments": {"file_id": "file-a"}},
            {"type": "skill_activated", "skill": enabled_skills[0]},
            {"type": "tool_result", "tool_call_id": "call-1", "name": "pdf_reader", "content": "读取第 2 页", "images": [
                {"file_id": "file-a", "file_name": "合同.pdf", "page": 2, "mime_type": "image/jpeg", "data_url": f"data:image/jpeg;base64,{image_data}"},
            ]},
            {"type": "context_window", "estimated_tokens": 20, "estimated_request_tokens": 30, "max_tokens": 1000},
        ]
        if include_history_state:
            events.extend([
                {"type": "history_state", "messages": [{"role": "assistant", "content": "答案"}], "enabled_skills": enabled_skills},
                {"type": "done", "rounds": 1},
            ])
        else:
            events.append({"type": "error", "message": "模型调用失败"})
        for event in events:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    monkeypatch.setattr(router_module, "stream_agent", fake_stream)
    response = await router_module.run_agent_stream(router_module.AgentRunRequest(
        file_ids=["file-a"], question="追问", conversation_id=turn["conversation_id"],
    ))

    output = []
    streamed_thinking = []
    streamed_tokens = []
    async for chunk in response.body_iterator:
        output.append(chunk)
        event = router_module._parse_sse_event(chunk)
        if not event or event["type"] in {"conversation", "conversation_title"}:
            continue
        if event["type"] == "thinking":
            streamed_thinking.append(event["text"])
            continue
        if event["type"] == "token":
            streamed_tokens.append(event["text"])
            continue
        # Bug 49：delta 实时转发 SSE，在非 delta 关键事件或终态前必须已完成批量落库且内容一致
        detail = await store.get_conversation(turn["conversation_id"])
        assert any(item["type"] == event["type"] for item in detail["history"])
        if event["type"] == "tool_call":
            saved_thinking = "".join(
                item["payload"].get("text", "")
                for item in detail["history"]
                if item["type"] == "thinking"
            )
            saved_tokens = "".join(
                item["payload"].get("text", "")
                for item in detail["history"]
                if item["type"] == "token"
            )
            assert saved_thinking == "".join(streamed_thinking)
            assert saved_tokens == "".join(streamed_tokens)

    public_events = [router_module._parse_sse_event(chunk) for chunk in output]
    public_events = [event for event in public_events if event]
    assert captured["file_ids"] == ["file-a"]
    assert captured["question"] == "追问"
    assert captured["history"][-1]["content"] == "旧问题"
    assert captured["skills"][0].metadata.name == "document-research"
    assert not any(event["type"] == "history_state" for event in public_events)
    result_event = next(event for event in public_events if event["type"] == "tool_result")
    image = result_event["images"][0]
    assert image["attachment_id"]
    assert image["url"].endswith(
        f"/agent/conversations/{turn['conversation_id']}/attachments/{image['attachment_id']}"
    )
    assert "data_url" not in image
    detail = await store.get_conversation(turn["conversation_id"])
    model_state = await store.get_model_state(turn["conversation_id"])
    if include_history_state:
        assert model_state["messages"][-1]["content"] == "答案"
        terminal_type = "done"
    else:
        assert model_state["messages"][-1]["role"] == "user"
        assert "追问" in model_state["messages"][-1]["content"]
        terminal_type = "error"
    terminal = next(event for event in public_events if event["type"] == terminal_type)
    assert terminal["token_usage"]
    assert isinstance(terminal["duration_ms"], int) and terminal["duration_ms"] >= 0
    assert all("image_bytes" not in event["payload"] for event in detail["history"])


@pytest.mark.asyncio
async def test_agent_stream_rejects_overlapping_turn_for_same_conversation(conversation_db, monkeypatch):
    import importlib

    from fastapi import HTTPException
    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")
    turn = await store.begin_turn(None, "已有问题")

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

    async def fake_stream(*_args):
        yield 'data: {"type":"history_state","messages":[],"enabled_skills":[]}\n\n'
        yield 'data: {"type":"done","rounds":0}\n\n'

    monkeypatch.setattr(router_module, "get_session_factory", lambda: FileSession)
    monkeypatch.setattr(router_module, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(base_url="http://agent.test/v1", model="test-model"),
    ))
    monkeypatch.setattr(router_module, "stream_agent", fake_stream)
    payload = router_module.AgentRunRequest(
        file_ids=["file-a"], question="追问", conversation_id=turn["conversation_id"],
    )

    response = await router_module.run_agent_stream(payload)
    with pytest.raises(HTTPException) as exc_info:
        await router_module.run_agent_stream(payload)
    assert exc_info.value.status_code == 409

    _ = [chunk async for chunk in response.body_iterator]
    next_response = await router_module.run_agent_stream(payload)
    _ = [chunk async for chunk in next_response.body_iterator]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_safe_snapshot", [False, True])
async def test_agent_stream_persists_cancelled_terminal_and_safe_model_state(
    conversation_db, monkeypatch, has_safe_snapshot,
):
    import importlib

    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")
    turn = await store.begin_turn(None, "已有问题")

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

    stream_entered = asyncio.Event()
    never_finish = asyncio.Event()

    async def fake_stream(*_args):
        if has_safe_snapshot:
            yield "data: " + json.dumps({
                "type": "history_state",
                "messages": [{"role": "user", "content": "SAFE_CHECKPOINT\n用户问题：追问"}],
                "enabled_skills": [],
            }) + "\n\n"
        yield 'data: {"type":"token","text":"部分回答"}\n\n'
        stream_entered.set()
        await never_finish.wait()

    monkeypatch.setattr(router_module, "get_session_factory", lambda: FileSession)
    monkeypatch.setattr(router_module, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(base_url="http://agent.test/v1", model="test-model"),
    ))
    monkeypatch.setattr(router_module, "stream_agent", fake_stream)
    response = await router_module.run_agent_stream(router_module.AgentRunRequest(
        file_ids=["file-a"], question="追问", conversation_id=turn["conversation_id"],
    ))

    async def consume():
        return [chunk async for chunk in response.body_iterator]

    consumer = asyncio.create_task(consume())
    await stream_entered.wait()
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer

    detail = await store.get_conversation(turn["conversation_id"])
    assert all(event["type"] != "model_state" for event in detail["history"])
    cancelled = [event for event in detail["history"] if event["type"] == "cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["turn_id"] != turn["turn_id"]
    from sqlalchemy import select

    async with conversation_db() as session:
        safe_snapshots = (
            await session.execute(
                select(AgentConversationEvent).where(
                    AgentConversationEvent.conversation_id == turn["conversation_id"],
                    AgentConversationEvent.turn_id == cancelled[0]["turn_id"],
                    AgentConversationEvent.event_type == "model_state",
                )
            )
        ).scalars().all()
    assert len(safe_snapshots) == 1
    model_state = await store.get_model_state(turn["conversation_id"])
    assert len(model_state["messages"]) == 1
    assert "用户问题：追问" in model_state["messages"][0]["content"]
    assert ("SAFE_CHECKPOINT" in model_state["messages"][0]["content"]) is has_safe_snapshot
    assert "tool_calls" not in model_state["messages"][0]

    captured = {}

    async def followup_stream(file_ids, question, history, skills):
        captured.update(file_ids=file_ids, question=question, history=history, skills=skills)
        yield "data: " + json.dumps({
            "type": "history_state", "messages": history, "enabled_skills": [],
        }) + "\n\n"
        yield 'data: {"type":"done","rounds":0}\n\n'

    monkeypatch.setattr(router_module, "stream_agent", followup_stream)
    followup = await router_module.run_agent_stream(router_module.AgentRunRequest(
        file_ids=["file-a"], question="继续追问", conversation_id=turn["conversation_id"],
    ))
    _ = [chunk async for chunk in followup.body_iterator]
    assert "用户问题：追问" in captured["history"][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spec_version", "disconnect_at_start"),
    [("2.3", False), ("2.4", False), ("2.4", True)],
)
async def test_agent_stream_disconnect_persists_cancelled_turn(
    conversation_db, monkeypatch, spec_version, disconnect_at_start,
):
    import importlib

    from starlette.requests import ClientDisconnect
    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")
    turn = await store.begin_turn(None, "已有问题")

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

    stream_started = False

    async def fake_stream(*_args):
        nonlocal stream_started
        stream_started = True
        yield "data: " + json.dumps({
            "type": "history_state",
            "messages": [{"role": "user", "content": "用户问题：追问"}],
            "enabled_skills": [],
        }) + "\n\n"
        yield 'data: {"type":"token","text":"部分回答"}\n\n'
        if spec_version == "2.3":
            await asyncio.Event().wait()

    monkeypatch.setattr(router_module, "get_session_factory", lambda: FileSession)
    monkeypatch.setattr(router_module, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(base_url="http://agent.test/v1", model="test-model"),
    ))
    monkeypatch.setattr(router_module, "stream_agent", fake_stream)
    response = await router_module.run_agent_stream(router_module.AgentRunRequest(
        file_ids=["file-a"], question="追问", conversation_id=turn["conversation_id"],
    ))

    disconnect = asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start" and disconnect_at_start:
            raise OSError("client disconnected before response body")
        if message["type"] == "http.response.body" and b'"type":"token"' in message["body"]:
            if spec_version == "2.3":
                disconnect.set()
            else:
                raise OSError("client disconnected")

    scope = {"type": "http", "asgi": {"spec_version": spec_version}, "method": "POST", "path": "/agent/stream", "headers": []}
    try:
        if spec_version == "2.4":
            with pytest.raises(ClientDisconnect):
                await response(scope, receive, send)
        else:
            await response(scope, receive, send)
    finally:
        await response.body_iterator.aclose()

    assert stream_started is not disconnect_at_start
    lock = await store.try_acquire_conversation_turn_lock(turn["conversation_id"])
    assert lock is not None
    lock.release()
    detail = await store.get_conversation(turn["conversation_id"])
    terminal_types = ["done", "error", "cancelled"]
    turn_events = [event for event in detail["history"] if event["turn_id"] != turn["turn_id"]]
    assert [event["type"] for event in turn_events if event["type"] in terminal_types] == ["cancelled"]
    assert any(
        event["type"] == "message" and event["payload"].get("text") == "追问"
        for event in turn_events
    )
    model_state = await store.get_model_state(turn["conversation_id"])
    assert "用户问题：追问" in model_state["messages"][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_write", ["event", "batch_delta", "attachment", "terminal"])
async def test_agent_stream_persistence_failure_never_sends_successful_done(
    conversation_db, monkeypatch, failed_write,
):
    import importlib

    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")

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

    monkeypatch.setattr(router_module, "get_session_factory", lambda: FileSession)
    monkeypatch.setattr(router_module, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(base_url="http://agent.test/v1", model="test-model"),
    ))

    if failed_write == "event":
        original_append_event = store.append_event

        async def fake_stream(*_args):
            yield 'data: {"type":"tool_call","tool_call_id":"c1","name":"search_bm25","arguments":{}}\n\n'
            yield 'data: {"type":"done"}\n\n'

        async def fail_append_event(conversation_id, turn_id, event_type, event_payload):
            if event_type == "tool_call":
                raise OSError("database unavailable")
            return await original_append_event(conversation_id, turn_id, event_type, event_payload)

        monkeypatch.setattr(store, "append_event", fail_append_event)
    elif failed_write == "batch_delta":
        async def fake_stream(*_args):
            yield 'data: {"type":"token","text":"not persisted"}\n\n'
            yield 'data: {"type":"done"}\n\n'

        async def fail_append_events_batch(*_args, **_kwargs):
            raise OSError("database unavailable")

        monkeypatch.setattr(store, "append_events_batch", fail_append_events_batch)
    elif failed_write == "terminal":
        original_append_event = store.append_event

        async def fake_stream(*_args):
            yield 'data: {"type":"token","text":"partial"}\n\n'
            yield 'data: {"type":"done"}\n\n'

        async def fail_append_terminal(conversation_id, turn_id, event_type, event_payload):
            if event_type == "done":
                raise OSError("database unavailable")
            return await original_append_event(conversation_id, turn_id, event_type, event_payload)

        monkeypatch.setattr(store, "append_event", fail_append_terminal)
    else:
        image_data = base64.b64encode(b"jpeg-bytes").decode("ascii")

        async def fake_stream(*_args):
            yield "data: " + json.dumps({
                "type": "tool_result",
                "tool_call_id": "call-1",
                "name": "pdf_reader",
                "content": "page image",
                "images": [{
                    "file_id": "file-a", "file_name": "contract.pdf", "page": 2,
                    "mime_type": "image/jpeg",
                    "data_url": f"data:image/jpeg;base64,{image_data}",
                }],
            }) + "\n\n"
            yield 'data: {"type":"done"}\n\n'

        async def fail_append_attachment(*_args, **_kwargs):
            raise OSError("database unavailable")

        monkeypatch.setattr(store, "append_attachment", fail_append_attachment)

    monkeypatch.setattr(router_module, "stream_agent", fake_stream)
    response = await router_module.run_agent_stream(router_module.AgentRunRequest(
        file_ids=["file-a"], question="问题",
    ))
    chunks = [chunk async for chunk in response.body_iterator]
    events = [router_module._parse_sse_event(chunk) for chunk in chunks]
    events = [event for event in events if event]
    assert not any(event.get("type") == "done" for event in events)
    assert any(event.get("type") == "persistence_error" for event in events)


def test_parse_follow_up_questions_variants_and_filters():
    from service import agent_conversation_service as store

    raw_json = """<think>先想几个追问方向</think>
```json
["核对两份合同的违约金比例差异？", "查看验收条款所在原始页图", "核对两份合同的违约金比例差异？", "与原问题完全一致", "补充第四条应被截断"]
```"""
    parsed = store._parse_follow_up_questions(raw_json, last_question="与原问题完全一致")
    assert parsed == [
        "核对两份合同的违约金比例差异？",
        "查看验收条款所在原始页图",
        "补充第四条应被截断",
    ]

    obj_raw = '{"questions": ["1. 检查付款节点", "- 核对签章页是否齐全"]}'
    assert store._parse_follow_up_questions(obj_raw) == [
        "检查付款节点",
        "核对签章页是否齐全",
    ]

    line_raw = "1. 对比近三年营收变化\n2. 核实关联交易披露情况\n3. 抽查附注原页"
    assert store._parse_follow_up_questions(line_raw) == [
        "对比近三年营收变化",
        "核实关联交易披露情况",
        "抽查附注原页",
    ]


@pytest.mark.asyncio
async def test_follow_up_suggestions_endpoint_persists_caches_and_handles_edge_cases(
    conversation_db, monkeypatch,
):
    import importlib
    from fastapi import HTTPException
    from service import agent_conversation_service as store

    router_module = importlib.import_module("xijuan_agent.router")
    turn = await store.begin_turn(None, "核对合同的付款期限与违约条款")
    cid = turn["conversation_id"]
    tid = turn["turn_id"]
    await store.append_event(
        cid, tid, "message",
        {"role": "user", "text": "核对合同的付款期限与违约条款", "files": [{"file_id": "f1", "file_name": "采购合同.pdf"}]},
    )
    await store.append_event(cid, tid, "token", {"round": 1, "text": "先检索合同正文。"})
    await store.append_event(cid, tid, "tool_call", {"round": 1, "tool_call_id": "c1", "name": "search_bm25", "arguments": {}})
    await store.append_event(cid, tid, "token", {"round": 2, "text": "付款期限为验收后 30 日，逾期按每日万分之五计违约金。"})

    # 未完成轮次不应调用 LLM，直接返回空推荐
    llm_calls = []

    async def fake_request_suggestions(question, answer, file_names, active_skills):
        llm_calls.append({
            "question": question,
            "answer": answer,
            "file_names": file_names,
            "active_skills": active_skills,
        })
        return [
            "违约金是否存在上限约定？",
            "验收标准和验收周期分别是什么？",
            "查看违约条款所在的原始 PDF 页图",
        ]

    monkeypatch.setattr(store, "_request_follow_up_questions", fake_request_suggestions)

    incomplete = await router_module.generate_agent_conversation_suggestions(cid, router_module.AgentSuggestionsRequest(turn_id=tid))
    assert incomplete == {"turn_id": tid, "questions": []}
    assert llm_calls == []

    # 标记 done 后首次请求生成并持久化
    await store.append_event(cid, tid, "done", {"turn_id": tid, "rounds": 2})
    first = await router_module.generate_agent_conversation_suggestions(cid, router_module.AgentSuggestionsRequest())
    assert first["turn_id"] == tid
    assert len(first["questions"]) == 3
    assert len(llm_calls) == 1
    assert llm_calls[0]["question"] == "核对合同的付款期限与违约条款"
    assert "先检索合同正文" not in llm_calls[0]["answer"]
    assert "验收后 30 日" in llm_calls[0]["answer"]
    assert llm_calls[0]["file_names"] == ["采购合同.pdf"]

    # 二次请求直接走历史缓存，不再调用模型
    second = await router_module.generate_agent_conversation_suggestions(cid, router_module.AgentSuggestionsRequest(turn_id=tid))
    assert second == first
    assert len(llm_calls) == 1

    # 会话详情时间线包含持久化后的 suggested_questions 事件
    detail = await store.get_conversation(cid)
    suggestion_events = [item for item in detail["history"] if item["type"] == "suggested_questions"]
    assert len(suggestion_events) == 1
    assert suggestion_events[0]["turn_id"] == tid
    assert suggestion_events[0]["payload"]["questions"] == first["questions"]

    # 不存在的会话返回 404
    with pytest.raises(HTTPException) as exc_info:
        await router_module.generate_agent_conversation_suggestions("missing-conv", router_module.AgentSuggestionsRequest())
    assert exc_info.value.status_code == 404

    # 确认 OpenAPI 文档已包含推荐追问接口
    from app import app
    schema = app.openapi()
    assert "post" in schema["paths"]["/agent/conversations/{conversation_id}/suggestions"]


@pytest.mark.asyncio
async def test_agent_stream_done_event_includes_turn_id(conversation_db, monkeypatch):
    import importlib

    router_module = importlib.import_module("xijuan_agent.router")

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

    async def fake_stream(*_args):
        yield 'data: {"type":"token","text":"完成。"}\n\n'
        yield 'data: {"type":"done","rounds":1}\n\n'

    monkeypatch.setattr(router_module, "get_session_factory", lambda: FileSession)
    monkeypatch.setattr(router_module, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(base_url="http://agent.test/v1", model="test-model"),
    ))
    monkeypatch.setattr(router_module, "stream_agent", fake_stream)
    response = await router_module.run_agent_stream(router_module.AgentRunRequest(
        file_ids=["file-a"], question="测试 turn_id",
    ))
    events = [router_module._parse_sse_event(chunk) for chunk in [c async for c in response.body_iterator]]
    done_events = [e for e in events if e and e.get("type") == "done"]
    assert len(done_events) == 1
    assert isinstance(done_events[0].get("turn_id"), str) and done_events[0]["turn_id"]


@pytest.mark.asyncio
async def test_lightweight_title_and_suggestion_requests_disable_thinking_when_supported(monkeypatch):
    from service import agent_conversation_service as store

    assert store._clean_title("<think>思考一下</think>\n《文档核心观点归纳》") == "文档核心观点归纳"

    captured_payloads = []

    class FakeResponse:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url, json=None, headers=None):
            captured_payloads.append(json)
            if len(captured_payloads) == 1:
                return FakeResponse({"choices": [{"finish_reason": "stop", "message": {"content": "核心观点归纳"}}]})
            if len(captured_payloads) == 2:
                return FakeResponse({"choices": [{"finish_reason": "stop", "message": {"content": '["追问一？","追问二？"]'}}]})
            return FakeResponse({
                "choices": [{"finish_reason": "length", "message": {"content": "", "reasoning_content": "截断思考"}}]
            })

    monkeypatch.setattr(store.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(store, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(
            base_url="http://agent.test/v1",
            model="deepseek-v4.1-flash",
            api_key="test-key",
            timeout=180,
            extra_params={"enable_thinking": True},
        ),
        concurrency=SimpleNamespace(global_llm=10),
    ))

    title = await store._request_title(["请梳理文档核心观点"])
    assert title == "核心观点归纳"
    assert captured_payloads[0]["enable_thinking"] is False
    assert captured_payloads[0]["max_tokens"] >= 512

    suggestions = await store._request_follow_up_questions("问题", "回答内容", ["a.pdf"], [])
    assert suggestions == ["追问一？", "追问二？"]
    assert captured_payloads[1]["enable_thinking"] is False
    assert captured_payloads[1]["max_tokens"] >= 1024

    # 未在 extra_params 配置思考开关时不注入私有字段，空正文返回 None
    monkeypatch.setattr(store, "get_config", lambda: SimpleNamespace(
        agent=SimpleNamespace(
            base_url="http://agent.test/v1",
            model="gpt-4o-mini",
            api_key="test-key",
            timeout=180,
            extra_params={},
        ),
        concurrency=SimpleNamespace(global_llm=10),
    ))
    empty_title = await store._request_title(["请梳理文档核心观点"])
    assert empty_title is None
    assert "enable_thinking" not in captured_payloads[2]


