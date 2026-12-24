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
