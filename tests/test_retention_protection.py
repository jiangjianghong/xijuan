"""Bug 19 回归测试：PDF 保留策略时区统一、在途/读者/.part 保护、防重入与防双倍淘汰。"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from service import retention_service
from utils import vl_client
from utils.config import StorageConfig


class _FakeScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _FakeRowsResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _FakeAsyncSession:
    """隔离 DB 的桩会话：第 1 次查询返回 db_now，第 2 次查询返回候选行，并记录事件顺序。"""

    def __init__(self, db_now, rows, events: list[str] | None = None):
        self._db_now = db_now
        self._rows = rows
        self.events = events if events is not None else []
        self.rollback_calls = 0

    async def execute(self, stmt):
        sql_text = str(stmt)
        if "FROM files" in sql_text or "from files" in sql_text:
            self.events.append("query_files")
            return _FakeRowsResult(self._rows)
        self.events.append("query_now")
        return _FakeScalarResult(self._db_now)

    async def rollback(self):
        self.rollback_calls += 1
        self.events.append("rollback")


def _patch_storage_cfg(monkeypatch, **overrides):
    cfg = StorageConfig(
        max_total_bytes=overrides.get("max_total_bytes", 0),
        max_retention_minutes=overrides.get("max_retention_minutes", 0),
        cleanup_interval_minutes=overrides.get("cleanup_interval_minutes", 10),
        protect_recent_minutes=overrides.get("protect_recent_minutes", 15),
    )
    monkeypatch.setattr(retention_service, "get_config", lambda: SimpleNamespace(storage=cfg))
    return cfg


def _set_mtime(path: Path, mtime: float) -> None:
    os.utime(path, (mtime, mtime))


def test_storage_config_protect_recent_minutes_validation():
    assert StorageConfig().protect_recent_minutes == 15
    assert StorageConfig(protect_recent_minutes=1).protect_recent_minutes == 1
    with pytest.raises(ValidationError):
        StorageConfig(protect_recent_minutes=0)


async def test_timezone_mismatch_immune_and_releases_db_before_scan(tmp_path, monkeypatch):
    """db_now 与容器本地时间差 8 小时、max_retention_minutes=30 时，刚上传 1 分钟的 PDF 绝不被删。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(monkeypatch, max_retention_minutes=30, protect_recent_minutes=15)

    # 模拟 MySQL 为 UTC，容器本地 datetime.now() 为 UTC+8（快 8 小时）
    db_now = datetime.now() - timedelta(hours=8)
    fresh_ct = db_now - timedelta(minutes=1)
    expired_ct = db_now - timedelta(minutes=60)

    (tmp_path / "fresh.pdf").write_bytes(b"a" * 50)
    (tmp_path / "expired.pdf").write_bytes(b"b" * 50)

    events: list[str] = []
    session = _FakeAsyncSession(
        db_now=db_now,
        rows=[
            ("expired", expired_ct, "complete", None, None),
            ("fresh", fresh_ct, "complete", None, None),
        ],
        events=events,
    )

    loop_thread_id = threading.get_ident()
    scan_thread_ids: list[int] = []
    orig_scan = retention_service._scan_and_evict

    def wrapped_scan(*args, **kwargs):
        events.append("scan")
        scan_thread_ids.append(threading.get_ident())
        return orig_scan(*args, **kwargs)

    monkeypatch.setattr(retention_service, "_scan_and_evict", wrapped_scan)

    await retention_service.enforce_pdf_retention(session)

    assert (tmp_path / "fresh.pdf").exists()
    assert not (tmp_path / "expired.pdf").exists()
    # 短事务查完必须先 rollback 释放 DB 连接再进入扫盘
    assert session.rollback_calls == 1
    assert events.index("rollback") < events.index("scan")
    # 扫盘/删除必须在工作线程中执行，不阻塞主循环
    assert scan_thread_ids and scan_thread_ids[0] != loop_thread_id


