"""独立文档智能体工作台的 HTTP 入口。"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from uuid import UUID, uuid4

import anyio
from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import FileResponse, StreamingResponse
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from starlette.background import BackgroundTask
from starlette.types import Send

from model.database import get_session_factory
from model.tables import File as FileModel
from utils.config import get_config
from utils.token_usage import token_usage_scope
from xijuan_agent.agent import stream_agent
from xijuan_agent import skills
from xijuan_agent.skills import LoadedSkill, SkillMetadata
from service import agent_conversation_service as conversation_service


router = APIRouter(prefix="/agent", tags=["智能体工作台"])
_PAGE = Path(__file__).resolve().parent / "ui" / "agent.html"
_FINALIZE_TIMEOUT_SECONDS = 10.0
_LEASE_RELEASE_TIMEOUT_SECONDS = 5.0


class AgentStreamingResponse(StreamingResponse):
    def __init__(self, *args: Any, finalize: Callable[[], Awaitable[None]], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._finalize = finalize

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        except BaseException:
            # 首帧或任意发送异常（含非 OSError/CancelledError）均须使用 shielded 超时收尾并释放租约
            with anyio.move_on_after(_FINALIZE_TIMEOUT_SECONDS, shield=True):
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    try:
                        await close()
                    except BaseException:
                        pass
            with anyio.move_on_after(_FINALIZE_TIMEOUT_SECONDS + _LEASE_RELEASE_TIMEOUT_SECONDS, shield=True):
                await self._finalize()
            raise


class AgentRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_ids: list[str] = Field(min_length=1, max_length=20)
    question: str = Field(min_length=1, max_length=12000)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=36)
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None

    @field_validator("conversation_id", mode="before")
    @classmethod
    def validate_conversation_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("conversation_id 必须是合法的 UUID 字符串")
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("conversation_id 不能为空")
        try:
            parsed = UUID(normalized)
        except ValueError as exc:
            raise ValueError("conversation_id 必须是合法的 UUID 格式") from exc
        return str(parsed).lower()

    @model_validator(mode="after")
    def normalize_references(self) -> "AgentRunRequest":
        ids = [str(value).strip() for value in self.file_ids if str(value).strip()]
        self.file_ids = list(dict.fromkeys(ids))
        if not self.file_ids:
            raise ValueError("file_ids 至少需要一个已处理完成的文件")
        if len(self.file_ids) > 20:
            raise ValueError("单条消息最多引用 20 个文件")
        self.question = self.question.strip()
        if not self.question:
            raise ValueError("question 不能为空")
        return self


class AgentConversationUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("title 不能为空")
        return value.strip()


class AgentSuggestionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("turn_id")
    @classmethod
    def validate_turn_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("turn_id 不能为空")
        return cleaned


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


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _restore_enabled_skills(snapshots: list[Any]) -> list[LoadedSkill]:
    restored = []
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        name = snapshot.get("name")
        description = snapshot.get("description")
        body = snapshot.get("body")
        content_hash = snapshot.get("content_hash")
        allowed_tools = snapshot.get("allowed_tools")
        if (
            not isinstance(name, str)
            or not isinstance(description, str)
            or not isinstance(body, str)
            or not isinstance(content_hash, str)
            or not isinstance(allowed_tools, list)
            or not all(isinstance(tool, str) for tool in allowed_tools)
        ):
            continue
        restored.append(LoadedSkill(
            metadata=SkillMetadata(name=name, description=description),
            body=body,
            allowed_tools=tuple(allowed_tools),
            content_hash=content_hash,
        ))
    return restored


async def _replace_image_data_urls(
    conversation_id: str, turn_id: str, event: dict[str, Any],
) -> dict[str, Any]:
    images = event.get("images")
    if not isinstance(images, list):
        return event

    public_images = []
    for image in images:
        if not isinstance(image, dict):
            continue
        data_url = image.get("data_url")
        if not isinstance(data_url, str):
            public_images.append({key: value for key, value in image.items() if key != "data_url"})
            continue
        header, separator, encoded = data_url.partition(",")
        mime_type = image.get("mime_type")
        if (
            not separator
            or header != f"data:{mime_type};base64"
            or mime_type not in {"image/jpeg", "image/png", "image/webp"}
        ):
            raise ValueError("页图 data URL 格式无效")
        image_bytes = base64.b64decode(encoded, validate=True)
        file_id = image.get("file_id")
        page_num = image.get("page")
        if not isinstance(file_id, str) or not file_id:
            raise ValueError("页图缺少来源文件 ID")
        if not isinstance(page_num, int) or isinstance(page_num, bool):
            page_num = None
        attachment = await conversation_service.append_attachment(
            conversation_id,
            turn_id,
            str(event.get("tool_call_id") or "unknown"),
            file_id,
            page_num,
            mime_type,
            image_bytes,
        )
        public_images.append({
            **{key: value for key, value in image.items() if key != "data_url"},
            "attachment_id": attachment["attachment_id"],
            "url": (
                f"/agent/conversations/{conversation_id}/attachments/"
                f"{attachment['attachment_id']}"
            ),
        })
    return {**event, "images": public_images}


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


@router.get("/skills")
async def list_agent_skills():
    """返回当前可用的 Skill 元数据，不加载正文。"""
    return [
        {"name": skill.name, "description": skill.description}
        for skill in skills.discover_skills()
    ]


@router.get(
    "/conversations/{conversation_id}/attachments/{attachment_id}",
    response_class=Response,
    responses={
        200: {
            "description": "PDF 页图二进制内容",
            "content": {
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}},
                "image/webp": {"schema": {"type": "string", "format": "binary"}},
            },
        },
        404: {"description": "附件不存在或不属于该会话"},
    },
)
async def get_agent_attachment(conversation_id: str, attachment_id: str):
    """仅读取属于指定会话的页图附件。"""
    attachment = await conversation_service.get_attachment(conversation_id, attachment_id)
    if attachment is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    return Response(
        content=attachment["image_bytes"],
        media_type=attachment["mime_type"],
        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/conversations")
async def list_agent_conversations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
):
    """按最近更新时间分页读取智能体会话。"""
    return await conversation_service.list_conversations(page, page_size)


@router.get("/conversations/{conversation_id}")
async def get_agent_conversation(conversation_id: str):
    """读取会话元数据及按序排列的完整事件历史。"""
    detail = await conversation_service.get_conversation(conversation_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="对话不存在")
    return detail


@router.patch("/conversations/{conversation_id}")
async def update_agent_conversation(
    conversation_id: str,
    payload: AgentConversationUpdateRequest,
):
    """仅更新手动标题。"""
    result = await conversation_service.update_conversation(
        conversation_id,
        title=payload.title,
        title_was_provided=True,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="对话不存在")
    return result


@router.post("/conversations/{conversation_id}/suggestions")
async def generate_agent_conversation_suggestions(
    conversation_id: str,
    payload: AgentSuggestionsRequest | None = None,
):
    """基于已完成轮次的问答内容生成并持久化推荐追问。"""
    result = await conversation_service.generate_follow_up_questions(
        conversation_id,
        turn_id=payload.turn_id if payload else None,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="对话不存在")
    return result


@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
        409: {"description": "引用文件尚未处理完成，或该对话已有研究轮次正在运行"},
        429: {"description": "当前活跃智能体会话数已达上限，请稍后重试"},
    },
)
async def run_agent_stream(payload: AgentRunRequest):
    question = payload.question
    file_ids = payload.file_ids

    config = get_config().agent
    if not config.base_url.strip() or not config.model.strip():
        raise HTTPException(status_code=503, detail="请先在系统设置的 Agent 分组配置模型服务地址和模型名称")

    turn_lock_ttl = max(20, int(getattr(config, "turn_lock_ttl_seconds", 60)))
    max_active_sessions = max(1, int(getattr(config, "max_active_sessions", 20)))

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
        files = [
            {"file_id": file_id, "file_name": by_id[file_id].file_name or file_id}
            for file_id in file_ids
        ]

    # 入口全局活跃会话数限流（跨实例按未过期 MySQL 租约数统计）
    active_sessions = await conversation_service.count_active_sessions()
    if active_sessions >= max_active_sessions:
        raise HTTPException(status_code=429, detail="当前活跃对话数已达上限，请稍后再试")

    lease_owner = conversation_service.INSTANCE_ID
    turn_id = str(uuid4())
    conversation_id = payload.conversation_id
    turn_lease_acquired = False
    turn_lease_released = False

    async def release_turn_lease_safe() -> None:
        nonlocal turn_lease_released
        if not turn_lease_acquired or turn_lease_released or not conversation_id:
            return
        try:
            await conversation_service.release_turn_lease(conversation_id, turn_id)
            turn_lease_released = True
        except Exception as exc:
            logger.warning(
                "释放智能体会话租约失败（将等待 TTL 过期自动释放） conversation_id={} turn_id={} error={}",
                conversation_id, turn_id, exc,
            )

    if conversation_id:
        acquired = await conversation_service.try_acquire_turn_lease(
            conversation_id, turn_id, lease_owner, turn_lock_ttl,
        )
        if not acquired:
            if not await conversation_service.conversation_exists(conversation_id):
                raise HTTPException(status_code=404, detail="对话不存在")
            raise HTTPException(status_code=409, detail="该对话已有研究轮次正在运行")
        turn_lease_acquired = True

    try:
        try:
            if conversation_id:
                conversation = await conversation_service.begin_turn(
                    conversation_id, question, turn_id=turn_id,
                )
            else:
                # 首轮预生成小写 UUID 与 turn_id，随首条 INSERT 带租约原子落库后再下发 SSE
                new_cid = str(uuid4())
                conversation = await conversation_service.begin_turn(
                    None,
                    question,
                    new_conversation_id=new_cid,
                    turn_id=turn_id,
                    lease_owner=lease_owner,
                    lease_ttl_seconds=turn_lock_ttl,
                )
                conversation_id = conversation["conversation_id"]
                turn_lease_acquired = True
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="对话不存在") from exc
        model_state = await conversation_service.get_model_state(conversation["conversation_id"])
        messages = model_state["messages"] if model_state else []
        enabled_skill_snapshots = list(model_state["enabled_skills"] if model_state else [])
        prior_enabled_skill_snapshots = list(enabled_skill_snapshots)
        enabled_skills = _restore_enabled_skills(enabled_skill_snapshots)
    except BaseException:
        with anyio.move_on_after(_LEASE_RELEASE_TIMEOUT_SECONDS, shield=True):
            await release_turn_lease_safe()
        raise

    stream_task: asyncio.Task[Any] | None = None
    lease_lost = False

    def on_lease_lost() -> None:
        nonlocal lease_lost
        lease_lost = True
        if stream_task is not None and not stream_task.done():
            stream_task.cancel()

    heartbeat_task: asyncio.Task[None] | None = asyncio.create_task(
        conversation_service.turn_lease_heartbeat(
            conversation["conversation_id"],
            turn_id,
            lease_owner,
            turn_lock_ttl,
            on_lease_lost,
        )
    )

    async def stop_heartbeat() -> None:
        if heartbeat_task is not None and not heartbeat_task.done():
            heartbeat_task.cancel()
        if heartbeat_task is not None:
            await asyncio.gather(heartbeat_task, return_exceptions=True)

    safe_model_state = {
        "messages": list(messages),
        "enabled_skills": prior_enabled_skill_snapshots,
    }
    state_persisted = False
    user_message_persisted = False
    turn_terminal_persisted = False
    cancelled_persisted = False
    stream_aborted = False

    async def persist_user_message() -> None:
        nonlocal user_message_persisted
        if user_message_persisted:
            return
        task = asyncio.create_task(conversation_service.append_event(
            conversation["conversation_id"],
            conversation["turn_id"],
            "message",
            {"role": "user", "text": question, "files": files},
        ))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True):
                result = (await asyncio.gather(task, return_exceptions=True))[0]
            if not isinstance(result, BaseException):
                user_message_persisted = True
            raise
        user_message_persisted = True

    async def persist_cancelled_turn() -> None:
        nonlocal state_persisted, cancelled_persisted
        if (
            turn_terminal_persisted
            or cancelled_persisted
            or stream_aborted
        ):
            return
        if not user_message_persisted:
            try:
                await persist_user_message()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("智能体取消时用户消息保存失败 conversation_id={} error={}", conversation["conversation_id"], exc)
        if not state_persisted:
            references = "\n".join(
                f"- {item['file_name']} (file_id: {item['file_id']})"
                for item in files
            )
            cancel_model_state = {
                "messages": [
                    *messages,
                    {
                        "role": "user",
                        "content": f"当前对话引用文件：\n{references}\n\n用户问题：{question}",
                    },
                ],
                "enabled_skills": prior_enabled_skill_snapshots,
            }
            try:
                await conversation_service.append_event(
                    conversation["conversation_id"],
                    conversation["turn_id"],
                    "model_state",
                    cancel_model_state,
                )
                state_persisted = True
            except Exception as exc:
                logger.warning("智能体取消时续聊状态保存失败 conversation_id={} error={}", conversation["conversation_id"], exc)
        try:
            await conversation_service.append_event(
                conversation["conversation_id"],
                conversation["turn_id"],
                "cancelled",
                {"message": "本次研究已停止"},
            )
            cancelled_persisted = True
        except Exception as exc:
            logger.warning("智能体取消终态保存失败 conversation_id={} error={}", conversation["conversation_id"], exc)

    async def _event_stream():
        nonlocal safe_model_state, state_persisted
        nonlocal user_message_persisted, turn_terminal_persisted, stream_aborted
        started_at = time.monotonic()
        title_task = None
        title_value = None
        conversation_id = conversation["conversation_id"]
        try:
            await persist_user_message()
        except Exception as exc:
            stream_aborted = True
            logger.warning("智能体用户消息持久化失败 conversation_id={} error={}", conversation_id, exc)
            yield _sse({"type": "persistence_error", "message": "用户消息未能保存，请重试。"})
            return

        yield _sse({
            "type": "conversation",
            "conversation_id": conversation_id,
            "title": conversation["title"],
            "title_generation_due": conversation["generate_title"],
        })
        if conversation["generate_title"]:
            title_task = asyncio.create_task(
                conversation_service.generate_title(
                    conversation_id,
                    conversation["question_count"],
                    conversation["title_questions"],
                )
            )

        terminal_event: dict[str, Any] | None = None
        persistence_failure: Exception | None = None
        try:
            async with token_usage_scope("agent_run") as usage:
                try:
                    agent_stream = (
                        stream_agent(
                            file_ids, question, messages, enabled_skills,
                            reasoning_effort=payload.reasoning_effort,
                        )
                        if payload.reasoning_effort is not None
                        else stream_agent(file_ids, question, messages, enabled_skills)
                    )
                    async for chunk in agent_stream:
                        event = _parse_sse_event(chunk)
                        if event is None or not isinstance(event.get("type"), str):
                            continue
                        event_type = event["type"]
                        if event_type == "history_state":
                            model_payload = {
                                "messages": event.get("messages") if isinstance(event.get("messages"), list) else [],
                                "enabled_skills": event.get("enabled_skills") if isinstance(event.get("enabled_skills"), list) else [],
                            }
                            try:
                                await conversation_service.append_event(
                                    conversation_id,
                                    conversation["turn_id"],
                                    "model_state",
                                    model_payload,
                                )
                            except Exception as exc:
                                persistence_failure = exc
                                break
                            safe_model_state = model_payload
                            state_persisted = True
                            continue
                        if event_type in {"done", "error"}:
                            terminal_event = event
                            continue

                        try:
                            public_event = await _replace_image_data_urls(
                                conversation_id, conversation["turn_id"], event,
                            )
                            await conversation_service.append_event(
                                conversation_id,
                                conversation["turn_id"],
                                event_type,
                                {key: value for key, value in public_event.items() if key != "type"},
                            )
                        except Exception as exc:
                            persistence_failure = exc
                            break
                        if event_type == "skill_activated":
                            snapshot = event.get("skill")
                            if isinstance(snapshot, dict) and not any(
                                item.get("name") == snapshot.get("name")
                                for item in enabled_skill_snapshots
                                if isinstance(item, dict)
                            ):
                                enabled_skill_snapshots.append(snapshot)
                        yield _sse(public_event)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("智能体 SSE 流处理中断 conversation_id={}", conversation_id)
                    terminal_event = {"type": "error", "message": str(exc)[:1000]}

                if persistence_failure is None and not state_persisted:
                    references = "\n".join(
                        f"- {item['file_name']} (file_id: {item['file_id']})"
                        for item in files
                    )
                    fallback_messages = [
                        *messages,
                        {
                            "role": "user",
                            "content": f"当前对话引用文件：\n{references}\n\n用户问题：{question}",
                        },
                    ]
                    try:
                        await conversation_service.append_event(
                            conversation_id,
                            conversation["turn_id"],
                            "model_state",
                            {
                                "messages": fallback_messages,
                                "enabled_skills": enabled_skill_snapshots,
                            },
                        )
                    except Exception as exc:
                        persistence_failure = exc

            if persistence_failure is not None:
                stream_aborted = True
                logger.warning("智能体历史持久化失败 conversation_id={} error={}", conversation_id, persistence_failure)
                if title_task is not None and not title_task.done():
                    title_task.cancel()
                yield _sse({"type": "persistence_error", "message": "研究记录未能完整保存，本轮已停止。"})
                return

            usage_snapshot = usage.snapshot()
            if terminal_event is None:
                terminal_event = {"type": "error", "message": "Agent 流结束时未返回终态事件。"}
            terminal_event["turn_id"] = conversation["turn_id"]
            terminal_event["token_usage"] = usage_snapshot
            terminal_event["duration_ms"] = max(0, round((time.monotonic() - started_at) * 1000))

            if title_task is not None:
                try:
                    title_value = await title_task
                except Exception as exc:
                    logger.warning("智能体标题任务失败 conversation_id={} error={}", conversation_id, exc)
            if title_value:
                yield _sse({
                    "type": "conversation_title",
                    "conversation_id": conversation_id,
                    "title": title_value,
                })

            try:
                await conversation_service.append_event(
                    conversation_id,
                    conversation["turn_id"],
                    terminal_event["type"],
                    {key: value for key, value in terminal_event.items() if key != "type"},
                )
            except Exception as exc:
                stream_aborted = True
                logger.warning("智能体终态持久化失败 conversation_id={} error={}", conversation_id, exc)
                yield _sse({"type": "persistence_error", "message": "研究终态未能保存，本轮不能标记为完成。"})
                return
            turn_terminal_persisted = True
            yield _sse(terminal_event)
        except asyncio.CancelledError:
            if title_task is not None and not title_task.done():
                title_task.cancel()
            raise

    async def event_stream():
        nonlocal stream_task
        stream_task = asyncio.current_task()
        if lease_lost:
            return
        source = _event_stream()
        stream_finished = False
        try:
            async for chunk in source:
                yield chunk
            stream_finished = True
        except asyncio.CancelledError:
            if lease_lost:
                logger.warning(
                    "智能体轮次因租约丢失而中止 conversation_id={} turn_id={}",
                    conversation["conversation_id"], turn_id,
                )
            raise
        finally:
            # 先关闭内层生成器（取消标题任务并收尾 stream_agent），再落库取消事件，最后按 fencing 释放租约
            with anyio.move_on_after(5.0, shield=True):
                try:
                    await source.aclose()
                except BaseException:
                    pass
            await finalize_response(persist_cancel=not stream_finished)

    async def finalize_response(*, persist_cancel: bool = True) -> None:
        if heartbeat_task is not None and not heartbeat_task.done():
            with anyio.move_on_after(2.0, shield=True):
                await stop_heartbeat()
        try:
            if persist_cancel and not lease_lost:
                with anyio.move_on_after(_FINALIZE_TIMEOUT_SECONDS, shield=True):
                    await persist_cancelled_turn()
        finally:
            with anyio.move_on_after(_LEASE_RELEASE_TIMEOUT_SECONDS, shield=True):
                await release_turn_lease_safe()

    return AgentStreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        background=BackgroundTask(finalize_response),
        finalize=finalize_response,
    )
