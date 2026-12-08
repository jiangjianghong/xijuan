"""清理超过保留期的智能体会话及其时间线数据。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from loguru import logger
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_session_factory
from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
)


RETENTION_DAYS = 30
CLEANUP_INTERVAL_SECONDS = 3600


async def cleanup_expired_agent_conversations(
    session: AsyncSession,
    now: datetime | None = None,
) -> int:
    """在单个事务中删除活动时间早于 30 天的会话及其子记录。"""
    cutoff = (now or datetime.now()) - timedelta(days=RETENTION_DAYS)
    result = await session.execute(
        select(AgentConversation.conversation_id).where(
            AgentConversation.updated_at < cutoff
        )
    )
    conversation_ids = list(result.scalars().all())
    if not conversation_ids:
        return 0

    await session.execute(
        delete(AgentConversationAttachment).where(
            AgentConversationAttachment.conversation_id.in_(conversation_ids)
        )
    )
    await session.execute(
        delete(AgentConversationEvent).where(
            AgentConversationEvent.conversation_id.in_(conversation_ids)
        )
    )
    await session.execute(
        delete(AgentConversation).where(
            AgentConversation.conversation_id.in_(conversation_ids)
        )
    )
    await session.commit()
    logger.info("智能体会话保留清理: 删除 {} 条过期会话", len(conversation_ids))
    return len(conversation_ids)


async def agent_conversation_retention_loop() -> None:
    """每小时扫描一次；单轮异常只记录，取消则交给 lifespan 收尾。"""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        try:
            async with get_session_factory()() as session:
                await cleanup_expired_agent_conversations(session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("智能体会话保留清理失败，将在下一周期重试: {}", exc)
