"""外部资源（Milvus 向量 / 物理 PDF）事务后异步清理与可重试清单服务。

设计原则（Bug 11）：
1. 数据库删除事务内只调用 `record_pending_cleanups()` 写入 `pending_cleanup` 清单，
   严禁在未 commit() 的事务内发起 Milvus RPC 或 unlink 磁盘文件。
2. 仅在 DB `commit()` 成功之后，才通过 BackgroundTasks 调度 `cleanup_deleted_files_batch()`。
3. 清理成功标为 `done`，清理失败递增 `attempts` 并记录 `last_error`，可通过
   `retry_pending_cleanups()` 重试并核对。
"""

from __future__ import annotations

import asyncio
import json
from typing import Sequence

from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_session_factory
from model.tables import PendingCleanup
from utils.milvus_client import get_milvus_client, run_in_milvus_executor

DEFAULT_CLEANUP_TARGETS: tuple[str, ...] = ("milvus", "pdf")
DB_DELETE_BATCH_SIZE = 200
MILVUS_DELETE_BATCH_SIZE = 100
_MAX_ERROR_LEN = 2000


def _chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _build_milvus_in_expr(file_ids: Sequence[str]) -> str:
    """使用 json.dumps 安全转义构造 Milvus `file_id in [...]` 删除表达式。"""
    values = ", ".join(json.dumps(str(fid)) for fid in file_ids)
    return f"file_id in [{values}]"


def _delete_milvus_batch_with_client(client: object, file_ids: list[str]) -> None:
    """使用指定 Milvus 客户端同步批量删除向量（供专用线程池调用）。"""
    delete_batch = getattr(client, "delete_by_file_ids", None)
    if callable(delete_batch):
        delete_batch(file_ids)
        return
    collection = getattr(client, "_collection", None)
    if collection is not None and callable(getattr(collection, "delete", None)):
        collection.delete(_build_milvus_in_expr(file_ids))
        return
    # 兼容仅实现 delete_by_file_id 的旧替身
    for fid in file_ids:
        client.delete_by_file_id(fid)


def _delete_milvus_batch(file_ids: list[str]) -> None:
    """同步删除一批文件的 Milvus 向量（保留兼容入口）。"""
    if not file_ids:
        return
    _delete_milvus_batch_with_client(get_milvus_client(), file_ids)


async def _delete_milvus_batch_async(file_ids: list[str]) -> None:
    """经由 Milvus 专用有界线程池批量删除向量，不阻塞事件循环或占用默认线程池。"""
    if not file_ids:
        return
    client = await run_in_milvus_executor(get_milvus_client)
    adelete_batch = getattr(client, "adelete_by_file_ids", None)
    if callable(adelete_batch):
        await adelete_batch(file_ids)
        return
    await run_in_milvus_executor(_delete_milvus_batch_with_client, client, file_ids)


def _unlink_pdf_file(file_id: str) -> None:
    """同步安全删除持久化 PDF 文件（供 asyncio.to_thread 调用）。"""
    from utils import vl_client as _vl_client_for_storage

    _vl_client_for_storage.pdf_path(file_id).unlink(missing_ok=True)


async def record_pending_cleanups(
    db: AsyncSession,
    file_ids: Sequence[str],
    *,
    targets: Sequence[str] = DEFAULT_CLEANUP_TARGETS,
) -> list[str]:
    """在当前 DB 事务内写入待清理清单（不提交、不触碰外部资源）。"""
    unique_ids = sorted({str(fid) for fid in file_ids if fid})
    if not unique_ids or not targets:
        return unique_ids
    for fid in unique_ids:
        for target in targets:
            db.add(
                PendingCleanup(
                    file_id=fid,
                    target=target,
                    status="pending",
                    attempts=0,
                    last_error=None,
                )
            )
    return unique_ids


async def _mark_target_done(
    *,
    row_ids: Sequence[int] | None = None,
    file_ids: Sequence[str] | None = None,
    target: str,
) -> None:
    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            stmt = update(PendingCleanup).values(
                status="done",
                attempts=PendingCleanup.attempts + 1,
                last_error=None,
            )
            if row_ids is not None:
                stmt = stmt.where(PendingCleanup.id.in_(list(row_ids)))
            else:
                stmt = stmt.where(
                    PendingCleanup.file_id.in_(list(file_ids or [])),
                    PendingCleanup.target == target,
                    PendingCleanup.status.in_(("pending", "failed")),
                )
            await session.execute(stmt)
            await session.commit()
    except Exception as exc:
        logger.warning("更新 pending_cleanup(done) 状态失败 target={}: {}", target, exc)


