"""文件阶段状态标记：把文件置为失败态，且这个动作自身绝不抛异常。

独立成模块而非放进 pipeline_service，是因为 parse_service 也要用，
而 pipeline_service 已经 import parse_service（反向 import 会成环）。
放 utils/errors.py 不合适（那是无依赖的纯文案工具），放 model/database.py
也不合适（那是纯引擎/会话管理）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, TypeVar

import anyio
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_session_factory, rollback_if_broken
from model.tables import File
from utils.errors import format_exception


_T = TypeVar("_T")

# 取消态/收尾写库默认单次超时（秒），避免阻塞停机与取消链路
_DEFAULT_SHIELD_TIMEOUT = 3.0
# 非取消态常规瞬断重试退避与总预算（秒），避免 47 秒重试风暴
_FAILURE_STATUS_RETRY_DELAYS = (0.5, 1.0)
_FAILURE_STATUS_RETRY_BUDGET = 5.0


def _is_cancellation_exc(exc: BaseException) -> bool:
    return isinstance(exc, (asyncio.CancelledError, GeneratorExit))


async def shield_async(
    coro: Awaitable[_T],
    timeout: float = _DEFAULT_SHIELD_TIMEOUT,
    *,
    desc: str = "shielded_op",
) -> _T | None:
    """在原 Task 上下文内用 anyio shield + 短超时执行收尾协程。

    同时保护 anyio CancelScope 取消与单次超时放弃；避免 asyncio.shield 新建
    子 Task 带来的 ContextVar 错位风险。超时时记录 WARNING 日志并返回 None，
    绝不阻塞停机与取消链路超过 ``timeout`` 秒。
    """
    result: _T | None = None
    with anyio.move_on_after(timeout, shield=True) as scope:
        result = await coro
    if scope.cancelled_caught:
        logger.warning("shield 操作超时已放弃: desc={}, timeout={}s", desc, timeout)
        return None
    return result


class StaleRunError(RuntimeError):
    """当前执行版本已失效或文件已被删除，旧执行器必须立即静默退出。"""

    def __init__(
        self,
        file_id: str,
        expected_version: int,
        actual_version: int | None = None,
        message: str | None = None,
    ) -> None:
        self.file_id = file_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        detail = message or (
            f"执行版本已失效: file_id={file_id}, expected_run_version={expected_version}, "
            f"actual_run_version={actual_version}"
        )
        super().__init__(detail)


async def assert_run_active(
    session: AsyncSession,
    file_id: str,
    run_version: int | None,
    *,
    for_update: bool = False,
) -> int | None:
    """核对 `files.run_version == run_version`；不存在或不匹配立即抛 `StaleRunError`。

    当 `run_version is None` 时保持向后兼容，直接返回 None。
    """
    if run_version is None:
        return None
    stmt = select(File.run_version).where(File.file_id == file_id)
    if for_update:
        stmt = stmt.with_for_update()
    actual = (await session.execute(stmt)).scalar_one_or_none()
    if actual is None or int(actual) != int(run_version):
        raise StaleRunError(
            file_id,
            int(run_version),
            None if actual is None else int(actual),
        )
    return int(actual)


async def mark_file_failed(
    session: AsyncSession,
    file_id: str,
    progress: str,
    exc: BaseException,
    run_version: int | None = None,
    **extra: Any,
) -> bool:
    """把文件标记为失败态，返回本次更新是否实际生效。

    先修复会话：DB 写失败后 SQLAlchemy 会话处于 DEACTIVE，此时任何 execute
    都会抛 PendingRollbackError，反而掩盖 exc 这个真正的失败原因，并让文件
    progress 永久卡在 *ing 态（2026-07-28 线上事故即此）。

    终态防御：SQL 固定携带 `progress != 'complete'`，绝不允许将已完成文件
    降级为 `*_failed`；若传入 `run_version`，同时校验执行版本。

    自身异常一律吞掉并记日志 —— 标记失败失败了也不能盖住原始异常，
    调用方靠 raise 把 exc 继续往上冒。

    Args:
        session: 数据库会话。
        file_id: 文件 ID。
        progress: 目标失败态，如 "extracting_failed"。
        exc: 触发失败的原始异常，其文案写入 files.error。
        run_version: 可选执行版本栅栏；传入后仅在版本仍匹配时才写失败态。
        **extra: 需要一并写入 files 的其他列。

    Returns:
        bool: SQL 更新生效返回 True；被终态/版本栅栏拦截或写库异常返回 False。
    """
    try:
        await rollback_if_broken(session)
        conditions = [File.file_id == file_id, File.progress != "complete"]
        if run_version is not None:
            conditions.append(File.run_version == int(run_version))
        result = await session.execute(
            update(File)
            .where(*conditions)
            .values(progress=progress, error=format_exception(exc), **extra)
        )
        await session.commit()
        if getattr(result, "rowcount", None) == 0:
            logger.warning(
                "忽略失败状态写入（文件已完成或执行版本已过期）: file_id={}, progress={}, run_version={}",
                file_id,
                progress,
                run_version,
            )
            return False
        return True
    except Exception as mark_exc:
        logger.error(
            "标记失败态失败（不影响原始异常上抛）: file_id={}, progress={}, error={}",
            file_id,
            progress,
            format_exception(mark_exc),
        )
        return False


def _build_failure_conditions(file_id: str, run_version: int | None) -> list[Any]:
    conditions: list[Any] = [File.file_id == file_id, File.progress != "complete"]
    if run_version is not None:
        conditions.append(File.run_version == int(run_version))
    return conditions


async def _mark_file_failed_once_with_new_session(
    file_id: str,
    progress: str,
    failure_message: str,
    *,
    run_version: int | None = None,
    release_lease: bool = True,
    **extra: Any,
) -> bool:
    """使用独立短会话执行单次失败态 UPDATE（带终态与执行版本守卫）。"""
    values: dict[str, Any] = {
        "progress": progress,
        "error": failure_message,
        **extra,
    }
    if release_lease:
        values.setdefault("lease_owner", None)
        values.setdefault("lease_expires_at", None)
    conditions = _build_failure_conditions(file_id, run_version)
    async with get_session_factory()() as new_session:
        result = await new_session.execute(
            update(File).where(*conditions).values(**values)
        )
        await new_session.commit()
    if getattr(result, "rowcount", None) == 0:
        logger.warning(
            "忽略失败状态写入（文件已完成或执行版本已过期）: file_id={}, progress={}, run_version={}",
            file_id,
            progress,
            run_version,
        )
        return False
    return True


async def mark_file_failed_shielded(
    file_id: str,
    failed_stage: str,
    exc: BaseException,
    *,
    run_version: int | None = None,
    timeout: float = _DEFAULT_SHIELD_TIMEOUT,
    release_lease: bool = True,
    **extra: Any,
) -> bool:
    """取消/收尾路径专用：shield + 短超时 + 独立短会话单次写失败态。

    不触碰可能已卡死或失效的外部共享 ``session``；默认释放租约字段；
    总耗时严格受 ``timeout`` 限制，超时或异常仅记告警并返回 False，
    交由启动/租约巡检兜底。
    """
    failure_message = format_exception(exc)
    try:
        result = await shield_async(
            _mark_file_failed_once_with_new_session(
                file_id,
                failed_stage,
                failure_message,
                run_version=run_version,
                release_lease=release_lease,
                **extra,
            ),
            timeout=timeout,
            desc=f"mark_file_failed:{file_id}:{failed_stage}",
        )
        if result is None:
            logger.warning(
                "取消/失败态落库超时未完成（交由租约巡检兜底）: file_id={}, stage={}, timeout={}s",
                file_id,
                failed_stage,
                timeout,
            )
            return False
        return bool(result)
    except Exception as mark_exc:
        logger.warning(
            "取消/失败态落库未完成（交由租约巡检兜底）: file_id={}, stage={}, error={}",
            file_id,
            failed_stage,
            format_exception(mark_exc),
        )
        return False


async def mark_file_failed_with_retry(
    session: AsyncSession | None,
    file_id: str,
    progress: str,
    exc: BaseException,
    run_version: int | None = None,
    *,
    release_lease: bool = True,
    **extra: Any,
) -> bool:
    """使用独立短会话写失败状态。

    - 取消态（``CancelledError`` / ``GeneratorExit``）：直接转调
      ``mark_file_failed_shielded``，单次写库且受 3s 超时与 shield 保护。
    - 非取消态：不触碰可能阻塞的外部共享 ``session``，按 ``(0.5, 1.0)``
      短退避重试且总预算严格不超过 ``5.0s``；保留 ``progress != 'complete'``
      与 ``run_version`` 守卫，默认顺带释放租约。
    """
    del session  # 不再对外部共享 session 执行可能阻塞的回滚/写入
    if _is_cancellation_exc(exc):
        return await mark_file_failed_shielded(
            file_id,
            progress,
            exc,
            run_version=run_version,
            timeout=_DEFAULT_SHIELD_TIMEOUT,
            release_lease=release_lease,
            **extra,
        )

    failure_message = format_exception(exc)
    deadline = time.monotonic() + _FAILURE_STATUS_RETRY_BUDGET
    max_attempts = len(_FAILURE_STATUS_RETRY_DELAYS) + 1
    for attempt in range(max_attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.error(
                "失败状态写入超出总预算放弃: file_id={}, progress={}, budget={}s, original_error={}",
                file_id,
                progress,
                _FAILURE_STATUS_RETRY_BUDGET,
                failure_message,
            )
            return False
        try:
            with anyio.move_on_after(remaining, shield=True) as scope:
                marked = await _mark_file_failed_once_with_new_session(
                    file_id,
                    progress,
                    failure_message,
                    run_version=run_version,
                    release_lease=release_lease,
                    **extra,
                )
            if scope.cancelled_caught:
                logger.warning(
                    "失败状态写入单次尝试超出剩余预算（交由租约巡检兜底）: file_id={}, progress={}, attempt={}/{}",
                    file_id,
                    progress,
                    attempt + 1,
                    max_attempts,
                )
                return False
            if marked and attempt:
                logger.info(
                    "失败状态重试写入成功: file_id={}, progress={}, attempt={}",
                    file_id,
                    progress,
                    attempt + 1,
                )
            return marked
        except Exception as mark_exc:
            if attempt < len(_FAILURE_STATUS_RETRY_DELAYS):
                delay = _FAILURE_STATUS_RETRY_DELAYS[attempt]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.error(
                        "失败状态写入超出总预算放弃: file_id={}, progress={}, attempt={}/{}, original_error={}, mark_error={}",
                        file_id,
                        progress,
                        attempt + 1,
                        max_attempts,
                        failure_message,
                        format_exception(mark_exc),
                    )
                    return False
                sleep_seconds = min(delay, remaining)
                logger.warning(
                    "写入失败状态失败，{} 秒后重试: file_id={}, progress={}, attempt={}/{}, error={}",
                    sleep_seconds,
                    file_id,
                    progress,
                    attempt + 1,
                    max_attempts,
                    format_exception(mark_exc),
                )
                await asyncio.sleep(sleep_seconds)
            else:
                logger.error(
                    "失败状态写入重试耗尽: file_id={}, progress={}, original_error={}, mark_error={}",
                    file_id,
                    progress,
                    failure_message,
                    format_exception(mark_exc),
                )
    return False
