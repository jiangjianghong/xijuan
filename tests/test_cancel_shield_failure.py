"""Bug 17 回归测试：取消态写库 shield 保护、短超时放弃与消除重复失败落库。"""

from __future__ import annotations

import asyncio
import secrets
import time
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import anyio
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model import database
from model.database import build_mysql_url
from model.tables import Base, DocType, File as FileModel, InvocationLog
from service import (
    init_service,
    invocation_log_service,
    parse_service,
    pipeline_service,
    stage_status,
)
from utils.config import get_config


@pytest.fixture
async def isolated_mysql_db(monkeypatch):
    """在本地 MySQL 创建隔离临时库，结束后彻底清理。"""
    temp_db = f"xijuan_test_b17_{secrets.token_hex(4)}"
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
            pool_size=8,
            max_overflow=4,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False
        )
        monkeypatch.setattr(database, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(stage_status, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(
            invocation_log_service, "get_session_factory", lambda: temp_factory
        )
        monkeypatch.setattr(parse_service, "get_session_factory", lambda: temp_factory)
        yield temp_engine, temp_factory
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


async def _init_schema_and_seed(
    temp_engine,
    session_factory,
    file_id: str,
    *,
    progress: str = "parsing",
    run_version: int = 1,
    log_id: str | None = None,
    lease_owner: str | None = "worker-1",
) -> None:
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as s:
        if not (
            await s.execute(select(DocType.type_id).where(DocType.type_id == "default"))
        ).scalar_one_or_none():
            s.add(DocType(type_id="default", type_name="默认类型", enabled=1))
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name=f"{file_id}.pdf",
                file_size=128,
                progress=progress,
                run_version=run_version,
                lease_owner=lease_owner,
                lease_expires_at=(
                    datetime.now() + timedelta(minutes=5) if lease_owner else None
                ),
            )
        )
        if log_id:
            s.add(
                InvocationLog(
                    log_id=log_id,
                    kind="file_processing",
                    status="running",
                    file_id=file_id,
                    type_id="default",
                    file_name=f"{file_id}.pdf",
                )
            )
        await s.commit()


class _BlockingRollbackSession:
    """一旦被调用 rollback 就记录并模拟卡顿，用于验证收尾不碰共享 session。"""

    def __init__(self) -> None:
        self.rollback_calls = 0

    async def rollback(self) -> None:
        self.rollback_calls += 1
        await asyncio.sleep(10)


@pytest.mark.asyncio
async def test_anyio_cancel_scope_shielded_mark_failed_and_log_finalize(
    isolated_mysql_db,
):
    """在已取消的 anyio.CancelScope 内，失败态与调用日志仍能成功落库且不碰共享 session。"""
    temp_engine, session_factory = isolated_mysql_db
    file_id = f"b17_cancel_{secrets.token_hex(4)}"
    log_id = f"log_{secrets.token_hex(4)}"
    await _init_schema_and_seed(
        temp_engine, session_factory, file_id, progress="parsing", run_version=2, log_id=log_id
    )

    marked = False
    with anyio.CancelScope() as outer_scope:
        outer_scope.cancel()
        marked = await stage_status.mark_file_failed_shielded(
            file_id,
            "parsing_failed",
            asyncio.CancelledError("client disconnected"),
            run_version=2,
            timeout=3.0,
        )

    assert marked is True
    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "parsing_failed"
        assert row.lease_owner is None
        assert row.lease_expires_at is None
        assert row.error is not None

    blocking_session = _BlockingRollbackSession()
    with anyio.CancelScope() as log_scope:
        async with invocation_log_service.track_file_call(
            log_id, file_id, blocking_session, bind_scope=False
        ):
            log_scope.cancel()
            await asyncio.sleep(0)

    assert blocking_session.rollback_calls == 0
    async with session_factory() as verify:
        log_row = await verify.get(InvocationLog, log_id)
        assert log_row is not None
        assert log_row.status == "failed"
        assert log_row.finished_at is not None


@pytest.mark.asyncio
async def test_anyio_cancel_scope_track_analysis_call_exits_running(isolated_mysql_db):
    """独立分析调用日志在 anyio.CancelScope 取消下也能成功退出 running。"""
    temp_engine, session_factory = isolated_mysql_db
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    log_id = f"alog_{secrets.token_hex(4)}"
    await invocation_log_service.create_log(
        log_id=log_id, kind="independent_analysis", status="queued"
    )

    with anyio.CancelScope() as scope:
        async with invocation_log_service.track_analysis_call(log_id):
            scope.cancel()
            await asyncio.sleep(0)

    async with session_factory() as verify:
        row = await verify.get(InvocationLog, log_id)
        assert row is not None
        assert row.status == "failed"
        assert row.finished_at is not None


