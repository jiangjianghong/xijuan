"""Pipeline 并发闸门。

concurrency.global_pipeline 的语义是「同时处理的文件数」，令牌在整条管线
（parsing → complete）全程持有。抢不到令牌的文件先落 queued 状态，
让前端能区分「排队中」与「卡住了」。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from loguru import logger
from sqlalchemy import or_, select, update

from model.tables import File
from service.lease_service import (
    INSTANCE_ID,
    build_lease_expiry_expr,
    build_now_expr,
    resolve_lease_ttl,
)
from utils.concurrency import get_limiter, limiter_context
from utils.config import get_config

_ACTIVE_STAGES = frozenset({
    "parsing",
    "tableing",
    "chunking",
    "embedding",
    "extracting",
    "analyzing",
})


async def mark_file_queued(
    file_id: str,
    *,
    retry_from_stage: str | None = None,
    last_stable_progress: str | None = None,
    claim_lease: bool = False,
    owner: str | None = None,
    ttl_seconds: int | None = None,
) -> None:
    """把文件标记为排队中。用独立短会话并立即提交，让前端轮询可见。

    Bug 13 阶段 1：支持记录 `retry_from_stage`、保护 `last_stable_progress`，
    并可选通过 `claim_lease=True` 原子写入轻量租约。
    """
    from model.database import get_session_factory

    session_factory = get_session_factory()
    async with session_factory() as session:
        values: dict[str, object] = {"progress": "queued", "error": None}
        if retry_from_stage is not None:
            values["retry_from_stage"] = retry_from_stage

        if last_stable_progress is not None:
            values["last_stable_progress"] = last_stable_progress
        else:
            row = (
                await session.execute(
                    select(File.progress, File.last_stable_progress).where(
                        File.file_id == file_id
                    )
                )
            ).first()
            if row is not None:
                curr_progress, curr_stable = row
                if (
                    curr_progress
                    and curr_progress != "queued"
                    and curr_progress not in _ACTIVE_STAGES
                ):
                    values["last_stable_progress"] = curr_progress
                elif curr_stable:
                    values["last_stable_progress"] = curr_stable

        stmt = update(File).where(File.file_id == file_id)
        if claim_lease:
            lease_owner = owner or INSTANCE_ID
            ttl = resolve_lease_ttl(ttl_seconds)
            now_expr = build_now_expr(session)
            values["lease_owner"] = lease_owner
            values["lease_expires_at"] = build_lease_expiry_expr(session, ttl)
            stmt = stmt.where(
                or_(
                    File.lease_expires_at.is_(None),
                    File.lease_expires_at < now_expr,
                    File.lease_owner == lease_owner,
                )
            )

        await session.execute(stmt.values(**values))
        await session.commit()


@asynccontextmanager
async def pipeline_slot(
    file_id: str,
    limit: int | None = None,
    mark_queued: Callable[[str], Awaitable[None]] | None = None,
    file_name: str | None = None,
) -> AsyncIterator[None]:
    """占用一个 global_pipeline 令牌，全程持有到管线结束。

    有空位时直接进入，不写 queued，避免状态在 queued/parsing 之间闪烁。
    没空位时先标 queued 再阻塞等待。

    同时把 file_id / file_name 绑定为并发环境上下文，管线内各阶段
    （tableing / extracting / analyzing）的 limiter 事件自动携带，
    运行台侧窗因此能显示文件名而不是只有 32 位 ID。

    Args:
        file_id: 文件 ID。
        limit: 并发上限，缺省读 concurrency.global_pipeline。
        mark_queued: 标记排队状态的回调，缺省用 mark_file_queued（测试可替换）。
        file_name: 文件名，仅用于可观测性，缺省时侧窗回退显示 file_id。
    """
    if limit is None:
        limit = get_config().concurrency.global_pipeline
    if mark_queued is None:
        mark_queued = mark_file_queued

    limiter = get_limiter("global_pipeline", limit)
    context = {"file_id": file_id, "stage": "pipeline"}

    if limiter.available() <= 0:
        # 标记失败不能拖垮管线：排队状态只是可观测性，不是正确性依赖
        try:
            await mark_queued(file_id)
            logger.info("管线并发已满，文件进入排队: {}", file_id)
        except Exception as e:
            logger.warning("标记排队状态失败（不影响管线）: file_id={}, error={}", file_id, e)

    ambient = {"file_id": file_id}
    if file_name:
        ambient["file_name"] = file_name

    # 不跨 yield 持有 limiter_context（ContextVar），防止异步生成器跨 Task 关闭时 reset() 报错；
    # acquire/release 通过显式 token 配对，释放阶段不依赖 ContextVar token reset。
    with limiter_context(**ambient):
        token = await limiter.acquire(context)
    try:
        yield
    finally:
        limiter.release(token)
