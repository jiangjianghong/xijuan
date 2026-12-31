"""Bug 25 回归测试：MinerU 异步提交轮询解耦、副状态兼容与双 poller 防重拉。"""

from __future__ import annotations

import asyncio
import importlib
import json
import secrets
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model import database
from model.database import build_mysql_url
from model.tables import Base, DocType, File as FileModel, FileContent
from service import (
    lease_service,
    mineru_client,
    mineru_poller,
    parse_service,
    pipeline_gate,
    pipeline_service,
    stage_status,
    upload_budget,
)
from service.mineru_client import DeferredRemoteParsing, compute_mineru_task_fingerprint
from utils import concurrency, vl_client
from utils.concurrency import clear_limiters, get_limiter
from utils.config import MineruConfig, get_config

file_router = importlib.import_module("blue_print.file_router")


class _MockResponse:
    def __init__(self, status_code=200, json_data=None, headers=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        if not (200 <= self.status_code < 300):
            req = httpx.Request("GET", "http://mineru.b25.test")
            resp = httpx.Response(self.status_code, request=req, text=self.text)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

    def json(self):
        return self._json_data


class _FakePollClient:
    def __init__(self, get_handler):
        self._get_handler = get_handler

    async def get(self, url, timeout=None):
        return await self._get_handler(url, timeout=timeout)


def _install_mineru_client(monkeypatch, post_handler, get_handler=None):
    class _RouterClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, files=None, data=None, timeout=None):
            return await post_handler(url, files=files, data=data, timeout=timeout)

        async def get(self, url, timeout=None):
            if get_handler is None:
                raise AssertionError(f"解耦提交阶段不应直接轮询 GET {url}")
            return await get_handler(url, timeout=timeout)

    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", _RouterClient)