async def test_sqlite_string_db_now_supported(tmp_path, monkeypatch):
    """兼容 SQLite func.now() 返回字符串格式的场景。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(monkeypatch, max_retention_minutes=30, protect_recent_minutes=15)

    db_now = datetime(2026, 6, 1, 12, 0, 0)
    (tmp_path / "keep.pdf").write_bytes(b"x" * 10)
    (tmp_path / "drop.pdf").write_bytes(b"y" * 10)

    session = _FakeAsyncSession(
        db_now="2026-06-01 12:00:00",
        rows=[
            ("drop", db_now - timedelta(minutes=90), "complete", None, None),
            ("keep", db_now - timedelta(minutes=5), "complete", None, None),
        ],
    )
    await retention_service.enforce_pdf_retention(session)

    assert (tmp_path / "keep.pdf").exists()
    assert not (tmp_path / "drop.pdf").exists()


async def test_in_flight_lease_mineru_and_active_reader_protected(tmp_path, monkeypatch):
    """在途状态、活跃租约、常规窗口 mineru_task_id 与活跃读者在极端阈值下全部完好保留。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(
        monkeypatch,
        max_total_bytes=1,
        max_retention_minutes=1,
        protect_recent_minutes=15,
    )

    db_now = datetime(2026, 6, 1, 12, 0, 0)
    very_old = db_now - timedelta(hours=48)
    two_hours_ago = db_now - timedelta(hours=2)

    rows = []
    protected_ids = []
    for state in ("queued", "parsing", "extracting", "analyzing", "table_name_validating"):
        fid = f"state_{state}"
        (tmp_path / f"{fid}.pdf").write_bytes(b"x" * 20)
        rows.append((fid, very_old, state, None, None))
        protected_ids.append(fid)

    # 活跃租约（未过期）
    (tmp_path / "active_lease.pdf").write_bytes(b"x" * 20)
    rows.append(("active_lease", very_old, "parsing_failed", None, db_now + timedelta(minutes=5)))
    protected_ids.append("active_lease")

    # 常规窗口内的 mineru_task_id（2h 前 < 24h）
    (tmp_path / "resumable_mineru.pdf").write_bytes(b"x" * 20)
    rows.append(("resumable_mineru", two_hours_ago, "parsing_failed", "task-abc-123", None))
    protected_ids.append("resumable_mineru")

    # 活跃读者登记
    (tmp_path / "active_reader.pdf").write_bytes(b"x" * 20)
    rows.append(("active_reader", very_old, "complete", None, None))
    protected_ids.append("active_reader")

    # 对照组：无任何保护的旧文件必须被淘汰
    (tmp_path / "evict_me.pdf").write_bytes(b"x" * 20)
    rows.append(("evict_me", very_old, "complete", None, None))

    session = _FakeAsyncSession(db_now=db_now, rows=rows)
    with retention_service.active_pdf_scope("active_reader"):
        await retention_service.enforce_pdf_retention(session)

    for fid in protected_ids:
        assert (tmp_path / f"{fid}.pdf").exists(), f"不应误删受保护文件: {fid}"
    assert not (tmp_path / "evict_me.pdf").exists()


