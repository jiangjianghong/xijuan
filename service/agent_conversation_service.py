"""文档研究智能体会话的持久化与标题生成。"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx
from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_session_factory
from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
)
from utils.concurrency import get_limiter
from utils.config import get_config
from utils.token_usage import estimate_messages_tokens, has_token_usage_scope, record_token_usage
from utils.tokenizer import count_tokens, encoding_name_for


TITLE_GENERATION_COUNTS = {1, 3, 5}
FALLBACK_TITLE_LENGTH = 32
_CONVERSATION_TURN_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_CONVERSATION_TURN_LOCKS_GUARD = asyncio.Lock()


async def try_acquire_conversation_turn_lock(conversation_id: str) -> asyncio.Lock | None:
    """在单 worker 内拒绝同一会话的重叠轮次。"""
    async with _CONVERSATION_TURN_LOCKS_GUARD:
        lock = _CONVERSATION_TURN_LOCKS.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            _CONVERSATION_TURN_LOCKS[conversation_id] = lock
        if lock.locked():
            return None
        await lock.acquire()
        return lock


async def migrate_legacy_agent_conversations(session: AsyncSession) -> int:
    """将旧会话消息及其引用、用量快照一次性迁移为事件。"""
    rows = (await session.execute(select(AgentConversation))).scalars().all()
    migrated = 0
    for row in rows:
        messages = row.messages or []
        file_ids = row.file_ids or []
        context_usage = row.context_usage
        if not messages and not file_ids and not context_usage:
            continue

        legacy_turn = 0
        turn_id = f"legacy-{legacy_turn}"
        for message in messages:
            if message.get("role") == "user":
                legacy_turn += 1
                turn_id = f"legacy-{legacy_turn}"
            session.add(AgentConversationEvent(
                conversation_id=row.conversation_id,
                turn_id=turn_id,
                event_type="message",
                payload={**message, "source": "legacy_migration"},
                created_at=row.created_at,
            ))
        if file_ids:
            session.add(AgentConversationEvent(
                conversation_id=row.conversation_id,
                turn_id="legacy-references",
                event_type="file_references",
                payload={"file_ids": file_ids, "source": "legacy_migration"},
                created_at=row.created_at,
            ))
        if context_usage:
            session.add(AgentConversationEvent(
                conversation_id=row.conversation_id,
                turn_id="legacy-context",
                event_type="context_usage",
                payload={"usage": context_usage, "source": "legacy_migration"},
                created_at=row.created_at,
            ))
        row.messages = []
        row.file_ids = []
        row.context_usage = None
        migrated += 1

    if migrated:
        await session.commit()
    return migrated


def fallback_title(question: str) -> str:
    """首个 AI 标题生成完成前，用首个问题生成可读标题。"""
    normalized = re.sub(r"\s+", " ", question).strip()
    if len(normalized) <= FALLBACK_TITLE_LENGTH:
        return normalized or "新研究"
    return normalized[:FALLBACK_TITLE_LENGTH].rstrip() + "…"


def _conversation_payload(row: AgentConversation) -> dict[str, Any]:
    return {
        "conversation_id": row.conversation_id,
        "title": row.title,
        "title_edited": bool(row.title_edited),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _event_payload(row: AgentConversationEvent) -> dict[str, Any]:
    return {
        "event_id": row.event_id,
        "turn_id": row.turn_id,
        "type": row.event_type,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "payload": row.payload,
    }


def _attachment_payload(
    row: AgentConversationAttachment, *, include_bytes: bool = False,
) -> dict[str, Any]:
    payload = {
        "attachment_id": row.attachment_id,
        "conversation_id": row.conversation_id,
        "turn_id": row.turn_id,
        "tool_call_id": row.tool_call_id,
        "file_id": row.file_id,
        "page_num": row.page_num,
        "mime_type": row.mime_type,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    if include_bytes:
        payload["image_bytes"] = row.image_bytes
    return payload


async def begin_turn(
    conversation_id: str | None,
    question: str,
) -> dict[str, Any]:
    """创建会话并更新标题生成元数据，不写入会话历史。"""
    now = datetime.now()
    turn_id = str(uuid4())
    async with get_session_factory()() as session:
        if conversation_id:
            row = (
                await session.execute(
                    select(AgentConversation)
                    .where(AgentConversation.conversation_id == conversation_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                raise LookupError(f"智能体会话不存在: {conversation_id}")
        else:
            conversation_id = str(uuid4())
            row = AgentConversation(
                conversation_id=conversation_id,
                title=fallback_title(question),
                title_edited=False,
                title_generation_count=0,
                question_count=0,
                questions=[],
                created_at=now,
                updated_at=now,
            )
            session.add(row)

        question_count = int(row.question_count or 0) + 1
        row.question_count = question_count
        questions = list(row.questions or [])
        if question_count <= max(TITLE_GENERATION_COUNTS):
            questions.append(question)
        row.questions = questions
        row.updated_at = now

        generate_title = (
            not row.title_edited
            and question_count in TITLE_GENERATION_COUNTS
        )
        if generate_title:
            row.title_generation_count = question_count
        await session.commit()
        return {
            **_conversation_payload(row),
            "turn_id": turn_id,
            "question_count": question_count,
            "generate_title": generate_title,
            "title_questions": questions if generate_title else [],
        }


async def append_event(
    conversation_id: str,
    turn_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """追加一个会话事件，并在同一事务中更新会话活动时间。"""
    async with get_session_factory()() as session:
        row = (
            await session.execute(
                select(AgentConversation)
                .where(AgentConversation.conversation_id == conversation_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise LookupError(f"智能体会话不存在: {conversation_id}")
        now = datetime.now()
        event = AgentConversationEvent(
            conversation_id=conversation_id,
            turn_id=turn_id,
            event_type=event_type,
            payload=payload,
            created_at=now,
        )
        session.add(event)
        row.updated_at = now
        await session.commit()
        return _event_payload(event)


async def append_attachment(
    conversation_id: str,
    turn_id: str,
    tool_call_id: str,
    file_id: str,
    page_num: int,
    mime_type: str,
    image_bytes: bytes,
) -> dict[str, Any]:
    """保存属于指定会话的工具页图附件。"""
    async with get_session_factory()() as session:
        row = (
            await session.execute(
                select(AgentConversation)
                .where(AgentConversation.conversation_id == conversation_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise LookupError(f"智能体会话不存在: {conversation_id}")
        now = datetime.now()
        attachment = AgentConversationAttachment(
            conversation_id=conversation_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            file_id=file_id,
            page_num=page_num,
            mime_type=mime_type,
            image_bytes=image_bytes,
            created_at=now,
        )
        session.add(attachment)
        row.updated_at = now
        await session.commit()
        return _attachment_payload(attachment)


async def get_attachment(
    conversation_id: str, attachment_id: str,
) -> dict[str, Any] | None:
    try:
        attachment_id = int(attachment_id)
    except (TypeError, ValueError):
        return None
    async with get_session_factory()() as session:
        row = (
            await session.execute(
                select(AgentConversationAttachment).where(
                    AgentConversationAttachment.conversation_id == conversation_id,
                    AgentConversationAttachment.attachment_id == attachment_id,
                )
            )
        ).scalar_one_or_none()
        return _attachment_payload(row, include_bytes=True) if row else None


async def get_model_state(conversation_id: str) -> dict[str, Any] | None:
    async with get_session_factory()() as session:
        row = (
            await session.execute(
                select(AgentConversationEvent)
                .where(
                    AgentConversationEvent.conversation_id == conversation_id,
                    AgentConversationEvent.event_type == "model_state",
                )
                .order_by(AgentConversationEvent.event_id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if row is None:
        return None
    payload = row.payload if isinstance(row.payload, dict) else {}
    messages = payload.get("messages")
    enabled_skills = payload.get("enabled_skills")
    return {
        "messages": messages if isinstance(messages, list) else [],
        "enabled_skills": enabled_skills if isinstance(enabled_skills, list) else [],
    }


async def update_conversation(
    conversation_id: str,
    *,
    title: str | None = None,
    title_was_provided: bool = False,
) -> dict[str, Any] | None:
    """仅更新会话标题。"""
    async with get_session_factory()() as session:
        row = await session.get(AgentConversation, conversation_id)
        if row is None:
            return None
        if title_was_provided:
            row.title = re.sub(r"\s+", " ", (title or "")).strip()
            row.title_edited = True
        row.updated_at = datetime.now()
        await session.commit()
        return _conversation_payload(row)


async def list_conversations(page: int, page_size: int) -> dict[str, Any]:
    async with get_session_factory()() as session:
        total = await session.scalar(select(func.count(AgentConversation.conversation_id))) or 0
        rows = (
            await session.execute(
                select(
                    AgentConversation.conversation_id,
                    AgentConversation.title,
                    AgentConversation.created_at,
                    AgentConversation.updated_at,
                )
                .order_by(
                    AgentConversation.updated_at.desc(),
                    AgentConversation.created_at.desc(),
                    AgentConversation.conversation_id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    return {
        "items": [
            {
                "conversation_id": row.conversation_id,
                "title": row.title,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
            for row in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def get_conversation(conversation_id: str) -> dict[str, Any] | None:
    async with get_session_factory()() as session:
        row = await session.get(AgentConversation, conversation_id)
        if row is None:
            return None
        events = (
            await session.execute(
                select(AgentConversationEvent)
                .where(AgentConversationEvent.conversation_id == conversation_id)
                .order_by(AgentConversationEvent.event_id)
            )
        ).scalars().all()

    file_refs: dict[str, dict[str, str]] = {}
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.event_type == "file_references":
            references = [
                {"file_id": file_id, "file_name": file_id}
                for file_id in payload.get("file_ids", [])
                if isinstance(file_id, str) and file_id
            ]
        elif event.event_type == "message" and payload.get("role") == "user":
            references = payload.get("files") or []
        else:
            continue

        for reference in references:
            if not isinstance(reference, dict):
                continue
            file_id = reference.get("file_id")
            if isinstance(file_id, str) and file_id:
                file_refs.setdefault(file_id, {
                    "file_id": file_id,
                    "file_name": str(reference.get("file_name") or file_id),
                })

    return {
        **_conversation_payload(row),
        "history": [_event_payload(event) for event in events],
        "files": list(file_refs.values()),
    }


def _clean_title(value: str) -> str:
    value = value.strip().strip("\"'`“”‘’《》")
    value = re.sub(r"^(标题|对话标题)\s*[:：]\s*", "", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:80].rstrip("，。；、：:;-")


async def _request_title(questions: list[str]) -> str | None:
    config = get_config()
    agent_config = config.agent
    if not agent_config.base_url.strip() or not agent_config.model.strip():
        return None

    headers = {"Content-Type": "application/json"}
    if agent_config.api_key:
        headers["Authorization"] = f"Bearer {agent_config.api_key}"
    payload = {
        "model": agent_config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "请只根据用户提出的问题概括一个简洁、具体的中文对话标题，优先提炼主题，"
                    "不要照抄完整问题。仅输出标题，不加引号、不解释。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(questions, ensure_ascii=False),
            },
        ],
        "temperature": 0.2,
        "max_tokens": 64,
    }
    limiter = get_limiter("global_llm", config.concurrency.global_llm)
    timeout = httpx.Timeout(min(agent_config.timeout, 20), connect=min(agent_config.timeout, 20))
    async with limiter.context({"stage": "agent_title", "model": agent_config.model}):
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{agent_config.base_url.rstrip('/')}/chat/completions",
                json=payload,
                headers=headers,
            )
    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"].get("content")
    if has_token_usage_scope():
        encoding_name = encoding_name_for(config)
        record_token_usage(
            "agent_title", data.get("usage"),
            estimated_prompt_tokens=estimate_messages_tokens(payload["messages"], encoding_name),
            estimated_completion_tokens=count_tokens(content or "", encoding_name),
        )
    if not isinstance(content, str):
        return None
    title = _clean_title(content)
    return title or None


async def generate_title(conversation_id: str, question_count: int, questions: list[str]) -> str | None:
    """标题生成失败时保留原标题；旧轮次完成不得覆盖新标题。"""
    try:
        async with get_session_factory()() as session:
            row = await session.get(AgentConversation, conversation_id)
            if (
                row is None
                or row.title_edited
                or row.title_generation_count != question_count
            ):
                return None
        title = await _request_title(questions)
        if not title:
            return None
        async with get_session_factory()() as session:
            row = await session.get(AgentConversation, conversation_id)
            if (
                row is None
                or row.title_edited
                or row.title_generation_count != question_count
            ):
                return None
            row.title = title
            row.updated_at = datetime.now()
            await session.commit()
        return title
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("智能体会话标题生成失败 conversation_id={} error={}", conversation_id, exc)
        return None
