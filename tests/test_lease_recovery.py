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


# ── 批量并发上传租约、MinerU 续接排队与移交回归测试 ──────────────


@pytest.mark.asyncio
async def test_batch_concurrent_uploads_exceeding_global_pipeline_never_falsely_reaped(
    monkeypatch, tmp_path
):
    """批量上传数量超过 global_pipeline 且排队/解析耗时超过 TTL 时，不得被误判租约过期。"""
    import importlib
    import io
    from fastapi import BackgroundTasks
    from starlette.datastructures import UploadFile
    import model.database as db_mod
    from model.tables import DocType
    from service import invocation_log_service, stage_status
    from utils import vl_client
    from utils.concurrency import clear_limiters

    file_router = importlib.import_module("blue_print.file_router")

    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        cfg = deepcopy(get_config())
        cfg.concurrency.global_pipeline = 2
        cfg.server.lease_ttl_seconds = 2

        monkeypatch.setattr(db_mod, "get_session_factory", lambda: factory)
        monkeypatch.setattr(file_router, "get_session_factory", lambda: factory)
        monkeypatch.setattr(stage_status, "get_session_factory", lambda: factory)
        monkeypatch.setattr(
            invocation_log_service, "get_session_factory", lambda: factory
        )
        monkeypatch.setattr(pipeline_gate, "get_config", lambda: cfg)
        monkeypatch.setattr(file_router, "get_config", lambda: cfg)
        monkeypatch.setattr(lease_service, "get_config", lambda: cfg)
        monkeypatch.setattr(lease_service, "resolve_lease_ttl", lambda ttl_seconds=None: 2)
        monkeypatch.setattr(file_router, "resolve_lease_ttl", lambda ttl_seconds=None: 2)
        monkeypatch.setattr(
            lease_service,
            "_resolve_heartbeat_interval",
            lambda interval_seconds=None: 0.2,
        )
        monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
        monkeypatch.setattr(file_router, "trigger_retention_check", lambda: None)

        async def _empty_params(_type_id, _db):
            return []

        async def _fake_snapshot(_session, _type_id, field_versions=None, rule_versions=None):
            return {"fields": [], "rules": []}

        monkeypatch.setattr("service.type_param_store.load_type_param_defs", _empty_params)
        monkeypatch.setattr(file_router, "resolve_file_config_snapshot", _fake_snapshot)

        async def _slow_run_pipeline(
            file_id, file_name, pdf_path, session, *, run_version=None, **kwargs
        ):
            assert run_version == 1
            row = await session.get(File, file_id)
            row.progress = "parsing"
            row.error = None
            await session.commit()
            # 超过 2 秒租约 TTL，验证执行期持续续租
            await asyncio.sleep(2.3)

            row = await session.get(File, file_id)
            row.progress = "tableing"
            row.error = None
            await session.commit()
            await asyncio.sleep(0.15)

            row = await session.get(File, file_id)
            row.progress = "complete"
            row.error = None
            row.lease_owner = None
            row.lease_expires_at = None
            row.retry_from_stage = None
            row.last_stable_progress = "complete"
            await session.commit()

        monkeypatch.setattr(file_router, "run_pipeline", _slow_run_pipeline)

        async with factory() as s:
            s.add(DocType(type_id="default", type_name="默认类型", enabled=1))
            await s.commit()

        clear_limiters()
        file_ids: list[str] = []
        bg_tasks: list[asyncio.Task] = []
        observed_failures: list[tuple[str, str, str | None]] = []
        reap_totals = {"ing_recovered": 0, "queued_retry_recovered": 0}
        stop_reaper = asyncio.Event()

        async def _reaper():
            while not stop_reaper.is_set():
                async with factory() as s:
                    stats = await lease_service.reap_expired_leases(s)
                    reap_totals["ing_recovered"] += stats["ing_recovered"]
                    reap_totals["queued_retry_recovered"] += stats["queued_retry_recovered"]
                    rows = (
                        await s.execute(
                            select(File.file_id, File.progress, File.error).where(
                                File.file_id.in_(file_ids)
                            )
                        )
                    ).all()
                    for fid, prog, err in rows:
                        if (isinstance(prog, str) and prog.endswith("_failed")) or (
                            err and "租约过期或服务重启恢复" in err
                        ):
                            observed_failures.append((fid, prog, err))
                await asyncio.sleep(0.25)

        try:
            for idx in range(4):
                bg = BackgroundTasks()
                upload = UploadFile(
                    file=io.BytesIO(f"%PDF-1.4-{idx}".encode()),
                    filename=f"batch_{idx}.pdf",
                )
                resp = await file_router.parse_file(
                    background_tasks=bg,
                    file=upload,
                    mode="async",
                    type_id="default",
                    parser=None,
                    callback_url=None,
                    model_config_json=None,
                    params=None,
                    field_versions_json=None,
                    rule_versions_json=None,
                    request=None,
                )
                fid = resp.data["file_id"]
                file_ids.append(fid)
                assert len(bg.tasks) == 1
                bg_tasks.append(asyncio.create_task(bg.tasks[0]()))

            reaper_task = asyncio.create_task(_reaper())
            await asyncio.wait_for(asyncio.gather(*bg_tasks), timeout=20.0)
            stop_reaper.set()
            await asyncio.wait_for(reaper_task, timeout=2.0)

            assert observed_failures == [], f"不应出现短暂租约过期失败: {observed_failures}"
            assert reap_totals == {"ing_recovered": 0, "queued_retry_recovered": 0}

            async with factory() as s:
                rows = (
                    await s.execute(select(File).where(File.file_id.in_(file_ids)))
                ).scalars().all()
                assert len(rows) == 4
                for row in rows:
                    assert row.progress == "complete"
                    assert row.error is None
                    assert row.lease_owner is None
                    assert row.lease_expires_at is None
        finally:
            stop_reaper.set()
            for t in bg_tasks:
                if not t.done():
                    t.cancel()
            clear_limiters()


