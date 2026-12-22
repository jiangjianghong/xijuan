"""Bug 15 回归测试：管线完成态唯一原子提交、防通知取消降级、终态 SQL 防御与回调时序。"""

from __future__ import annotations

import asyncio
import secrets
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from loguru import logger
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model import database
from model.database import build_mysql_url
from model.tables import (
    Base,
    DocType,
    File as FileModel,
    FileChunk,
    FileContent,
    FileTable,
)
from service import (
    analysis_service,
    init_service,
    pipeline_service,
    stage_status,
)
from service.stage_status import StaleRunError, mark_file_failed, mark_file_failed_with_retry
from utils import callback as callback_mod
from utils.config import get_config


@pytest.fixture
async def isolated_mysql_db(monkeypatch):
    """在本地 MySQL 创建隔离临时库，结束后彻底清理。"""
    temp_db = f"xijuan_test_b15_{secrets.token_hex(4)}"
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
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield temp_factory
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


async def _seed_file(
    session_factory,
    file_id: str,
    *,
    progress: str = "parsing",
    run_version: int = 1,
    error: str | None = "历史旧错误",
    lease_owner: str | None = "worker-a",
    retry_from_stage: str | None = "extracting",
    with_upstream: bool = True,
) -> None:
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
                file_size=512,
                progress=progress,
                run_version=run_version,
                error=error,
                lease_owner=lease_owner,
                lease_expires_at=(
                    datetime.now() + timedelta(minutes=5) if lease_owner else None
                ),
                retry_from_stage=retry_from_stage,
                last_stable_progress="extracting",
            )
        )
        if with_upstream:
            s.add(
                FileContent(
                    file_id=file_id,
                    file_content="# 正文",
                    middle_json="{}",
                    page_mapping=[],
                )
            )
            s.add(
                FileTable(
                    file_id=file_id,
                    table_index=0,
                    total_table=1,
                    table_name="表1",
                    table_content="<table></table>",
                    start_pos=0,
                    end_pos=15,
                    page_num="1",
                )
            )
            s.add(
                FileChunk(
                    file_id=file_id,
                    chunk_id=f"{file_id}_c0",
                    chunk_index=0,
                    total_chunks=1,
                    chunk_content="分块内容",
                    start_pos=0,
                    end_pos=4,
                    page_num="1",
                )
            )
        await s.commit()


def _patch_common_stages(monkeypatch, *, type_enable_embedding: bool = False):
    """打桩上游解析/表格/分块/向量化阶段，聚焦验证完成态与回调时序。"""

    async def _fake_parse_file(*args, **kwargs):
        return "# 正文", "{}"

    async def _fake_save_content(*args, **kwargs):
        return None

    async def _fake_parse_tables(*args, **kwargs):
        return []

    async def _fake_save_tables(*args, **kwargs):
        return None

    async def _fake_chunk_content(*args, **kwargs):
        return [
            {
                "file_id": args[0],
                "chunk_id": f"{args[0]}_c0",
                "chunk_index": 0,
                "total_chunks": 1,
                "chunk_content": "分块内容",
                "start_pos": 0,
                "end_pos": 4,
                "page_num": "1",
            }
        ]

    async def _fake_save_chunks(*args, **kwargs):
        return None

    async def _fake_type_cfg(file_id, session):
        return SimpleNamespace(type_id="default", enable_embedding=type_enable_embedding)

    monkeypatch.setattr(pipeline_service, "parse_file", _fake_parse_file)
    monkeypatch.setattr(pipeline_service, "save_file_content", _fake_save_content)
    monkeypatch.setattr(pipeline_service, "_build_page_mapping_with_metrics", lambda *a: [])
    monkeypatch.setattr(pipeline_service, "parse_tables", _fake_parse_tables)
    monkeypatch.setattr(pipeline_service, "save_tables", _fake_save_tables)
    monkeypatch.setattr(pipeline_service, "chunk_content", _fake_chunk_content)
    monkeypatch.setattr(pipeline_service, "save_chunks", _fake_save_chunks)
    monkeypatch.setattr(pipeline_service, "get_file_type_runtime_config", _fake_type_cfg)
    monkeypatch.setattr(
        pipeline_service,
        "_cleanup_milvus_after_prepare",
        lambda *a, **kw: asyncio.sleep(0),
    )


