"""文件级轻量租约、心跳续租与过期回收服务（Bug 13 阶段 1 最小止血）。

设计约束：
- 仅读写 `files` 表的轻量租约/阶段/版本列，不引入 `job_run` / `visible_run_id` 多版本表体系。
- MySQL 环境下全部租约时间比较与续期统一使用数据库端 `NOW()` / `DATE_ADD(NOW(), INTERVAL :ttl SECOND)`，
  避免多实例宿主机时钟漂移导致误抢或误杀；SQLite 仅作单测兼容回退。
- 回收过程绝不删除任何上游已成功数据（正文/表格/分块/抽取/分析/向量/原件），
  也绝不触碰 `lease_expires_at >= NOW()` 的活跃任务。
"""

from __future__ import annotations

import asyncio
import os
import socket
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from loguru import logger
from sqlalchemy import bindparam, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from model.tables import File
from utils.config import get_config


INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
POLLER_LEASE_PREFIX = "mineru-poller"


def build_poller_lease_owner(instance_id: str | None = None) -> str:
    """构造绑定提交实例亲和性的远端轮询租约持有者标识（最长 128 字符）。"""
    inst = (instance_id if instance_id is not None else INSTANCE_ID).strip()
    if not inst or inst == POLLER_LEASE_PREFIX:
        return POLLER_LEASE_PREFIX
    if inst.startswith(f"{POLLER_LEASE_PREFIX}:"):
        return inst[:128]
    return f"{POLLER_LEASE_PREFIX}:{inst}"[:128]


def is_poller_lease_owner(owner: str | None) -> bool:
    """判断租约持有者是否为后台 MinerU 轮询器（兼容公共标识与实例亲和标识）。"""
    return isinstance(owner, str) and (
        owner == POLLER_LEASE_PREFIX
        or owner.startswith(f"{POLLER_LEASE_PREFIX}:")
    )

# 处理中状态 -> 对应失败状态
_ING_TO_FAILED: dict[str, str] = {
    "parsing": "parsing_failed",
    "tableing": "tableing_failed",
    "chunking": "chunking_failed",
    "embedding": "embedding_failed",
    "extracting": "extracting_failed",
    "analyzing": "analyzing_failed",
}
_VALID_RETRY_STAGES: frozenset[str] = frozenset(_ING_TO_FAILED.keys())
# 处于排队或任意执行中阶段（用于同文件并发互斥与删除保护）
ACTIVE_LEASE_STAGES: frozenset[str] = _VALID_RETRY_STAGES | {"queued"}

# 历史旧状态名归一化（仅针对确实需回收的过期/无租约行处理）
_LEGACY_STATUS_MAPPING: dict[str, str] = {
    "table_name_validating": "tableing_failed",
    "table_name_validating_failed": "tableing_failed",
}


def resolve_lease_ttl(ttl_seconds: int | None = None) -> int:
    """解析有效租约 TTL（秒）。"""
    if ttl_seconds is not None:
        return max(1, int(ttl_seconds))
    return max(30, int(get_config().server.lease_ttl_seconds))


def _resolve_heartbeat_interval(interval_seconds: float | None = None) -> float:
    """解析有效心跳续租间隔（秒）。"""
    if interval_seconds is not None:
        return max(0.05, float(interval_seconds))
    return max(5.0, float(get_config().server.lease_heartbeat_seconds))


def _is_sqlite_session(session: AsyncSession) -> bool:
    """判断当前会话底层方言是否为 SQLite（仅用于单元测试兼容）。"""
    try:
        bind = (
            session.get_bind()
            if hasattr(session, "get_bind")
            else getattr(session, "bind", None)
        )
        if bind is not None and getattr(bind, "dialect", None) is not None:
            return (bind.dialect.name or "").lower() == "sqlite"
    except Exception:
        pass
    return False


def build_now_expr(session: AsyncSession) -> Any:
    """构造数据库当前时间表达式：MySQL 严格使用 `NOW()`。"""
    if _is_sqlite_session(session):
        return datetime.now()
    return text("NOW()")


