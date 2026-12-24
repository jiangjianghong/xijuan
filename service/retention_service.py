"""PDF 保留策略:按最久保存时间(TTL)与总容量上限清理 uploads 下的 PDF。

只删物理 PDF 文件,不动数据库;被清文件的解析/抽取结果仍可查,
仅 PDF 预览(GET /file/{id}/pdf)与 VL 抽取会 404。
同时顺带清理超过保护窗且无活跃登记的孤儿 `.pdf` 与残留 `.part` 临时文件。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Literal

from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_session_factory
from model.tables import AnalysisTask, File, InvocationLog
from service.settings_service import register_config_swapped_hook
from utils import vl_client
from utils.config import AppConfig, get_config

INVOCATION_TERMINAL_STATES: tuple[str, ...] = ("complete", "partial_failed", "failed")
ANALYSIS_TASK_TERMINAL_STATES: tuple[str, ...] = ("complete", "failed", "analysis_failed")
_DB_CLEANUP_BATCH_PAUSE_SECONDS = 0.05

PROTECTED_STATES: tuple[str, ...] = (
    "queued",
    "parsing",
    "table_name_validating",
    "tableing",
    "chunking",
    "embedding",
    "extracting",
    "analyzing",
)

# mineru_task_id 非空但非活跃、无有效租约时的常规保护窗下限（分钟），避免僵尸 ID 永久豁免
_MINERU_TASK_PROTECT_MINUTES_FLOOR = 24 * 60

_active_lock = threading.Lock()
_active_pdf_refs: dict[str, int] = {}
_active_part_refs: dict[str, int] = {}


def _normalize_part_key(path_or_name: str | Path) -> str:
    """将活跃临时文件登记项归一化为绝对路径或裸文件名键。"""
    raw = str(path_or_name)
    if not raw:
        return ""
    p = Path(path_or_name)
    if not p.is_absolute() and p.parent == Path("."):
        return p.name
    try:
        return str(p.resolve())
    except OSError:
        return os.path.abspath(raw)


def register_active_pdf(file_id: str) -> None:
    """登记正在被读取（如 PDF 预览 / VL 抽取）的 file_id（引用计数 +1）。"""
    if not file_id:
        return
    with _active_lock:
        _active_pdf_refs[file_id] = _active_pdf_refs.get(file_id, 0) + 1


def unregister_active_pdf(file_id: str) -> None:
    """解除 file_id 活跃读取登记（引用计数 -1，归零后移除）。"""
    if not file_id:
        return
    with _active_lock:
        count = _active_pdf_refs.get(file_id, 0)
        if count <= 1:
            _active_pdf_refs.pop(file_id, None)
        else:
            _active_pdf_refs[file_id] = count - 1


@contextmanager
def active_pdf_scope(file_id: str) -> Iterator[None]:
    """上下文管理器：在作用域内保护指定 file_id 的物理 PDF 不被保留策略淘汰。"""
    register_active_pdf(file_id)
    try:
        yield
    finally:
        unregister_active_pdf(file_id)


def _is_active_pdf(file_id: str) -> bool:
    with _active_lock:
        return _active_pdf_refs.get(file_id, 0) > 0


def _snapshot_active_pdfs() -> set[str]:
    with _active_lock:
        return set(_active_pdf_refs.keys())


def register_active_upload_part(path_or_name: str | Path) -> None:
    """登记正在写入中的上传临时 `.part` 文件（引用计数 +1）。"""
    key = _normalize_part_key(path_or_name)
    if not key:
        return
    with _active_lock:
        _active_part_refs[key] = _active_part_refs.get(key, 0) + 1


def unregister_active_upload_part(path_or_name: str | Path) -> None:
    """解除上传临时 `.part` 文件的活跃登记（引用计数 -1，归零后移除）。"""
    key = _normalize_part_key(path_or_name)
    if not key:
        return
    with _active_lock:
        count = _active_part_refs.get(key, 0)
        if count <= 1:
            _active_part_refs.pop(key, None)
        else:
            _active_part_refs[key] = count - 1


def _is_active_upload_part(path: Path) -> bool:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = os.path.abspath(str(path))
    name = path.name
    with _active_lock:
        return _active_part_refs.get(resolved, 0) > 0 or _active_part_refs.get(name, 0) > 0


def _try_unlink(path: Path) -> Literal["deleted", "missing", "error"]:
    """删除单个物理文件，失败只记日志不抛。返回三态: deleted / missing / error。"""
    try:
        path.unlink()
        return "deleted"
    except FileNotFoundError:
        logger.debug("待清理文件已不存在，按已释放计入: {}", path)
        return "missing"
    except OSError as e:
        logger.warning("删除 PDF 失败 {}: {}", path, e)
        return "error"


def _normalize_dt_pair(a: datetime, b: datetime) -> tuple[datetime, datetime]:
    """确保两个 datetime 具备一致的 tzinfo 语义以便比较。"""
    if (a.tzinfo is None) == (b.tzinfo is None):
        return a, b
    return a.replace(tzinfo=None), b.replace(tzinfo=None)


async def _fetch_db_now(session: AsyncSession) -> datetime:
    """读取数据库当前时间，确保与 File.create_time / lease_expires_at 同源。"""
    raw = (await session.execute(select(func.now()))).scalar_one()
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            pass
    return datetime.now()


def _build_protected_ids(
    rows: list[tuple[str, datetime | None, str | None, str | None, datetime | None]],
    db_now: datetime,
    protect_recent_minutes: int,
    active_pdf_ids: set[str],
) -> tuple[set[str], dict[str, datetime], set[str]]:
    """根据 DB 快照与活跃读者登记构建 (all_db_ids, create_time_map, protected_ids)。"""
    all_db_ids: set[str] = set()
    create_time_map: dict[str, datetime] = {}
    protected_ids: set[str] = set(active_pdf_ids)

    recent_delta = timedelta(minutes=protect_recent_minutes)
    mineru_protect_delta = timedelta(
        minutes=max(_MINERU_TASK_PROTECT_MINUTES_FLOOR, protect_recent_minutes)
    )

    for file_id, create_time, progress, mineru_task_id, lease_expires_at in rows:
        all_db_ids.add(file_id)
        if create_time is not None:
            create_time_map[file_id] = create_time

        if progress in PROTECTED_STATES:
            protected_ids.add(file_id)
            continue

        if lease_expires_at is not None:
            lease_dt, now_dt = _normalize_dt_pair(lease_expires_at, db_now)
            if lease_dt >= now_dt:
                protected_ids.add(file_id)
                continue

        if create_time is not None:
            ct_dt, now_dt = _normalize_dt_pair(create_time, db_now)
            age = now_dt - ct_dt
            if age < recent_delta:
                protected_ids.add(file_id)
                continue
            # mineru_task_id 不再永久豁免：仅在常规长保护窗内保留，超时僵尸 ID 允许淘汰
            if mineru_task_id is not None and str(mineru_task_id).strip() and age < mineru_protect_delta:
                protected_ids.add(file_id)
                continue

    return all_db_ids, create_time_map, protected_ids


def _scan_and_evict(
    storage_dir: Path,
    all_db_ids: set[str],
    create_time_map: dict[str, datetime],
    protected_ids: set[str],
    db_now: datetime,
    max_bytes: int,
    max_minutes: int,
    protect_recent_minutes: int,
    host_now: float,
) -> tuple[int, int, int]:
    """在工作线程中执行扫盘、孤儿清理与 TTL/容量淘汰。"""
    if not storage_dir.exists():
        return 0, 0, 0

    protect_recent_seconds = max(1, protect_recent_minutes) * 60
    pdfs: list[tuple[Path, str, datetime, int]] = []
    orphan_candidates: list[tuple[Path, int, bool]] = []  # (path, size, is_part_or_tmp)

    try:
        with os.scandir(storage_dir) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    name = entry.name
                    if name.endswith(".pdf"):
                        st = entry.stat(follow_symlinks=False)
                        file_id = name[:-4]
                        if file_id in all_db_ids:
                            ct = create_time_map.get(file_id)
                            if ct is not None:
                                pdfs.append((Path(entry.path), file_id, ct, st.st_size))
                        elif (host_now - st.st_mtime) > protect_recent_seconds:
                            orphan_candidates.append((Path(entry.path), st.st_size, False))
                    elif name.endswith(".part"):
                        st = entry.stat(follow_symlinks=False)
                        p = Path(entry.path)
                        if (host_now - st.st_mtime) > protect_recent_seconds and not _is_active_upload_part(p):
                            orphan_candidates.append((p, st.st_size, True))
                except OSError:
                    continue
    except OSError as e:
        logger.warning("扫描 PDF 目录失败 {}: {}", storage_dir, e)
        return 0, 0, 0

    tmp_dir = storage_dir / ".tmp"
    if tmp_dir.is_dir():
        try:
            with os.scandir(tmp_dir) as it:
                for entry in it:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        name = entry.name
                        if not (name.endswith(".pdf") or name.endswith(".part")):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if (host_now - st.st_mtime) <= protect_recent_seconds:
                            continue
                        p = Path(entry.path)
                        if _is_active_upload_part(p):
                            continue
                        if name.endswith(".pdf") and name[:-4] in protected_ids:
                            continue
                        orphan_candidates.append((p, st.st_size, True))
                    except OSError:
                        continue
        except OSError as e:
            logger.warning("扫描临时上传目录失败 {}: {}", tmp_dir, e)

    removed = 0
    freed = 0
    orphan_removed = 0

    # 清理超保护窗且无活跃登记的孤儿 PDF 与临时 .part 文件
    for p, size, is_part_or_tmp in orphan_candidates:
        if is_part_or_tmp and _is_active_upload_part(p):
            continue
        if p.name.endswith(".pdf") and _is_active_pdf(p.stem):
            continue
        if _try_unlink(p) == "deleted":
            removed += 1
            freed += size
            orphan_removed += 1

    total = sum(size for _, _, _, size in pdfs)

    # ① 最久保存时间(TTL)：一律与 DB 时钟 db_now 比较，绝不混用容器本地 datetime.now()
    if max_minutes > 0:
        cutoff = db_now - timedelta(minutes=max_minutes)
        survivors: list[tuple[Path, str, datetime, int]] = []
        for p, file_id, ct, size in pdfs:
            if file_id in protected_ids:
                survivors.append((p, file_id, ct, size))
                continue
            ct_dt, cutoff_dt = _normalize_dt_pair(ct, cutoff)
            if ct_dt < cutoff_dt:
                # 删除前再次复核活跃读者登记
                if _is_active_pdf(file_id):
                    survivors.append((p, file_id, ct, size))
                    continue
                status = _try_unlink(p)
                if status == "deleted":
                    removed += 1
                    freed += size
                    total -= size
                elif status == "missing":
                    total -= size
                else:
                    survivors.append((p, file_id, ct, size))
            else:
                survivors.append((p, file_id, ct, size))
        pdfs = survivors

    # ② 总容量上限(按 (create_time, file_id) 从最旧稳定淘汰,直到回落到上限以下)
    if max_bytes > 0 and total > max_bytes:
        pdfs.sort(key=lambda t: (t[2], t[1]))
        for p, file_id, _ct, size in pdfs:
            if total <= max_bytes:
                break
            if file_id in protected_ids:
                continue
            # 删除前再次复核活跃读者登记
            if _is_active_pdf(file_id):
                continue
            status = _try_unlink(p)
            if status == "deleted":
                removed += 1
                freed += size
                total -= size
            elif status == "missing":
                # 已被并发协程删除时仍扣减 total，彻底杜绝双倍过度淘汰
                total -= size

    return removed, freed, orphan_removed


async def _run_retention_pass(session: AsyncSession) -> None:
    """执行单轮 PDF 保留清理：短事务查 DB 后立即 rollback 释放连接，再线程化扫盘删除。"""
    cfg = get_config().storage
    max_bytes = cfg.max_total_bytes
    max_minutes = cfg.max_retention_minutes
    if max_bytes <= 0 and max_minutes <= 0:
        return

    protect_recent_minutes = max(1, getattr(cfg, "protect_recent_minutes", 15))
    storage_dir = vl_client._get_pdf_storage_dir()

    stmt = (
        select(
            File.file_id,
            File.create_time,
            File.progress,
            File.mineru_task_id,
            File.lease_expires_at,
        )
        .order_by(File.create_time.asc(), File.file_id.asc())
    )
    try:
        db_now = await _fetch_db_now(session)
        rows = (await session.execute(stmt)).all()
    finally:
        # 查完立刻释放 DB 连接，绝不携带读事务进入磁盘扫描与删除
        await session.rollback()

    active_pdf_ids = _snapshot_active_pdfs()
    all_db_ids, create_time_map, protected_ids = _build_protected_ids(
        rows=rows,
        db_now=db_now,
        protect_recent_minutes=protect_recent_minutes,
        active_pdf_ids=active_pdf_ids,
    )

    removed, freed, orphan_removed = await asyncio.to_thread(
        _scan_and_evict,
        storage_dir,
        all_db_ids,
        create_time_map,
        protected_ids,
        db_now,
        max_bytes,
        max_minutes,
        protect_recent_minutes,
        time.time(),
    )

    if removed:
        logger.info(
            "PDF 保留清理: 删除 {} 个（含孤儿/临时 {} 个）, 释放 {} 字节",
            removed,
            orphan_removed,
            freed,
        )


# 按事件循环隔离的保留清理唤醒信号与防重入锁/脏位，避免跨 loop 复用报错
_loop_registry_lock = threading.Lock()
_last_storage_signature: tuple[int, ...] | None = None
_retention_events: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Event] = (
    weakref.WeakKeyDictionary()
)
_retention_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_retention_dirty_flags: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, list[bool]] = (
    weakref.WeakKeyDictionary()
)


def _storage_signature(
    storage_cfg: object, *, cleanup_interval_minutes: int | None = None
) -> tuple[int, ...]:
    """提取 storage 组影响保留清理周期与 TTL 的关键参数签名。"""
    interval_minutes = (
        int(cleanup_interval_minutes)
        if cleanup_interval_minutes is not None
        else int(getattr(storage_cfg, "cleanup_interval_minutes", 10) or 10)
    )
    return (
        int(getattr(storage_cfg, "max_total_bytes", 0) or 0),
        int(getattr(storage_cfg, "max_retention_minutes", 0) or 0),
        interval_minutes,
        int(getattr(storage_cfg, "protect_recent_minutes", 15) or 15),
        int(getattr(storage_cfg, "invocation_log_retention_days", 0) or 0),
        int(getattr(storage_cfg, "analysis_task_retention_days", 0) or 0),
        int(getattr(storage_cfg, "retention_batch_size", 500) or 500),
    )


def _record_storage_signature(
    storage_cfg: object, *, cleanup_interval_minutes: int | None = None
) -> None:
    global _last_storage_signature
    sig = _storage_signature(
        storage_cfg, cleanup_interval_minutes=cleanup_interval_minutes
    )
    with _loop_registry_lock:
        _last_storage_signature = sig


def _wake_all_retention_loops() -> None:
    """线程安全地唤醒所有已注册事件循环上的清理循环。"""
    with _loop_registry_lock:
        items = list(_retention_events.items())
    try:
        current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    for loop, event in items:
        if loop.is_closed():
            continue
        if current_loop is loop:
            event.set()
        else:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                continue


def _handle_config_swapped(new_cfg: AppConfig) -> None:
    """配置热替换回调：仅当 storage 组变更时跨线程安全唤醒后台清理循环。"""
    global _last_storage_signature
    new_sig = _storage_signature(new_cfg.storage)
    with _loop_registry_lock:
        changed = _last_storage_signature != new_sig
        _last_storage_signature = new_sig
    if changed:
        _wake_all_retention_loops()


def _get_retention_lock_and_dirty() -> tuple[asyncio.Lock, list[bool]]:
    """获取当前运行事件循环对应的防重入锁与合并脏位（惰性创建）。"""
    loop = asyncio.get_running_loop()
    with _loop_registry_lock:
        lock = _retention_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _retention_locks[loop] = lock
        dirty = _retention_dirty_flags.get(loop)
        if dirty is None:
            dirty = [False]
            _retention_dirty_flags[loop] = dirty
    return lock, dirty


async def enforce_pdf_retention(session: AsyncSession) -> None:
    """按 storage 配置清理 uploads 下的 PDF。两项配置 ≤0 时对应策略关闭。

    并发防重入：同一事件循环内若已有清理在执行，仅置位合并脏位并立刻返回；
    持锁方结束当前轮次前若脏位为真则清脏位并补跑 1 轮。
    """
    lock, dirty = _get_retention_lock_and_dirty()
    if lock.locked():
        dirty[0] = True
        return

    async with lock:
        while True:
            dirty[0] = False
            await _run_retention_pass(session)
            if not dirty[0]:
                break


async def _cleanup_table_in_batches(
    model_cls: type[InvocationLog] | type[AnalysisTask],
    pk_col: Any,
    terminal_states: tuple[str, ...],
    retention_days_attr: str,
) -> int:
    """按 DB 时钟分批短事务删除终态过期记录，每批之间休眠让出 DB 锁与事件循环。"""
    deleted_total = 0
    session_factory = get_session_factory()
    while True:
        cfg = get_config().storage
        days = int(getattr(cfg, retention_days_attr, 0) or 0)
        if days <= 0:
            break
        batch_size = max(1, min(5000, int(getattr(cfg, "retention_batch_size", 500) or 500)))
        async with session_factory() as session:
            db_now = await _fetch_db_now(session)
            cutoff = db_now - timedelta(days=days)
            id_rows = (
                await session.execute(
                    select(pk_col)
                    .where(
                        model_cls.status.in_(terminal_states),
                        model_cls.created_at < cutoff,
                    )
                    .order_by(model_cls.created_at.asc(), pk_col.asc())
                    .limit(batch_size)
                )
            ).scalars().all()
            if not id_rows:
                await session.rollback()
                break
            res = await session.execute(
                delete(model_cls).where(
                    pk_col.in_(id_rows),
                    model_cls.status.in_(terminal_states),
                )
            )
            await session.commit()
            batch_deleted = int(res.rowcount or 0)
        deleted_total += batch_deleted
        if batch_deleted <= 0 or len(id_rows) < batch_size:
            break
        await asyncio.sleep(_DB_CLEANUP_BATCH_PAUSE_SECONDS)
    return deleted_total


async def cleanup_expired_db_records() -> dict[str, int]:
    """按 storage TTL 热配置分批短事务清理终态过期 invocation_log 与 analysis_task。

    默认 retention_days=0 时直接跳过，保护历史审计数据。
    仅删除已终态记录，绝不触碰 queued / running / analyzing 等活跃任务。
    """
    cfg = get_config().storage
    inv_days = int(getattr(cfg, "invocation_log_retention_days", 0) or 0)
    task_days = int(getattr(cfg, "analysis_task_retention_days", 0) or 0)
    if inv_days <= 0 and task_days <= 0:
        return {"invocation_log": 0, "analysis_task": 0}

    inv_deleted = 0
    if inv_days > 0:
        inv_deleted = await _cleanup_table_in_batches(
            InvocationLog,
            InvocationLog.log_id,
            INVOCATION_TERMINAL_STATES,
            "invocation_log_retention_days",
        )
    task_deleted = 0
    if task_days > 0:
        task_deleted = await _cleanup_table_in_batches(
            AnalysisTask,
            AnalysisTask.task_id,
            ANALYSIS_TASK_TERMINAL_STATES,
            "analysis_task_retention_days",
        )
    if inv_deleted or task_deleted:
        logger.info(
            "数据库过期记录清理: invocation_log 删除 {} 条, analysis_task 删除 {} 条",
            inv_deleted,
            task_deleted,
        )
    return {"invocation_log": inv_deleted, "analysis_task": task_deleted}


def _get_retention_event() -> asyncio.Event:
    """获取当前运行事件循环对应的保留清理唤醒事件（惰性创建）。"""
    loop = asyncio.get_running_loop()
    with _loop_registry_lock:
        event = _retention_events.get(loop)
        if event is None:
            event = asyncio.Event()
            _retention_events[loop] = event
        return event


def trigger_retention_check() -> None:
    """非阻塞合并唤醒后台 PDF 保留清理循环（O(1)，零扫盘、零阻塞）。

    并发上传连续调用多次仅置位同一个 asyncio.Event，自然合并为一轮清理。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    with _loop_registry_lock:
        event = _retention_events.get(loop)
        if event is None:
            event = asyncio.Event()
            _retention_events[loop] = event
    event.set()


register_config_swapped_hook(_handle_config_swapped)


async def retention_loop() -> None:
    """后台周期任务:每 cleanup_interval_minutes 分钟或收到合并/热配置唤醒后执行清理。

    启动时 run_init 已清理过一次,故循环先等待间隔或唤醒信号再执行。
    clear() 位于执行前,确保清理期间到达的新唤醒不会丢失。
    整体 try/except 包裹,单轮失败只记日志不杀循环;收到取消向上抛出以便优雅退出。
    """
    event = _get_retention_event()
    while True:
        storage_cfg = get_config().storage
        interval_minutes = max(1, storage_cfg.cleanup_interval_minutes)
        _record_storage_signature(storage_cfg, cleanup_interval_minutes=interval_minutes)
        interval = interval_minutes * 60
        try:
            await asyncio.wait_for(event.wait(), timeout=interval)
        except TimeoutError:
            pass
        event.clear()
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                await enforce_pdf_retention(session)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("PDF 保留策略后台清理失败: {}", e)
        try:
            await cleanup_expired_db_records()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("数据库过期记录后台清理失败: {}", e)