@pytest.fixture
async def isolated_mysql_db(monkeypatch, tmp_path):
    """在本地 MySQL 创建隔离临时库，结束后彻底清理。"""
    temp_db = f"xijuan_test_b25_{secrets.token_hex(4)}"
    cfg = deepcopy(get_config())
    cfg.mysql.database = temp_db
    cfg.mineru.request_mode = "async"
    cfg.mineru.base_url = "http://mineru.b25.test"
    cfg.mineru.backend = "pipeline"
    cfg.mineru.queue_width = 1
    cfg.mineru.max_remote_inflight = None
    cfg.mineru.submit_concurrency = 1
    cfg.mineru.coordinator_poll_seconds = 3.0
    cfg.concurrency.global_pipeline = 2

    monkeypatch.setattr(parse_service, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline_service, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline_gate, "get_config", lambda: cfg)
    monkeypatch.setattr(mineru_client, "get_config", lambda: cfg)
    monkeypatch.setattr(mineru_poller, "get_config", lambda: cfg)
    monkeypatch.setattr(file_router, "get_config", lambda: cfg)
    monkeypatch.setattr(lease_service, "get_config", lambda: cfg)
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    clear_limiters()
    mineru_poller.clear_poller_state()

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
            pool_size=10,
            max_overflow=6,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False
        )
        monkeypatch.setattr(database, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(parse_service, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(mineru_poller, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(stage_status, "get_session_factory", lambda: temp_factory)
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with temp_factory() as s:
            s.add(
                DocType(
                    type_id="default",
                    type_name="默认类型",
                    is_default=1,
                    enabled=1,
                    enable_embedding=0,
                )
            )
            await s.commit()
        yield temp_factory, cfg, tmp_path
    finally:
        mineru_poller.clear_poller_state()
        clear_limiters()
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


def test_mineru_config_decouple_defaults_and_bounds():
    cfg = MineruConfig()
    assert cfg.max_remote_inflight is None
    assert cfg.submit_concurrency == 1
    assert cfg.coordinator_poll_seconds == 3.0
    assert parse_service.resolve_max_remote_inflight(cfg) == cfg.queue_width == 1

    cfg_custom = MineruConfig(queue_width=2, max_remote_inflight=None)
    assert parse_service.resolve_max_remote_inflight(cfg_custom) == 2

    cfg_explicit = MineruConfig(queue_width=1, max_remote_inflight=4)
    assert parse_service.resolve_max_remote_inflight(cfg_explicit) == 4

    with pytest.raises(ValidationError):
        MineruConfig(max_remote_inflight=0)
    with pytest.raises(ValidationError):
        MineruConfig(submit_concurrency=0)
    with pytest.raises(ValidationError):
        MineruConfig(coordinator_poll_seconds=0.5)
    with pytest.raises(ValidationError):
        MineruConfig(coordinator_poll_seconds=31.0)


@pytest.mark.asyncio
async def test_default_max_remote_inflight_inherits_queue_width(isolated_mysql_db, monkeypatch):
    """未显式设置 max_remote_inflight 时，远端活跃任务严格受限于 queue_width（默认 1）。"""
    sf, cfg, tmp_path = isolated_mysql_db
    assert cfg.mineru.max_remote_inflight is None
    assert cfg.mineru.queue_width == 1

    submitted_order: list[str] = []

    async def fake_post(url, files=None, data=None, timeout=None):
        task_id = f"task-{len(submitted_order) + 1}"
        submitted_order.append(task_id)
        return _MockResponse(200, {"task_id": task_id})

    _install_mineru_client(monkeypatch, fake_post)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    async with sf() as s:
        s.add_all(
            [
                FileModel(file_id="f-limit-1", type_id="default", file_name="a.pdf", progress="queued"),
                FileModel(file_id="f-limit-2", type_id="default", file_name="b.pdf", progress="queued"),
            ]
        )
        await s.commit()

    # 第一个提交立即成功并进入 remote_polling
    async with sf() as s1:
        res1 = await parse_service.parse_file(
            "a.pdf", b"%PDF-1", "f-limit-1", s1, defer_remote_polling=True
        )
    assert isinstance(res1, DeferredRemoteParsing)
    assert res1.task_id == "task-1"

    # 第二个提交因活跃数 1 == queue_width(1) 必须阻塞等待，不得超发
    async def _submit_second():
        async with sf() as s2:
            return await parse_service.parse_file(
                "b.pdf", b"%PDF-2", "f-limit-2", s2, defer_remote_polling=True
            )

    t2 = asyncio.create_task(_submit_second())
    await asyncio.sleep(0.35)
    assert not t2.done()
    assert submitted_order == ["task-1"]

    # 第一个完成离开 remote_polling 后，第二个立刻被放行提交
    async with sf() as s:
        row1 = await s.get(FileModel, "f-limit-1")
        row1.progress = "tableing"
        row1.parsing_substage = None
        await s.commit()

    res2 = await asyncio.wait_for(t2, timeout=2.0)
    assert isinstance(res2, DeferredRemoteParsing)
    assert res2.task_id == "task-2"
    assert submitted_order == ["task-1", "task-2"]


@pytest.mark.asyncio
async def test_n03_decouple_releases_global_pipeline_and_unblocks_fast_and_retry(
    isolated_mysql_db, monkeypatch
):
    """回归 N03：异步 MinerU 落库 remote_polling 后立刻释放 global_pipeline 与 upload_budget。"""
    sf, cfg, tmp_path = isolated_mysql_db
    cfg.concurrency.global_pipeline = 2
    cfg.mineru.submit_concurrency = 2
    cfg.mineru.max_remote_inflight = 4
    cfg.mineru.queue_width = 1

    submit_counter = 0

    async def fake_post(url, files=None, data=None, timeout=None):
        nonlocal submit_counter
        submit_counter += 1
        return _MockResponse(200, {"task_id": f"slow-task-{submit_counter}"})

    _install_mineru_client(monkeypatch, fake_post)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    async with sf() as s:
        s.add_all(
            [
                FileModel(
                    file_id=f"mineru-{i}",
                    type_id="default",
                    file_name=f"slow-{i}.pdf",
                    progress="queued",
                )
                for i in range(1, 5)
            ]
        )
        s.add(
            FileModel(
                file_id="fast-1",
                type_id="default",
                file_name="fast.pdf",
                progress="queued",
                parser="pymupdf",
            )
        )
        s.add(
            FileModel(
                file_id="retry-an-1",
                type_id="default",
                file_name="retry.pdf",
                progress="analyzing_failed",
                parser="pymupdf",
                run_version=1,
            )
        )
        s.add(
            FileContent(
                file_id="retry-an-1",
                file_content="# existing md",
                middle_json="{}",
                page_mapping=[],
            )
        )
        await s.commit()

    # 预占 upload_budget 票据模拟上传入口，验证移交后台后不泄漏（先重置防前序用例全局预算残留）
    upload_budget.reset_upload_budget()
    budget_tickets = [f"b25-ticket-{i}" for i in range(1, 5)]
    for tk in budget_tickets:
        assert upload_budget.try_reserve_file_slot(tk, 10)
        assert upload_budget.add_reserved_bytes(tk, 1024, 1024 * 1024)

    for i in range(1, 5):
        fid = f"mineru-{i}"
        await file_router._execute_pipeline_entry(
            fid,
            f"slow-{i}.pdf",
            "parsing",
            None,
            None,
            lambda session, _fid=fid, _i=i: pipeline_service.run_pipeline(
                _fid,
                f"slow-{i}.pdf",
                b"%PDF-slow",
                session,
                parser="mineru",
                defer_remote_polling=True,
            ),
            type_id="default",
            is_retry=False,
            enable_heartbeat=False,
            reraise=False,
            budget_ticket=budget_tickets[i - 1],
        )

    # 4 个慢异步 MinerU 全部进入 remote_polling，global_pipeline 与预算占用必须为 0
    pipeline_lim = get_limiter("global_pipeline", 2)
    assert pipeline_lim.snapshot()["active"] == 0
    assert upload_budget.snapshot()["active_files"] == 0
    assert upload_budget.snapshot()["reserved_bytes"] == 0

    async with sf() as s:
        rows = (
            await s.execute(
                select(FileModel).where(FileModel.file_id.like("mineru-%")).order_by(FileModel.file_id)
            )
        ).scalars().all()
        assert len(rows) == 4
        for idx, row in enumerate(rows, start=1):
            assert row.progress == "parsing"
            assert row.parsing_substage == "remote_polling"
            assert row.mineru_task_id == f"slow-task-{idx}"
            assert row.mineru_task_fingerprint

    # 老下游兼容性：status / processing / detail 均保持 progress='parsing' 并透出可选 parsing_substage
    async with sf() as s:
        status_resp = await file_router.get_file_status("mineru-1", db=s)
        assert status_resp.data["progress"] == "parsing"
        assert status_resp.data["parsing_substage"] == "remote_polling"

        proc_resp = await file_router.list_processing(type_id="default", db=s)
        proc_map = {item["file_id"]: item for item in proc_resp.data}
        assert proc_map["mineru-1"]["progress"] == "parsing"
        assert proc_map["mineru-1"]["parsing_substage"] == "remote_polling"

        detail_resp = await file_router.get_file_detail("mineru-1", db=s)
        assert detail_resp.data["progress"] == "parsing"
        assert detail_resp.data["parsing_substage"] == "remote_polling"

    # 此时 PyMuPDF 快任务与 retry/analyzing 必须立刻启动并完成
    monkeypatch.setattr(
        parse_service,
        "parse_pdf_fast_for_pipeline",
        lambda src, max_parse_pages=None: ("# fast", "{}", {"decision": "ok"}),
    )
    monkeypatch.setattr(pipeline_service, "parse_tables", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(pipeline_service, "run_extraction", AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}))
    monkeypatch.setattr(pipeline_service, "run_analysis", AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}))
    monkeypatch.setattr(pipeline_service, "get_file_type_runtime_config", AsyncMock(return_value=SimpleNamespace(type_id="default", enable_embedding=False, max_parse_pages=None, default_parser="pymupdf")))
    monkeypatch.setattr(pipeline_service, "_cleanup_milvus_after_prepare", AsyncMock())

    async def _run_fast():
        async with sf() as s:
            await pipeline_service.run_pipeline("fast-1", "fast.pdf", b"%PDF-fast", s, parser="pymupdf")

    async def _run_retry_analyzing():
        async with sf() as s:
            await pipeline_service.run_from_stage("retry-an-1", "analyzing", s, run_version=1)

    await asyncio.wait_for(asyncio.gather(_run_fast(), _run_retry_analyzing()), timeout=5.0)

    async with sf() as s:
        assert (await s.get(FileModel, "fast-1")).progress == "complete"
        assert (await s.get(FileModel, "retry-an-1")).progress == "complete"


