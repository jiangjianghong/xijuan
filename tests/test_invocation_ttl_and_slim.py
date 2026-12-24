"""Bug 45 回归测试：调用日志去重瘦身、槽位释放解耦、error 截断与热配置分批 TTL 清理。"""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from model.database import get_db
from model.tables import (
    AnalysisResult,
    AnalysisRule,
    AnalysisRuleVersion,
    AnalysisTask,
    ExtractionField,
    ExtractionResult,
    File,
    InvocationLog,
)
from service import invocation_log_service, retention_service
from service.pipeline_gate import pipeline_slot
from service.settings_service import (
    SettingsService,
    notify_config_swapped,
)
from utils.config import AppConfig, StorageConfig, get_config
from utils.concurrency import get_limiter
from utils.errors import MAX_MESSAGE_LENGTH
from utils.token_usage import record_token_usage

analysis_module = importlib.import_module("blue_print.analysis_router")
invocation_module = importlib.import_module("blue_print.invocation_router")


def _make_full_sqlite_session_factory(monkeypatch, *, include_file_tables: bool = False):
    """构建真实 SQLite 异步适配器，覆盖 InvocationLog / AnalysisTask（按需含 File 与结果表）。"""
    engine = create_engine("sqlite://")
    AnalysisTask.__table__.create(engine)
    InvocationLog.__table__.create(engine)
    if include_file_tables:
        # 仅在临时 SQLite 测试库内用原生 DDL 建表，避开 MySQL TINYINT/LONGTEXT/ENUM 方言差异，
        # 不修改任何全局 SQLAlchemy 编译器。
        with engine.begin() as conn:
            conn.exec_driver_sql(
                """
                CREATE TABLE files (
                    file_id TEXT PRIMARY KEY,
                    type_id TEXT NOT NULL DEFAULT 'default',
                    file_name TEXT NOT NULL,
                    file_size INTEGER DEFAULT 0,
                    parser TEXT,
                    mineru_task_id TEXT,
                    mineru_task_fingerprint TEXT,
                    input_params JSON,
                    config_snapshot JSON,
                    create_time DATETIME,
                    start_parsing_time DATETIME,
                    end_parsing_time DATETIME,
                    start_tableing_time DATETIME,
                    end_tableing_time DATETIME,
                    start_chunking_time DATETIME,
                    end_chunking_time DATETIME,
                    start_embedding_time DATETIME,
                    end_embedding_time DATETIME,
                    start_extracting_time DATETIME,
                    end_extracting_time DATETIME,
                    start_analyzing_time DATETIME,
                    end_analyzing_time DATETIME,
                    progress TEXT DEFAULT 'parsing',
                    retry_from_stage TEXT,
                    last_stable_progress TEXT,
                    lease_owner TEXT,
                    lease_expires_at DATETIME,
                    run_version INTEGER NOT NULL DEFAULT 0,
                    parsing_substage TEXT,
                    error TEXT,
                    updated_at DATETIME
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE extraction_field (
                    field_id TEXT PRIMARY KEY,
                    type_id TEXT NOT NULL DEFAULT 'default',
                    latest_version INTEGER NOT NULL DEFAULT 1,
                    default_version INTEGER,
                    field_name TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'text',
                    enabled INTEGER DEFAULT 1,
                    priority INTEGER DEFAULT 0
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE extraction_result (
                    file_id TEXT NOT NULL,
                    field_id TEXT NOT NULL,
                    field_version INTEGER,
                    extracted_value TEXT DEFAULT '',
                    reason TEXT,
                    source_refs JSON,
                    model_pages JSON,
                    token_usage JSON,
                    run_version INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (file_id, field_id)
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE analysis_rule (
                    rule_id TEXT PRIMARY KEY,
                    type_id TEXT NOT NULL DEFAULT 'default',
                    latest_version INTEGER NOT NULL DEFAULT 1,
                    default_version INTEGER,
                    rule_name TEXT NOT NULL,
                    rule_type TEXT NOT NULL DEFAULT 'judge',
                    expression TEXT NOT NULL DEFAULT '',
                    enabled INTEGER DEFAULT 1,
                    priority INTEGER DEFAULT 0
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE analysis_rule_version (
                    rule_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    name TEXT,
                    type_id TEXT NOT NULL DEFAULT 'default',
                    config JSON NOT NULL,
                    created_at DATETIME,
                    updated_at DATETIME,
                    PRIMARY KEY (rule_id, version)
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE analysis_result (
                    file_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    rule_version INTEGER,
                    result_value TEXT DEFAULT '',
                    input_values JSON,
                    reason TEXT,
                    source_refs JSON,
                    token_usage JSON,
                    run_version INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (file_id, rule_id)
                )
                """
            )

    sql_log: list[str] = []

    class SessionAdapter:
        async def __aenter__(self):
            self.session = Session(engine)
            return self

        async def __aexit__(self, *args):
            self.session.close()

        def add(self, obj):
            self.session.add(obj)

        async def execute(self, statement):
            sql_log.append(str(statement))
            return self.session.execute(statement)

        async def get(self, model, key):
            return self.session.get(model, key)

        async def commit(self):
            self.session.commit()

        async def rollback(self):
            self.session.rollback()

    monkeypatch.setattr(invocation_log_service, "get_session_factory", lambda: SessionAdapter)
    monkeypatch.setattr(retention_service, "get_session_factory", lambda: SessionAdapter)
    return engine, SessionAdapter, sql_log