async def _mark_target_failed(
    *,
    row_ids: Sequence[int] | None = None,
    file_ids: Sequence[str] | None = None,
    target: str,
    error: Exception | str,
) -> None:
    err_text = str(error)[:_MAX_ERROR_LEN]
    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            stmt = update(PendingCleanup).values(
                status="failed",
                attempts=PendingCleanup.attempts + 1,
                last_error=err_text,
            )
            if row_ids is not None:
                stmt = stmt.where(PendingCleanup.id.in_(list(row_ids)))
            else:
                stmt = stmt.where(
                    PendingCleanup.file_id.in_(list(file_ids or [])),
                    PendingCleanup.target == target,
                    PendingCleanup.status.in_(("pending", "failed")),
                )
            await session.execute(stmt)
            await session.commit()
    except Exception as exc:
        logger.warning("更新 pending_cleanup(failed) 状态失败 target={}: {}", target, exc)


async def cleanup_deleted_files_batch(
    file_ids: Sequence[str],
    *,
    targets: Sequence[str] = DEFAULT_CLEANUP_TARGETS,
) -> dict[str, int]:
    """在 DB commit() 成功后批量异步清理 Milvus 向量与物理 PDF。

    按每批 100 个 file_id 清理 Milvus，逐个安全 unlink PDF；
    任何异常均被记录到日志与 `pending_cleanup`，不向上抛出。
    """
    unique_ids = sorted({str(fid) for fid in file_ids if fid})
    stats = {
        "total": len(unique_ids),
        "milvus_ok": 0,
        "milvus_failed": 0,
        "pdf_ok": 0,
        "pdf_failed": 0,
    }
    if not unique_ids:
        return stats

    if "milvus" in targets:
        for batch in _chunked(unique_ids, MILVUS_DELETE_BATCH_SIZE):
            try:
                await _delete_milvus_batch_async(batch)
                stats["milvus_ok"] += len(batch)
                await _mark_target_done(file_ids=batch, target="milvus")
            except Exception as exc:
                stats["milvus_failed"] += len(batch)
                logger.warning(
                    "后台批量删除 Milvus 向量失败 (count={}): {}", len(batch), exc
                )
                await _mark_target_failed(file_ids=batch, target="milvus", error=exc)

    if "pdf" in targets:
        for fid in unique_ids:
            try:
                await asyncio.to_thread(_unlink_pdf_file, fid)
                stats["pdf_ok"] += 1
                await _mark_target_done(file_ids=[fid], target="pdf")
            except Exception as exc:
                stats["pdf_failed"] += 1
                logger.warning("后台清理 PDF 失败 file_id={}: {}", fid, exc)
                await _mark_target_failed(file_ids=[fid], target="pdf", error=exc)

    return stats


async def retry_pending_cleanups(limit: int = 200) -> dict[str, int]:
    """重试 `pending_cleanup` 中未完成的 Milvus / PDF 清理任务。"""
    stats = {
        "picked": 0,
        "milvus_ok": 0,
        "milvus_failed": 0,
        "pdf_ok": 0,
        "pdf_failed": 0,
    }
    if limit <= 0:
        return stats

    session_factory = get_session_factory()
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(PendingCleanup.id, PendingCleanup.file_id, PendingCleanup.target)
                .where(PendingCleanup.status.in_(("pending", "failed")))
                .order_by(PendingCleanup.created_at.asc(), PendingCleanup.id.asc())
                .limit(limit)
            )
        ).fetchall()

    if not rows:
        return stats

    stats["picked"] = len(rows)
    milvus_rows: list[tuple[int, str]] = []
    pdf_rows: list[tuple[int, str]] = []
    for row_id, file_id, target in rows:
        if target == "milvus":
            milvus_rows.append((int(row_id), str(file_id)))
        elif target == "pdf":
            pdf_rows.append((int(row_id), str(file_id)))
        else:
            await _mark_target_failed(
                row_ids=[int(row_id)],
                target=str(target),
                error=f"不支持的清理目标: {target}",
            )

    for start in range(0, len(milvus_rows), MILVUS_DELETE_BATCH_SIZE):
        chunk = milvus_rows[start : start + MILVUS_DELETE_BATCH_SIZE]
        row_ids = [rid for rid, _ in chunk]
        batch_fids = sorted({fid for _, fid in chunk})
        try:
            await _delete_milvus_batch_async(batch_fids)
            stats["milvus_ok"] += len(chunk)
            await _mark_target_done(row_ids=row_ids, target="milvus")
        except Exception as exc:
            stats["milvus_failed"] += len(chunk)
            logger.warning(
                "重试批量删除 Milvus 向量失败 (count={}): {}", len(chunk), exc
            )
            await _mark_target_failed(row_ids=row_ids, target="milvus", error=exc)

    for row_id, fid in pdf_rows:
        try:
            await asyncio.to_thread(_unlink_pdf_file, fid)
            stats["pdf_ok"] += 1
            await _mark_target_done(row_ids=[row_id], target="pdf")
        except Exception as exc:
            stats["pdf_failed"] += 1
            logger.warning("重试清理 PDF 失败 file_id={}: {}", fid, exc)
            await _mark_target_failed(row_ids=[row_id], target="pdf", error=exc)

    return stats
