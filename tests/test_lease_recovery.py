"""Bug 13 阶段 1：轻量租约、过期精准回收、E01 回归与心跳丢失自停测试。"""

from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model.database import build_mysql_url
from model.tables import (
    AnalysisResult,
    Base,
    ExtractionResult,
    File,
    FileChunk,
    FileContent,
    FileTable,
)
from service import init_service, lease_service, pipeline_gate
from utils.config import ServerConfig, get_config


@asynccontextmanager
async def _isolated_mysql_session_factory(monkeypatch):
    """创建独立临时 MySQL 库（自动建表与销毁），绝不污染开发库。"""
    temp_db = f"xijuan_test_lease_{secrets.token_hex(4)}"
    cfg = deepcopy(get_config())
    cfg.mysql.database = temp_db
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)

    server_engine = create_async_engine(
        build_mysql_url(include_database=False),
        echo=False,
        connect_args={"connect_timeout": 5},
    )
    temp_engine = None
    try:
        async with server_engine.begin() as conn:
            await conn.execute(
                text(
                    f"CREATE DATABASE `{temp_db}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            )

        temp_engine = create_async_engine(
            build_mysql_url(database=temp_db),
            pool_size=6,
            max_overflow=4,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False
        )
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        yield temp_factory
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


async def _seed_complete_file(session: AsyncSession, file_id: str) -> None:
    """在 6 张业务表各插入 1 行，模拟已完成的完整文件。"""
    session.add(
        File(
            file_id=file_id,
            type_id="default",
            file_name=f"{file_id}.pdf",
            file_size=1024,
            progress="complete",
        )
    )
    session.add(
        FileContent(
            file_id=file_id,
            file_content="# 完整正文内容",
            middle_json="{}",
            page_mapping=[],
        )
    )
    session.add(
        FileTable(
            file_id=file_id,
            table_index=0,
            total_table=1,
            table_name="测试表",
            table_content="<table><tr><td>1</td></tr></table>",
        )
    )
    session.add(
        FileChunk(
            file_id=file_id,
            chunk_id=f"{file_id}_c0",
            chunk_index=0,
            total_chunks=1,
            chunk_content="测试分块内容",
        )
    )
    session.add(
        ExtractionResult(
            file_id=file_id,
            field_id="f_test",
            extracted_value="抽取结果",
            reason="测试",
        )
    )
    session.add(
        AnalysisResult(
            file_id=file_id,
            rule_id="r_test",
            result_value="分析结果",
            reason="测试",
        )
    )
    await session.commit()


async def _count_six_tables(session: AsyncSession, file_id: str) -> dict[str, int]:
    """统计单个文件在 6 张核心表中的行数。"""
    counts: dict[str, int] = {}
    for name, model in (
        ("files", File),
        ("file_content", FileContent),
        ("file_table", FileTable),
        ("file_chunk", FileChunk),
        ("extraction_result", ExtractionResult),
        ("analysis_result", AnalysisResult),
    ):
        result = await session.execute(
            select(func.count()).select_from(model).where(model.file_id == file_id)
        )
        counts[name] = int(result.scalar() or 0)
    return counts


class _SpyMilvus:
    def __init__(self) -> None:
        self.deleted_ids: list[str] = []

    def delete_by_file_id(self, file_id: str) -> None:
        self.deleted_ids.append(file_id)


# ── 配置与 Schema 契约测试 ────────────────────────────────────


def test_schema_version_and_phase1_columns_only():
    assert init_service.CURRENT_SCHEMA_VERSION >= 4

    expected_cols = {
        "retry_from_stage",
        "last_stable_progress",
        "lease_owner",
        "lease_expires_at",
        "run_version",
        "parsing_substage",
    }
    orm_cols = set(File.__table__.columns.keys())
    assert expected_cols.issubset(orm_cols)

    migrated_file_cols = {
        col for table, col, _ in init_service._COLUMN_MIGRATIONS if table == "files"
    }
    assert expected_cols.issubset(migrated_file_cols)

    # 严格遵守阶段 1 范围：不建 job_run 表、不加 active_run_id/visible_run_id
    assert "job_run" not in Base.metadata.tables
    assert "active_run_id" not in orm_cols
    assert "visible_run_id" not in orm_cols


def test_server_config_lease_defaults_and_bounds():
    cfg = ServerConfig()
    assert cfg.lease_ttl_seconds == 90
    assert cfg.lease_heartbeat_seconds == 20
    assert cfg.lease_reaper_interval_seconds == 30

    with pytest.raises(ValidationError):
        ServerConfig(lease_ttl_seconds=29)
    with pytest.raises(ValidationError):
        ServerConfig(lease_heartbeat_seconds=4)
    with pytest.raises(ValidationError):
        ServerConfig(lease_reaper_interval_seconds=9)


# ── E01 回归、遗留 queued 保留与多实例租约隔离（真实 MySQL） ──


@pytest.mark.asyncio
async def test_e01_regression_analyzing_retry_queued_preserves_all_data(monkeypatch):
    """E01：complete 文件排队 analyzing 重试后重启，精准标为 analyzing_failed 且 6 表数据与向量全完好。"""
    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        file_id = "e01_analyzing_retry"
        spy_milvus = _SpyMilvus()

        async with factory() as session:
            await _seed_complete_file(session, file_id)
            await session.execute(
                text(
                    "UPDATE files SET progress='queued', retry_from_stage='analyzing', "
                    "last_stable_progress='complete' WHERE file_id=:fid"
                ),
                {"fid": file_id},
            )
            await session.commit()

        async with factory() as session:
            await init_service.recover_abnormal_status(session)
            await init_service.cleanup_garbage_data(session, milvus_client=spy_milvus)

        async with factory() as session:
            row = await session.get(File, file_id)
            assert row is not None
            assert row.progress == "analyzing_failed", f"绝不能退回 parsing_failed，实际 {row.progress}"
            assert row.lease_owner is None
            assert row.lease_expires_at is None
            assert row.last_stable_progress == "complete"
            counts = await _count_six_tables(session, file_id)
            assert counts == {k: 1 for k in counts}
            assert spy_milvus.deleted_ids == []


@pytest.mark.asyncio
async def test_legacy_queued_without_retry_stage_is_preserved(monkeypatch):
    """无 retry_from_stage 的老 queued 遗留行运行恢复后保留原数据与状态且不删向量。"""
    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        fid_no_stable = "legacy_queued_no_stable"
        fid_with_stable = "legacy_queued_with_stable"
        spy_milvus = _SpyMilvus()
        warnings: list[str] = []
        monkeypatch.setattr(
            lease_service.logger,
            "warning",
            lambda msg, *a, **kw: warnings.append(str(msg)),
        )

        async with factory() as session:
            await _seed_complete_file(session, fid_no_stable)
            await _seed_complete_file(session, fid_with_stable)
            await session.execute(
                text(
                    "UPDATE files SET progress='queued', retry_from_stage=NULL, "
                    "last_stable_progress=NULL, lease_owner='dead-inst', lease_expires_at=NULL "
                    "WHERE file_id=:fid"
                ),
                {"fid": fid_no_stable},
            )
            await session.execute(
                text(
                    "UPDATE files SET progress='queued', retry_from_stage=NULL, "
                    "last_stable_progress='complete', lease_owner='dead-inst', lease_expires_at=NULL "
                    "WHERE file_id=:fid"
                ),
                {"fid": fid_with_stable},
            )
            await session.commit()

        async with factory() as session:
            await init_service.recover_abnormal_status(session)
            await init_service.cleanup_garbage_data(session, milvus_client=spy_milvus)

        async with factory() as session:
            row1 = await session.get(File, fid_no_stable)
            assert row1 is not None
            assert row1.progress == "queued"
            assert row1.lease_owner is None
            assert row1.lease_expires_at is None
            assert await _count_six_tables(session, fid_no_stable) == {
                "files": 1,
                "file_content": 1,
                "file_table": 1,
                "file_chunk": 1,
                "extraction_result": 1,
                "analysis_result": 1,
            }

            row2 = await session.get(File, fid_with_stable)
            assert row2 is not None
            assert row2.progress == "complete"
            assert row2.lease_owner is None
            assert row2.lease_expires_at is None
            assert await _count_six_tables(session, fid_with_stable) == {
                "files": 1,
                "file_content": 1,
                "file_table": 1,
                "file_chunk": 1,
                "extraction_result": 1,
                "analysis_result": 1,
            }

            assert spy_milvus.deleted_ids == []
            assert any("遗留 queued" in msg for msg in warnings)


@pytest.mark.asyncio
async def test_multi_instance_lease_isolation_and_expiry_reap(monkeypatch):
    """实例 A 持有效租约时实例 B 绝不误杀；过期后精准回收且不删上游数据。"""
    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        fid_ing = "inst_a_active_ing"
        fid_queued = "inst_a_active_queued"
        spy_milvus = _SpyMilvus()

        async with factory() as session:
            await _seed_complete_file(session, fid_ing)
            await _seed_complete_file(session, fid_queued)
            await session.execute(
                text(
                    "UPDATE files SET progress='analyzing', lease_owner='inst-A', "
                    "lease_expires_at=DATE_ADD(NOW(), INTERVAL 60 SECOND) "
                    "WHERE file_id=:fid"
                ),
                {"fid": fid_ing},
            )
            await session.execute(
                text(
                    "UPDATE files SET progress='queued', retry_from_stage='extracting', "
                    "last_stable_progress='complete', lease_owner='inst-A', "
                    "lease_expires_at=DATE_ADD(NOW(), INTERVAL 60 SECOND) "
                    "WHERE file_id=:fid"
                ),
                {"fid": fid_queued},
            )
            await session.commit()

        # 实例 B 启动执行恢复与清理：活跃租约必须毫发无损
        async with factory() as session:
            await init_service.recover_abnormal_status(session)
            await init_service.cleanup_garbage_data(session, milvus_client=spy_milvus)

        async with factory() as session:
            row_ing = await session.get(File, fid_ing)
            row_q = await session.get(File, fid_queued)
            assert row_ing.progress == "analyzing"
            assert row_ing.lease_owner == "inst-A"
            assert row_ing.lease_expires_at is not None
            assert row_q.progress == "queued"
            assert row_q.lease_owner == "inst-A"
            assert row_q.lease_expires_at is not None
            assert spy_milvus.deleted_ids == []

        # 将租约设为已过期（NOW() - 10s），实例 B 再次回收
        async with factory() as session:
            await session.execute(
                text(
                    "UPDATE files SET lease_expires_at=DATE_SUB(NOW(), INTERVAL 10 SECOND) "
                    "WHERE file_id IN (:f1, :f2)"
                ),
                {"f1": fid_ing, "f2": fid_queued},
            )
            await session.commit()

        async with factory() as session:
            await init_service.recover_abnormal_status(session)
            await init_service.cleanup_garbage_data(session, milvus_client=spy_milvus)

        async with factory() as session:
            row_ing = await session.get(File, fid_ing)
            row_q = await session.get(File, fid_queued)
            assert row_ing.progress == "analyzing_failed"
            assert row_ing.lease_owner is None
            assert row_ing.lease_expires_at is None
            assert row_q.progress == "extracting_failed"
            assert row_q.lease_owner is None
            assert row_q.lease_expires_at is None
            assert await _count_six_tables(session, fid_ing) == {
                "files": 1,
                "file_content": 1,
                "file_table": 1,
                "file_chunk": 1,
                "extraction_result": 1,
                "analysis_result": 1,
            }
            assert await _count_six_tables(session, fid_queued) == {
                "files": 1,
                "file_content": 1,
                "file_table": 1,
                "file_chunk": 1,
                "extraction_result": 1,
                "analysis_result": 1,
            }
            assert spy_milvus.deleted_ids == []


@pytest.mark.asyncio
async def test_claim_renew_release_and_mark_file_queued_mysql(monkeypatch):
    """验证 MySQL 原子 claim/renew/release 以及 mark_file_queued 保留稳定状态与写租约。"""
    import model.database as db_mod

    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        monkeypatch.setattr(db_mod, "get_session_factory", lambda: factory)
        file_id = "lease_ops_file"

        async with factory() as session:
            await _seed_complete_file(session, file_id)

        # mark_file_queued 在 complete 文件上自动记录 last_stable_progress='complete' 并可申请租约
        await pipeline_gate.mark_file_queued(
            file_id,
            retry_from_stage="analyzing",
            claim_lease=True,
            owner="inst-1",
            ttl_seconds=60,
        )

        async with factory() as session:
            row = await session.get(File, file_id)
            assert row.progress == "queued"
            assert row.retry_from_stage == "analyzing"
            assert row.last_stable_progress == "complete"
            assert row.lease_owner == "inst-1"
            assert row.lease_expires_at is not None

        # inst-2 无法抢占 inst-1 的有效租约
        async with factory() as session:
            assert await lease_service.claim_file_lease(
                session, file_id, owner="inst-2", ttl_seconds=60
            ) is False

        # inst-1 可以续租，inst-2 续租返回 False
        async with factory() as session:
            assert await lease_service.renew_file_lease(
                session, file_id, owner="inst-1", ttl_seconds=120
            ) is True
            assert await lease_service.renew_file_lease(
                session, file_id, owner="inst-2", ttl_seconds=120
            ) is False

        # inst-1 释放后 inst-2 可认领
        async with factory() as session:
            assert await lease_service.release_file_lease(
                session, file_id, owner="inst-1"
            ) is True
            assert await lease_service.claim_file_lease(
                session, file_id, owner="inst-2", ttl_seconds=60
            ) is True


# ── 心跳丢失自停与后台巡检容错测试 ────────────────────────────


@pytest.mark.asyncio
async def test_heartbeat_loop_cancels_target_when_lease_lost(monkeypatch):
    """模拟 DB 中 lease_owner 被其他实例替换，heartbeat_loop 下一次心跳必须取消旧任务。"""
    import model.database as db_mod

    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        monkeypatch.setattr(db_mod, "get_session_factory", lambda: factory)
        file_id = "hb_lost_file"

        async with factory() as session:
            await _seed_complete_file(session, file_id)
            assert await lease_service.claim_file_lease(
                session, file_id, owner="inst-A", ttl_seconds=60
            ) is True

        cancelled = asyncio.Event()

        async def _worker():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        target_task = asyncio.create_task(_worker())
        hb_task = asyncio.create_task(
            lease_service.heartbeat_loop(
                file_id,
                target_task,
                owner="inst-A",
                interval_seconds=0.05,
                ttl_seconds=60,
            )
        )

        # 模拟 DB 中 lease_owner 被替换成 inst-B
        async with factory() as session:
            await session.execute(
                text("UPDATE files SET lease_owner='inst-B' WHERE file_id=:fid"),
                {"fid": file_id},
            )
            await session.commit()

        await asyncio.wait_for(hb_task, timeout=2.0)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(target_task, timeout=2.0)
        assert cancelled.is_set()


@pytest.mark.asyncio
async def test_heartbeat_loop_unit_mock_calls_cancel(monkeypatch):
    """纯单测桩验证 renew_file_lease 返回 False 时立即调用 target_task.cancel()。"""
    import model.database as db_mod

    class _DummySessionCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(db_mod, "get_session_factory", lambda: _DummySessionCtx)

    async def _fake_renew(_session, _file_id, *, owner, ttl_seconds):
        assert owner == "inst-old"
        return False

    monkeypatch.setattr(lease_service, "renew_file_lease", _fake_renew)

    fake_task = MagicMock()
    fake_task.done.return_value = False

    await asyncio.wait_for(
        lease_service.heartbeat_loop(
            "fid",
            fake_task,
            owner="inst-old",
            interval_seconds=0.05,
            ttl_seconds=60,
        ),
        timeout=1.0,
    )
    fake_task.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_lease_reaper_loop_survives_exception(monkeypatch):
    """后台巡检单轮抛异常仅记日志不退出，收到取消时优雅退出。"""
    import model.database as db_mod

    class _DummySessionCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(db_mod, "get_session_factory", lambda: _DummySessionCtx)

    real_sleep = asyncio.sleep
    sleep_calls = 0

    async def _fast_sleep(_seconds):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 3:
            raise asyncio.CancelledError()
        await real_sleep(0)

    attempts = 0

    async def _flaky_reap(_session):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient db error")
        return {"total": 0}

    monkeypatch.setattr(lease_service.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(lease_service, "reap_expired_leases", _flaky_reap)

    with pytest.raises(asyncio.CancelledError):
        await lease_service.lease_reaper_loop()
    assert attempts == 2
