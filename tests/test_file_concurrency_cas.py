"""Bug 14 回归测试：同文件并发互斥 CAS、先验后删保护、StaleRunError 栅栏与删除防孤儿。"""

from __future__ import annotations

import asyncio
import importlib
import secrets
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model import database
from model.database import build_mysql_url
from model.tables import (
    AnalysisResult,
    AnalysisRule,
    Base,
    DocType,
    ExtractionField,
    ExtractionResult,
    File as FileModel,
    FileChunk,
    FileContent,
    FileTable,
)
from service import (
    analysis_service,
    chunk_service,
    cleanup_service,
    extraction_service,
    init_service,
    lease_service,
    parse_service,
    pipeline_service,
    table_service,
)
from service.stage_status import StaleRunError, assert_run_active, mark_file_failed
from utils import vl_client
from utils.config import get_config

file_router = importlib.import_module("blue_print.file_router")

_SIX_TABLES = (
    AnalysisResult,
    ExtractionResult,
    FileChunk,
    FileTable,
    FileContent,
    FileModel,
)


@pytest.fixture
async def isolated_mysql_db(monkeypatch, tmp_path):
    """在本地 MySQL 创建隔离临时库，结束后彻底清理。"""
    temp_db = f"xijuan_test_b14_{secrets.token_hex(4)}"
    cfg = deepcopy(get_config())
    cfg.mysql.database = temp_db
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)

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
            pool_size=12,
            max_overflow=8,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False
        )
        monkeypatch.setattr(init_service, "get_engine", lambda: temp_engine)
        monkeypatch.setattr(init_service, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(database, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(cleanup_service, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(file_router, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(parse_service, "get_session_factory", lambda: temp_factory)
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield temp_db, temp_engine, temp_factory, tmp_path
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


async def _seed_complete_file(
    session_factory,
    file_id: str,
    *,
    type_id: str = "default",
    progress: str = "complete",
    run_version: int = 1,
    mineru_task_id: str | None = None,
    lease_owner: str | None = None,
    lease_expires_at: datetime | None = None,
) -> None:
    """在 6 张业务表各插入 1 行，模拟完整文件记录。"""
    async with session_factory() as s:
        existing_type = (
            await s.execute(select(DocType.type_id).where(DocType.type_id == type_id))
        ).scalar_one_or_none()
        if not existing_type:
            s.add(DocType(type_id=type_id, type_name="测试类型", enabled=1))
        s.add(
            FileModel(
                file_id=file_id,
                type_id=type_id,
                file_name=f"{file_id}.pdf",
                file_size=1024,
                progress=progress,
                run_version=run_version,
                mineru_task_id=mineru_task_id,
                lease_owner=lease_owner,
                lease_expires_at=lease_expires_at,
                start_parsing_time=datetime.now(),
                end_parsing_time=datetime.now(),
                start_tableing_time=datetime.now(),
                end_tableing_time=datetime.now(),
                start_chunking_time=datetime.now(),
                end_chunking_time=datetime.now(),
                start_embedding_time=datetime.now(),
                end_embedding_time=datetime.now(),
                start_extracting_time=datetime.now(),
                end_extracting_time=datetime.now(),
                start_analyzing_time=datetime.now(),
                end_analyzing_time=datetime.now(),
                config_snapshot={
                    "fields": [{"field_id": "f1", "version": 1, "enabled": 1, "priority": 1}],
                    "rules": [{"rule_id": "r1", "version": 1, "enabled": 1, "priority": 1}],
                },
            )
        )
        s.add(
            FileContent(
                file_id=file_id,
                file_content="# 完整正文内容",
                middle_json="{}",
                page_mapping=[],
            )
        )
        s.add(
            FileTable(
                file_id=file_id,
                table_index=0,
                total_table=1,
                table_name="测试表",
                table_content="<table><tr><td>1</td></tr></table>",
                start_pos=0,
                end_pos=34,
                page_num="1",
            )
        )
        s.add(
            FileChunk(
                file_id=file_id,
                chunk_id=f"{file_id}_c0",
                chunk_index=0,
                total_chunks=1,
                chunk_content="完整分块内容",
                start_pos=0,
                end_pos=6,
                page_num="1",
            )
        )
        s.add(
            ExtractionResult(
                file_id=file_id,
                field_id="f1",
                field_version=1,
                extracted_value="100",
                reason="ok",
                run_version=run_version,
            )
        )
        s.add(
            AnalysisResult(
                file_id=file_id,
                rule_id="r1",
                rule_version=1,
                result_value="pass",
                reason="ok",
                run_version=run_version,
            )
        )
        await s.commit()


async def _table_counts(session_factory, file_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with session_factory() as s:
        for model_cls in _SIX_TABLES:
            cnt = (
                await s.execute(
                    select(func.count())
                    .select_from(model_cls)
                    .where(model_cls.file_id == file_id)
                )
            ).scalar_one()
            counts[model_cls.__tablename__] = int(cnt)
    return counts


@pytest.mark.asyncio
async def test_schema_version_5_and_result_run_version_columns(isolated_mysql_db):
    """Schema 版本递增至 5，且迁移幂等补齐两张结果表的 run_version 列。"""
    _, temp_engine, _, _ = isolated_mysql_db
    assert init_service.CURRENT_SCHEMA_VERSION >= 5
    migration_pairs = {(t, c) for t, c, _ in init_service._COLUMN_MIGRATIONS}
    assert ("extraction_result", "run_version") in migration_pairs
    assert ("analysis_result", "run_version") in migration_pairs

    async with temp_engine.connect() as conn:
        for table_name in ("extraction_result", "analysis_result"):
            cols = (
                await conn.execute(
                    text(
                        "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_DEFAULT "
                        "FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :tbl "
                        "AND COLUMN_NAME = 'run_version'"
                    ),
                    {"tbl": table_name},
                )
            ).fetchall()
            assert len(cols) == 1
            assert cols[0][1].lower() == "bigint"
            assert cols[0][2] == "NO"
            assert str(cols[0][3]) == "0"


@pytest.mark.asyncio
async def test_e02_concurrent_retry_cas_409_and_frozen_snapshot(
    isolated_mysql_db, monkeypatch
):
    """回归 E02：同文件并发两次重试不同规则版本，仅 1 次受理、1 次 409，执行器拿到获胜版本。"""
    _, _, temp_factory, _ = isolated_mysql_db
    file_id = "f_e02_race"
    await _seed_complete_file(session_factory=temp_factory, file_id=file_id, run_version=1)

    @asynccontextmanager
    async def _noop_ctx(*args, **kwargs):
        yield

    async def _noop_log(**kwargs):
        return kwargs["log_id"]

    async def _fake_resolve_field_configs(session, type_id):
        return [{"field_id": "f1", "version": 1, "enabled": 1, "priority": 1}]

    async def _fake_resolve_rule_configs(session, type_id, versions=None):
        ver = int((versions or {}).get("r1", 1))
        await asyncio.sleep(0.03)
        return [{"rule_id": "r1", "version": ver, "enabled": 1, "priority": 1}]

    captured_runs: list[tuple[int | None, int | None]] = []

    async def _fake_run_from_stage(fid, stage, session, **kwargs):
        snap = kwargs.get("frozen_config_snapshot") or {}
        rule_ver = (snap.get("rules") or [{}])[0].get("version")
        captured_runs.append((kwargs.get("run_version"), rule_ver))

    monkeypatch.setattr(file_router, "pipeline_slot", _noop_ctx)
    monkeypatch.setattr(file_router, "track_file_call", _noop_ctx)
    monkeypatch.setattr(file_router, "resolve_field_configs", _fake_resolve_field_configs)
    monkeypatch.setattr(file_router, "resolve_rule_configs", _fake_resolve_rule_configs)
    monkeypatch.setattr(file_router, "run_from_stage", _fake_run_from_stage)
    monkeypatch.setattr(
        "service.invocation_log_service.create_log",
        _noop_log,
    )

    bg1 = BackgroundTasks()
    bg2 = BackgroundTasks()

    async def _call(ver: int, bg: BackgroundTasks):
        return await file_router.retry_file(
            file_id=file_id,
            stage="analyzing",
            background_tasks=bg,
            mode="async",
            parser=None,
            callback_url=None,
            rule_versions_body={"r1": ver},
            field_versions_body=None,
            model_config_body=None,
            request=None,
        )

    results = await asyncio.gather(_call(1, bg1), _call(2, bg2), return_exceptions=True)

    successes = [r for r in results if not isinstance(r, BaseException)]
    conflicts = [
        r for r in results if isinstance(r, HTTPException) and r.status_code == 409
    ]
    assert len(successes) == 1, f"应仅 1 次成功，实际: {results}"
    assert len(conflicts) == 1, f"应有 1 次 409 冲突，实际: {results}"

    winner_idx = 0 if not isinstance(results[0], BaseException) else 1
    winner_ver = 1 if winner_idx == 0 else 2
    winner_resp = results[winner_idx]
    winner_bg = bg1 if winner_idx == 0 else bg2
    assert winner_resp.data["run_version"] == 2
    assert winner_resp.data["config_versions"]["rule_versions"]["r1"] == winner_ver

    # 手工触发获胜者的后台任务，确认执行器拿到的是获胜请求冻结的快照与 run_version
    for task in winner_bg.tasks:
        await task()

    assert captured_runs == [(2, winner_ver)]

    # 后台任务完成后租约已释放
    async with temp_factory() as s:
        row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.lease_owner is None
        assert row.lease_expires_at is None
        assert row.run_version == 2
        assert row.retry_from_stage == "analyzing"
        assert row.last_stable_progress == "complete"


@pytest.mark.asyncio
async def test_ten_way_concurrent_retry_allows_only_one(isolated_mysql_db, monkeypatch):
    """同文件 10 路并发重试最多 1 路成功，其余 9 路全部 409。"""
    _, _, temp_factory, _ = isolated_mysql_db
    file_id = "f_10way"
    await _seed_complete_file(session_factory=temp_factory, file_id=file_id, run_version=1)

    async def _noop_log(**kwargs):
        return kwargs["log_id"]

    async def _fake_resolve_field_configs(session, type_id):
        return []

    async def _fake_resolve_rule_configs(session, type_id, versions=None):
        return [{"rule_id": "r1", "version": 1, "enabled": 1, "priority": 1}]

    monkeypatch.setattr(file_router, "resolve_field_configs", _fake_resolve_field_configs)
    monkeypatch.setattr(file_router, "resolve_rule_configs", _fake_resolve_rule_configs)
    monkeypatch.setattr("service.invocation_log_service.create_log", _noop_log)

    async def _attempt():
        bg = BackgroundTasks()
        return await file_router.retry_file(
            file_id=file_id,
            stage="analyzing",
            background_tasks=bg,
            mode="async",
            parser=None,
            callback_url=None,
            rule_versions_body=None,
            field_versions_body=None,
            model_config_body=None,
            request=None,
        )

    results = await asyncio.gather(*[_attempt() for _ in range(10)], return_exceptions=True)
    ok_count = sum(1 for r in results if not isinstance(r, BaseException))
    conflict_count = sum(
        1 for r in results if isinstance(r, HTTPException) and r.status_code == 409
    )
    assert ok_count == 1
    assert conflict_count == 9


@pytest.mark.asyncio
async def test_precondition_before_delete_keeps_all_six_tables(
    isolated_mysql_db, monkeypatch
):
    """先验后删：complete 文件移除 PDF（无 mineru_task_id）后重试 parsing，返回 400 且 6 表全完好。"""
    _, _, temp_factory, tmp_path = isolated_mysql_db
    file_id = "f_no_pdf"
    await _seed_complete_file(
        session_factory=temp_factory,
        file_id=file_id,
        progress="complete",
        run_version=3,
        mineru_task_id=None,
    )
    assert not (tmp_path / f"{file_id}.pdf").exists()

    # 1) 路由层 retry/parsing 返回 400，且 6 张表和 run_version/progress 均未改变
    with pytest.raises(HTTPException) as exc_info:
        await file_router.retry_file(
            file_id=file_id,
            stage="parsing",
            background_tasks=BackgroundTasks(),
            mode="async",
            parser=None,
            callback_url=None,
            rule_versions_body=None,
            field_versions_body=None,
            model_config_body=None,
            request=None,
        )
    assert exc_info.value.status_code == 400
    assert await _table_counts(temp_factory, file_id) == {
        t.__tablename__: 1 for t in _SIX_TABLES
    }
    async with temp_factory() as s:
        row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "complete"
        assert row.run_version == 3

    # 2) 编排层 run_from_stage 同样先验后删：直接抛 FileNotFoundError 且 6 表行数全完好
    class _FakeMilvus:
        def connect(self):
            pass

        def delete_by_file_id(self, fid):
            raise AssertionError("前置校验失败不得清理 Milvus")

    monkeypatch.setattr(pipeline_service, "MilvusClient", _FakeMilvus)

    async with temp_factory() as s:
        with pytest.raises(FileNotFoundError):
            await pipeline_service.run_from_stage(
                file_id, "parsing", s, run_version=3
            )

    assert await _table_counts(temp_factory, file_id) == {
        t.__tablename__: 1 for t in _SIX_TABLES
    }


@pytest.mark.asyncio
async def test_stale_run_error_fence_blocks_writes_and_preserves_new_state(
    isolated_mysql_db,
):
    """过期执行版本栅栏：手动递增 files.run_version 后，旧执行器写内容/表/块/抽取/分析/失败状态全部被拦。"""
    _, _, temp_factory, _ = isolated_mysql_db
    file_id = "f_stale_fence"
    await _seed_complete_file(
        session_factory=temp_factory,
        file_id=file_id,
        progress="extracting",
        run_version=1,
    )

    # 模拟新任务接管：递增 run_version 到 2
    async with temp_factory() as s:
        row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        row.run_version = 2
        row.progress = "analyzing"
        row.error = None
        await s.commit()

    # 1) assert_run_active 抛 StaleRunError
    async with temp_factory() as s:
        with pytest.raises(StaleRunError):
            await assert_run_active(s, file_id, 1, for_update=True)

    # 2) save_file_content / save_tables / save_chunks 均抛 StaleRunError
    async with temp_factory() as s:
        with pytest.raises(StaleRunError):
            await parse_service.save_file_content(file_id, "stale md", s, run_version=1)
        with pytest.raises(StaleRunError):
            await table_service.save_tables(
                [
                    {
                        "file_id": file_id,
                        "table_index": 9,
                        "total_table": 1,
                        "table_name": "stale",
                        "table_content": "<table></table>",
                    }
                ],
                s,
                run_version=1,
            )
        with pytest.raises(StaleRunError):
            await chunk_service.save_chunks(
                [
                    {
                        "file_id": file_id,
                        "chunk_id": f"{file_id}_stale",
                        "chunk_index": 9,
                        "total_chunks": 1,
                        "chunk_content": "stale chunk",
                    }
                ],
                s,
                run_version=1,
            )

    # 3) 抽取与分析结果落库均抛 StaleRunError，旧结果未被写入/覆盖
    fake_field = SimpleNamespace(
        field_id="f1",
        field_name="字段1",
        version=99,
        is_advanced=0,
    )
    fake_ext_comp = extraction_service.FieldComputation(
        field=fake_field,
        value="STALE",
        reason="stale",
        source_refs={},
        model_pages=[],
        token_usage=None,
        success=True,
        index=1,
    )
    async with temp_factory() as s:
        with pytest.raises(StaleRunError):
            await extraction_service._persist_field_computation(
                file_id, s, fake_ext_comp, None, 1, {}, {}, {}, run_version=1
            )

    fake_rule_comp = analysis_service.FileRuleComputation(
        rule_id="r1",
        rule_name="规则1",
        rule_type="calc",
        version=99,
        result="STALE",
        input_values={},
        reason="stale",
        source_refs={},
        token_usage=None,
        success=True,
    )
    async with temp_factory() as s:
        with pytest.raises(StaleRunError):
            await analysis_service._persist_file_computation_safely(
                file_id, fake_rule_comp, s, run_version=1
            )

    # 4) run_from_stage 遇到过期版本静默退出，不篡改新任务 progress
    async with temp_factory() as s:
        await pipeline_service.run_from_stage(file_id, "analyzing", s, run_version=1)

    # 5) mark_file_failed 带过期 run_version 不篡改新任务状态
    async with temp_factory() as s:
        await mark_file_failed(
            s, file_id, "extracting_failed", RuntimeError("stale boom"), run_version=1
        )

    # 验证新任务状态与原有结果均未被污染
    async with temp_factory() as s:
        f_row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert f_row.run_version == 2
        assert f_row.progress == "analyzing"
        assert f_row.error is None

        ext_row = (
            await s.execute(
                select(ExtractionResult).where(ExtractionResult.file_id == file_id)
            )
        ).scalar_one()
        assert ext_row.extracted_value == "100"

        ana_row = (
            await s.execute(
                select(AnalysisResult).where(AnalysisResult.file_id == file_id)
            )
        ).scalar_one()
        assert ana_row.result_value == "pass"

        assert await _table_counts(temp_factory, file_id) == {
            t.__tablename__: 1 for t in _SIX_TABLES
        }


@pytest.mark.asyncio
async def test_delete_inflight_file_409_batch_skip_and_force_prevents_orphan(
    isolated_mysql_db,
):
    """在途活跃文件默认 DELETE 返回 409、批量删除跳过记 failed_ids；force=true 后旧执行器回写被拒零孤儿。"""
    _, _, temp_factory, _ = isolated_mysql_db
    active_id = "f_active_del"
    idle_id = "f_idle_del"
    await _seed_complete_file(
        session_factory=temp_factory,
        file_id=active_id,
        progress="extracting",
        run_version=2,
        lease_owner=lease_service.INSTANCE_ID,
        lease_expires_at=datetime.now() + timedelta(minutes=5),
    )
    await _seed_complete_file(
        session_factory=temp_factory,
        file_id=idle_id,
        progress="complete",
        run_version=1,
    )

    # 1) 默认 DELETE 在途文件 -> 409
    async with temp_factory() as s:
        with pytest.raises(HTTPException) as exc_info:
            await file_router.delete_file(
                active_id, BackgroundTasks(), s, force=False
            )
        assert exc_info.value.status_code == 409

    # 2) 批量删除：在途活跃文件被拒记入 failed_ids，空闲文件正常删除
    from model.schemas import BatchDeleteRequest

    batch_resp = await file_router.batch_delete_files(
        BatchDeleteRequest(file_ids=[active_id, idle_id]),
        BackgroundTasks(),
    )
    assert batch_resp.data["deleted_count"] == 1
    assert batch_resp.data["failed_ids"] == [active_id]
    assert (await _table_counts(temp_factory, active_id))["files"] == 1
    assert (await _table_counts(temp_factory, idle_id))["files"] == 0

    # 3) force=true 删除在途文件，并取消进程内活跃任务
    cancelled = asyncio.Event()

    async def _dummy_inflight():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    inflight_task = asyncio.create_task(_dummy_inflight())
    await asyncio.sleep(0)
    file_router.active_pipeline_tasks[active_id] = inflight_task
    try:
        async with temp_factory() as s:
            del_resp = await file_router.delete_file(
                active_id, BackgroundTasks(), s, force=True
            )
        assert del_resp.code == 200
        await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    finally:
        file_router.active_pipeline_tasks.pop(active_id, None)
        if not inflight_task.done():
            inflight_task.cancel()
            await asyncio.gather(inflight_task, return_exceptions=True)

    # 4) 旧执行器尝试回写内容/表格/分块/抽取/分析结果，全部被拒绝且零孤儿子表行
    async with temp_factory() as s:
        with pytest.raises(StaleRunError):
            await parse_service.save_file_content(active_id, "orphan", s, run_version=2)
        with pytest.raises(StaleRunError):
            await table_service.save_tables(
                [
                    {
                        "file_id": active_id,
                        "table_index": 0,
                        "total_table": 1,
                        "table_name": "orphan",
                        "table_content": "<table></table>",
                    }
                ],
                s,
                run_version=2,
            )
        with pytest.raises(StaleRunError):
            await chunk_service.save_chunks(
                [
                    {
                        "file_id": active_id,
                        "chunk_id": f"{active_id}_orphan",
                        "chunk_index": 0,
                        "total_chunks": 1,
                        "chunk_content": "orphan",
                    }
                ],
                s,
                run_version=2,
            )

    assert await _table_counts(temp_factory, active_id) == {
        t.__tablename__: 0 for t in _SIX_TABLES
    }