class _TrackingSession:
    """包装真实 AsyncSession，记录每次 execute/commit 的 complete 写入与提交顺序。"""

    def __init__(self, inner: AsyncSession, events: list[tuple[str, object]]):
        self._inner = inner
        self._events = events
        self.complete_update_count = 0
        self._pending_updates: list[str] = []

    async def execute(self, stmt, *args, **kwargs):
        compiled_params = getattr(stmt, "_values", None)
        if compiled_params:
            vals = {
                (k.name if hasattr(k, "name") else str(k)): getattr(v, "value", v)
                for k, v in compiled_params.items()
            }
            if vals.get("progress") == "complete":
                self.complete_update_count += 1
                self._pending_updates.append("commit_complete")
            elif "end_extracting_time" in vals:
                self._pending_updates.append("commit_end_extracting_time")
        return await self._inner.execute(stmt, *args, **kwargs)

    async def commit(self):
        await self._inner.commit()
        for tag in self._pending_updates:
            self._events.append(("db", tag))
        self._pending_updates.clear()

    async def rollback(self):
        self._pending_updates.clear()
        await self._inner.rollback()

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["run_pipeline", "run_from_stage"])
async def test_e03_cancel_during_complete_callback_preserves_complete(
    isolated_mysql_db, monkeypatch, entry
):
    """回归 E03：complete 回调等待期间被取消时，终态保持 complete 且不发 stage_failed。"""
    session_factory = isolated_mysql_db
    file_id = f"e03_{entry}_{secrets.token_hex(3)}"
    await _seed_file(session_factory, file_id, progress="parsing", run_version=3)
    _patch_common_stages(monkeypatch)

    seen_calls: list[dict] = []
    extraction_kwargs: list[dict] = []
    analysis_kwargs: list[dict] = []

    async def _fake_extraction(fid, sess, **kwargs):
        extraction_kwargs.append(kwargs)
        return {"total": 1, "succeeded": 1, "failed": 0, "results": []}

    async def _fake_analysis(fid, sess, **kwargs):
        analysis_kwargs.append(kwargs)
        return {"total": 1, "succeeded": 1, "failed": 0, "results": []}

    complete_cb_started = asyncio.Event()

    async def _fake_notify(url, fid, status, *, event=None, data=None, timeout=None):
        seen_calls.append({"status": status, "event": event, "data": data})
        if status == "complete":
            complete_cb_started.set()
            await asyncio.sleep(30)

    monkeypatch.setattr(pipeline_service, "run_extraction", _fake_extraction)
    monkeypatch.setattr(pipeline_service, "run_analysis", _fake_analysis)
    monkeypatch.setattr(pipeline_service, "notify_callback", _fake_notify)

    async with session_factory() as raw_session:
        if entry == "run_pipeline":
            task = asyncio.create_task(
                pipeline_service.run_pipeline(
                    file_id,
                    f"{file_id}.pdf",
                    b"%PDF",
                    raw_session,
                    callback_url="http://cb.test",
                    run_version=3,
                )
            )
        else:
            task = asyncio.create_task(
                pipeline_service.run_from_stage(
                    file_id,
                    "extracting",
                    raw_session,
                    callback_url="http://cb.test",
                    run_version=3,
                )
            )

        await asyncio.wait_for(complete_cb_started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert extraction_kwargs[0]["emit_stage_done"] is False
    assert analysis_kwargs[0]["emit_stage_done"] is False
    assert analysis_kwargs[0]["mark_complete"] is False
    assert not [c for c in seen_calls if c["event"] == "stage_failed"]

    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "complete"
        assert row.end_analyzing_time is not None
        assert row.error is None
        assert row.lease_owner is None
        assert row.lease_expires_at is None
        assert row.retry_from_stage is None
        assert row.last_stable_progress == "complete"


@pytest.mark.asyncio
async def test_terminal_defense_sql_blocks_complete_downgrade(isolated_mysql_db):
    """终态防御 SQL：对 progress='complete' 文件调用 mark_file_failed* 必须拦截并返回 False。"""
    session_factory = isolated_mysql_db
    file_id = f"def_{secrets.token_hex(4)}"
    await _seed_file(
        session_factory,
        file_id,
        progress="complete",
        run_version=5,
        error=None,
        lease_owner=None,
        retry_from_stage=None,
    )

    async with session_factory() as session:
        changed1 = await mark_file_failed(
            session, file_id, "analyzing_failed", RuntimeError("late error"), run_version=5
        )
        changed2 = await mark_file_failed(
            session, file_id, "analyzing_failed", RuntimeError("late error no ver")
        )
        changed3 = await mark_file_failed_with_retry(
            session, file_id, "analyzing_failed", RuntimeError("late retry"), run_version=5
        )
        changed4 = await mark_file_failed_with_retry(
            session, file_id, "analyzing_failed", RuntimeError("late retry no ver")
        )

    assert (changed1, changed2, changed3, changed4) == (False, False, False, False)

    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "complete"
        assert row.error is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["run_pipeline", "run_from_stage"])
