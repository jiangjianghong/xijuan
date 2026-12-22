"""Bug 18 回归测试：管线六入口取消兜底统一、mode 枚举校验与移除串行保留任务。"""

from __future__ import annotations

import asyncio
import importlib
import secrets
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model import database
from model.database import build_mysql_url
from model.tables import (
    AnalysisResult,
    Base,
    DocType,
    ExtractionResult,
    File as FileModel,
    FileChunk,
    FileContent,
    FileTable,
    InvocationLog,
)
from service import (
    init_service,
    invocation_log_service,
    lease_service,
    retention_service,
    stage_status,
)
from utils import vl_client
from utils.config import get_config

file_router = importlib.import_module("blue_print.file_router")


@pytest.fixture
async def isolated_mysql_db(monkeypatch, tmp_path):
    """在本地 MySQL 创建隔离临时库，结束后彻底清理。"""
    temp_db = f"xijuan_test_b18_{secrets.token_hex(4)}"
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
            pool_size=8,
            max_overflow=4,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False
        )
        monkeypatch.setattr(database, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(file_router, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(stage_status, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(
            invocation_log_service, "get_session_factory", lambda: temp_factory
        )
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with temp_factory() as s:
            s.add(DocType(type_id="default", type_name="默认类型", enabled=1))
            await s.commit()
        yield temp_engine, temp_factory, tmp_path
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


async def _seed_retry_file(session_factory, file_id: str) -> None:
    """预置带完整上游数据的文件，用于验证重试 analyzing 取消不破坏上游成果。"""
    async with session_factory() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name=f"{file_id}.pdf",
                file_size=128,
                progress="complete",
                run_version=1,
                config_snapshot={
                    "fields": [{"field_id": "f1", "version": 1, "enabled": 1, "priority": 1}],
                    "rules": [{"rule_id": "r1", "version": 1, "enabled": 1, "priority": 1}],
                },
            )
        )
        s.add(
            FileContent(
                file_id=file_id,
                file_content="# 原始正文",
                middle_json="{}",
                page_mapping=[],
            )
        )
        s.add(
            FileTable(
                file_id=file_id,
                table_index=0,
                total_table=1,
                table_name="原始表",
                table_content="<table><tr><td>ok</td></tr></table>",
                start_pos=0,
                end_pos=35,
                page_num="1",
            )
        )
        s.add(
            FileChunk(
                file_id=file_id,
                chunk_id=f"{file_id}_c0",
                chunk_index=0,
                total_chunks=1,
                chunk_content="原始分块",
                start_pos=0,
                end_pos=4,
                page_num="1",
            )
        )
        s.add(
            ExtractionResult(
                file_id=file_id,
                field_id="f1",
                field_version=1,
                extracted_value="42",
                reason="ok",
                run_version=1,
            )
        )
        s.add(
            AnalysisResult(
                file_id=file_id,
                rule_id="r1",
                rule_version=1,
                result_value="pass",
                reason="ok",
                run_version=1,
            )
        )
        await s.commit()


@pytest.mark.asyncio
async def test_invalid_mode_returns_422(client):
    """parse 与 retry 系列路由非法 mode 统一返回 HTTP 422。"""
    parse_resp = await client.post(
        "/file/parse",
        params={"mode": "invalid"},
        files={"file": ("bad.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert parse_resp.status_code == 422

    for path in (
        "/file/any-id/retry/analyzing",
        "/file/any-id/retry/extracting",
        "/file/any-id/retry/tableing",
    ):
        resp = await client.post(path, params={"mode": "invalid"})
        assert resp.status_code == 422, f"{path} 应返回 422，实际 {resp.status_code}"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["parse", "retry"])
@pytest.mark.parametrize("mode", ["async", "sync", "stream"])
async def test_six_entries_cancel_while_queued(
    isolated_mysql_db, monkeypatch, kind, mode
):
    """占满 pipeline_slot 后，6 个入口排队取消均退出 queued/running 且保留上游数据。"""
    _, session_factory, _ = isolated_mysql_db
    waiting_event = asyncio.Event()
    slot_entered = 0

    @asynccontextmanager
    async def _blocking_pipeline_slot(file_id, file_name=None):
        nonlocal slot_entered
        slot_entered += 1
        waiting_event.set()
        try:
            await asyncio.sleep(60)
            yield
        except asyncio.CancelledError:
            raise

    async def _noop_resolve_fields(session, type_id):
        return [{"field_id": "f1", "version": 1, "enabled": 1, "priority": 1}]

    async def _noop_resolve_rules(session, type_id, versions=None):
        return [{"rule_id": "r1", "version": 1, "enabled": 1, "priority": 1}]

    async def _fake_snapshot(session, type_id, field_versions=None, rule_versions=None):
        return {"fields": [], "rules": []}

    async def _empty_params(type_id, db):
        return []

    async def _fail_if_pipeline_runs(*args, **kwargs):
        raise AssertionError("排队期间被取消不应进入管线执行")

    monkeypatch.setattr(file_router, "pipeline_slot", _blocking_pipeline_slot)
    monkeypatch.setattr(file_router, "resolve_field_configs", _noop_resolve_fields)
    monkeypatch.setattr(file_router, "resolve_rule_configs", _noop_resolve_rules)
    monkeypatch.setattr(file_router, "resolve_file_config_snapshot", _fake_snapshot)
    monkeypatch.setattr("service.type_param_store.load_type_param_defs", _empty_params)
    monkeypatch.setattr(file_router, "run_pipeline", _fail_if_pipeline_runs)
    monkeypatch.setattr(file_router, "run_pipeline_stream", _fail_if_pipeline_runs)
    monkeypatch.setattr(file_router, "run_from_stage", _fail_if_pipeline_runs)
    monkeypatch.setattr(file_router, "run_from_stage_stream", _fail_if_pipeline_runs)
    monkeypatch.setattr(file_router, "trigger_retention_check", lambda: None)

    bg = BackgroundTasks()
    if kind == "parse":
        from starlette.datastructures import UploadFile
        import io

        upload = UploadFile(file=io.BytesIO(b"%PDF-1.4"), filename="queued.pdf")
        if mode == "async":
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
            file_id = resp.data["file_id"]
            assert len(bg.tasks) == 1
            task = asyncio.create_task(bg.tasks[0]())
        elif mode == "stream":
            resp = await file_router.parse_file(
                background_tasks=bg,
                file=upload,
                mode="stream",
                type_id="default",
                parser=None,
                callback_url=None,
                model_config_json=None,
                params=None,
                field_versions_json=None,
                rule_versions_json=None,
                request=None,
            )
            async with session_factory() as s:
                file_id = (
                    await s.execute(select(FileModel.file_id))
                ).scalar_one()

            async def _consume():
                async for _ in resp.body_iterator:
                    pass

            task = asyncio.create_task(_consume())
        else:
            task = asyncio.create_task(
                file_router.parse_file(
                    background_tasks=bg,
                    file=upload,
                    mode="sync",
                    type_id="default",
                    parser=None,
                    callback_url=None,
                    model_config_json=None,
                    params=None,
                    field_versions_json=None,
                    rule_versions_json=None,
                    request=None,
                )
            )
            await asyncio.wait_for(waiting_event.wait(), timeout=2.0)
            async with session_factory() as s:
                file_id = (
                    await s.execute(select(FileModel.file_id))
                ).scalar_one()
        expected_progress = "parsing_failed"
    else:
        file_id = f"b18_retry_{mode}"
        await _seed_retry_file(session_factory, file_id)
        if mode == "async":
            await file_router.retry_file(
                file_id=file_id,
                stage="analyzing",
                background_tasks=bg,
                mode="async",
                parser=None,
                callback_url=None,
                model_config_body=None,
                request=None,
                field_versions_body=None,
                rule_versions_body=None,
            )
            assert len(bg.tasks) == 1
            task = asyncio.create_task(bg.tasks[0]())
        elif mode == "stream":
            resp = await file_router.retry_file(
                file_id=file_id,
                stage="analyzing",
                background_tasks=bg,
                mode="stream",
                parser=None,
                callback_url=None,
                model_config_body=None,
                request=None,
                field_versions_body=None,
                rule_versions_body=None,
            )

            async def _consume_retry():
                async for _ in resp.body_iterator:
                    pass

            task = asyncio.create_task(_consume_retry())
        else:
            task = asyncio.create_task(
                file_router.retry_file(
                    file_id=file_id,
                    stage="analyzing",
                    background_tasks=bg,
                    mode="sync",
                    parser=None,
                    callback_url=None,
                    model_config_body=None,
                    request=None,
                    field_versions_body=None,
                    rule_versions_body=None,
                )
            )
        expected_progress = "analyzing_failed"

    await asyncio.wait_for(waiting_event.wait(), timeout=2.0)
    assert slot_entered == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert file_id not in file_router.active_pipeline_tasks

    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == expected_progress
        assert row.lease_owner is None
        assert row.lease_expires_at is None

        log_row = (
            await verify.execute(
                select(InvocationLog).where(InvocationLog.file_id == file_id)
            )
        ).scalar_one()
        assert log_row.status == "failed"
        assert log_row.finished_at is not None

        if kind == "retry":
            # 重试 analyzing 在排队期间取消，绝不破坏上游已成功数据
            assert (
                await verify.execute(
                    select(FileContent.file_id).where(FileContent.file_id == file_id)
                )
            ).scalar_one_or_none() == file_id
            assert (
                await verify.execute(
                    select(ExtractionResult.extracted_value).where(
                        ExtractionResult.file_id == file_id
                    )
                )
            ).scalar_one_or_none() == "42"


@pytest.mark.asyncio
async def test_parse_async_no_serial_retention_task_and_triggers_coalesced_check(
    isolated_mysql_db, monkeypatch
):
    """POST /file/parse?mode=async 仅挂载管线任务，不挂 _enforce_retention_background，且触发 trigger_retention_check。"""
    import io
    from starlette.datastructures import UploadFile

    trigger_calls = 0

    def _fake_trigger():
        nonlocal trigger_calls
        trigger_calls += 1

    async def _empty_params(type_id, db):
        return []

    async def _fake_snapshot(session, type_id, field_versions=None, rule_versions=None):
        return {"fields": [], "rules": []}

    monkeypatch.setattr(file_router, "trigger_retention_check", _fake_trigger)
    monkeypatch.setattr("service.type_param_store.load_type_param_defs", _empty_params)
    monkeypatch.setattr(file_router, "resolve_file_config_snapshot", _fake_snapshot)
    assert not hasattr(file_router, "_enforce_retention_background")

    bg = BackgroundTasks()
    upload = UploadFile(file=io.BytesIO(b"%PDF-1.4"), filename="fast.pdf")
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
    assert resp.code == 200
    assert trigger_calls == 1
    assert len(bg.tasks) == 1
    assert bg.tasks[0].func is file_router._run_pipeline_background


@pytest.mark.asyncio
async def test_retention_loop_coalesces_five_triggers(monkeypatch):
    """retention_loop 连续收到 5 次 trigger_retention_check() 仅合并执行 1 次清理。"""
    enforce_calls = 0
    done = asyncio.Event()

    class Storage:
        cleanup_interval_minutes = 60

    class Config:
        storage = Storage()

    class FakeSessionFactory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    async def _fake_enforce(_session):
        nonlocal enforce_calls
        enforce_calls += 1
        done.set()

    monkeypatch.setattr(retention_service, "get_config", lambda: Config())
    monkeypatch.setattr(retention_service, "get_session_factory", FakeSessionFactory())
    monkeypatch.setattr(retention_service, "enforce_pdf_retention", _fake_enforce)

    # 先清理当前循环遗留状态，再启动循环
    loop_task = asyncio.create_task(retention_service.retention_loop())
    await asyncio.sleep(0)

    try:
        for _ in range(5):
            retention_service.trigger_retention_check()
        await asyncio.wait_for(done.wait(), timeout=2.0)
        # 再让出几个事件循环 tick，确认不会重复触发第 2 次清理
        await asyncio.sleep(0.05)
        assert enforce_calls == 1
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task