async def test_stale_zombie_mineru_task_id_not_exempt_forever(tmp_path, monkeypatch):
    """超过 24h 且非活跃/无有效租约的僵尸 mineru_task_id 允许淘汰。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(
        monkeypatch,
        max_total_bytes=1,
        max_retention_minutes=60,
        protect_recent_minutes=15,
    )

    db_now = datetime(2026, 6, 1, 12, 0, 0)
    stale_48h = db_now - timedelta(hours=48)
    expired_lease = db_now - timedelta(minutes=1)
    two_hours_ago = db_now - timedelta(hours=2)

    (tmp_path / "zombie_no_lease.pdf").write_bytes(b"z" * 30)
    (tmp_path / "zombie_expired_lease.pdf").write_bytes(b"z" * 30)
    (tmp_path / "blank_task_id.pdf").write_bytes(b"z" * 30)
    (tmp_path / "recent_task_id.pdf").write_bytes(b"z" * 30)

    session = _FakeAsyncSession(
        db_now=db_now,
        rows=[
            ("zombie_no_lease", stale_48h, "parsing_failed", "zombie-1", None),
            ("zombie_expired_lease", stale_48h, "parsing_failed", "zombie-2", expired_lease),
            ("blank_task_id", two_hours_ago, "parsing_failed", "   ", None),
            ("recent_task_id", two_hours_ago, "parsing_failed", "live-task-1", None),
        ],
    )
    await retention_service.enforce_pdf_retention(session)

    assert not (tmp_path / "zombie_no_lease.pdf").exists()
    assert not (tmp_path / "zombie_expired_lease.pdf").exists()
    assert not (tmp_path / "blank_task_id.pdf").exists()
    assert (tmp_path / "recent_task_id.pdf").exists()


async def test_recheck_active_reader_right_before_unlink(tmp_path, monkeypatch):
    """快照后、实际 unlink 前才进入活跃读取的文件必须被复核保护。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(monkeypatch, max_retention_minutes=30, protect_recent_minutes=15)

    db_now = datetime(2026, 6, 1, 12, 0, 0)
    (tmp_path / "late_reader.pdf").write_bytes(b"r" * 40)

    orig_scan = retention_service._scan_and_evict

    def register_then_scan(*args, **kwargs):
        with retention_service.active_pdf_scope("late_reader"):
            return orig_scan(*args, **kwargs)

    monkeypatch.setattr(retention_service, "_scan_and_evict", register_then_scan)

    session = _FakeAsyncSession(
        db_now=db_now,
        rows=[("late_reader", db_now - timedelta(hours=2), "complete", None, None)],
    )
    await retention_service.enforce_pdf_retention(session)

    assert (tmp_path / "late_reader.pdf").exists()


async def test_concurrent_reentry_coalesced_and_no_double_eviction(tmp_path, monkeypatch):
    """5 路并发调用合并防重入，且首个文件返回 missing 时仍扣减 total 不双倍淘汰较新文件。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(monkeypatch, max_total_bytes=150, protect_recent_minutes=15)

    db_now = datetime(2026, 6, 1, 12, 0, 0)
    # 两个文件总大小 200 > 150：最旧 a 已先被另一协程删除（返回 missing），b 必须完好保留
    (tmp_path / "a_oldest.pdf").write_bytes(b"a" * 100)
    (tmp_path / "b_newer.pdf").write_bytes(b"b" * 100)

    # 额外验证同秒上传按 file_id ASC 稳定排序
    same_ct = db_now - timedelta(hours=2)
    rows = [
        ("a_oldest", same_ct, "complete", None, None),
        ("b_newer", same_ct, "complete", None, None),
    ]

    unlinked_calls: list[str] = []

    def fake_unlink(path: Path):
        unlinked_calls.append(path.name)
        if path.name == "a_oldest.pdf":
            return "missing"
        path.unlink()
        return "deleted"

    pass_count = 0
    active_passes = 0
    max_concurrent_passes = 0
    orig_pass = retention_service._run_retention_pass

    async def tracked_pass(sess):
        nonlocal pass_count, active_passes, max_concurrent_passes
        pass_count += 1
        active_passes += 1
        max_concurrent_passes = max(max_concurrent_passes, active_passes)
        try:
            await asyncio.sleep(0.03)
            await orig_pass(sess)
        finally:
            active_passes -= 1

    monkeypatch.setattr(retention_service, "_try_unlink", fake_unlink)
    monkeypatch.setattr(retention_service, "_run_retention_pass", tracked_pass)

    session = _FakeAsyncSession(db_now=db_now, rows=rows)
    await asyncio.gather(*(retention_service.enforce_pdf_retention(session) for _ in range(5)))

    assert max_concurrent_passes == 1
    assert pass_count == 2  # 首次执行 + 合并后的 1 次补跑
    # missing 也必须扣减 total（200 - 100 = 100 <= 150），绝不继续误删 b_newer.pdf
    assert (tmp_path / "b_newer.pdf").exists()
    assert "b_newer.pdf" not in unlinked_calls


async def test_unlink_error_does_not_subtract_total(tmp_path, monkeypatch):
    """OS 删除报错 error 时文件仍在磁盘，不应虚减 total。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(monkeypatch, max_total_bytes=150, protect_recent_minutes=15)

    db_now = datetime(2026, 6, 1, 12, 0, 0)
    (tmp_path / "a_err.pdf").write_bytes(b"a" * 100)
    (tmp_path / "b_ok.pdf").write_bytes(b"b" * 100)

    def fake_unlink(path: Path):
        if path.name == "a_err.pdf":
            return "error"
        path.unlink()
        return "deleted"

    monkeypatch.setattr(retention_service, "_try_unlink", fake_unlink)
    session = _FakeAsyncSession(
        db_now=db_now,
        rows=[
            ("a_err", db_now - timedelta(hours=3), "complete", None, None),
            ("b_ok", db_now - timedelta(hours=2), "complete", None, None),
        ],
    )
    await retention_service.enforce_pdf_retention(session)

    assert (tmp_path / "a_err.pdf").exists()
    assert not (tmp_path / "b_ok.pdf").exists()