async def test_callback_ordering_and_single_complete_write_non_stream(
    isolated_mysql_db, monkeypatch, entry
):
    """非流式 2 个编排函数：stage_done 严格发生在 commit 之后，且 complete 只写库 1 次。"""
    session_factory = isolated_mysql_db
    file_id = f"ord_{entry}_{secrets.token_hex(3)}"
    await _seed_file(session_factory, file_id, progress="parsing", run_version=2)
    _patch_common_stages(monkeypatch)

    events: list[tuple[str, object]] = []

    async def _fake_extraction(fid, sess, **kwargs):
        assert kwargs.get("emit_stage_done") is False
        return {"total": 1, "succeeded": 1, "failed": 0, "results": [{"field_id": "f1"}]}

    async def _fake_analysis(fid, sess, **kwargs):
        assert kwargs.get("emit_stage_done") is False
        assert kwargs.get("mark_complete") is False
        return {"total": 1, "succeeded": 1, "failed": 0, "results": [{"rule_id": "r1"}]}

    async def _fake_notify(url, fid, status, *, event=None, data=None, timeout=None):
        events.append(("cb", (status, event, data)))

    monkeypatch.setattr(pipeline_service, "run_extraction", _fake_extraction)
    monkeypatch.setattr(pipeline_service, "run_analysis", _fake_analysis)
    monkeypatch.setattr(pipeline_service, "notify_callback", _fake_notify)

    log_messages: list[str] = []
    sink_id = logger.add(lambda msg: log_messages.append(str(msg)))
    try:
        async with session_factory() as raw_session:
            tracked = _TrackingSession(raw_session, events)
            if entry == "run_pipeline":
                await pipeline_service.run_pipeline(
                    file_id,
                    f"{file_id}.pdf",
                    b"%PDF",
                    tracked,
                    callback_url="http://cb.test",
                    run_version=2,
                )
            else:
                await pipeline_service.run_from_stage(
                    file_id,
                    "extracting",
                    tracked,
                    callback_url="http://cb.test",
                    run_version=2,
                )
    finally:
        logger.remove(sink_id)

    assert tracked.complete_update_count == 1

    ext_commit_idx = events.index(("db", "commit_end_extracting_time"))
    ext_cb_idx = next(
        i
        for i, (kind, payload) in enumerate(events)
        if kind == "cb" and payload[0] == "extracting" and payload[1] == "stage_done"
    )
    assert ext_commit_idx < ext_cb_idx

    complete_commit_idx = events.index(("db", "commit_complete"))
    ana_cb_idx = next(
        i
        for i, (kind, payload) in enumerate(events)
        if kind == "cb" and payload[0] == "analyzing" and payload[1] == "stage_done"
    )
    complete_cb_idx = next(
        i
        for i, (kind, payload) in enumerate(events)
        if kind == "cb" and payload[0] == "complete"
    )
    assert complete_commit_idx < ana_cb_idx < complete_cb_idx

    if entry == "run_from_stage":
        assert any("从 extracting 阶段重新开始完成" in m for m in log_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["run_pipeline_stream", "run_from_stage_stream"])
