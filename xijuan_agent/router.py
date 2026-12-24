"""独立文档智能体工作台的 HTTP 入口。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from uuid import UUID, uuid4

import anyio
from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.params import Query as QueryParam
from fastapi.responses import FileResponse, StreamingResponse
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.engine import Result as SAResult
from starlette.background import BackgroundTask
from starlette.types import Send

from model.database import get_session_factory, release_read_transaction
from model.tables import File as FileModel
from utils.config import get_config
from utils.token_usage import token_usage_scope
from xijuan_agent.agent import iter_agent_events, stream_agent
from xijuan_agent import skills
from xijuan_agent.skills import LoadedSkill, SkillMetadata
from service import agent_conversation_service as conversation_service


router = APIRouter(prefix="/agent", tags=["智能体工作台"])
_PAGE = Path(__file__).resolve().parent / "ui" / "agent.html"
_DEFAULT_STREAM_AGENT = stream_agent
CANCEL_CLEANUP_TIMEOUT_SEC = 3.0
_TITLE_CANCEL_TIMEOUT_SEC = 1.0
_FINALIZE_TIMEOUT_SECONDS = CANCEL_CLEANUP_TIMEOUT_SEC
_LEASE_RELEASE_TIMEOUT_SECONDS = 5.0
_SSE_QUEUE_MAXSIZE = 256
_SLOW_CLIENT_PUT_TIMEOUT_SECONDS = 5.0
_SLOW_CLIENT_MAX_CONSECUTIVE_TIMEOUTS = 3
_CLIENT_SEND_TIMEOUT_SECONDS = 15.0
_DELTA_EVENT_TYPES = frozenset({"thinking", "token", "tool_call_delta"})
_STREAM_EOF = object()
# Bug 51：登记主回答完成后脱钩后台运行的标题任务，供 lifespan shutdown 统一 cancel/drain
_BACKGROUND_TITLE_TASKS: set[asyncio.Task[Any]] = set()


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """消费后台/超时取消任务的异常，避免 Task exception was never retrieved 告警。"""
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.warning("智能体后台任务异常退出: task={}, error={!r}", task.get_name(), exc)


def _track_background_title_task(task: asyncio.Task[Any]) -> None:
    """登记标题生成任务，完成时自动移除并消费异常。"""
    _BACKGROUND_TITLE_TASKS.add(task)

    def _on_done(done_task: asyncio.Task[Any]) -> None:
        _BACKGROUND_TITLE_TASKS.discard(done_task)
        if done_task.cancelled():
            return
        try:
            exc = done_task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logger.warning("智能体后台标题任务异常退出: error={!r}", exc)

    task.add_done_callback(_on_done)


async def shutdown_background_title_tasks(timeout: float = 2.0) -> None:
    """停机阶段统一取消并收敛后台标题生成任务。"""
    tasks = [task for task in list(_BACKGROUND_TITLE_TASKS) if not task.done()]
    if not tasks:
        _BACKGROUND_TITLE_TASKS.clear()
        return
    for task in tasks:
        task.cancel()
    _done, pending = await asyncio.wait(tasks, timeout=max(0.1, float(timeout)))
    if pending:
        logger.warning(
            "智能体后台标题任务在 {}s 停机超时内未退出: count={}",
            timeout, len(pending),
        )


class DeltaEventBuffer:
    """流式 delta 事件内存聚合器：仅合并相邻同键 delta，保持严格事件时序。"""

    def __init__(
        self,
        *,
        flush_interval_ms: int = 300,
        flush_max_chars: int = 2048,
    ) -> None:
        self.flush_interval_ms = max(1, int(flush_interval_ms))
        self.flush_max_chars = max(1, int(flush_max_chars))
        self._items: list[tuple[str, dict[str, Any]]] = []
        self._last_key: tuple[Any, ...] | None = None
        self._pending_chars = 0
        self._first_pending_at: float | None = None

    @property
    def has_pending(self) -> bool:
        return bool(self._items)

    @property
    def pending_chars(self) -> int:
        return self._pending_chars

    @property
    def pending_count(self) -> int:
        return len(self._items)

    @staticmethod
    def _aggregation_key(event_type: str, payload: dict[str, Any]) -> tuple[Any, ...]:
        round_num = payload.get("round")
        if event_type == "tool_call_delta":
            # 含 index 防止不同工具调用的参数增量拼混
            return (event_type, round_num, payload.get("index", 0))
        return (event_type, round_num)

    @staticmethod
    def _delta_char_len(event_type: str, payload: dict[str, Any]) -> int:
        if event_type == "tool_call_delta":
            return len(str(payload.get("name_delta") or "")) + len(
                str(payload.get("arguments_delta") or "")
            )
        return len(str(payload.get("text") or ""))

    def add(self, event_type: str, payload: dict[str, Any], *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        key = self._aggregation_key(event_type, payload)
        if not self._items:
            self._first_pending_at = ts
        if self._items and key == self._last_key:
            last_payload = self._items[-1][1]
            if event_type == "tool_call_delta":
                if payload.get("id"):
                    # agent.py 已累积完整 tool_call id，聚合时覆盖而非重复拼接
                    last_payload["id"] = payload["id"]
                last_payload["name_delta"] = (
                    f"{last_payload.get('name_delta') or ''}"
                    f"{payload.get('name_delta') or ''}"
                )
                last_payload["arguments_delta"] = (
                    f"{last_payload.get('arguments_delta') or ''}"
                    f"{payload.get('arguments_delta') or ''}"
                )
            else:
                last_payload["text"] = (
                    f"{last_payload.get('text') or ''}"
                    f"{payload.get('text') or ''}"
                )
        else:
            self._items.append((event_type, dict(payload)))
            self._last_key = key
        self._pending_chars += self._delta_char_len(event_type, payload)

    def should_flush(self, *, now: float | None = None) -> bool:
        if not self._items:
            return False
        if self._pending_chars >= self.flush_max_chars:
            return True
        if self._first_pending_at is None:
            return False
        ts = time.monotonic() if now is None else now
        return (ts - self._first_pending_at) * 1000.0 >= self.flush_interval_ms

    def time_until_flush(self, *, now: float | None = None) -> float:
        if not self._items or self._first_pending_at is None:
            return self.flush_interval_ms / 1000.0
        ts = time.monotonic() if now is None else now
        elapsed = ts - self._first_pending_at
        return max(0.0, (self.flush_interval_ms / 1000.0) - elapsed)

    def drain(self) -> list[tuple[str, dict[str, Any]]]:
        if not self._items:
            return []
        batch = self._items
        self._items = []
        self._last_key = None
        self._pending_chars = 0
        self._first_pending_at = None
        return batch


class AgentStreamingResponse(StreamingResponse):
    def __init__(
        self,
        *args: Any,
        finalize: Callable[[], Awaitable[None]],
        send_timeout: float | None = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self._finalize = finalize
        self._send_timeout = send_timeout

    async def stream_response(self, send: Send) -> None:
        timeout_limit = (
            self._send_timeout
            if self._send_timeout is not None
            else _CLIENT_SEND_TIMEOUT_SECONDS
        )

        async def _timed_send(message: Any) -> None:
            try:
                if timeout_limit and timeout_limit > 0:
                    await asyncio.wait_for(send(message), timeout=timeout_limit)
                else:
                    await send(message)
            except TimeoutError as exc:
                logger.warning("智能体 SSE 客户端接收超时（{}s），主动断开连接", timeout_limit)
                raise ConnectionError("客户端接收超时，已主动断开连接") from exc

        try:
            await super().stream_response(_timed_send)
        except BaseException:
            # 首帧或任意发送异常（含非 OSError/CancelledError）均须在 3.0s shielded 超时内完成关流，
            # 严格在其完成或超时后再执行兜底 finalize 与租约释放。
            with anyio.move_on_after(CANCEL_CLEANUP_TIMEOUT_SEC, shield=True) as cleanup_scope:
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    try:
                        await close()
                    except BaseException:
                        pass
            if cleanup_scope.cancelled_caught:
                logger.warning(
                    "智能体 SSE 断连关闭流在 {}s 内超时，继续执行收尾兜底与租约释放",
                    CANCEL_CLEANUP_TIMEOUT_SEC,
                )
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


_MAX_FILE_SEARCH_PAGE_SIZE = 50
_MAX_FILE_SEARCH_QUERY_LEN = 100
_MAX_FILE_SEARCH_PAGE = 1000


@router.get("/files")
async def list_agent_files(
    q: str = Query(default="", max_length=_MAX_FILE_SEARCH_QUERY_LEN),
    type_id: str | None = Query(default=None, max_length=64),
    page: int = Query(default=1, ge=1, le=_MAX_FILE_SEARCH_PAGE),
    page_size: int = Query(default=20, ge=1, le=_MAX_FILE_SEARCH_PAGE_SIZE),
):
    """给工作台选择器使用的已处理文件搜索列表（优先按状态/类型过滤，避免无条件前导通配符扫表）。"""
    resolved_q = "" if isinstance(q, QueryParam) else str(q or "")
    resolved_type_id = (
        None if isinstance(type_id, QueryParam) or type_id is None else str(type_id).strip()
    )
    resolved_page = 1 if isinstance(page, QueryParam) else max(1, min(int(page), _MAX_FILE_SEARCH_PAGE))
    resolved_page_size = (
        20
        if isinstance(page_size, QueryParam)
        else max(1, min(int(page_size), _MAX_FILE_SEARCH_PAGE_SIZE))
    )

    filters = [FileModel.progress == "complete"]
    if resolved_type_id:
        filters.append(FileModel.type_id == resolved_type_id)
    query = resolved_q.strip()[:_MAX_FILE_SEARCH_QUERY_LEN]
    if query:
        escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        if len(query) == 1:
            # 单字符仅做前缀匹配，避免前导 % 触发全表扫描
            prefix_pattern = f"{escaped_query}%"
            filters.append(
                or_(
                    FileModel.file_name.ilike(prefix_pattern, escape="\\"),
                    FileModel.file_id.ilike(prefix_pattern, escape="\\"),
                )
            )
        else:
            name_pattern = f"%{escaped_query}%"
            id_pattern = f"%{escaped_query}%" if len(query) >= 6 else f"{escaped_query}%"
            filters.append(
                or_(
                    FileModel.file_name.ilike(name_pattern, escape="\\"),
                    FileModel.file_id.ilike(id_pattern, escape="\\"),
                )
            )
    async with get_session_factory()() as session:
        total = await session.scalar(select(func.count(FileModel.file_id)).where(*filters)) or 0
        rows = (
            await session.execute(
                select(FileModel.file_id, FileModel.file_name, FileModel.create_time, FileModel.type_id)
                .where(*filters)
                .order_by(FileModel.create_time.desc())
                .offset((resolved_page - 1) * resolved_page_size)
                .limit(resolved_page_size)
            )
        ).all()
        await release_read_transaction(session)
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
        "page": resolved_page,
        "page_size": resolved_page_size,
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
async def get_agent_conversation(
    conversation_id: str,
    before_event_id: int | None = Query(default=None, ge=1),
    limit: int | None = Query(default=None, ge=1, le=500),
):
    """读取会话元数据及按序排列的完整事件历史（默认过滤 model_state，支持游标分页）。"""
    resolved_before = None if isinstance(before_event_id, QueryParam) else before_event_id
    resolved_limit = None if isinstance(limit, QueryParam) else limit
    detail = await conversation_service.get_conversation(
        conversation_id,
        before_event_id=resolved_before,
        limit=resolved_limit,
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="对话不存在")
    return detail


@router.delete(
    "/conversations/{conversation_id}",
    responses={
        404: {"description": "对话不存在"},
        409: {"description": "会话正在生成中，请先停止或稍后删除"},
    },
)
async def delete_agent_conversation(conversation_id: str):
    """锁父行检查租约后级联删除智能体会话及其事件与附件。"""
    cid = conversation_service.normalize_conversation_id(conversation_id)
    status = await conversation_service.delete_conversation(cid)
    if status == "not_found":
        raise HTTPException(status_code=404, detail="对话不存在")
    if status == "busy":
        raise HTTPException(
            status_code=409,
            detail="会话正在生成中，请先停止或稍后删除",
        )
    return {"deleted": True, "conversation_id": cid}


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
        # 显式 5 列投影，排除 config_snapshot 等大 JSON 列，并透传给 agent 避免重复查询 File 表
        file_res = await session.execute(
            select(
                FileModel.file_id,
                FileModel.file_name,
                FileModel.progress,
                FileModel.type_id,
                FileModel.input_params,
            ).where(FileModel.file_id.in_(file_ids))
        )
        rows = (
            file_res.all()
            if isinstance(file_res, SAResult)
            else file_res.scalars().all()
        )
        await release_read_transaction(session)
        by_id = {row.file_id: row for row in rows}
        missing = [file_id for file_id in file_ids if file_id not in by_id]
        if missing:
            raise HTTPException(status_code=404, detail=f"文件不存在：{', '.join(missing)}")
        incomplete = [row.file_name or row.file_id for row in rows if row.progress != "complete"]
        if incomplete:
            raise HTTPException(status_code=409, detail=f"文件尚未处理完成：{', '.join(incomplete)}")
        file_metadata = {
            file_id: {
                "file_id": file_id,
                "file_name": by_id[file_id].file_name or file_id,
                "progress": by_id[file_id].progress,
                "type_id": getattr(by_id[file_id], "type_id", None) or "default",
                "input_params": dict(getattr(by_id[file_id], "input_params", None) or {}),
            }
            for file_id in file_ids
        }
        files = [
            {"file_id": file_id, "file_name": file_metadata[file_id]["file_name"]}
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
    producer_task: asyncio.Task[Any] | None = None
    flush_timer_task: asyncio.Task[Any] | None = None
    title_task: asyncio.Task[str | None] | None = None
    title_task_detached = False
    cleanup_attempted = False
    lease_lost = False
    slow_client_aborted = False
    slow_abort_event = asyncio.Event()

    flush_interval_ms = max(50, int(getattr(config, "event_flush_interval_ms", 300)))
    flush_max_chars = max(256, int(getattr(config, "event_flush_max_chars", 2048)))
    delta_buffer = DeltaEventBuffer(
        flush_interval_ms=flush_interval_ms,
        flush_max_chars=flush_max_chars,
    )
    flush_lock = asyncio.Lock()
    sse_queue: asyncio.Queue[object] = asyncio.Queue(maxsize=_SSE_QUEUE_MAXSIZE)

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
    persistence_failure: Exception | None = None
    updated_at_touched = False

    async def touch_updated_at_once() -> None:
        nonlocal updated_at_touched
        if updated_at_touched or lease_lost:
            return
        try:
            await conversation_service.touch_conversation_updated_at(conversation["conversation_id"])
            updated_at_touched = True
        except Exception as exc:
            logger.warning(
                "更新智能体会话活动时间失败 conversation_id={} error={}",
                conversation["conversation_id"], exc,
            )

    async def flush_deltas() -> bool:
        """将缓冲中的连续 delta 批量单事务落库；失败时置位中止标记且绝不继续发 done。"""
        nonlocal persistence_failure, stream_aborted
        async with flush_lock:
            if lease_lost or stream_aborted:
                return persistence_failure is None
            batch = delta_buffer.drain()
            if not batch:
                return True
            try:
                await conversation_service.append_events_batch(
                    conversation["conversation_id"],
                    conversation["turn_id"],
                    batch,
                )
            except Exception as exc:
                persistence_failure = exc
                stream_aborted = True
                return False
            return True

    async def _scheduled_flush_loop() -> None:
        try:
            while delta_buffer.has_pending and not stream_aborted and not lease_lost:
                wait_s = delta_buffer.time_until_flush()
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                if not delta_buffer.has_pending or stream_aborted or lease_lost:
                    break
                if delta_buffer.should_flush():
                    ok = await flush_deltas()
                    if not ok:
                        if producer_task is not None and not producer_task.done():
                            producer_task.cancel()
                        break
        except asyncio.CancelledError:
            raise

    def ensure_flush_timer() -> None:
        nonlocal flush_timer_task
        if not delta_buffer.has_pending or stream_aborted or lease_lost:
            return
        if flush_timer_task is None or flush_timer_task.done():
            flush_timer_task = asyncio.create_task(_scheduled_flush_loop())

    async def stop_flush_timer() -> None:
        if flush_timer_task is not None and not flush_timer_task.done():
            flush_timer_task.cancel()
        if flush_timer_task is not None:
            await asyncio.gather(flush_timer_task, return_exceptions=True)

    async def enqueue_sse(item: object) -> bool:
        """将事件放入有界队列；队列满时不静默丢历史，连续超时则判定慢客户端并触发断连。"""
        nonlocal slow_client_aborted
        try:
            sse_queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            pass
        consecutive_timeouts = 0
        put_timeout = max(0.01, float(_SLOW_CLIENT_PUT_TIMEOUT_SECONDS))
        max_timeouts = max(1, int(_SLOW_CLIENT_MAX_CONSECUTIVE_TIMEOUTS))
        while True:
            if lease_lost or slow_client_aborted:
                return False
            try:
                await asyncio.wait_for(sse_queue.put(item), timeout=put_timeout)
                return True
            except TimeoutError:
                consecutive_timeouts += 1
                if consecutive_timeouts >= max_timeouts:
                    slow_client_aborted = True
                    logger.warning(
                        "智能体 SSE 队列持续满载（连续超时 {} 次，单次 {}s），主动断连释放上游槽位 conversation_id={} turn_id={}",
                        consecutive_timeouts,
                        put_timeout,
                        conversation["conversation_id"],
                        turn_id,
                    )
                    return False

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
        # 取消/断连落库终态前必须先将未刷盘的 delta 完整持久化
        if delta_buffer.has_pending:
            ok = await flush_deltas()
            if not ok:
                logger.warning(
                    "智能体取消时缓冲 delta 刷盘失败 conversation_id={} error={}",
                    conversation["conversation_id"], persistence_failure,
                )
                return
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
        await touch_updated_at_once()

    async def _run_title_generation() -> str | None:
        async with token_usage_scope("agent_title"):
            return await conversation_service.generate_title(
                conversation["conversation_id"],
                conversation["question_count"],
                conversation["title_questions"],
            )

    async def _produce_events() -> None:
        nonlocal safe_model_state, state_persisted, slow_client_aborted
        nonlocal user_message_persisted, turn_terminal_persisted, stream_aborted
        nonlocal persistence_failure, title_task, title_task_detached
        started_at = time.monotonic()
        title_value = None
        conversation_id = conversation["conversation_id"]
        agent_stream = None
        try:
            try:
                await persist_user_message()
            except Exception as exc:
                stream_aborted = True
                logger.warning("智能体用户消息持久化失败 conversation_id={} error={}", conversation_id, exc)
                await enqueue_sse(_sse({"type": "persistence_error", "message": "用户消息未能保存，请重试。"}))
                return

            if not await enqueue_sse(_sse({
                "type": "conversation",
                "conversation_id": conversation_id,
                "title": conversation["title"],
                "title_generation_due": conversation["generate_title"],
            })):
                return

            terminal_event: dict[str, Any] | None = None
            try:
                async with token_usage_scope("agent_run") as usage:
                    # Bug 51：在 token_usage_scope 内创建 title_task，继承 agent_run 账单并登记供停机收敛
                    if conversation["generate_title"]:
                        title_task = asyncio.create_task(
                            _run_title_generation(),
                            name=f"agent-title-{conversation_id[:8]}",
                        )
                        _track_background_title_task(title_task)
                    try:
                        # 生产路径直接消费 dict 事件消除内部重复 JSON 编解码；
                        # 若测试 monkeypatch 了 router.stream_agent，则兼容走旧入口。
                        if stream_agent is _DEFAULT_STREAM_AGENT:
                            iter_kwargs: dict[str, Any] = {"file_metadata": file_metadata}
                            if payload.reasoning_effort is not None:
                                iter_kwargs["reasoning_effort"] = payload.reasoning_effort
                            agent_stream = iter_agent_events(
                                file_ids, question, messages, enabled_skills,
                                **iter_kwargs,
                            )
                        else:
                            agent_stream = (
                                stream_agent(
                                    file_ids, question, messages, enabled_skills,
                                    reasoning_effort=payload.reasoning_effort,
                                )
                                if payload.reasoning_effort is not None
                                else stream_agent(file_ids, question, messages, enabled_skills)
                            )
                        async with contextlib.aclosing(agent_stream) as active_stream:
                            async for raw_item in active_stream:
                                if persistence_failure is not None:
                                    break
                                event = raw_item if isinstance(raw_item, dict) else _parse_sse_event(raw_item)
                                if event is None or not isinstance(event.get("type"), str):
                                    continue
                                event_type = event["type"]

                                if event_type in _DELTA_EVENT_TYPES:
                                    # 实时立即转发 SSE 保持打字机体验；DB 侧按 300ms / 2KB 连续聚合批量落库
                                    delta_payload = {
                                        key: value for key, value in event.items() if key != "type"
                                    }
                                    delta_buffer.add(event_type, delta_payload)
                                    if not await enqueue_sse(_sse(event)):
                                        break
                                    # 让出一次调度机会，确保消费者及时把已入队的 delta 实时推送给前端
                                    await asyncio.sleep(0)
                                    if delta_buffer.should_flush():
                                        if not await flush_deltas():
                                            break
                                    else:
                                        ensure_flush_timer()
                                    continue

                                # 非 delta 关键事件前必须先将已有缓冲 delta 批量落库保证严格时序
                                if not await flush_deltas():
                                    break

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
                                if not await enqueue_sse(_sse(public_event)):
                                    break
                    except asyncio.CancelledError:
                        # 定时 flush 失败主动取消 producer 时，转为持久化错误收尾而非静默取消
                        if persistence_failure is None:
                            raise
                    except Exception as exc:
                        logger.exception("智能体 SSE 流处理中断 conversation_id={}", conversation_id)
                        terminal_event = {"type": "error", "message": str(exc)[:1000]}
                    finally:
                        agent_stream = None

                    if slow_client_aborted:
                        return

                    await stop_flush_timer()
                    if persistence_failure is None:
                        await flush_deltas()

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
                    await enqueue_sse(_sse({"type": "persistence_error", "message": "研究记录未能完整保存，本轮已停止。"}))
                    return

                usage_snapshot = usage.snapshot()
                if terminal_event is None:
                    terminal_event = {"type": "error", "message": "Agent 流结束时未返回终态事件。"}
                terminal_event["turn_id"] = conversation["turn_id"]
                terminal_event["token_usage"] = usage_snapshot
                terminal_event["duration_ms"] = max(0, round((time.monotonic() - started_at) * 1000))

                # Bug 51：不阻塞 done 与租约释放；仅当标题已生成完毕时同步下发，未完成则待终态落库后脱钩后台运行
                if title_task is not None and title_task.done():
                    try:
                        title_value = title_task.result()
                    except asyncio.CancelledError:
                        title_value = None
                    except Exception as exc:
                        logger.warning("智能体标题任务失败 conversation_id={} error={}", conversation_id, exc)
                if title_value:
                    if not await enqueue_sse(_sse({
                        "type": "conversation_title",
                        "conversation_id": conversation_id,
                        "title": title_value,
                    })):
                        return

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
                    await enqueue_sse(_sse({"type": "persistence_error", "message": "研究终态未能保存，本轮不能标记为完成。"}))
                    return
                turn_terminal_persisted = True
                if title_task is not None and not title_task.done():
                    title_task_detached = True
                    logger.debug(
                        "智能体主回答已落库但标题仍在生成，脱钩后台继续运行 conversation_id={} turn_id={}",
                        conversation_id, conversation["turn_id"],
                    )
                await touch_updated_at_once()
                await enqueue_sse(_sse(terminal_event))
            except asyncio.CancelledError:
                raise
        finally:
            await stop_flush_timer()
            # 覆盖正常结束、CancelledError 与 GeneratorExit：非脱钩未完成标题任务立即取消并有界收敛
            if title_task is not None and not title_task_detached:
                if not title_task.done():
                    title_task.cancel()
                with anyio.move_on_after(_TITLE_CANCEL_TIMEOUT_SEC, shield=True):
                    await asyncio.gather(title_task, return_exceptions=True)
            if slow_client_aborted:
                # 慢客户端场景：先落库残留 delta/cancelled 并释放租约，再通知消费端退出（绝不误取消调用方任务）
                await finalize_response(persist_cancel=True)
                slow_abort_event.set()
                try:
                    sse_queue.put_nowait(_STREAM_EOF)
                except asyncio.QueueFull:
                    pass
            else:
                await enqueue_sse(_STREAM_EOF)

    async def _run_cancel_cleanup(*, persist_cancel: bool) -> None:
        if heartbeat_task is not None and not heartbeat_task.done():
            await stop_heartbeat()
        await stop_flush_timer()
        if not lease_lost and not stream_aborted and delta_buffer.has_pending:
            await flush_deltas()
        if persist_cancel and not lease_lost:
            await persist_cancelled_turn()

    async def event_stream():
        nonlocal stream_task, producer_task, cleanup_attempted
        stream_task = asyncio.current_task()
        if lease_lost:
            return
        producer_task = asyncio.create_task(_produce_events())
        producer_task.add_done_callback(_consume_task_result)
        stream_finished = False
        try:
            while True:
                if slow_abort_event.is_set():
                    break
                item = await sse_queue.get()
                if item is _STREAM_EOF or slow_abort_event.is_set():
                    break
                yield item
            stream_finished = not slow_client_aborted
        except asyncio.CancelledError:
            if lease_lost:
                logger.warning(
                    "智能体轮次因租约丢失而中止 conversation_id={} turn_id={}",
                    conversation["conversation_id"], turn_id,
                )
            elif slow_client_aborted:
                return
            raise
        finally:
            cleanup_attempted = True
            try:
                with anyio.move_on_after(CANCEL_CLEANUP_TIMEOUT_SEC, shield=True) as cleanup_scope:
                    # 同一 shield + 3.0s 保护块：先关上游流（source.aclose）并收敛标题任务，再刷盘与落库取消终态
                    if producer_task is not None and not producer_task.done():
                        producer_task.cancel()
                    if producer_task is not None:
                        await asyncio.gather(producer_task, return_exceptions=True)
                    if title_task is not None and not title_task.done() and not title_task_detached:
                        title_task.cancel()
                        with anyio.move_on_after(_TITLE_CANCEL_TIMEOUT_SEC):
                            await asyncio.gather(title_task, return_exceptions=True)
                    await _run_cancel_cleanup(persist_cancel=not stream_finished)
                if cleanup_scope.cancelled_caught:
                    if title_task is not None and not title_task.done() and not title_task_detached:
                        title_task.cancel()
                    logger.warning(
                        "智能体断连关流与取消收尾在 {}s 内超时，继续释放租约 conversation_id={} turn_id={}",
                        CANCEL_CLEANUP_TIMEOUT_SEC,
                        conversation["conversation_id"],
                        turn_id,
                    )
            finally:
                # 严格在 source.aclose() + flush + persist_cancelled_turn() 完成或超时后再释放租约
                with anyio.move_on_after(_LEASE_RELEASE_TIMEOUT_SECONDS, shield=True):
                    await release_turn_lease_safe()

    async def finalize_response(*, persist_cancel: bool = True) -> None:
        nonlocal cleanup_attempted
        try:
            if not cleanup_attempted:
                cleanup_attempted = True
                with anyio.move_on_after(CANCEL_CLEANUP_TIMEOUT_SEC, shield=True) as cleanup_scope:
                    await _run_cancel_cleanup(persist_cancel=persist_cancel)
                if cleanup_scope.cancelled_caught:
                    logger.warning(
                        "智能体兜底收尾在 {}s 内超时，继续释放租约 conversation_id={} turn_id={}",
                        CANCEL_CLEANUP_TIMEOUT_SEC,
                        conversation["conversation_id"],
                        turn_id,
                    )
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