@pytest.mark.asyncio
async def test_mark_file_failed_shielded_timeout_protection(monkeypatch):
    """DB 卡顿 10s 时，mark_file_failed_shielded(..., timeout=0.3) 须在 <1s 内返回 False。"""

    async def _slow_write(*args, **kwargs):
        await asyncio.sleep(10)
        return True

    monkeypatch.setattr(
        stage_status, "_mark_file_failed_once_with_new_session", _slow_write
    )

    t0 = time.monotonic()
    marked = await stage_status.mark_file_failed_shielded(
        "f-timeout",
        "parsing_failed",
        asyncio.CancelledError("stop"),
        timeout=0.3,
    )
    elapsed = time.monotonic() - t0

    assert marked is False
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_mark_file_failed_with_retry_budget_and_cancel_delegation(monkeypatch):
    """非取消态 DB 卡顿严格受 5s 总预算限制；取消态直接走 shielded 单次路径。"""
    calls = 0

    async def _slow_write(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(10)
        return True

    monkeypatch.setattr(
        stage_status, "_mark_file_failed_once_with_new_session", _slow_write
    )
    monkeypatch.setattr(stage_status, "_FAILURE_STATUS_RETRY_BUDGET", 0.4)

    t0 = time.monotonic()
    marked = await stage_status.mark_file_failed_with_retry(
        None, "f-budget", "parsing_failed", RuntimeError("db stall")
    )
    elapsed = time.monotonic() - t0

    assert marked is False
    assert calls == 1
    assert elapsed < 1.0

    # 取消态委托给 mark_file_failed_shielded
    delegated: list[dict] = []

    async def _fake_shielded(file_id, stage, exc, *, run_version=None, timeout=3.0, **extra):
        delegated.append(
            {"file_id": file_id, "stage": stage, "timeout": timeout, "run_version": run_version}
        )
        return True

    monkeypatch.setattr(stage_status, "mark_file_failed_shielded", _fake_shielded)
    ok = await stage_status.mark_file_failed_with_retry(
        None, "f-cancel", "extracting_failed", asyncio.CancelledError("bye"), run_version=7
    )
    assert ok is True
    assert delegated == [
        {"file_id": "f-cancel", "stage": "extracting_failed", "timeout": 3.0, "run_version": 7}
    ]


@pytest.mark.asyncio
async def test_complete_and_stale_version_not_downgraded(isolated_mysql_db):
    """已完成文件与版本不匹配文件不被 mark_file_failed_shielded / retry 降级。"""
    temp_engine, session_factory = isolated_mysql_db
    done_id = f"b17_done_{secrets.token_hex(4)}"
    run_id = f"b17_ver_{secrets.token_hex(4)}"
    await _init_schema_and_seed(
        temp_engine, session_factory, done_id, progress="complete", run_version=3, lease_owner=None
    )
    await _init_schema_and_seed(
        temp_engine, session_factory, run_id, progress="extracting", run_version=5
    )

    assert (
        await stage_status.mark_file_failed_shielded(
            done_id, "analyzing_failed", RuntimeError("late"), run_version=3
        )
        is False
    )
    assert (
        await stage_status.mark_file_failed_with_retry(
            None, done_id, "analyzing_failed", RuntimeError("late"), run_version=3
        )
        is False
    )
    assert (
        await stage_status.mark_file_failed_shielded(
            run_id, "extracting_failed", RuntimeError("stale"), run_version=4
        )
        is False
    )

    async with session_factory() as verify:
        done_row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == done_id))
        ).scalar_one()
        ver_row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == run_id))
        ).scalar_one()
        assert done_row.progress == "complete"
        assert ver_row.progress == "extracting"
        assert ver_row.lease_owner == "worker-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["run_pipeline", "run_pipeline_stream"])