@pytest.mark.asyncio
async def test_dual_poller_cas_prevents_duplicate_fetch(isolated_mysql_db):
    """两个 poller 并发扫描同一已完成任务，仅 1 个抢到 fetching CAS 并触发推进。"""
    sf, cfg, _ = isolated_mysql_db
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)

    async with sf() as s:
        s.add(
            FileModel(
                file_id="dup-1",
                type_id="default",
                file_name="dup.pdf",
                progress="parsing",
                parsing_substage="remote_polling",
                mineru_task_id="task-dup-1",
                mineru_task_fingerprint=fp,
                run_version=3,
                lease_owner="mineru-poller",
                lease_expires_at=datetime.now() + timedelta(seconds=60),
            )
        )
        await s.commit()

    claimed_jobs: list[dict] = []

    async def fake_get(url, timeout=None):
        await asyncio.sleep(0.05)
        return _MockResponse(200, {"status": "completed"})

    async def fake_resume(job):
        claimed_jobs.append(job)

    poll_client = _FakePollClient(fake_get)
    res_a, res_b = await asyncio.gather(
        mineru_poller.poll_remote_parsing_once(
            sf, poll_client=poll_client, resume_handler=fake_resume, owner_prefix="poller-A"
        ),
        mineru_poller.poll_remote_parsing_once(
            sf, poll_client=poll_client, resume_handler=fake_resume, owner_prefix="poller-B"
        ),
    )

    assert len(claimed_jobs) == 1
    assert res_a["completed_claimed"] + res_b["completed_claimed"] == 1
    assert res_a["completed_missed"] + res_b["completed_missed"] == 1

    async with sf() as s:
        row = await s.get(FileModel, "dup-1")
        assert row.progress == "parsing"
        assert row.parsing_substage == "fetching"


@pytest.mark.asyncio
async def test_poller_auth_unknown_failed_and_reaper_safety(isolated_mysql_db):
    """验证 401 保留 ID、未知满 3 次标失败保留 ID、终态失败清 ID、租约巡检不误杀 remote_polling。"""
    sf, cfg, _ = isolated_mysql_db
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)

    async with sf() as s:
        s.add_all(
            [
                FileModel(
                    file_id="auth-1",
                    type_id="default",
                    file_name="auth.pdf",
                    progress="parsing",
                    parsing_substage="remote_polling",
                    mineru_task_id="task-auth",
                    mineru_task_fingerprint=fp,
                    run_version=1,
                    lease_expires_at=datetime.now() - timedelta(seconds=10),
                ),
                FileModel(
                    file_id="unk-1",
                    type_id="default",
                    file_name="unk.pdf",
                    progress="parsing",
                    parsing_substage="remote_polling",
                    mineru_task_id="task-unk",
                    mineru_task_fingerprint=fp,
                    run_version=1,
                ),
                FileModel(
                    file_id="fail-1",
                    type_id="default",
                    file_name="fail.pdf",
                    progress="parsing",
                    parsing_substage="remote_polling",
                    mineru_task_id="task-fail",
                    mineru_task_fingerprint=fp,
                    run_version=1,
                ),
            ]
        )
        await s.commit()

    # 租约巡检不得误收割 remote_polling 且保留 mineru_task_id 的行
    async with sf() as s:
        reaped = await lease_service.reap_expired_leases(s)
        assert reaped["ing_recovered"] == 0
        assert (await s.get(FileModel, "auth-1")).progress == "parsing"

    async def fake_get(url, timeout=None):
        if "task-auth" in url:
            return _MockResponse(401, text="unauthorized")
        if "task-unk" in url:
            return _MockResponse(200, {"status": "weird_state"})
        if "task-fail" in url:
            return _MockResponse(200, {"status": "failed", "error": "boom"})
        return _MockResponse(404)

    poll_client = _FakePollClient(fake_get)
    # 第 1 轮：auth 退避保 ID；unk 1/3 仍为 parsing；fail 终态清 ID
    await mineru_poller.poll_remote_parsing_once(sf, poll_client=poll_client)
    async with sf() as s:
        r_auth = await s.get(FileModel, "auth-1")
        assert r_auth.progress == "parsing"
        assert r_auth.parsing_substage == "remote_polling"
        assert r_auth.mineru_task_id == "task-auth"
        assert r_auth.mineru_task_fingerprint == fp

        r_unk = await s.get(FileModel, "unk-1")
        assert r_unk.progress == "parsing"
        assert r_unk.parsing_substage == "remote_polling"

        r_fail = await s.get(FileModel, "fail-1")
        assert r_fail.progress == "parsing_failed"
        assert r_fail.parsing_substage is None
        assert r_fail.mineru_task_id is None
        assert r_fail.mineru_task_fingerprint is None

    # 第 2、3 轮：unk 满 3 次标 parsing_failed + 清 substage，但保留 task_id 与指纹
    await mineru_poller.poll_remote_parsing_once(sf, poll_client=poll_client)
    async with sf() as s:
        assert (await s.get(FileModel, "unk-1")).progress == "parsing"

    await mineru_poller.poll_remote_parsing_once(sf, poll_client=poll_client)
    async with sf() as s:
        r_unk = await s.get(FileModel, "unk-1")
        assert r_unk.progress == "parsing_failed"
        assert r_unk.parsing_substage is None
        assert r_unk.mineru_task_id == "task-unk"
        assert r_unk.mineru_task_fingerprint == fp


