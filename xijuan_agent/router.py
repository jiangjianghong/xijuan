"""独立文档智能体工作台的 HTTP 入口。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, or_, select

from model.database import get_session_factory
from model.tables import File as FileModel
from utils.config import get_config
from utils.token_usage import token_usage_scope
from xijuan_agent.agent import stream_agent
from service import agent_conversation_service as conversation_service


router = APIRouter(prefix="/agent", tags=["智能体工作台"])
_PAGE = Path(__file__).resolve().parent / "ui" / "agent.html"


class AgentRunRequest(BaseModel):
    file_ids: list[str] = Field(default_factory=list, max_length=20)
    # 兼容最初的单文件 Agent 客户端。
    file_id: str | None = Field(default=None, max_length=64)
    question: str = Field(min_length=1, max_length=12000)
    history: list[dict[str, Any]] = Field(default_factory=list, max_length=240)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=36)

    @model_validator(mode="after")
    def normalize_references(self) -> "AgentRunRequest":
        ids = [str(value).strip() for value in self.file_ids if str(value).strip()]
        if self.file_id and self.file_id.strip():
            ids.insert(0, self.file_id.strip())
        self.file_ids = list(dict.fromkeys(ids))
        if not self.file_ids:
            raise ValueError("file_ids 至少需要一个已处理完成的文件")
        if len(self.file_ids) > 20:
            raise ValueError("单条消息最多引用 20 个文件")
        self.question = self.question.strip()
        if not self.question:
            raise ValueError("question 不能为空")
        return self


class AgentConversationMessage(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(max_length=200000)
    outcome: str | None = Field(default=None, max_length=100)


class AgentConversationUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    messages: list[AgentConversationMessage] | None = Field(default=None, max_length=500)
    file_ids: list[str] | None = Field(default=None, max_length=20)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("title 不能为空")
        return value.strip() if value is not None else value


def _parse_sse_event(chunk: str) -> dict[str, Any] | None:
    data = "\n".join(
        line[5:].strip() for line in chunk.splitlines() if line.startswith("data:")
    )
    if not data:
        return None
    try:
        value = json.loads(data)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


@router.get("", include_in_schema=False)
async def agent_page():
    return FileResponse(_PAGE, media_type="text/html; charset=utf-8")


@router.get("/files")
async def list_agent_files(
    q: str = Query(default="", max_length=200),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
):
    """给工作台选择器使用的已处理文件搜索列表。"""
    async with get_session_factory()() as session:
        filters = [FileModel.progress == "complete"]
        query = q.strip()
        if query:
            escaped_query = query.replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped_query}%"
            filters.append(or_(FileModel.file_name.ilike(pattern, escape="\\"), FileModel.file_id.ilike(pattern, escape="\\")))
        total = await session.scalar(select(func.count(FileModel.file_id)).where(*filters)) or 0
        rows = (
            await session.execute(
                select(FileModel.file_id, FileModel.file_name, FileModel.create_time, FileModel.type_id)
                .where(*filters)
                .order_by(FileModel.create_time.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    return {
        "items": [
            {
                "file_id": row.file_id,
                "file_name": row.file_name,
                "create_time": row.create_time.isoformat() if row.create_time else None,
                "type_id": row.type_id or "default",
            }
            for row in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/conversations")
async def list_agent_conversations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
):
    """按最近更新时间分页读取智能体会话。"""
    return await conversation_service.list_conversations(page, page_size)


@router.get("/conversations/{conversation_id}")
async def get_agent_conversation(conversation_id: str):
    """读取会话标题、时间、问答记录及引用文件。"""
    detail = await conversation_service.get_conversation(conversation_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="对话不存在")

    file_ids = detail["file_ids"]
    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                select(FileModel.file_id, FileModel.file_name, FileModel.progress)
                .where(FileModel.file_id.in_(file_ids))
            )
        ).all() if file_ids else []
    files_by_id = {row.file_id: row for row in rows}
    detail["files"] = [
        {
            "file_id": file_id,
            "file_name": files_by_id[file_id].file_name or file_id
            if file_id in files_by_id else file_id,
            "available": file_id in files_by_id and files_by_id[file_id].progress == "complete",
        }
        for file_id in file_ids
    ]
    return detail


@router.patch("/conversations/{conversation_id}")
async def update_agent_conversation(
    conversation_id: str,
    payload: AgentConversationUpdateRequest,
):
    """更新手动标题、问答记录或引用文件。"""
    if "title" in payload.model_fields_set and payload.title is None:
        raise HTTPException(status_code=422, detail="title 不能为空")
    if "messages" in payload.model_fields_set and payload.messages is None:
        raise HTTPException(status_code=422, detail="messages 不能为 null")
    if "file_ids" in payload.model_fields_set and payload.file_ids is None:
        raise HTTPException(status_code=422, detail="file_ids 不能为 null")
    result = await conversation_service.update_conversation(
        conversation_id,
        title=payload.title,
        title_was_provided="title" in payload.model_fields_set,
        messages=[message.model_dump(exclude_none=True) for message in payload.messages or []],
        messages_were_provided="messages" in payload.model_fields_set,
        file_ids=payload.file_ids,
        file_ids_were_provided="file_ids" in payload.model_fields_set,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="对话不存在")
    return result


@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def run_agent_stream(payload: AgentRunRequest):
    question = payload.question
    file_ids = payload.file_ids

    config = get_config().agent
    if not config.base_url.strip() or not config.model.strip():
        raise HTTPException(status_code=503, detail="请先在系统设置的 Agent 分组配置模型服务地址和模型名称")

    async with get_session_factory()() as session:
        rows = (
            await session.execute(select(FileModel).where(FileModel.file_id.in_(file_ids)))
        ).scalars().all()
        by_id = {row.file_id: row for row in rows}
        missing = [file_id for file_id in file_ids if file_id not in by_id]
        if missing:
            raise HTTPException(status_code=404, detail=f"文件不存在：{', '.join(missing)}")
        incomplete = [row.file_name or row.file_id for row in rows if row.progress != "complete"]
        if incomplete:
            raise HTTPException(status_code=409, detail=f"文件尚未处理完成：{', '.join(incomplete)}")

    try:
        conversation = await conversation_service.begin_turn(
            payload.conversation_id, question, file_ids
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="对话不存在") from exc

    async def event_stream():
        title_task = None
        title_value = None
        answer_parts: list[str] = []
        terminal_event = None
        terminal_data = None
        answer_outcome: str | None = "研究中断"
        assistant_saved = False
        last_context_usage = None

        async def persist_answer() -> None:
            nonlocal assistant_saved
            try:
                assistant_saved = await conversation_service.append_assistant_message(
                    conversation["conversation_id"],
                    "".join(answer_parts),
                    outcome=answer_outcome,
                )
            except Exception as exc:
                logger.warning(
                    "智能体回答持久化失败 conversation_id={} error={}",
                    conversation["conversation_id"],
                    exc,
                )

        yield f"data: {json.dumps({'type': 'conversation', 'conversation_id': conversation['conversation_id'], 'title': conversation['title'], 'title_generation_due': conversation['generate_title']}, ensure_ascii=False)}\n\n"

        try:
            async with token_usage_scope("agent_run") as usage:
                if conversation["generate_title"]:
                    title_task = asyncio.create_task(
                        conversation_service.generate_title(
                            conversation["conversation_id"],
                            conversation["question_count"],
                            conversation["title_questions"],
                        )
                    )
                async for chunk in stream_agent(file_ids, question, payload.history):
                    event = _parse_sse_event(chunk)
                    if event and event.get("type") == "token":
                        answer_parts.append(str(event.get("text") or ""))
                    if event and event.get("type") == "context_window":
                        last_context_usage = event
                        try:
                            await conversation_service.save_context_usage(
                                conversation["conversation_id"], event
                            )
                        except Exception as exc:
                            logger.warning(
                                "智能体上下文用量持久化失败 conversation_id={} error={}",
                                conversation["conversation_id"],
                                exc,
                            )
                    if event and event.get("type") in {"done", "error"}:
                        terminal_data = event
                        answer_outcome = "研究中断" if event["type"] == "error" else None
                    else:
                        yield chunk

                if title_task is not None:
                    try:
                        title_value = await title_task
                    except Exception as exc:
                        logger.warning("智能体标题任务失败 conversation_id={} error={}", conversation["conversation_id"], exc)
                usage_snapshot = usage.snapshot()
                if terminal_data is not None:
                    terminal_data["token_usage"] = usage_snapshot
                    terminal_event = f"data: {json.dumps(terminal_data, ensure_ascii=False, separators=(',', ':'))}\n\n"
                if last_context_usage:
                    try:
                        await conversation_service.save_context_usage(
                            conversation["conversation_id"],
                            {**last_context_usage, "token_usage": usage_snapshot},
                        )
                    except Exception as exc:
                        logger.warning(
                            "智能体 Token 用量持久化失败 conversation_id={} error={}",
                            conversation["conversation_id"], exc,
                        )

            if title_value:
                yield f"data: {json.dumps({'type': 'conversation_title', 'conversation_id': conversation['conversation_id'], 'title': title_value}, ensure_ascii=False)}\n\n"
            await persist_answer()
            if terminal_event:
                yield terminal_event
        finally:
            if not assistant_saved:
                await persist_answer()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