def test_storage_config_ttl_defaults_and_bounds():
    """TTL 字段默认 0 关闭自动清理，并校验合法范围。"""
    cfg = StorageConfig()
    assert cfg.invocation_log_retention_days == 0
    assert cfg.analysis_task_retention_days == 0
    assert cfg.retention_batch_size == 500

    custom = StorageConfig(
        invocation_log_retention_days=30,
        analysis_task_retention_days=90,
        retention_batch_size=100,
    )
    assert custom.invocation_log_retention_days == 30
    assert custom.analysis_task_retention_days == 90
    assert custom.retention_batch_size == 100

    with pytest.raises(ValidationError):
        StorageConfig(invocation_log_retention_days=-1)
    with pytest.raises(ValidationError):
        StorageConfig(invocation_log_retention_days=3651)
    with pytest.raises(ValidationError):
        StorageConfig(analysis_task_retention_days=3651)
    with pytest.raises(ValidationError):
        StorageConfig(retention_batch_size=49)
    with pytest.raises(ValidationError):
        StorageConfig(retention_batch_size=5001)


def test_settings_service_and_ui_expose_storage_ttl_fields(tmp_path):
    """SettingsService 可热更写入 storage TTL 字段，且 settings.js 已暴露表单项。"""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "storage:\n  max_total_bytes: 0\n  max_retention_minutes: 0\n  cleanup_interval_minutes: 10\n",
        encoding="utf-8",
    )
    service = SettingsService(config_path=cfg_path)
    initial = service.read_public_config()
    assert initial["config"]["storage"]["invocation_log_retention_days"] == 0
    assert initial["config"]["storage"]["analysis_task_retention_days"] == 0
    assert initial["config"]["storage"]["retention_batch_size"] == 500

    saved_cfg, _limits, payload = service.persist_config_update(
        base_version=initial["version"],
        changes={
            "storage": {
                "invocation_log_retention_days": 30,
                "analysis_task_retention_days": 14,
                "retention_batch_size": 200,
            }
        },
        secrets={},
    )
    assert saved_cfg.storage.invocation_log_retention_days == 30
    assert payload["config"]["storage"]["analysis_task_retention_days"] == 14
    assert payload["config"]["storage"]["retention_batch_size"] == 200

    # 恢复进程内配置快照，防止污染其他测试
    from utils.config import reset_config

    reset_config()

    js_text = (Path(__file__).resolve().parent.parent / "ui" / "js" / "settings.js").read_text(
        encoding="utf-8"
    )
    for field in (
        "invocation_log_retention_days",
        "analysis_task_retention_days",
        "retention_batch_size",
    ):
        assert field in js_text