@pytest.mark.asyncio
async def test_stream_mode_wait_releases_global_pipeline_slot(isolated_mysql_db, monkeypatch):
    """mode=stream 提交异步 MinerU 后等待期间 global_pipeline.active == 0，且正常收到 SSE。"""
    sf, cfg, _ = isolated_mysql_db
    cfg.concurrency.global_pipeline = 1
    cfg.mineru.max_remote_inflight = 2

    async def fake_post(url, files=None, data=None, timeout=None):
        return _MockResponse(200, {"task_id": "stream-task-1"})

    _install_mineru_client(monkeypatch, fake_post)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    async with sf() as s:
        s.add(
            FileModel(
                file_id="stream-1",
                type_id="default",
                file_name="stream.pdf",
                progress="queued",
            )
        )
        await s.commit()

    # 加速 SSE 短轮询间隔
    orig_wait = file_router._stream_deferred_events
    monkeypatch.setattr(
        file_router,
        "_stream_deferred_events",
        lambda fid, ver, tid, poll_interval=0.05: orig_wait(fid, ver, tid, poll_interval=0.05),
    )

    deferred_holder: dict = {}
    stream = file_router._stream_pipeline_entry(
        "stream-1",
        "stream.pdf",
        "parsing",
        None,
        None,
        lambda session: pipeline_service.run_pipeline_stream(
            "stream-1",
            "stream.pdf",
            b"%PDF-stream",
            session,
            parser="mineru",
            deferred_holder=deferred_holder,
        ),
        type_id="default",
        is_retry=False,
        enable_heartbeat=False,
        deferred_holder=deferred_holder,
    )

    received_events: list[tuple[str, dict]] = []

    def _parse_sse(raw: str) -> tuple[str, dict]:
        ev_name = ""
        ev_data = {}
        for line in raw.splitlines():
            if line.startswith("event:"):
                ev_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                ev_data = json.loads(line.split(":", 1)[1].strip())
        return ev_name, ev_data

    # 消费到 parsing_progress(remote_polling)
    async for raw_ev in stream:
        ev_name, ev_data = _parse_sse(raw_ev)
        received_events.append((ev_name, ev_data))
        if ev_name == "parsing_progress" and ev_data.get("parsing_substage") == "remote_polling":
            break

    assert any(n == "parsing_progress" and d.get("task_id") == "stream-task-1" for n, d in received_events)

    # 异步推进 DB 模拟 poller 完成，同时断言等待期间 global_pipeline 槽位已归还
    async def _finish_in_background():
        await asyncio.sleep(0.15)
        lim = get_limiter("global_pipeline", 1)
        assert lim.snapshot()["active"] == 0
        async with sf() as s:
            row = await s.get(FileModel, "stream-1")
            row.progress = "tableing"
            row.parsing_substage = None
            await s.commit()
        await asyncio.sleep(0.15)
        async with sf() as s:
            row = await s.get(FileModel, "stream-1")
            row.progress = "complete"
            await s.commit()

    finisher = asyncio.create_task(_finish_in_background())
    async for raw_ev in stream:
        received_events.append(_parse_sse(raw_ev))
    await finisher

    event_names = [n for n, _ in received_events]
    assert "tableing" in event_names
    assert event_names[-1] == "complete"
    assert get_limiter("global_pipeline", 1).snapshot()["active"] == 0


# ── 异步回调与调用日志跨实例/重启/竞态恢复回归测试 ──────────────