async def test_orphan_pdf_and_part_cleanup_with_active_registration(tmp_path, monkeypatch):
    """超过保护窗且无活跃登记的孤儿 .pdf / .part（含 .tmp/ 下）被清理，近期与活跃登记保留。"""
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    _patch_storage_cfg(monkeypatch, max_retention_minutes=60, protect_recent_minutes=15)

    now_ts = time.time()
    two_hours_ago_ts = now_ts - 2 * 3600
    one_minute_ago_ts = now_ts - 60

    tmp_dir = tmp_path / ".tmp"
    tmp_dir.mkdir()

    stale_orphan_pdf = tmp_path / "orphan_stale.pdf"
    fresh_orphan_pdf = tmp_path / "orphan_fresh.pdf"
    stale_part = tmp_path / "upload_stale.part"
    fresh_part = tmp_path / "upload_fresh.part"
    active_part = tmp_path / "upload_active.part"

    tmp_stale_part = tmp_dir / "stage_stale.part"
    tmp_stale_pdf = tmp_dir / "stage_stale.pdf"
    tmp_fresh_part = tmp_dir / "stage_fresh.part"
    tmp_active_by_name = tmp_dir / "stage_active.part"

    for p in (
        stale_orphan_pdf,
        fresh_orphan_pdf,
        stale_part,
        fresh_part,
        active_part,
        tmp_stale_part,
        tmp_stale_pdf,
        tmp_fresh_part,
        tmp_active_by_name,
    ):
        p.write_bytes(b"data")

    for p in (stale_orphan_pdf, stale_part, active_part, tmp_stale_part, tmp_stale_pdf, tmp_active_by_name):
        _set_mtime(p, two_hours_ago_ts)
    for p in (fresh_orphan_pdf, fresh_part, tmp_fresh_part):
        _set_mtime(p, one_minute_ago_ts)

    # 验证引用计数：登记 2 次、解除 1 次后仍受保护
    retention_service.register_active_upload_part(active_part)
    retention_service.register_active_upload_part(active_part)
    retention_service.unregister_active_upload_part(active_part)
    retention_service.register_active_upload_part("stage_active.part")
    try:
        session = _FakeAsyncSession(db_now=datetime(2026, 6, 1, 12, 0, 0), rows=[])
        await retention_service.enforce_pdf_retention(session)

        assert not stale_orphan_pdf.exists()
        assert not stale_part.exists()
        assert not tmp_stale_part.exists()
        assert not tmp_stale_pdf.exists()

        assert fresh_orphan_pdf.exists()
        assert fresh_part.exists()
        assert tmp_fresh_part.exists()
        assert active_part.exists()
        assert tmp_active_by_name.exists()
    finally:
        retention_service.unregister_active_upload_part(active_part)
        retention_service.unregister_active_upload_part("stage_active.part")

    # 全部解除登记后再跑一次，原先受保护的超时 .part 应被清理
    session2 = _FakeAsyncSession(db_now=datetime(2026, 6, 1, 12, 0, 0), rows=[])
    await retention_service.enforce_pdf_retention(session2)
    assert not active_part.exists()
    assert not tmp_active_by_name.exists()