async def test_stream_single_complete_write_and_close_after_complete_no_downgrade(
    isolated_mysql_db, monkeypatch, entry
):
    """流式 2 个编排函数：complete 仅写 1 次，且在 complete 之后取消/关闭不降级。"""
    session_factory = isolated_mysql_db
    file_id = f"str_{entry}_{secrets.token_hex(3)}"
    await _seed_file(session_factory, file_id, progress="parsing", run_version=4)
    _patch_common_stages(monkeypatch)

    events: list[tuple[str, object]] = []

    async def _fake_extraction_stream(fid, sess, **kwargs):
        assert kwargs.get("emit_stage_done") is False
        yield {"field_id": "f1", "field_name": "字段1", "success": True, "current": 1, "total": 1}

    async def _fake_analysis_stream(fid, sess, **kwargs):
        assert kwargs.get("emit_stage_done") is False
        assert kwargs.get("mark_complete") is False
        yield {"rule_id": "r1", "rule_name": "规则1", "success": True, "current": 1, "total": 1}

    monkeypatch.setattr(pipeline_service, "run_extraction_stream", _fake_extraction_stream)
    monkeypatch.setattr(pipeline_service, "run_analysis_stream", _fake_analysis_stream)

    async with session_factory() as raw_session:
        tracked = _TrackingSession(raw_session, events)
        if entry == "run_pipeline_stream":
            gen = pipeline_service.run_pipeline_stream(
                file_id, f"{file_id}.pdf", b"%PDF", tracked, run_version=4
            )
        else:
            gen = pipeline_service.run_from_stage_stream(
                file_id, "extracting", tracked, run_version=4
            )

        yielded: list[str] = []
        async for chunk in gen:
            event_name = chunk.splitlines()[0].split(": ", 1)[1]
            events.append(("sse", event_name))
            yielded.append(event_name)
            if event_name == "analysis":
                # 模拟客户端在 analysis 之后、complete 之前断开连接
                await gen.aclose()
                break

    assert tracked.complete_update_count == 1
    assert events.index(("db", "commit_end_extracting_time")) < events.index(("sse", "extraction"))
    assert events.index(("db", "commit_complete")) < events.index(("sse", "analysis"))

    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "complete"
        assert row.end_analyzing_time is not None
        assert row.error is None
        assert row.lease_owner is None
        assert row.last_stable_progress == "complete"


@pytest.mark.asyncio
async def test_commit_pipeline_complete_stale_version_raises(isolated_mysql_db):
    """_commit_pipeline_complete 命中 rowcount==0 时必须回滚并抛 StaleRunError。"""
    session_factory = isolated_mysql_db
    file_id = f"stale_{secrets.token_hex(4)}"
    await _seed_file(session_factory, file_id, progress="analyzing", run_version=10)

    async with session_factory() as session:
        with pytest.raises(StaleRunError):
            await pipeline_service._commit_pipeline_complete(session, file_id, run_version=9)

    async with session_factory() as verify:
        row = (
            await verify.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "analyzing"
        assert row.run_version == 10


@pytest.mark.asyncio
async def test_callback_resolve_timeout_error_swallowed_and_logged(monkeypatch):
    """utils/callback.py：_resolve_timeout 抛异常必须被 try 捕获并记录告警。"""
    warnings: list[str] = []
    sink_id = logger.add(
        lambda msg: warnings.append(str(msg)),
        level="WARNING",
    )

    def _boom_timeout(timeout):
        raise RuntimeError("hot config corrupted")

    monkeypatch.setattr(callback_mod, "_resolve_timeout", _boom_timeout)
    try:
        await callback_mod.notify_callback("http://cb.test", "f1", "complete")
        await callback_mod.notify_analysis_task_callback("http://cb.test", "t1", "complete")
    finally:
        logger.remove(sink_id)

    assert len(warnings) == 2
    assert all("hot config corrupted" in msg for msg in warnings)


@pytest.mark.asyncio
async def test_run_analysis_orchestrator_flags_skip_complete_and_stage_done(monkeypatch):
    """run_analysis 在 emit_stage_done=False, mark_complete=False 时不改 progress 且不发 stage_done。"""
    callbacks: list[tuple[str | None, dict | None]] = []

    async def _fake_load(*args, **kwargs):
        return [], {}, {}, {}

    async def _fake_compute(*args, **kwargs):
        return []

    async def _fake_cb(url, fid, status, *, event=None, data=None):
        callbacks.append((event, data))

    class _NoWriteSession:
        def __init__(self):
            self.execute_calls = 0
            self.commit_calls = 0

        async def execute(self, *args, **kwargs):
            self.execute_calls += 1

        async def commit(self):
            self.commit_calls += 1

    monkeypatch.setattr(analysis_service, "_load_file_analysis_context", _fake_load)
    monkeypatch.setattr(analysis_service, "_compute_file_rules", _fake_compute)
    monkeypatch.setattr(analysis_service, "notify_callback", _fake_cb)

    sess = _NoWriteSession()
    summary = await analysis_service.run_analysis(
        "f1",
        sess,
        callback_url="http://cb.test",
        emit_stage_done=False,
        mark_complete=False,
    )

    assert summary == {"total": 0, "succeeded": 0, "failed": 0, "results": []}
    assert sess.execute_calls == 0
    assert sess.commit_calls == 0
    assert callbacks == []