@pytest.mark.asyncio
async def test_poller_recovers_callback_and_finalizes_invocation_log_across_instance_or_restart(
    isolated_mysql_db, monkeypatch
):
    """清空内存上下文（跨实例抢单或重启）后，轮询器仍从 invocation_log 恢复回调并收尾日志。"""
    from model.tables import InvocationLog
    from service import invocation_log_service

    sf, cfg, _ = isolated_mysql_db
    monkeypatch.setattr(invocation_log_service, "get_session_factory", lambda: sf)
    monkeypatch.setattr(file_router, "get_session_factory", lambda: sf)

    file_id = "recover-ctx-1"
    log_id = "recover-log-1"
    cb_url = "http://downstream.test/cb"
    initial_started_at = datetime(2026, 12, 28, 16, 0, 0)
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)

    async with sf() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="fast.docx",
                file_size=512,
                progress="parsing",
                parsing_substage="remote_polling",
                mineru_task_id="task-recover-1",
                mineru_task_fingerprint=fp,
                run_version=1,
                lease_owner="mineru-poller",
                lease_expires_at=datetime.now() + timedelta(seconds=60),
            )
        )
        s.add(
            InvocationLog(
                log_id=log_id,
                kind="file_parse",
                status="running",
                file_id=file_id,
                file_name="fast.docx",
                file_size=512,
                type_id="default",
                parameters={
                    "mode": "async",
                    "type_id": "default",
                    "parser": "mineru",
                    "run_version": 1,
                    "callback_url": cb_url,
                    "callback_mode": "full",
                    "model_config": {
                        "extraction": {"model": "qwen-custom", "api_key": "***"}
                    },
                },
                started_at=initial_started_at,
            )
        )
        await s.commit()

    # 模拟重启：recover_interrupted_logs 不得误标仍在 remote_polling 的日志为失败
    async with sf() as s:
        await invocation_log_service.recover_interrupted_logs(s)
    async with sf() as s:
        assert (await s.get(InvocationLog, log_id)).status == "running"

    # 清空进程内内存字典，等效跨实例抢单或服务重启
    mineru_poller.clear_poller_state()

    callbacks: list[tuple[str | None, str, str | None]] = []

    async def _record_callback(url, fid, status, event=None, data=None, **kwargs):
        callbacks.append((url, status, event))

    seen_model_configs: list[dict | None] = []
    orig_resume = pipeline_service.resume_pipeline_from_tableing

    async def _spy_resume(fid, content, middle_json_str, page_mapping, session, **kwargs):
        seen_model_configs.append(kwargs.get("model_config"))
        return await orig_resume(fid, content, middle_json_str, page_mapping, session, **kwargs)

    monkeypatch.setattr(mineru_poller, "notify_callback", _record_callback)
    monkeypatch.setattr(pipeline_service, "notify_callback", _record_callback)
    monkeypatch.setattr(mineru_poller, "resume_pipeline_from_tableing", _spy_resume)
    monkeypatch.setattr(
        mineru_poller,
        "fetch_async_result_once",
        AsyncMock(return_value={"md_content": "# 恢复测试", "middle_json": "{}", "middle_json_obj": None}),
    )
    monkeypatch.setattr(pipeline_service, "parse_tables", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(
        pipeline_service,
        "run_extraction",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        pipeline_service,
        "run_analysis",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", enable_embedding=False, max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    poll_client = _FakePollClient(lambda url, timeout=None: asyncio.sleep(0, result=_MockResponse(200, {"status": "completed"})))
    stats = await mineru_poller.poll_remote_parsing_once(
        sf, poll_client=poll_client, spawn_resume=False
    )
    assert stats["completed_claimed"] == 1

    # 等待异步派发的日志收尾短任务完成
    await invocation_log_service.wait_pending_file_log_finalizers(timeout=5.0)

    # 下游应收到全部阶段回调及 complete，且 URL 正确
    assert all(url == cb_url for url, _, _ in callbacks)
    assert (cb_url, "parsing", "stage_done") in callbacks
    for st in ("tableing", "chunking", "embedding", "extracting", "analyzing"):
        assert (cb_url, st, None) in callbacks
    assert (cb_url, "complete", None) in callbacks

    # 恢复的 model_config 保留 model，但剔除了脱敏占位符 api_key='***'
    assert seen_model_configs == [{"extraction": {"model": "qwen-custom"}}]

    async with sf() as s:
        assert (await s.get(FileModel, file_id)).progress == "complete"
        log_row = await s.get(InvocationLog, log_id)
        assert log_row.status == "complete"
        assert log_row.finished_at is not None
        assert log_row.started_at == initial_started_at


@pytest.mark.asyncio
async def test_fast_completion_before_submit_return_still_delivers_callbacks_and_finalizes_log(
    isolated_mysql_db, monkeypatch
):
    """极快文档在 on_task_submitted 刚落库、尚未返回提交包装器时即被轮询抢跑，回调与日志仍完整送达。"""
    from model.tables import InvocationLog
    from service import invocation_log_service

    sf, cfg, _ = isolated_mysql_db
    monkeypatch.setattr(invocation_log_service, "get_session_factory", lambda: sf)
    monkeypatch.setattr(file_router, "get_session_factory", lambda: sf)
    cfg.concurrency.global_pipeline = 2
    cfg.mineru.max_remote_inflight = 2

    file_id = "race-fast-1"
    log_id = "race-log-1"
    cb_url = "http://downstream.test/race"

    async with sf() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="race.docx",
                file_size=256,
                progress="queued",
                run_version=1,
                retry_from_stage="parsing",
                lease_owner=lease_service.INSTANCE_ID,
                lease_expires_at=datetime.now() + timedelta(seconds=60),
            )
        )
        s.add(
            InvocationLog(
                log_id=log_id,
                kind="file_parse",
                status="queued",
                file_id=file_id,
                file_name="race.docx",
                file_size=256,
                type_id="default",
                parameters={
                    "mode": "async",
                    "type_id": "default",
                    "parser": "mineru",
                    "run_version": 1,
                    "callback_url": cb_url,
                    "callback_mode": "full",
                },
            )
        )
        await s.commit()

    callbacks: list[tuple[str | None, str, str | None]] = []

    async def _record_callback(url, fid, status, event=None, data=None, **kwargs):
        callbacks.append((url, status, event))

    monkeypatch.setattr(mineru_poller, "notify_callback", _record_callback)
    monkeypatch.setattr(pipeline_service, "notify_callback", _record_callback)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", max_parse_pages=None, default_parser="mineru"
            )
        ),
    )
    monkeypatch.setattr(
        mineru_poller,
        "fetch_async_result_once",
        AsyncMock(return_value={"md_content": "# race ok", "middle_json": "{}", "middle_json_obj": None}),
    )
    monkeypatch.setattr(pipeline_service, "parse_tables", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(
        pipeline_service,
        "run_extraction",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        pipeline_service,
        "run_analysis",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", enable_embedding=False, max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    orig_persist = parse_service._persist_mineru_task_state
    poller_task_holder: list[asyncio.Task] = []

    async def _persist_then_poll(*args, **kwargs):
        await orig_persist(*args, **kwargs)
        if kwargs.get("assign_poller_lease"):
            poll_client = _FakePollClient(
                lambda url, timeout=None: asyncio.sleep(0, result=_MockResponse(200, {"status": "completed"}))
            )
            # 在提交函数尚未返回 _execute_pipeline_entry 前立即触发轮询完成
            stats = await mineru_poller.poll_remote_parsing_once(
                sf, poll_client=poll_client, spawn_resume=False
            )
            assert stats["completed_claimed"] == 1

    monkeypatch.setattr(parse_service, "_persist_mineru_task_state", _persist_then_poll)

    async def fake_post(url, files=None, data=None, timeout=None):
        return _MockResponse(200, {"task_id": "race-task-1"})

    _install_mineru_client(monkeypatch, fake_post)

    await file_router._run_pipeline_background(
        file_id,
        "race.docx",
        b"%PDF-race",
        callback_url=cb_url,
        type_id="default",
        callback_mode="full",
        log_id=log_id,
        parser="mineru",
        run_version=1,
    )
    await invocation_log_service.wait_pending_file_log_finalizers(timeout=5.0)
    assert not poller_task_holder
    assert (cb_url, "parsing", "stage_done") in callbacks
    assert (cb_url, "complete", None) in callbacks
    assert mineru_poller._deferred_contexts == {}

    async with sf() as s:
        assert (await s.get(FileModel, file_id)).progress == "complete"
        log_row = await s.get(InvocationLog, log_id)
        assert log_row.status == "complete"
        assert log_row.finished_at is not None


@pytest.mark.asyncio
async def test_poller_terminal_failure_finalizes_invocation_log_and_pushes_callback(
    isolated_mysql_db, monkeypatch
):
    """远端 MinerU 终态失败时，即使内存上下文已清空，也会回调下游并收敛调用日志为 failed。"""
    from model.tables import InvocationLog
    from service import invocation_log_service

    sf, cfg, _ = isolated_mysql_db
    monkeypatch.setattr(invocation_log_service, "get_session_factory", lambda: sf)
    file_id = "fail-ctx-1"
    log_id = "fail-log-1"
    cb_url = "http://downstream.test/fail"
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)

    async with sf() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="bad.docx",
                file_size=64,
                progress="parsing",
                parsing_substage="remote_polling",
                mineru_task_id="task-fail-ctx",
                mineru_task_fingerprint=fp,
                run_version=1,
            )
        )
        s.add(
            InvocationLog(
                log_id=log_id,
                kind="file_parse",
                status="running",
                file_id=file_id,
                file_name="bad.docx",
                file_size=64,
                type_id="default",
                parameters={
                    "mode": "async",
                    "type_id": "default",
                    "run_version": 1,
                    "callback_url": cb_url,
                    "callback_mode": "full",
                },
            )
        )
        await s.commit()

    mineru_poller.clear_poller_state()
    callbacks: list[tuple[str | None, str, str | None]] = []

    async def _record_callback(url, fid, status, event=None, data=None, **kwargs):
        callbacks.append((url, status, event))

    monkeypatch.setattr(mineru_poller, "notify_callback", _record_callback)

    poll_client = _FakePollClient(
        lambda url, timeout=None: asyncio.sleep(
            0, result=_MockResponse(200, {"status": "failed", "error": "remote boom"})
        )
    )
    stats = await mineru_poller.poll_remote_parsing_once(sf, poll_client=poll_client)
    assert stats["failed"] == 1
    assert callbacks == [(cb_url, "parsing_failed", "stage_failed")]

    async with sf() as s:
        assert (await s.get(FileModel, file_id)).progress == "parsing_failed"
        log_row = await s.get(InvocationLog, log_id)
        assert log_row.status == "failed"
        assert log_row.finished_at is not None
        assert "remote boom" in (log_row.error or "")