async def test_single_failure_update_on_parse_error(isolated_mysql_db, monkeypatch, entry):
    """解析阶段抛异常经编排层运行时，files 表失败 UPDATE 严格只执行 1 次，且不给异常挂属性。"""
    temp_engine, session_factory = isolated_mysql_db
    file_id = f"b17_once_{entry}_{secrets.token_hex(3)}"
    await _init_schema_and_seed(
        temp_engine, session_factory, file_id, progress="parsing", run_version=1
    )

    # 通过 SQLAlchemy before_cursor_execute 精确统计写失败态 UPDATE 次数
    failed_updates: list[str] = []

    def _count_failed_update(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "update files" in sql and "progress" in sql:
            param_text = str(parameters).lower()
            if "parsing_failed" in param_text:
                failed_updates.append(statement)

    event.listen(temp_engine.sync_engine, "before_cursor_execute", _count_failed_update)

    async def _fake_type_cfg(*args, **kwargs):
        return SimpleNamespace(type_id="default", default_parser="mineru", max_parse_pages=None)

    boom_exc = RuntimeError("mineru parse boom")

    async def _fake_parse_pdf(*args, **kwargs):
        raise boom_exc

    monkeypatch.setattr(parse_service, "get_file_type_runtime_config", _fake_type_cfg)
    monkeypatch.setattr(parse_service, "parse_pdf", _fake_parse_pdf)

    try:
        async with session_factory() as session:
            if entry == "run_pipeline":
                with pytest.raises(RuntimeError, match="mineru parse boom"):
                    await pipeline_service.run_pipeline(
                        file_id, f"{file_id}.pdf", b"%PDF", session, run_version=1
                    )
            else:
                events = [
                    ev
                    async for ev in pipeline_service.run_pipeline_stream(
                        file_id, f"{file_id}.pdf", b"%PDF", session, run_version=1
                    )
                ]
                assert any("event: error" in ev for ev in events)
    finally:
        event.remove(temp_engine.sync_engine, "before_cursor_execute", _count_failed_update)

    assert len(failed_updates) == 1
    assert not hasattr(boom_exc, "_xijuan_failure_marked")

    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "parsing_failed"
        assert "mineru parse boom" in (row.error or "")
        assert row.lease_owner is None
        assert row.lease_expires_at is None


@pytest.mark.asyncio
async def test_parse_file_standalone_still_marks_failed(isolated_mysql_db, monkeypatch):
    """独立调用 parse_file（默认 mark_on_failure=True）保持向后兼容，仍会写入 parsing_failed。"""
    temp_engine, session_factory = isolated_mysql_db
    file_id = f"b17_std_{secrets.token_hex(4)}"
    await _init_schema_and_seed(
        temp_engine, session_factory, file_id, progress="parsing", run_version=1
    )

    async def _fake_type_cfg(*args, **kwargs):
        return SimpleNamespace(type_id="default", default_parser="mineru", max_parse_pages=None)

    async def _fake_parse_pdf(*args, **kwargs):
        raise RuntimeError("standalone fail")

    monkeypatch.setattr(parse_service, "get_file_type_runtime_config", _fake_type_cfg)
    monkeypatch.setattr(parse_service, "parse_pdf", _fake_parse_pdf)

    async with session_factory() as session:
        with pytest.raises(RuntimeError, match="standalone fail"):
            await parse_service.parse_file(
                f"{file_id}.pdf", b"%PDF", file_id, session, run_version=1
            )

    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "parsing_failed"
        assert "standalone fail" in (row.error or "")


@pytest.mark.asyncio
async def test_single_failure_update_on_tableing_error(isolated_mysql_db, monkeypatch):
    """非 parse 阶段（tableing）异常时，编排层对 files 表的失败 UPDATE 也严格只执行 1 次。"""
    temp_engine, session_factory = isolated_mysql_db
    file_id = f"b17_tbl_{secrets.token_hex(4)}"
    await _init_schema_and_seed(
        temp_engine, session_factory, file_id, progress="parsing", run_version=1
    )

    failed_updates: list[str] = []

    def _count_failed_update(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "update files" in sql and "tableing_failed" in str(parameters).lower():
            failed_updates.append(statement)

    event.listen(temp_engine.sync_engine, "before_cursor_execute", _count_failed_update)

    async def _fake_parse_file(*args, **kwargs):
        return "# doc", "{}"

    async def _fake_save_content(*args, **kwargs):
        return None

    async def _boom_tables(*args, **kwargs):
        raise RuntimeError("tableing boom")

    monkeypatch.setattr(pipeline_service, "parse_file", _fake_parse_file)
    monkeypatch.setattr(pipeline_service, "save_file_content", _fake_save_content)
    monkeypatch.setattr(pipeline_service, "_build_page_mapping_with_metrics", lambda *a: [])
    monkeypatch.setattr(pipeline_service, "parse_tables", _boom_tables)

    try:
        async with session_factory() as session:
            with pytest.raises(RuntimeError, match="tableing boom"):
                await pipeline_service.run_pipeline(
                    file_id, f"{file_id}.pdf", b"%PDF", session, run_version=1
                )
    finally:
        event.remove(temp_engine.sync_engine, "before_cursor_execute", _count_failed_update)

    assert len(failed_updates) == 1
