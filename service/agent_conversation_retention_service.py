"""清理超过保留期的智能体会话及其时间线数据。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from loguru import logger
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_session_factory
from model.tables import AgentConversation
from service.agent_conversation_service import (
    _build_now_expr,
    _session_dialect_name,
    get_active_local_conversation_ids,
)


RETENTION_DAYS = 30
CLEANUP_INTERVAL_SECONDS = 3600
CLEANUP_BATCH_SIZE = 100
CLEANUP_BATCH_SLEEP_SECONDS = 0.05


async def _cleanup_one_batch(
    session: AsyncSession,
    cutoff: datetime,
    last_id: str | None,
) -> tuple[int, int, str | None]:
    """执行单批父表同序锁清理；依赖外键 ON DELETE CASCADE 自动清除子记录。"""
    dialect = _session_dialect_name(session)
    now_expr = _build_now_expr(session)

    stmt = (
        select(AgentConversation.conversation_id)
        .where(
            AgentConversation.updated_at < cutoff,
            or_(
                AgentConversation.turn_lock_expires_at.is_(None),
                AgentConversation.turn_lock_expires_at < now_expr,
            ),
        )
        .order_by(AgentConversation.conversation_id)
        .limit(CLEANUP_BATCH_SIZE)
    )
    if last_id is not None:
        stmt = stmt.where(AgentConversation.conversation_id > last_id)
    if dialect != "sqlite":
        # MySQL 8.0+ 跳过正在被续聊或其它实例锁定的父行，彻底避免 1213 反向锁序死锁
        stmt = stmt.with_for_update(skip_locked=True)

    candidate_ids = list((await session.execute(stmt)).scalars().all())
    if not candidate_ids:
        if hasattr(session, "rollback"):
            await session.rollback()
        return 0, 0, last_id

    next_cursor = candidate_ids[-1]
    # 双保险：排除本进程活跃内存租约中的会话 ID
    active_local_ids = get_active_local_conversation_ids()
    deletable_ids = [cid for cid in candidate_ids if cid not in active_local_ids]
    if not deletable_ids:
        if hasattr(session, "rollback"):
            await session.rollback()
        return len(candidate_ids), 0, next_cursor

    del_result = await session.execute(
        delete(AgentConversation).where(
            AgentConversation.conversation_id.in_(deletable_ids)
        )
    )
    await session.commit()
    deleted_count = (
        int(del_result.rowcount)
        if getattr(del_result, "rowcount", None) is not None and del_result.rowcount >= 0
        else len(deletable_ids)
    )
    return len(candidate_ids), deleted_count, next_cursor


async def cleanup_expired_agent_conversations(
    session: AsyncSession | None = None,
    now: datetime | None = None,
) -> int:
    """按批独立事务同序删除超过 30 天且无活跃租约的会话（依赖 ON DELETE CASCADE）。"""
    cutoff = (now or datetime.now()) - timedelta(days=RETENTION_DAYS)
    total_deleted = 0
    batches = 0
    last_id: str | None = None

    while True:
        if session is not None:
            fetched_count, deleted_count, last_id = await _cleanup_one_batch(
                session, cutoff, last_id
            )
        else:
            async with get_session_factory()() as batch_session:
                fetched_count, deleted_count, last_id = await _cleanup_one_batch(
                    batch_session, cutoff, last_id
                )

        if fetched_count == 0:
            break
        if deleted_count > 0:
            batches += 1
            total_deleted += deleted_count
        if fetched_count < CLEANUP_BATCH_SIZE:
            break
        await asyncio.sleep(CLEANUP_BATCH_SLEEP_SECONDS)

    if total_deleted > 0:
        logger.info(
            "智能体会话保留清理: 分 {} 批删除 {} 条过期会话",
            batches,
            total_deleted,
        )
    return total_deleted


async def agent_conversation_retention_loop() -> None:
    """启动后延迟并按周期扫描；单轮异常只记录，取消则交给 lifespan 收尾。"""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        try:
            async with get_session_factory()() as session:
                await cleanup_expired_agent_conversations(session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("智能体会话保留清理失败，将在下一周期重试: {}", exc)