@pytest.mark.asyncio
async def test_poller_submitter_affinity_blocks_other_live_instance_and_fails_over_on_expiry(
    isolated_mysql_db, monkeypatch
):
    """提交实例存活持租约时其他实例不得扫描/抢单；租约过期后允许其他实例接管完成。"""
    sf, cfg, _ = isolated_mysql_db
    file_id = "affinity-1"

    async def fake_post(url, files=None, data=None, timeout=None):
        return _MockResponse(200, {"task_id": "task-affinity-1"})

    _install_mineru_client(monkeypatch, fake_post)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    async with sf() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="affinity.pdf",
                progress="queued",
                run_version=1,
            )
        )
        await s.commit()

    # 实例 A 提交任务 -> 写入实例亲和租约 mineru-poller:{INSTANCE_ID}
    async with sf() as s:
        res = await parse_service.parse_file(
            "affinity.pdf", b"%PDF-aff", file_id, s, defer_remote_polling=True
        )
    assert isinstance(res, DeferredRemoteParsing)

    async with sf() as s:
        row = await s.get(FileModel, file_id)
        assert row.lease_owner == f"mineru-poller:{lease_service.INSTANCE_ID}"
        assert row.lease_expires_at is not None

    poll_calls: list[str] = []

    async def fake_get_should_not_run(url, timeout=None):
        poll_calls.append(url)
        return _MockResponse(200, {"status": "completed"})

    # 实例 B 在实例 A 租约有效期内执行轮询：必须直接跳过，既不抢单也不打远端 MinerU
    stats_b = await mineru_poller.poll_remote_parsing_once(
        sf,
        poll_client=_FakePollClient(fake_get_should_not_run),
        owner_prefix="other-dev-machine",
    )
    assert stats_b["scanned"] == 0
    assert stats_b["completed_claimed"] == 0
    assert poll_calls == []

    # 模拟实例 A 硬崩溃导致租约过期：先由实例 B 轮询到 active，租约自动收归实例 B 名下
    async with sf() as s:
        await s.execute(
            text(
                "UPDATE files SET lease_expires_at=DATE_SUB(NOW(), INTERVAL 10 SECOND) "
                "WHERE file_id=:fid"
            ),
            {"fid": file_id},
        )
        await s.commit()

    stats_failover_active = await mineru_poller.poll_remote_parsing_once(
        sf,
        poll_client=_FakePollClient(
            lambda url, timeout=None: asyncio.sleep(
                0, result=_MockResponse(200, {"status": "processing"})
            )
        ),
        owner_prefix="other-dev-machine",
    )
    assert stats_failover_active["scanned"] == 1
    assert stats_failover_active["active"] == 1
    async with sf() as s:
        row = await s.get(FileModel, file_id)
        assert row.lease_owner == "mineru-poller:other-dev-machine"

    # 随后远端完成，实例 B 成功抢占并完成推进
    monkeypatch.setattr(
        mineru_poller,
        "fetch_async_result_once",
        AsyncMock(return_value={"md_content": "# failover ok", "middle_json": "{}", "middle_json_obj": None}),
    )
    monkeypatch.setattr(pipeline_service, "parse_tables", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(
        pipeline_service,
        "run_extraction",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        pipeline_service,
        "run_analysis",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        pipeline_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", enable_embedding=False, max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    stats_done = await mineru_poller.poll_remote_parsing_once(
        sf,
        poll_client=_FakePollClient(
            lambda url, timeout=None: asyncio.sleep(
                0, result=_MockResponse(200, {"status": "completed"})
            )
        ),
        owner_prefix="other-dev-machine",
        spawn_resume=False,
    )
    assert stats_done["completed_claimed"] == 1
    async with sf() as s:
        assert (await s.get(FileModel, file_id)).progress == "complete"


@pytest.mark.asyncio
async def test_graceful_shutdown_downgrades_owned_polling_lease_for_immediate_restart_pickup(
    isolated_mysql_db,
):
    """优雅停机降级本实例亲和租约回公共标识后，新进程无需等待 TTL 即可立即接管。"""
    sf, cfg, _ = isolated_mysql_db
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)
    file_id = "graceful-handoff-1"

    async with sf() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="restart.pdf",
                progress="parsing",
                parsing_substage="remote_polling",
                mineru_task_id="task-restart-1",
                mineru_task_fingerprint=fp,
                run_version=1,
                lease_owner="mineru-poller:inst-A",
                lease_expires_at=datetime.now() + timedelta(seconds=60),
            )
        )
        await s.commit()

    # 优雅停机前，新进程无法抢占
    stats_before = await mineru_poller.poll_remote_parsing_once(
        sf,
        poll_client=_FakePollClient(
            lambda url, timeout=None: asyncio.sleep(0, result=_MockResponse(200, {"status": "processing"}))
        ),
        owner_prefix="inst-A-new",
    )
    assert stats_before["scanned"] == 0

    # 执行优雅停机降级
    downgraded = await mineru_poller._release_owned_remote_polling_leases(
        sf, effective_instance="inst-A"
    )
    assert downgraded == 1
    async with sf() as s:
        assert (await s.get(FileModel, file_id)).lease_owner == "mineru-poller"

    # 新进程无需等待 TTL 首轮即可无缝接管并收归新实例名下
    stats_after = await mineru_poller.poll_remote_parsing_once(
        sf,
        poll_client=_FakePollClient(
            lambda url, timeout=None: asyncio.sleep(0, result=_MockResponse(200, {"status": "processing"}))
        ),
        owner_prefix="inst-A-new",
    )
    assert stats_after["scanned"] == 1
    assert stats_after["active"] == 1
    async with sf() as s:
        assert (await s.get(FileModel, file_id)).lease_owner == "mineru-poller:inst-A-new"


# ── 双向解耦防死锁、热扩容与取消阶段精度回归测试 ────────────────────


