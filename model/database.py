"""SQLAlchemy 引擎与会话管理。"""

from __future__ import annotations

import asyncio
import inspect
from typing import AsyncGenerator, Awaitable, Optional, TypeVar

from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from utils.config import get_config

_T = TypeVar("_T")


def build_mysql_url(
    database: Optional[str] = None,
    *,
    include_database: bool = True,
) -> URL:
    """使用 URL.create 构建 MySQL DSN，兼容密码中的 @:/#?% 等特殊字符。"""
    cfg = get_config().mysql
    return URL.create(
        drivername="mysql+aiomysql",
        username=cfg.username,
        password=cfg.password,
        host=cfg.host,
        port=cfg.port,
        database=(cfg.database if database is None else database) if include_database else None,
        query={"charset": "utf8mb4"},
    )


def _build_database_url() -> URL:
    return build_mysql_url()


def _build_connect_args() -> dict[str, object]:
    """构建 aiomysql 0.3.2 实际支持的建连与会话级超时参数。

    注意：aiomysql 0.3.2 不支持 read_timeout / write_timeout，传入会抛 TypeError。
    """
    cfg = get_config().mysql
    return {
        "connect_timeout": cfg.connect_timeout,
        "init_command": (
            f"SET SESSION max_execution_time={cfg.max_execution_time_ms}, "
            f"lock_wait_timeout={cfg.lock_wait_timeout}, "
            f"innodb_lock_wait_timeout={cfg.innodb_lock_wait_timeout}, "
            f"net_read_timeout={cfg.net_read_timeout}, "
            f"net_write_timeout={cfg.net_write_timeout}"
        ),
    }


_engine: Optional[AsyncEngine] = None
_session_factory: Optional[async_sessionmaker[AsyncSession]] = None


def get_engine() -> AsyncEngine:
    """获取数据库引擎（懒加载）。"""
    global _engine
    if _engine is None:
        cfg = get_config().mysql
        # 暂不切换 isolation_level="READ COMMITTED"，避免未经全量事务审计改变语义。
        _engine = create_async_engine(
            _build_database_url(),
            pool_size=cfg.pool_size,
            max_overflow=cfg.max_overflow,
            pool_timeout=cfg.pool_timeout,
            pool_recycle=300,
            pool_pre_ping=True,
            echo=False,
            connect_args=_build_connect_args(),
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """获取会话工厂（懒加载）。"""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入：获取数据库会话（异常与任务取消均显式回滚）。"""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


async def get_readonly_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入：获取只读数据库会话，退出时仅回滚释放连接，不发送 commit。"""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
        finally:
            await session.rollback()


async def execute_with_timeout(
    conn: AsyncConnection | AsyncSession,
    coro: Awaitable[_T],
    timeout: float,
) -> _T:
    """带客户端超时兜底的数据库操作包装；超时时丢弃疑似半开连接而非归还连接池。"""
    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        try:
            await conn.invalidate()
        except Exception:
            pass
        raise


async def release_read_transaction(session: object) -> bool:
    """释放已完成读取的活跃只读事务，使连接在外部等待期间立即归还连接池。

    仅对真实存在活跃事务的会话执行 rollback，避免影响单测中的桩会话。
    """
    rollback = getattr(session, "rollback", None)
    if rollback is None:
        return False
    in_tx = getattr(session, "in_transaction", None)
    if not callable(in_tx) or inspect.iscoroutinefunction(in_tx):
        return False
    active = in_tx()
    if inspect.iscoroutine(active):
        active.close()
        return False
    if not active:
        return False
    await rollback()
    return True


async def rollback_if_broken(session: AsyncSession) -> bool:
    """会话因写入失败进入 DEACTIVE 时回滚，使其重新可用。

    写入失败（如 DataError）后 SQLAlchemy 把会话置为 DEACTIVE，此后任何
    execute 都抛 PendingRollbackError；异常处理里若直接写库，就会用次生异常
    掩盖真正的失败原因。

    只在真坏掉时回滚：rollback 会 expire 会话中所有 ORM 实例，对没碰过 DB 的
    业务异常做无谓回滚，会让调用方后续访问 field/rule 等对象属性触发 lazy
    refresh —— 多一次 IO，非 greenlet 上下文还会直接抛 MissingGreenlet。

    Returns:
        是否执行了回滚。
    """
    if session.is_active:
        return False
    await session.rollback()
    return True