def build_lease_expiry_expr(session: AsyncSession, ttl_seconds: int) -> Any:
    """构造租约过期时间表达式：MySQL 严格使用 `DATE_ADD(NOW(), INTERVAL :ttl SECOND)`。"""
    ttl = max(1, int(ttl_seconds))
    if _is_sqlite_session(session):
        return datetime.now() + timedelta(seconds=ttl)
    return text("DATE_ADD(NOW(), INTERVAL :ttl SECOND)").bindparams(
        bindparam("ttl", value=ttl)
    )


async def claim_file_lease(
    session: AsyncSession,
    file_id: str,
    *,
    owner: str = INSTANCE_ID,
    ttl_seconds: int | None = None,
    retry_from_stage: str | None = None,
    last_stable_progress: str | None = None,
) -> bool:
    """原子认领文件租约（仅当无租约、租约已过期或已是当前持有者时成功）。"""
    ttl = resolve_lease_ttl(ttl_seconds)
    now_expr = build_now_expr(session)
    expiry_expr = build_lease_expiry_expr(session, ttl)

    values: dict[str, Any] = {
        "lease_owner": owner,
        "lease_expires_at": expiry_expr,
    }
    if retry_from_stage is not None:
        values["retry_from_stage"] = retry_from_stage
    if last_stable_progress is not None:
        values["last_stable_progress"] = last_stable_progress

    stmt = (
        update(File)
        .where(
            File.file_id == file_id,
            or_(
                File.lease_expires_at.is_(None),
                File.lease_expires_at < now_expr,
                File.lease_owner == owner,
            ),
        )
        .values(**values)
    )
    result = await session.execute(stmt)
    await session.commit()
    return bool((getattr(result, "rowcount", 0) or 0) > 0)


async def renew_file_lease(
    session: AsyncSession,
    file_id: str,
    *,
    owner: str = INSTANCE_ID,
    ttl_seconds: int | None = None,
) -> bool:
    """仅当当前持有者仍匹配时续租；返回 False 表示租约已丢失或被接管。"""
    ttl = resolve_lease_ttl(ttl_seconds)
    expiry_expr = build_lease_expiry_expr(session, ttl)

    stmt = (
        update(File)
        .where(File.file_id == file_id, File.lease_owner == owner)
        .values(lease_expires_at=expiry_expr)
    )
    result = await session.execute(stmt)
    await session.commit()
    return bool((getattr(result, "rowcount", 0) or 0) > 0)


async def is_file_lease_active(
    session: AsyncSession,
    file_id: str,
    *,
    progress: str | None = None,
    lease_expires_at: datetime | None = None,
) -> bool:
    """判定文件是否处于活跃未过期执行租约中。

    MySQL 环境下统一使用数据库端 `NOW()` 比较，避免宿主机时钟漂移。
    """
    if progress is not None and progress not in ACTIVE_LEASE_STAGES:
        return False
    if lease_expires_at is None:
        return False
    if _is_sqlite_session(session):
        return lease_expires_at >= datetime.now()
    row = (
        await session.execute(
            select(File.file_id).where(
                File.file_id == file_id,
                File.progress.in_(tuple(ACTIVE_LEASE_STAGES)),
                File.lease_expires_at.is_not(None),
                File.lease_expires_at >= text("NOW()"),
            )
        )
    ).scalar_one_or_none()
    return row is not None


async def release_file_lease(
    session: AsyncSession,
    file_id: str,
    *,
    owner: str = INSTANCE_ID,
    run_version: int | None = None,
) -> bool:
    """释放当前持有者（及匹配运行版本）的文件租约。"""
    conditions = [File.file_id == file_id, File.lease_owner == owner]
    if run_version is not None:
        conditions.append(File.run_version == int(run_version))
    stmt = (
        update(File)
        .where(*conditions)
        .values(lease_owner=None, lease_expires_at=None)
    )
    result = await session.execute(stmt)
    await session.commit()
    return bool((getattr(result, "rowcount", 0) or 0) > 0)