@pytest.mark.asyncio
async def test_batch_uploads_exceeding_pipeline_and_remote_inflight_never_deadlock_or_starve_fast_tasks(
    isolated_mysql_db, monkeypatch
):
    """精确复现 global_pipeline(4) > max_remote_inflight(2) 且并发 12 文件：无死锁、不饿死快任务。"""
    sf, cfg, _ = isolated_mysql_db
    cfg.concurrency.global_pipeline = 4
    cfg.mineru.queue_width = 2
    cfg.mineru.max_remote_inflight = None
    cfg.mineru.submit_concurrency = 2

    monkeypatch.setattr(file_router, "get_session_factory", lambda: sf)

    submitted_tasks: dict[str, str] = {}
    ready_tasks: set[str] = set()
    submit_counter = 0

    async def fake_post(url, files=None, data=None, timeout=None):
        nonlocal submit_counter
        submit_counter += 1
        task_id = f"dl-task-{submit_counter}"
        submitted_tasks[task_id] = "active"
        return _MockResponse(200, {"task_id": task_id})

    _install_mineru_client(monkeypatch, fake_post)

    async def fake_type_cfg(file_id, session):
        default_parser = "pymupdf" if file_id.startswith("fast-") else "mineru"
        return SimpleNamespace(
            type_id="default",
            enable_embedding=False,
            max_parse_pages=None,
            default_parser=default_parser,
        )

    monkeypatch.setattr(parse_service, "get_file_type_runtime_config", fake_type_cfg)
    monkeypatch.setattr(pipeline_service, "get_file_type_runtime_config", fake_type_cfg)
    monkeypatch.setattr(
        parse_service,
        "parse_pdf_fast_for_pipeline",
        lambda src, max_parse_pages=None: ("# fast ok", "{}", {"decision": "ok"}),
    )
    monkeypatch.setattr(pipeline_service, "parse_tables", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(
        pipeline_service,
        "run_extraction",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        pipeline_service,
        "run_analysis",
        AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0, "results": []}),
    )
    monkeypatch.setattr(
        mineru_poller,
        "fetch_async_result_once",
        AsyncMock(return_value={"md_content": "# mineru ok", "middle_json": "{}", "middle_json_obj": None}),
    )

    total_mineru = 12
    async with sf() as s:
        s.add_all(
            [
                FileModel(
                    file_id=f"dl-{i:02d}",
                    type_id="default",
                    file_name=f"doc-{i:02d}.pdf",
                    parser="mineru",
                    progress="queued",
                    run_version=1,
                    retry_from_stage="parsing",
                )
                for i in range(1, total_mineru + 1)
            ]
        )
        s.add(
            FileModel(
                file_id="fast-probe",
                type_id="default",
                file_name="fast.pdf",
                parser="pymupdf",
                progress="queued",
                run_version=1,
                retry_from_stage="parsing",
            )
        )
        await s.commit()

    async def _run_mineru_entry(fid: str, fname: str):
        return await file_router._execute_pipeline_entry(
            fid,
            fname,
            "parsing",
            None,
            1,
            lambda session: pipeline_service.run_pipeline(
                fid,
                fname,
                b"%PDF-dl",
                session,
                parser="mineru",
                run_version=1,
                defer_remote_polling=True,
            ),
            type_id="default",
            is_retry=False,
            enable_heartbeat=False,
            reraise=True,
        )

    mineru_tasks = [
        asyncio.create_task(_run_mineru_entry(f"dl-{i:02d}", f"doc-{i:02d}.pdf"))
        for i in range(1, total_mineru + 1)
    ]

    # 等待首批 2 个提交进入 remote_polling，其余 10 个正在等待远端名额
    for _ in range(50):
        async with sf() as s:
            polling_cnt = len(
                (
                    await s.execute(
                        select(FileModel.file_id).where(
                            FileModel.file_id.like("dl-%"),
                            FileModel.parsing_substage == "remote_polling",
                        )
                    )
                ).all()
            )
        if polling_cnt == 2:
            break
        await asyncio.sleep(0.05)

    assert submit_counter == 2
    assert get_limiter("global_pipeline", 4).snapshot()["active"] == 0

    # 其余 10 个 MinerU 任务等待远端名额期间，PyMuPDF 快文件必须立即拿到管线槽位并完成
    await asyncio.wait_for(
        file_router._execute_pipeline_entry(
            "fast-probe",
            "fast.pdf",
            "parsing",
            None,
            1,
            lambda session: pipeline_service.run_pipeline(
                "fast-probe",
                "fast.pdf",
                b"%PDF-fast",
                session,
                parser="pymupdf",
                run_version=1,
            ),
            type_id="default",
            is_retry=False,
            enable_heartbeat=False,
            reraise=True,
        ),
        timeout=3.0,
    )
    async with sf() as s:
        assert (await s.get(FileModel, "fast-probe")).progress == "complete"

    # 模拟 MinerU 远端全部解析完成并启动后台轮询循环，验证 12 个文件全部收敛到 complete
    async def fake_poll_get(url, timeout=None):
        tid = url.rsplit("/", 1)[-1]
        if tid in ready_tasks:
            return _MockResponse(200, {"status": "completed"})
        return _MockResponse(200, {"status": "processing"})

    poll_client = _FakePollClient(fake_poll_get)
    stop_poller = asyncio.Event()

    async def _poller_driver():
        while not stop_poller.is_set():
            ready_tasks.update(submitted_tasks.keys())
            await mineru_poller.poll_remote_parsing_once(
                sf, poll_client=poll_client, spawn_resume=True
            )
            await asyncio.sleep(0.05)

    poller_task = asyncio.create_task(_poller_driver())
    try:
        async def _wait_all_complete():
            while True:
                async with sf() as s:
                    rows = (
                        await s.execute(
                            select(FileModel).where(FileModel.file_id.like("dl-%"))
                        )
                    ).scalars().all()
                if rows and all(r.progress == "complete" for r in rows):
                    return rows
                await asyncio.sleep(0.05)

        await asyncio.wait_for(asyncio.gather(*mineru_tasks), timeout=10.0)
        final_rows = await asyncio.wait_for(_wait_all_complete(), timeout=10.0)
        assert len(final_rows) == total_mineru
        for row in final_rows:
            assert row.progress == "complete"
            assert row.parsing_substage is None
            assert row.lease_owner is None
            assert row.lease_expires_at is None
        assert get_limiter("global_pipeline", 4).snapshot()["active"] == 0
    finally:
        stop_poller.set()
        poller_task.cancel()
        await asyncio.gather(poller_task, return_exceptions=True)
        for t in mineru_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*mineru_tasks, return_exceptions=True)
        pending_resumes = list(mineru_poller._active_resume_tasks)
        if pending_resumes:
            await asyncio.gather(*pending_resumes, return_exceptions=True)


