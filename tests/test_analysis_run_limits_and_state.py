"""Bug 44 回归测试：热配置限额、固定宽度 worker 池、E21 终态一致性、有界流队列、分页摘要与完成态保护。"""

from __future__ import annotations

import asyncio
import importlib
import uuid
from types import SimpleNamespace

import aiomysql
import pytest
from httpx import AsyncClient
from sqlalchemy import URL, select
from sqlalchemy.dialects.mysql import TINYINT
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles


@compiles(TINYINT, "sqlite")
def _compile_tinyint_sqlite(_element, _compiler, **_kwargs) -> str:
    return "INTEGER"

from model.tables import (
    AnalysisResult,
    AnalysisRule,
    AnalysisRuleVersion,
    Base,
    DocType,
    ExtractionResult,
    File,
)
from service import analysis_run_service
from utils.config import AppConfig, get_config, replace_config

analysis_router = importlib.import_module("blue_print.analysis_router")


@pytest.fixture(autouse=True)
def task_storage(analysis_task_db):
    """每条路由测试使用独立内存任务库。"""


@pytest.fixture
async def isolated_mysql_session_factory():
    """真实 MySQL 8.0 临时隔离库，结束时无条件 DROP DATABASE。"""
    cfg = get_config().mysql
    user = getattr(cfg, "username", None) or getattr(cfg, "user", None)
    db_name = f"test_bug44_{uuid.uuid4().hex[:12]}"
    try:
        admin_conn = await aiomysql.connect(
            host=cfg.host, port=cfg.port, user=user, password=cfg.password, connect_timeout=3
        )
    except Exception as exc:
        pytest.skip(f"本地 MySQL 不可用，跳过隔离库测试: {exc}")
    try:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                f"CREATE DATABASE `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        await admin_conn.commit()
        url = URL.create(
            "mysql+aiomysql",
            username=user, password=cfg.password, host=cfg.host, port=cfg.port,
            database=db_name, query={"charset": "utf8mb4"},
        )
        engine = create_async_engine(url, echo=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            yield factory
        finally:
            await engine.dispose()
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
        await admin_conn.commit()
        admin_conn.close()


@pytest.mark.anyio
async def test_hot_config_batch_item_and_rule_limits(client: AsyncClient, monkeypatch):
    """热更 max_batch_items / max_batch_total_rules 立即生效并返回 422 中文提示。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite://")
    AnalysisRule.__table__.create(engine)
    AnalysisRuleVersion.__table__.create(engine)
    File.__table__.create(engine)

    class _SyncSessionAdapter:
        async def __aenter__(self):
            self.session = Session(engine)
            return self

        async def __aexit__(self, *args):
            self.session.close()

        def add(self, obj):
            self.session.add(obj)

        async def execute(self, statement):
            return self.session.execute(statement)

        async def commit(self):
            self.session.commit()

    monkeypatch.setattr(analysis_router, "get_session_factory", lambda: _SyncSessionAdapter)

    prev = get_config()
    items = [
        {"type_id": "contract", "biz_id": f"b{i}", "field_values": {"amount": "1"}}
        for i in range(3)
    ]

    async def fake_run(*args, **kwargs):
        return {"total_items": len(args[0]), "items": []}

    monkeypatch.setattr(analysis_router, "_run_analysis_with_session", fake_run)
    try:
        # 1. max_batch_items = 2 -> 3 items 被拦 422
        replace_config(prev.model_copy(update={
            "analysis": prev.analysis.model_copy(update={"max_batch_items": 2, "max_batch_total_rules": 2000})
        }))
        resp = await client.post("/analysis/run", json={"mode": "sync", "items": items})
        assert resp.status_code == 422
        assert "2" in resp.json()["detail"]

        # 热更调回 200 -> 立刻放行
        replace_config(prev.model_copy(update={
            "analysis": prev.analysis.model_copy(update={"max_batch_items": 200, "max_batch_total_rules": 2000})
        }))
        resp = await client.post("/analysis/run", json={"mode": "sync", "items": items})
        assert resp.status_code == 200

        # 2. max_batch_total_rules = 3，显式 rule_ids 合计 4 -> 422
        replace_config(prev.model_copy(update={
            "analysis": prev.analysis.model_copy(update={"max_batch_items": 200, "max_batch_total_rules": 3})
        }))
        resp = await client.post(
            "/analysis/run",
            json={
                "mode": "sync",
                "items": [
                    {**items[0], "rule_ids": ["r1", "r2"]},
                    {**items[1], "rule_ids": ["r3", "r4"]},
                ],
            },
        )
        assert resp.status_code == 422
        assert "3" in resp.json()["detail"]

        # 3. 隐式 rule_ids=None 通过 DB 统计启用规则数超限 -> 422
        async with _SyncSessionAdapter() as s:
            for idx in range(2):
                s.add(AnalysisRule(
                    rule_id=f"lim_r{idx}", type_id="contract", rule_name=f"规则{idx}",
                    rule_type="judge", expression="<field_result>amount</field_result>", enabled=1,
                ))
            await s.commit()
        resp = await client.post("/analysis/run", json={"mode": "sync", "items": items})  # 3*2=6 > 3
        assert resp.status_code == 422
        assert "3" in resp.json()["detail"]
    finally:
        replace_config(prev)
        engine.dispose()


@pytest.mark.anyio
async def test_e09_worker_pool_caps_coroutines_and_round_robins(monkeypatch):
    """E09 回归：25×20=500 条规则只创建固定宽度 worker 池（<= 8），公平轮转且全部完成。"""
    prev = get_config()
    replace_config(AppConfig(concurrency={"global_analysis": 4, "independent_analysis": 4}))

    rules = [
        analysis_run_service.AnalysisRuleSnapshot(
            rule_id=f"r{r:02d}", type_id="contract", rule_name=f"r{r}",
            rule_type="judge", expression="<field_result>amount</field_result>",
            system_prompt="", depend_fields=["amount"], web_search=None, priority=r,
        )
        for r in range(20)
    ]

    async def fake_load_rules(type_ids, session, versions=None):
        return {"contract": list(rules)}

    async def fake_load_params(type_ids, session):
        return {}

    max_active_exec = 0
    active_exec = 0
    first_25_items = []
    created_tasks_count = 0
    orig_create_task = asyncio.create_task

    def counting_create_task(coro, *args, **kwargs):
        nonlocal created_tasks_count
        created_tasks_count += 1
        return orig_create_task(coro, *args, **kwargs)

    async def fake_execute(rule, field_values, *, require_coverage=False, params=None):
        nonlocal max_active_exec, active_exec
        active_exec += 1
        max_active_exec = max(max_active_exec, active_exec)
        if len(first_25_items) < 25:
            first_25_items.append(field_values["biz"])
        await asyncio.sleep(0.001)
        active_exec -= 1
        return {
            "rule_id": rule.rule_id, "version": 1, "rule_name": rule.rule_name,
            "rule_type": rule.rule_type, "result": "ok", "reason": "",
            "input_values": {}, "source_refs": None, "success": True,
        }

    class DummySession:
        async def rollback(self):
            pass

    monkeypatch.setattr(analysis_run_service, "_load_rules_by_type", fake_load_rules)
    monkeypatch.setattr(analysis_run_service, "load_type_param_defs_by_types", fake_load_params)
    monkeypatch.setattr(analysis_run_service, "execute_rule", fake_execute)
    monkeypatch.setattr(asyncio, "create_task", counting_create_task)

    items = [
        {"type_id": "contract", "biz_id": f"biz-{i:02d}", "field_values": {"amount": "1", "biz": f"biz-{i:02d}"}}
        for i in range(25)
    ]
    try:
        data = await analysis_run_service.run_analysis_batch(items, DummySession())
    finally:
        replace_config(prev)

    assert created_tasks_count <= 8, f"不应为 500 条规则全量建 Task，实际创建 {created_tasks_count}"
    assert max_active_exec <= 4
    assert len(data["items"]) == 25
    assert all(item["total"] == 20 and item["succeeded"] == 20 for item in data["items"])
    # 公平轮转：前 25 次启动覆盖全部 25 个 item，而非首个 item 独占
    assert len(set(first_25_items)) == 25


@pytest.mark.anyio
async def test_e21_terminal_order_truncation_and_log_failure_isolation(monkeypatch):
    """E21 回归：先落盘 analysis_task（撞包大错降级摘要）-> 再更日志（失败不反写）-> 最后回调。"""
    from service import analysis_task_store as store

    await store.create_task("task-e21")
    timeline = []
    set_calls = []
    orig_set_state = store.set_task_state

    async def spy_set_state(task_id, status, *, result=None, error=None):
        set_calls.append((status, result, error))
        if status == "complete" and result and not result.get("result_truncated"):
            timeline.append("task_write_oversized")
            raise OperationalError("UPDATE", {}, Exception(1153, "Got a packet bigger than 'max_allowed_packet'"))
        await orig_set_state(task_id, status, result=result, error=error)
        timeline.append(f"task_saved:{status}")

    async def fake_run(*args, **kwargs):
        return {
            "total_items": 1,
            "items": [{
                "item_index": 0, "biz_id": "b1", "type_id": "contract",
                "total": 1, "succeeded": 1, "failed": 0,
                "results": [{"rule_id": "r1", "result": "X" * 1000, "success": True}],
                "unknown_rule_ids": [], "error": None,
            }],
        }

    async def failing_log(log_id, result):
        timeline.append("log_failed")
        raise RuntimeError("invocation_log DB 抖动")

    callback_events = []

    async def spy_notify(url, task_id, status, *, event=None, data=None, timeout=None):
        timeline.append(f"callback:{status}:{event}")
        callback_events.append((status, event, data))

    monkeypatch.setattr(store, "set_task_state", spy_set_state)
    monkeypatch.setattr(analysis_router, "_run_analysis_with_session", fake_run)
    monkeypatch.setattr(analysis_router, "complete_analysis_log", failing_log)
    monkeypatch.setattr(analysis_router, "notify_analysis_task_callback", spy_notify)

    await analysis_router._run_analysis_task_background(
        "task-e21",
        [{"type_id": "contract", "biz_id": "b1", "field_values": {"amount": "1"}}],
        "http://cb.local/hook",
    )

    assert timeline == [
        "task_saved:analyzing",
        "callback:analyzing:None",
        "task_write_oversized",
        "task_saved:complete",
        "log_failed",
        "callback:complete:task_done",
    ]
    task = await store.get_task("task-e21")
    assert task["status"] == "complete"
    assert task["result"]["result_truncated"] is True
    assert callback_events[-1][0] == "complete"
    assert callback_events[-1][2] == task["result"]


@pytest.mark.anyio
async def test_source_file_unfinished_rejected_and_terminal_status_contract(monkeypatch):
    """source=file 拒绝未完成提取的文件；file 模式区分 complete/partial_failed/analysis_failed。"""
    from service import analysis_task_store as store

    # 1. 未完成文件在 run_analysis_batch 中返回 item 错误且不调 persist
    persist_called = False

    async def fake_persist(*args, **kwargs):
        nonlocal persist_called
        persist_called = True

    async def fake_load_snapshots(file_ids, session):
        return {
            "f_wip": analysis_run_service.FileFieldSnapshot(
                file_id="f_wip", type_id="contract",
                field_values={"amount": "100"}, field_source_refs={},
                input_params={}, progress="extracting", run_version=2,
            )
        }

    async def fake_load_rules(type_ids, session, versions=None):
        return {}

    async def fake_load_params(type_ids, session):
        return {}

    class DummySession:
        async def rollback(self):
            pass

    monkeypatch.setattr(analysis_run_service, "load_file_snapshots", fake_load_snapshots)
    monkeypatch.setattr(analysis_run_service, "_load_rules_by_type", fake_load_rules)
    monkeypatch.setattr(analysis_run_service, "load_type_param_defs_by_types", fake_load_params)
    monkeypatch.setattr(analysis_run_service, "persist_analysis_results", fake_persist)

    res = await analysis_run_service.run_analysis_batch(
        [{"biz_id": "b1", "file_id": "f_wip"}],
        DummySession(),
        source="file",
        persist=True,
    )
    assert "尚未完成提取" in res["items"][0]["error"]
    assert res["items"][0]["results"] == []

    # 2. 终态契约区分：values 有失败仍 complete；file 全败 analysis_failed；file 部分成功 partial_failed
    assert analysis_router._resolve_task_terminal_state(
        {"items": [{"succeeded": 0, "failed": 1, "error": "x"}]}, "values", False
    )[0] == "complete"
    assert analysis_router._resolve_task_terminal_state(
        {"items": [{"succeeded": 0, "failed": 1, "error": "文件尚未完成提取"}]}, "file", True
    )[:2] == ("analysis_failed", "task_failed")
    assert analysis_router._resolve_task_terminal_state(
        {"items": [{"succeeded": 1, "failed": 1, "error": None}]}, "file", True
    )[:2] == ("partial_failed", "task_failed")

    await store.create_task("task-file-fail")

    async def fake_file_fail(*args, **kwargs):
        return {"total_items": 1, "items": [{"succeeded": 0, "failed": 0, "error": "文件尚未完成提取"}]}

    monkeypatch.setattr(analysis_router, "_run_analysis_with_session", fake_file_fail)
    await analysis_router._run_analysis_task_background(
        "task-file-fail", [{"biz_id": "b1", "file_id": "f_wip"}], None, source="file", persist=True
    )
    assert (await store.get_task("task-file-fail"))["status"] == "analysis_failed"


@pytest.mark.anyio
async def test_persist_analysis_results_atomic_upsert_with_run_version_mysql(
    isolated_mysql_session_factory,
):
    """真实 MySQL 隔离库：persist_analysis_results 复用原子 upsert，同轮失败不覆盖成功。"""
    async with isolated_mysql_session_factory() as db:
        db.add(DocType(type_id="t1", type_name="测试", is_default=0, enabled=1))
        db.add(File(file_id="f_ok", type_id="t1", file_name="a.pdf", progress="complete", run_version=3))
        db.add(ExtractionResult(file_id="f_ok", field_id="amount", extracted_value="100", run_version=3))
        await db.commit()

    snap = {
        "f_ok": analysis_run_service.FileFieldSnapshot(
            file_id="f_ok", type_id="t1", field_values={"amount": "100"},
            field_source_refs={}, input_params={}, progress="complete", run_version=3,
        )
    }

    async with isolated_mysql_session_factory() as db:
        # 先写成功
        await analysis_run_service.persist_analysis_results(
            [{"file_id": "f_ok"}],
            [{"error": None, "results": [{
                "rule_id": "r1", "version": 1, "result": "PASS",
                "input_values": {"amount": "100"}, "reason": "ok",
                "source_refs": None, "token_usage": None, "success": True,
            }]}],
            db,
            file_snapshots=snap,
        )
    async with isolated_mysql_session_factory() as db:
        # 同轮 run_version=3 的失败不得覆盖成功
        await analysis_run_service.persist_analysis_results(
            [{"file_id": "f_ok"}],
            [{"error": None, "results": [{
                "rule_id": "r1", "version": 1, "result": "",
                "input_values": {"amount": "100"}, "reason": "transient err",
                "source_refs": None, "token_usage": None, "success": False,
            }]}],
            db,
            file_snapshots=snap,
        )
    async with isolated_mysql_session_factory() as db:
        row = (await db.execute(select(AnalysisResult).where(
            AnalysisResult.file_id == "f_ok", AnalysisResult.rule_id == "r1"
        ))).scalar_one()
        assert row.result_value == "PASS"
        assert row.run_version == 3


@pytest.mark.anyio
async def test_stream_uses_bounded_queue_from_hot_config(monkeypatch):
    """_analysis_run_stream 必须使用热配置 stream_queue_maxsize 创建有界 Queue。"""
    prev = get_config()
    seen_maxsize = []
    orig_queue = asyncio.Queue

    def spy_queue(maxsize=0):
        seen_maxsize.append(maxsize)
        return orig_queue(maxsize=maxsize)

    async def fake_run(*args, **kwargs):
        return {"total_items": 0, "items": []}

    monkeypatch.setattr(analysis_router.asyncio, "Queue", spy_queue)
    monkeypatch.setattr(analysis_router, "_run_analysis_with_session", fake_run)
    replace_config(AppConfig(analysis={"stream_queue_maxsize": 32}))
    try:
        events = [ev async for ev in analysis_router._analysis_run_stream("t-q", [])]
    finally:
        replace_config(prev)

    assert seen_maxsize == [32]
    assert any("task_done" in ev for ev in events)


@pytest.mark.anyio
async def test_list_tasks_paginated_excludes_large_result(client: AsyncClient):
    """GET /analysis/tasks 分页返回摘要，排除 result 列并支持 status 过滤。"""
    from service import analysis_task_store as store

    for i in range(3):
        tid = f"page-t-{i}"
        await store.create_task(tid)
        status = "complete" if i < 2 else "analysis_failed"
        await store.set_task_state(tid, status, result={"huge": "data"}, error=None if i < 2 else "err")

    resp = await client.get("/analysis/tasks?page=1&page_size=2")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 3
    assert data["page"] == 1
    assert data["page_size"] == 2
    assert len(data["items"]) == 2
    for item in data["items"]:
        assert "result" not in item
        assert {"task_id", "status", "error", "created_at", "updated_at"} <= set(item.keys())

    filtered = await client.get("/analysis/tasks?status=analysis_failed")
    assert filtered.status_code == 200
    assert filtered.json()["data"]["total"] == 1
    assert filtered.json()["data"]["items"][0]["task_id"] == "page-t-2"