async def test_analysis_run_deduplicates_request_and_list_excludes_parameters(monkeypatch):
    """50 条大文本 item 请求只存 1 份脱敏请求体；列表 SQL 排除 parameters 且详情 biz_ids 截断 20。"""
    engine, session_factory, sql_log = _make_full_sqlite_session_factory(monkeypatch)
    try:
        app = FastAPI()
        app.include_router(analysis_module.router)
        app.include_router(invocation_module.router)

        async def db_override():
            async with session_factory() as session:
                yield session

        app.dependency_overrides[get_db] = db_override

        async def fake_run(*args, **kwargs):
            return {"total_items": 50, "items": []}

        monkeypatch.setattr(analysis_module, "_run_analysis_with_session", fake_run)

        big_text = "甲" * 2000
        payload = {
            "mode": "sync",
            "model_config": {"analysis": {"api_key": "top-secret-key", "model": "demo"}},
            "items": [
                {
                    "type_id": "contract",
                    "biz_id": f"biz-{i:03d}",
                    "rule_ids": ["r1", "r2"],
                    "field_values": {"text": big_text},
                }
                for i in range(50)
            ],
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/analysis/run", json=payload)
            assert resp.status_code == 200

            async with session_factory() as session:
                row = (await session.execute(select(InvocationLog))).scalar_one()
                log_id = row.log_id
                assert "raw_body" not in row.request_input
                assert "top-secret-key" not in json.dumps(row.request_input, ensure_ascii=False)
                assert row.request_input["body"]["model_config"]["analysis"]["api_key"] == "***"
                assert row.parameters == {
                    "mode": "sync",
                    "source": "values",
                    "item_count": 50,
                    "rule_count": 100,
                    "biz_ids_preview": [f"biz-{i:03d}" for i in range(20)],
                }
                # 体积远小于 3 份完整请求体（约 1/3）
                raw_size = len(json.dumps(payload, ensure_ascii=False))
                stored_size = len(
                    json.dumps(
                        {"request_input": row.request_input, "parameters": row.parameters},
                        ensure_ascii=False,
                    )
                )
                assert stored_size < raw_size * 1.2

            sql_log.clear()
            list_resp = await client.get("/invocations")
            assert list_resp.status_code == 200
            listing = list_resp.json()["data"]
            assert listing["total"] == 1
            item = listing["items"][0]
            assert "parameters" not in item
            assert "request_input" not in item
            assert "result" not in item
            assert item["biz_ids"] == []
            select_sql = next(sql for sql in sql_log if sql.startswith("SELECT invocation_log."))
            assert "invocation_log.parameters" not in select_sql
            assert "invocation_log.request_input" not in select_sql
            assert "invocation_log.result" not in select_sql

            # 详情接口兼容历史大 parameters，biz_ids 截断为前 20 个
            detail_resp = await client.get(f"/invocations/{log_id}")
            assert detail_resp.status_code == 200
            detail = detail_resp.json()["data"]
            assert detail["item_count"] == 50
            assert len(detail["biz_ids"]) == 20

            legacy_log_id = await invocation_log_service.create_log(
                kind="independent_analysis",
                status="complete",
                parameters={
                    "mode": "sync",
                    "items": [{"biz_id": f"old-{i:02d}"} for i in range(30)],
                },
                created_at=datetime.now(),
            )
            legacy_detail = (await client.get(f"/invocations/{legacy_log_id}")).json()["data"]
            assert legacy_detail["item_count"] == 30
            assert len(legacy_detail["biz_ids"]) == 20
            assert legacy_detail["biz_ids"][0] == "old-00"
            assert legacy_detail["biz_ids"][-1] == "old-19"
    finally:
        engine.dispose()


async def test_track_analysis_call_merges_token_usage_into_single_update(monkeypatch):
    """complete_analysis_log 合并 token_usage 到同一次 UPDATE，省掉多余往返。"""
    engine, session_factory, _sql_log = _make_full_sqlite_session_factory(monkeypatch)
    try:
        update_calls: list[dict] = []
        orig_update = invocation_log_service.update_log

        async def spy_update(log_id: str, **values):
            update_calls.append({"log_id": log_id, **values})
            await orig_update(log_id, **values)

        monkeypatch.setattr(invocation_log_service, "update_log", spy_update)
        log_id = await invocation_log_service.create_log(
            kind="independent_analysis", status="queued", created_at=datetime.now()
        )
        async with invocation_log_service.track_analysis_call(log_id):
            record_token_usage(
                "chat", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            )
            await invocation_log_service.complete_analysis_log(
                log_id, {"total_items": 1, "items": []}
            )

        # 仅 2 次 UPDATE：running + 完成（合并 token_usage），不再有第 3 次补写
        assert len(update_calls) == 2
        assert update_calls[0]["status"] == "running"
        assert update_calls[1]["status"] == "complete"
        assert update_calls[1]["actual_total_tokens"] == 15
        assert update_calls[1]["actual_calls"] == 1

        async with session_factory() as session:
            row = await session.get(InvocationLog, log_id)
            assert row.actual_total_tokens == 15
            assert row.token_usage["actual"]["total_tokens"] == 15
    finally:
        engine.dispose()


async def test_error_fields_are_truncated_to_4000_chars(monkeypatch):
    """create_log / update_log / track_analysis_call / finalize_file_log 写入 error 均截断至 4000。"""
    engine, session_factory, _sql_log = _make_full_sqlite_session_factory(monkeypatch)
    try:
        huge = "E" * 10000
        lid1 = await invocation_log_service.create_log(
            kind="independent_analysis", status="failed", error=huge, created_at=datetime.now()
        )
        lid2 = await invocation_log_service.create_log(
            kind="independent_analysis", status="queued", created_at=datetime.now()
        )
        with pytest.raises(RuntimeError):
            async with invocation_log_service.track_analysis_call(lid2):
                raise RuntimeError(huge)

        lid3 = await invocation_log_service.create_log(
            kind="file_parse", status="running", file_id="f-err", created_at=datetime.now()
        )
        await invocation_log_service.finalize_file_log(
            lid3,
            "f-err",
            error=huge,
            summary={"progress": "parsing_failed", "type_id": "default"},
        )

        async with session_factory() as session:
            for lid in (lid1, lid2, lid3):
                row = await session.get(InvocationLog, lid)
                assert row.error is not None
                assert len(row.error) == MAX_MESSAGE_LENGTH
                assert row.error.endswith("...(已截断)")
    finally:
        engine.dispose()


async def test_finalize_file_log_decoupled_from_pipeline_slot(monkeypatch):
    """mock finalize_file_log 延迟 500ms 时，退出 pipeline_slot 后 active 立刻归 0。"""
    started = asyncio.Event()
    finished = asyncio.Event()
    captured: dict = {}

    async def noop_update(log_id, **values):
        return None

    async def slow_finalize(log_id, file_id, error=None, *, token_usage=None, run_version=None, summary=None):
        captured.update(
            log_id=log_id,
            file_id=file_id,
            error=error,
            run_version=run_version,
            summary=summary,
        )
        started.set()
        await asyncio.sleep(0.5)
        finished.set()

    monkeypatch.setattr(invocation_log_service, "safe_update_log", noop_update)
    monkeypatch.setattr(invocation_log_service, "finalize_file_log", slow_finalize)

    limiter = get_limiter("global_pipeline", 1)
    t0 = time.monotonic()
    async with pipeline_slot("file-slot-1", limit=1, file_name="demo.pdf"):
        async with invocation_log_service.track_file_call(
            "log-slot-1",
            "file-slot-1",
            SimpleNamespace(),
            run_version=7,
            summary={"progress": "complete"},
        ):
            pass
    elapsed = time.monotonic() - t0
    assert limiter.snapshot()["active"] == 0
    assert elapsed < 0.2
    assert not finished.is_set()

    await invocation_log_service.wait_pending_file_log_finalizers(timeout=2.0)
    assert started.is_set() and finished.is_set()
    assert captured["run_version"] == 7
    assert captured["summary"] == {"progress": "complete"}


async def test_finalize_file_log_single_file_query_and_run_version_guard(monkeypatch):
    """未传 summary 时仅查 1 次 File；run_version 不一致时跳过跨版本结果快照。"""
    engine, session_factory, sql_log = _make_full_sqlite_session_factory(
        monkeypatch, include_file_tables=True
    )
    try:
        now = datetime.now()
        async with session_factory() as session:
            session.add(
                File(
                    file_id="f-ver",
                    type_id="default",
                    file_name="demo.pdf",
                    file_size=123,
                    progress="complete",
                    run_version=3,
                    config_snapshot={"fields": [], "rules": []},
                    start_parsing_time=now - timedelta(seconds=2),
                    end_parsing_time=now - timedelta(seconds=1),
                )
            )
            session.add(
                ExtractionResult(
                    file_id="f-ver",
                    field_id="amt",
                    field_version=1,
                    extracted_value="100",
                    run_version=3,
                )
            )
            session.add(
                AnalysisResult(
                    file_id="f-ver",
                    rule_id="r1",
                    rule_version=1,
                    result_value="ok",
                    run_version=3,
                )
            )
            session.add(
                InvocationLog(log_id="log-match", kind="file_parse", status="running", file_id="f-ver")
            )
            session.add(
                InvocationLog(log_id="log-stale", kind="file_parse", status="running", file_id="f-ver")
            )
            await session.commit()

        sql_log.clear()
        await invocation_log_service.finalize_file_log("log-match", "f-ver", run_version=3)
        file_selects = [s for s in sql_log if s.startswith("SELECT files.")]
        assert len(file_selects) == 1

        # 旧执行版本 2 收尾时，不得把第 3 轮结果写进旧日志
        await invocation_log_service.finalize_file_log("log-stale", "f-ver", run_version=2)

        async with session_factory() as session:
            matched = await session.get(InvocationLog, "log-match")
            stale = await session.get(InvocationLog, "log-stale")
            assert matched.status == "complete"
            assert matched.result["extraction"][0]["extracted_value"] == "100"
            assert matched.result["analysis"][0]["result_value"] == "ok"
            assert stale.status == "failed"
            assert stale.result is None
            assert "新一轮" in (stale.error or "")
    finally:
        engine.dispose()


async def test_cleanup_expired_db_records_respects_default_zero_and_batches(monkeypatch):
    """默认 0 不删除；开启后分批短事务只删终态过期记录，保留未过期与活跃记录。"""
    engine, session_factory, _sql_log = _make_full_sqlite_session_factory(monkeypatch)
    try:
        now = datetime.now()
        old = now - timedelta(days=8)
        recent = now - timedelta(days=6)

        async with session_factory() as session:
            for i in range(5):
                st = ("complete", "partial_failed", "failed")[i % 3]
                session.add(InvocationLog(log_id=f"inv-old-{i}", kind="independent_analysis", status=st, created_at=old))
            session.add(InvocationLog(log_id="inv-old-running", kind="independent_analysis", status="running", created_at=old))
            session.add(InvocationLog(log_id="inv-old-queued", kind="independent_analysis", status="queued", created_at=old))
            session.add(InvocationLog(log_id="inv-recent", kind="independent_analysis", status="complete", created_at=recent))

            for i, st in enumerate(("complete", "failed", "analysis_failed", "complete")):
                session.add(AnalysisTask(task_id=f"task-old-{i}", status=st, created_at=old))
            session.add(AnalysisTask(task_id="task-old-analyzing", status="analyzing", created_at=old))
            session.add(AnalysisTask(task_id="task-old-queued", status="queued", created_at=old))
            session.add(AnalysisTask(task_id="task-old-partial", status="partial_failed", created_at=old))
            session.add(AnalysisTask(task_id="task-recent", status="complete", created_at=recent))
            await session.commit()

        cfg = get_config().storage
        monkeypatch.setattr(cfg, "invocation_log_retention_days", 0)
        monkeypatch.setattr(cfg, "analysis_task_retention_days", 0)
        assert await retention_service.cleanup_expired_db_records() == {
            "invocation_log": 0,
            "analysis_task": 0,
        }

        sleeps: list[float] = []
        orig_sleep = asyncio.sleep

        async def spy_sleep(delay):
            sleeps.append(delay)
            await orig_sleep(0)

        monkeypatch.setattr(cfg, "invocation_log_retention_days", 7)
        monkeypatch.setattr(cfg, "analysis_task_retention_days", 7)
        monkeypatch.setattr(cfg, "retention_batch_size", 2)
        monkeypatch.setattr(retention_service.asyncio, "sleep", spy_sleep)

        res = await retention_service.cleanup_expired_db_records()
        assert res == {"invocation_log": 5, "analysis_task": 4}
        assert len(sleeps) >= 3  # invocation_log 2 批间歇 + analysis_task 批间歇

        async with session_factory() as session:
            inv_ids = {r for r in (await session.execute(select(InvocationLog.log_id))).scalars().all()}
            task_ids = {r for r in (await session.execute(select(AnalysisTask.task_id))).scalars().all()}
            assert inv_ids == {"inv-old-running", "inv-old-queued", "inv-recent"}
            assert task_ids == {"task-old-analyzing", "task-old-queued", "task-old-partial", "task-recent"}
    finally:
        engine.dispose()


async def test_retention_loop_hot_reload_wakeup_cross_thread(monkeypatch):
    """cleanup_interval_minutes=60 休眠中跨线程热更 storage TTL，<1s 立即唤醒并清理过期日志。"""
    engine, session_factory, _sql_log = _make_full_sqlite_session_factory(monkeypatch)
    try:
        now = datetime.now()
        async with session_factory() as session:
            session.add(
                InvocationLog(
                    log_id="inv-8d-done",
                    kind="independent_analysis",
                    status="complete",
                    created_at=now - timedelta(days=8),
                )
            )
            session.add(
                InvocationLog(
                    log_id="inv-8d-running",
                    kind="independent_analysis",
                    status="running",
                    created_at=now - timedelta(days=8),
                )
            )
            session.add(
                InvocationLog(
                    log_id="inv-6d-done",
                    kind="independent_analysis",
                    status="complete",
                    created_at=now - timedelta(days=6),
                )
            )
            await session.commit()

        cfg = get_config()
        monkeypatch.setattr(cfg.storage, "max_total_bytes", 0)
        monkeypatch.setattr(cfg.storage, "max_retention_minutes", 0)
        monkeypatch.setattr(cfg.storage, "cleanup_interval_minutes", 60)
        monkeypatch.setattr(cfg.storage, "invocation_log_retention_days", 0)
        monkeypatch.setattr(cfg.storage, "analysis_task_retention_days", 0)

        cleaned_event = asyncio.Event()
        orig_cleanup = retention_service.cleanup_expired_db_records

        async def wrapped_cleanup():
            out = await orig_cleanup()
            if out["invocation_log"] == 1:
                cleaned_event.set()
            return out

        async def noop_enforce(session):
            return None

        monkeypatch.setattr(retention_service, "enforce_pdf_retention", noop_enforce)
        monkeypatch.setattr(retention_service, "cleanup_expired_db_records", wrapped_cleanup)

        loop_task = asyncio.create_task(retention_service.retention_loop())
        await asyncio.sleep(0.05)  # 确保循环已进入 asyncio.wait_for 休眠

        # 模拟工作线程热更非 storage 组（不应唤醒），再变更 storage 组（应立即唤醒）
        non_storage_cfg = cfg.model_copy(
            update={
                "extraction": cfg.extraction.model_copy(
                    update={"temperature": cfg.extraction.temperature + 0.1}
                )
            }
        )
        t_non = threading.Thread(target=lambda: notify_config_swapped(non_storage_cfg))
        t_non.start()
        t_non.join(timeout=2.0)
        await asyncio.sleep(0.05)
        assert not cleaned_event.is_set()

        t0 = time.monotonic()
        new_cfg = AppConfig(
            storage={
                "max_total_bytes": 0,
                "max_retention_minutes": 0,
                "cleanup_interval_minutes": 1,
                "invocation_log_retention_days": 7,
                "analysis_task_retention_days": 0,
                "retention_batch_size": 500,
            }
        )
        monkeypatch.setattr(cfg.storage, "cleanup_interval_minutes", 1)
        monkeypatch.setattr(cfg.storage, "invocation_log_retention_days", 7)

        def _swap_in_thread():
            notify_config_swapped(new_cfg)

        worker = threading.Thread(target=_swap_in_thread)
        worker.start()
        worker.join(timeout=2.0)

        await asyncio.wait_for(cleaned_event.wait(), timeout=1.0)
        assert (time.monotonic() - t0) < 1.0

        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task

        async with session_factory() as session:
            remaining = {
                r for r in (await session.execute(select(InvocationLog.log_id))).scalars().all()
            }
            assert remaining == {"inv-8d-running", "inv-6d-done"}
    finally:
        engine.dispose()