@pytest.mark.asyncio
async def test_hot_increase_max_remote_inflight_wakes_waiting_submitter_immediately(
    isolated_mysql_db, monkeypatch
):
    """等待远端名额期间热调大 max_remote_inflight，等待中任务保持 queued 且立即获准提交。"""
    sf, cfg, _ = isolated_mysql_db
    cfg.concurrency.global_pipeline = 2
    cfg.mineru.queue_width = 1
    cfg.mineru.max_remote_inflight = None

    submit_order: list[str] = []

    async def fake_post(url, files=None, data=None, timeout=None):
        tid = f"hot-task-{len(submit_order) + 1}"
        submit_order.append(tid)
        return _MockResponse(200, {"task_id": tid})

    _install_mineru_client(monkeypatch, fake_post)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", max_parse_pages=None, default_parser="mineru"
            )
        ),
    )

    async with sf() as s:
        s.add_all(
            [
                FileModel(file_id="hot-1", type_id="default", file_name="h1.pdf", progress="queued", run_version=1),
                FileModel(file_id="hot-2", type_id="default", file_name="h2.pdf", progress="queued", run_version=1),
            ]
        )
        await s.commit()

    async with pipeline_gate.pipeline_slot("hot-1", limit=2):
        async with sf() as s1:
            res1 = await parse_service.parse_file(
                "h1.pdf", b"%PDF-1", "hot-1", s1, run_version=1, defer_remote_polling=True
            )
    assert isinstance(res1, DeferredRemoteParsing)
    assert submit_order == ["hot-task-1"]

    async def _submit_second():
        async with pipeline_gate.pipeline_slot("hot-2", limit=2):
            async with sf() as s2:
                return await parse_service.parse_file(
                    "h2.pdf", b"%PDF-2", "hot-2", s2, run_version=1, defer_remote_polling=True
                )

    t2 = asyncio.create_task(_submit_second())
    await asyncio.sleep(0.25)
    assert not t2.done()
    assert get_limiter("global_pipeline", 2).snapshot()["active"] == 0
    async with sf() as s:
        row2 = await s.get(FileModel, "hot-2")
        assert row2.progress == "queued"
        assert row2.start_parsing_time is None

    # 模拟系统设置热扩容 max_remote_inflight=2，第 2 个任务必须在 1s 内自动通过
    cfg.mineru.max_remote_inflight = 2
    res2 = await asyncio.wait_for(t2, timeout=1.0)
    assert isinstance(res2, DeferredRemoteParsing)
    assert res2.task_id == "hot-task-2"
    assert submit_order == ["hot-task-1", "hot-task-2"]
    async with sf() as s:
        row2 = await s.get(FileModel, "hot-2")
        assert row2.progress == "parsing"
        assert row2.parsing_substage == "remote_polling"
        assert row2.start_parsing_time is not None


@pytest.mark.asyncio
async def test_poller_cancel_while_waiting_pipeline_slot_after_persist_marks_tableing_failed_and_keeps_content(
    isolated_mysql_db, monkeypatch
):
    """阶段 1 已落库、阶段 2 等 pipeline_slot 期间取消：精准标 tableing_failed 且保留 FileContent。"""
    from model.tables import InvocationLog
    from service import invocation_log_service

    sf, cfg, _ = isolated_mysql_db
    cfg.concurrency.global_pipeline = 1
    monkeypatch.setattr(invocation_log_service, "get_session_factory", lambda: sf)

    file_id = "cancel-after-persist-1"
    log_id = "cancel-log-1"
    claim_owner = "poller-test:fetch:cancel1"
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)

    async with sf() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="cancel.pdf",
                progress="parsing",
                parsing_substage="fetching",
                mineru_task_id="task-cancel-1",
                mineru_task_fingerprint=fp,
                run_version=1,
                lease_owner=claim_owner,
                lease_expires_at=datetime.now() + timedelta(seconds=60),
            )
        )
        s.add(
            InvocationLog(
                log_id=log_id,
                kind="file_parse",
                status="running",
                file_id=file_id,
                file_name="cancel.pdf",
                type_id="default",
                parameters={"mode": "async", "type_id": "default", "run_version": 1},
            )
        )
        await s.commit()

    mineru_poller.register_deferred_context(
        file_id, 1, log_id=log_id, type_id="default", file_name="cancel.pdf"
    )
    monkeypatch.setattr(
        mineru_poller,
        "fetch_async_result_once",
        AsyncMock(return_value={"md_content": "# persisted md", "middle_json": "{}", "middle_json_obj": None}),
    )
    monkeypatch.setattr(mineru_poller, "_build_page_mapping_with_metrics", lambda *a, **kw: [])

    clear_limiters()
    limiter = get_limiter("global_pipeline", 1)
    hold_token = await limiter.acquire({"file_id": "blocker"})
    resume_task: asyncio.Task | None = None
    try:
        resume_task = asyncio.create_task(
            mineru_poller._resume_after_remote_completion(
                file_id=file_id,
                file_name="cancel.pdf",
                type_id="default",
                task_id="task-cancel-1",
                run_version=1,
                frozen_config_snapshot=None,
                claim_owner=claim_owner,
                session_factory=sf,
            )
        )

        # 等待阶段 1 落库完成并进入阶段 2 pipeline_slot 排队
        for _ in range(50):
            async with sf() as s:
                row = await s.get(FileModel, file_id)
                fc = await s.get(FileContent, file_id)
            if fc is not None and row.parsing_substage is None and row.retry_from_stage == "tableing":
                break
            await asyncio.sleep(0.05)

        assert fc is not None and fc.file_content == "# persisted md"
        assert row.parsing_substage is None
        assert row.retry_from_stage == "tableing"
        assert limiter.snapshot()["queued"] == 1

        resume_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resume_task

        async with sf() as s:
            row = await s.get(FileModel, file_id)
            assert row.progress == "tableing_failed"
            assert row.lease_owner is None
            assert row.lease_expires_at is None
            fc_after = await s.get(FileContent, file_id)
            assert fc_after is not None and fc_after.file_content == "# persisted md"
            log_row = await s.get(InvocationLog, log_id)
            assert log_row.status == "failed"
            assert log_row.finished_at is not None
    finally:
        if hold_token is not None:
            limiter.release(hold_token)
        if resume_task is not None and not resume_task.done():
            resume_task.cancel()
            await asyncio.gather(resume_task, return_exceptions=True)
        clear_limiters()