async def _is_handed_off_to_poller(
    session: AsyncSession,
    file_id: str,
    *,
    owner: str,
    run_version: int | None = None,
) -> bool:
    """判断租约是否已正常移交给后台 MinerU 轮询器或拉取续接任务。"""
    if is_poller_lease_owner(owner) or ":fetch:" in owner:
        return False
    if not hasattr(session, "execute"):
        return False
    try:
        row = (
            await session.execute(
                select(File.lease_owner, File.parsing_substage, File.run_version).where(
                    File.file_id == file_id
                )
            )
        ).first()
    except Exception:
        return False
    if row is None or len(row) < 3:
        return False
    row_owner, row_substage, row_ver = row[0], row[1], row[2]
    if run_version is not None and (row_ver is None or int(row_ver) != int(run_version)):
        return False
    if is_poller_lease_owner(row_owner) and row_substage == "remote_polling":
        return True
    if isinstance(row_owner, str) and ":fetch:" in row_owner:
        return True
    return False


async def heartbeat_loop(
    file_id: str,
    target_task: asyncio.Task[Any],
    *,
    owner: str = INSTANCE_ID,
    interval_seconds: float | None = None,
    ttl_seconds: int | None = None,
    run_version: int | None = None,
) -> None:
    """周期性续租后台协程；若发现租约丢失/被替换，主动取消目标任务并退出。"""
    from model.database import get_session_factory

    interval = _resolve_heartbeat_interval(interval_seconds)
    while not target_task.done():
        await asyncio.sleep(interval)
        if target_task.done():
            return
        handed_off = False
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                renewed = await renew_file_lease(
                    session,
                    file_id,
                    owner=owner,
                    ttl_seconds=ttl_seconds,
                )
                if not renewed:
                    handed_off = await _is_handed_off_to_poller(
                        session,
                        file_id,
                        owner=owner,
                        run_version=run_version,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "文件租约心跳续租异常（本轮忽略并继续重试）: file_id={}, owner={}, error={}",
                file_id,
                owner,
                exc,
            )
            continue

        if not renewed:
            if handed_off:
                logger.debug(
                    "文件租约已移交后台 MinerU 轮询器，停止本地心跳: file_id={}, owner={}",
                    file_id,
                    owner,
                )
                return
            logger.warning(
                "检测到文件租约已丢失或被其他实例接管，主动取消任务: file_id={}, owner={}",
                file_id,
                owner,
            )
            if not target_task.done():
                target_task.cancel()
            return