@pytest.mark.asyncio
async def test_mineru_poller_fetching_queue_wait_keeps_lease_alive_and_preserves_parsing_state(
    monkeypatch,
):
    """MinerU 远端完成切 fetching 后等待 pipeline_slot 超 TTL 时，持续续租且不回退 queued。"""
    import model.database as db_mod
    from service import mineru_poller
    from utils.concurrency import clear_limiters, get_limiter

    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        cfg = deepcopy(get_config())
        cfg.concurrency.global_pipeline = 1
        cfg.server.lease_ttl_seconds = 2

        monkeypatch.setattr(db_mod, "get_session_factory", lambda: factory)
        monkeypatch.setattr(mineru_poller, "get_config", lambda: cfg)
        monkeypatch.setattr(pipeline_gate, "get_config", lambda: cfg)
        monkeypatch.setattr(lease_service, "get_config", lambda: cfg)
        monkeypatch.setattr(lease_service, "resolve_lease_ttl", lambda ttl_seconds=None: 2)
        monkeypatch.setattr(
            lease_service,
            "_resolve_heartbeat_interval",
            lambda interval_seconds=None: 0.2,
        )

        file_id = "poll_wait_lease_1"
        claim_owner = "poller-test:fetch:001"
        async with factory() as s:
            s.add(
                File(
                    file_id=file_id,
                    type_id="default",
                    file_name="wait.pdf",
                    file_size=128,
                    progress="parsing",
                    parsing_substage="fetching",
                    run_version=1,
                    lease_owner=claim_owner,
                    lease_expires_at=lease_service.build_lease_expiry_expr(s, 2),
                )
            )
            await s.commit()

        async def _fake_fetch(*args, **kwargs):
            return {"md_content": "# ok", "middle_json": "{}", "middle_json_obj": None}

        async def _fake_resume(fid, content, middle_json_str, page_mapping, session, **kwargs):
            row = await session.get(File, fid)
            row.progress = "complete"
            row.parsing_substage = None
            row.error = None
            row.lease_owner = None
            row.lease_expires_at = None
            await session.commit()

        monkeypatch.setattr(mineru_poller, "fetch_async_result_once", _fake_fetch)
        monkeypatch.setattr(mineru_poller, "resume_pipeline_from_tableing", _fake_resume)
        monkeypatch.setattr(
            mineru_poller, "_build_page_mapping_with_metrics", lambda *a, **kw: []
        )

        clear_limiters()
        limiter = get_limiter("global_pipeline", 1)
        hold_token = await limiter.acquire({"file_id": "blocker"})
        resume_task: asyncio.Task | None = None
        try:
            resume_task = asyncio.create_task(
                mineru_poller._resume_after_remote_completion(
                    file_id=file_id,
                    file_name="wait.pdf",
                    type_id="default",
                    task_id="task-wait-1",
                    run_version=1,
                    frozen_config_snapshot=None,
                    claim_owner=claim_owner,
                    session_factory=factory,
                )
            )

            # 占满槽位超过 2 秒 TTL，期间持续运行租约回收器
            for _ in range(10):
                await asyncio.sleep(0.26)
                async with factory() as s:
                    stats = await lease_service.reap_expired_leases(s)
                    assert stats["ing_recovered"] == 0
                    assert stats["queued_retry_recovered"] == 0
                    row = await s.get(File, file_id)
                    assert row.progress == "parsing", f"不应回退或失败，实际 {row.progress}"
                    assert row.parsing_substage is None
                    assert row.retry_from_stage == "tableing"
                    assert row.error is None
                    fc = await s.get(FileContent, file_id)
                    assert fc is not None and fc.file_content == "# ok"

            limiter.release(hold_token)
            hold_token = None
            await asyncio.wait_for(resume_task, timeout=5.0)

            async with factory() as s:
                row = await s.get(File, file_id)
                assert row.progress == "complete"
                assert row.parsing_substage is None
                assert row.lease_owner is None
                assert row.lease_expires_at is None
        finally:
            if hold_token is not None:
                limiter.release(hold_token)
            if resume_task is not None and not resume_task.done():
                resume_task.cancel()
            clear_limiters()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_owner", "new_substage", "new_run_version", "should_cancel"),
    [
        ("mineru-poller", "remote_polling", 1, False),
        ("mineru-poller:inst-A", "remote_polling", 1, False),
        ("inst-b:fetch:12345678", "fetching", 1, False),
        ("mineru-poller", "remote_polling", 2, True),
        (None, None, 1, True),
    ],
)
async def test_heartbeat_loop_exits_quietly_on_mineru_poller_handoff(
    monkeypatch, new_owner, new_substage, new_run_version, should_cancel
):
    """租约移交给 mineru-poller/fetching 且 run_version 一致时安静退出；否则仍取消旧任务。"""
    import model.database as db_mod

    async with _isolated_mysql_session_factory(monkeypatch) as factory:
        monkeypatch.setattr(db_mod, "get_session_factory", lambda: factory)
        file_id = "hb_handoff_file"

        async with factory() as s:
            await _seed_complete_file(s, file_id)
            assert await lease_service.claim_file_lease(
                s, file_id, owner="inst-A", ttl_seconds=60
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
                run_version=1,
            )
        )

        try:
            async with factory() as s:
                row = await s.get(File, file_id)
                row.lease_owner = new_owner
                row.parsing_substage = new_substage
                row.run_version = new_run_version
                await s.commit()

            await asyncio.wait_for(hb_task, timeout=2.0)
            if should_cancel:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(target_task, timeout=2.0)
                assert cancelled.is_set()
            else:
                await asyncio.sleep(0.05)
                assert not target_task.done()
                assert not cancelled.is_set()
        finally:
            if not target_task.done():
                target_task.cancel()
                await asyncio.gather(target_task, return_exceptions=True)