async def reap_expired_leases(session: AsyncSession) -> dict[str, int]:
    """按租约精准回收过期或无租约的异常 `*ing`/`queued` 行。

    规则：
    1. 绝不触碰 `lease_expires_at >= NOW()` 的活跃任务；
    2. 绝不删除任何上游已成功数据（正文/表/块/抽取/分析/向量/原件全部保留）；
    3. `*ing` 过期/无租约行 -> `{progress}_failed`，清空 `lease_owner`/`lease_expires_at`；
    4. `queued` 且含有效 `retry_from_stage` -> `{retry_from_stage}_failed`，清空租约；
    5. `queued` 且缺少有效 `retry_from_stage` 的历史遗留行：
       - 若 `last_stable_progress` 非空，恢复为 `last_stable_progress` 并清空租约；
       - 否则保留 `progress='queued'`（清空租约）并记录 WARNING 等待人工核对/重试；
       绝不再无差别变为 `parsing_failed`。
    """
    now_expr = build_now_expr(session)
    reclaimable = or_(
        File.lease_expires_at.is_(None),
        File.lease_expires_at < now_expr,
    )

    stats: dict[str, int] = {
        "legacy_normalized": 0,
        "ing_recovered": 0,
        "queued_retry_recovered": 0,
        "queued_stable_restored": 0,
        "queued_legacy_preserved": 0,
        "total": 0,
    }

    # 1) 历史旧状态名归一化（仅针对过期/无租约行）
    for old_status, target_status in _LEGACY_STATUS_MAPPING.items():
        values: dict[str, Any] = {
            "progress": target_status,
            "lease_owner": None,
            "lease_expires_at": None,
        }
        if old_status == "table_name_validating":
            values["error"] = (
                f"租约过期或服务重启恢复：{old_status} -> {target_status}"
            )
        result = await session.execute(
            update(File)
            .where(File.progress == old_status, reclaimable)
            .values(**values)
        )
        count = int(result.rowcount or 0)
        if count > 0:
            stats["legacy_normalized"] += count
            logger.info(
                "归一化过期/遗留历史状态 {} -> {}: {} 条记录",
                old_status,
                target_status,
                count,
            )

    # 2) 处理中 *ing 过期/无租约行 -> 对应 *_failed
    # 注意：parsing 阶段且处于 remote_polling（且保留 mineru_task_id）的异步任务由
    # mineru_poller 统一接管判断终态与超时，避免巡检器误收割。
    # 若 parsing 阶段已完成结果落库（parsing_substage IS NULL 且 retry_from_stage='tableing'），
    # 精准回收为 tableing_failed，避免硬崩溃恢复后重试重跑 MinerU。
    # 先做无锁快照 SELECT 定位过期候选主键，避免对活跃 parsing 行加二级索引 X 锁引发 InnoDB 1213 死锁。
    saved_parsing_ids = (
        await session.execute(
            select(File.file_id).where(
                File.progress == "parsing",
                File.parsing_substage.is_(None),
                File.retry_from_stage == "tableing",
                reclaimable,
            )
        )
    ).scalars().all()
    if saved_parsing_ids:
        saved_parsing_result = await session.execute(
            update(File)
            .where(
                File.file_id.in_(saved_parsing_ids),
                File.progress == "parsing",
                File.parsing_substage.is_(None),
                File.retry_from_stage == "tableing",
                reclaimable,
            )
            .values(
                progress="tableing_failed",
                error="租约过期或服务重启恢复：parsing(content_saved) -> tableing_failed",
                lease_owner=None,
                lease_expires_at=None,
            )
        )
        saved_parsing_count = int(saved_parsing_result.rowcount or 0)
        if saved_parsing_count > 0:
            stats["ing_recovered"] += saved_parsing_count
            logger.info(
                "回收已落库解析结果的过期/无租约 parsing 状态为 tableing_failed: {} 条记录",
                saved_parsing_count,
            )

    for ing_status, failed_status in _ING_TO_FAILED.items():
        conditions = [File.progress == ing_status, reclaimable]
        if ing_status == "parsing":
            conditions.append(
                or_(
                    File.parsing_substage.is_(None),
                    File.parsing_substage != "remote_polling",
                    File.mineru_task_id.is_(None),
                )
            )
        result = await session.execute(
            update(File)
            .where(*conditions)
            .values(
                progress=failed_status,
                error=f"租约过期或服务重启恢复：{ing_status} -> {failed_status}",
                lease_owner=None,
                lease_expires_at=None,
            )
        )
        count = int(result.rowcount or 0)
        if count > 0:
            stats["ing_recovered"] += count
            logger.info(
                "回收过期/无租约 {} 状态为 {}: {} 条记录",
                ing_status,
                failed_status,
                count,
            )

    # 3) queued 且携带有效 retry_from_stage 的过期/无租约行 -> {retry_from_stage}_failed
    for stage, failed_status in _ING_TO_FAILED.items():
        result = await session.execute(
            update(File)
            .where(
                File.progress == "queued",
                File.retry_from_stage == stage,
                reclaimable,
            )
            .values(
                progress=failed_status,
                error=f"租约过期或服务重启恢复：queued(retry={stage}) -> {failed_status}",
                lease_owner=None,
                lease_expires_at=None,
            )
        )
        count = int(result.rowcount or 0)
        if count > 0:
            stats["queued_retry_recovered"] += count
            logger.info(
                "回收过期/无租约 queued(retry_from_stage={}) 为 {}: {} 条记录",
                stage,
                failed_status,
                count,
            )

    # 4) queued 且缺少有效 retry_from_stage 的历史遗留行：绝不退回 parsing_failed
    missing_retry_cond = or_(
        File.retry_from_stage.is_(None),
        File.retry_from_stage == "",
        ~File.retry_from_stage.in_(tuple(_VALID_RETRY_STAGES)),
    )
    has_stable_cond = (
        File.last_stable_progress.is_not(None)
        & (File.last_stable_progress != "")
    )
    no_stable_cond = or_(
        File.last_stable_progress.is_(None),
        File.last_stable_progress == "",
    )

    # 4a) 有 last_stable_progress：恢复至上一稳定状态并清空租约
    stable_rows = (
        await session.execute(
            select(File.file_id, File.last_stable_progress, File.retry_from_stage).where(
                File.progress == "queued",
                missing_retry_cond,
                has_stable_cond,
                reclaimable,
            )
        )
    ).fetchall()
    for fid, stable_progress, retry_stage in stable_rows:
        await session.execute(
            update(File)
            .where(File.file_id == fid, File.progress == "queued", reclaimable)
            .values(
                progress=stable_progress,
                error=(
                    f"租约过期或服务重启恢复：遗留 queued 任务缺少有效 retry_from_stage"
                    f"（值={retry_stage!r}），已保留全部数据并恢复至 {stable_progress}，请人工核对或重试"
                ),
                lease_owner=None,
                lease_expires_at=None,
            )
        )
        stats["queued_stable_restored"] += 1
        logger.warning(
            "遗留 queued 任务恢复至上一稳定状态并保留全部数据: file_id={}, stable_progress={}, retry_from_stage={}",
            fid,
            stable_progress,
            retry_stage,
        )

    # 4b) 无 last_stable_progress 且无有效 retry_from_stage：保持 queued，清空租约并告警
    legacy_queued_rows = (
        await session.execute(
            select(
                File.file_id,
                File.retry_from_stage,
                File.lease_owner,
                File.lease_expires_at,
                File.error,
            ).where(
                File.progress == "queued",
                missing_retry_cond,
                no_stable_cond,
                reclaimable,
            )
        )
    ).fetchall()
    legacy_notice = (
        "遗留 queued 任务缺少 retry_from_stage，已保留全部数据等待人工核对或重试"
    )
    for fid, retry_stage, lease_owner, lease_expires_at, existing_error in legacy_queued_rows:
        needs_update = (
            lease_owner is not None
            or lease_expires_at is not None
            or existing_error != legacy_notice
        )
        if needs_update:
            await session.execute(
                update(File)
                .where(File.file_id == fid, File.progress == "queued", reclaimable)
                .values(
                    error=legacy_notice,
                    lease_owner=None,
                    lease_expires_at=None,
                )
            )
            logger.warning(
                "检测到历史遗留 queued 任务（无 retry_from_stage 与 last_stable_progress），"
                "已保留原状态与全部数据等待人工核对/重试: file_id={}, retry_from_stage={}",
                fid,
                retry_stage,
            )
        stats["queued_legacy_preserved"] += 1

    await session.commit()
    stats["total"] = (
        stats["legacy_normalized"]
        + stats["ing_recovered"]
        + stats["queued_retry_recovered"]
        + stats["queued_stable_restored"]
        + stats["queued_legacy_preserved"]
    )
    if stats["total"] > 0:
        logger.info("租约回收完成: {}", stats)
    return stats


async def lease_reaper_loop() -> None:
    """后台常驻租约巡检回收循环：单轮失败仅记日志不退出循环。"""
    from model.database import get_session_factory

    while True:
        interval = max(10, int(get_config().server.lease_reaper_interval_seconds))
        await asyncio.sleep(interval)
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                await reap_expired_leases(session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("租约回收后台巡检失败: {}", exc)
