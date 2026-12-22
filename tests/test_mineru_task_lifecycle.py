"""Bug 23 回归测试：MinerU 任务 ID 生命周期闭环与参数指纹防误续接。"""

from __future__ import annotations

import importlib
import secrets
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model import database
from model.database import build_mysql_url
from model.tables import Base, DocType, File as FileModel, FileChunk, FileContent, FileTable
from service import init_service, mineru_client, parse_service, pipeline_service
from service.mineru_client import (
    MineruAuthError,
    MineruTaskTerminalError,
    MineruUnknownStateError,
    cancel_remote_task,
    compute_mineru_task_fingerprint,
)
from utils import vl_client
from utils.concurrency import clear_limiters
from utils.config import AppConfig, get_config

file_router = importlib.import_module("blue_print.file_router")


class _MockResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.content = content
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        if not (200 <= self.status_code < 300):
            req = httpx.Request("GET", "http://mineru.example")
            resp = httpx.Response(self.status_code, request=req, text=self.text)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

    def json(self):
        return self._json_data


def _install_router_client(monkeypatch, post_handler, get_handler):
    class RouterClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, files=None, data=None, timeout=None):
            return await post_handler(url, files=files, data=data, timeout=timeout)

        async def get(self, url, timeout=None):
            return await get_handler(url, timeout=timeout)

    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", RouterClient)


@pytest.fixture
async def isolated_mysql_db(monkeypatch, tmp_path):
    """在本地 MySQL 创建隔离临时库，结束后彻底清理。"""
    temp_db = f"xijuan_test_b23_{secrets.token_hex(4)}"
    cfg = deepcopy(get_config())
    cfg.mysql.database = temp_db
    cfg.mineru.request_mode = "async"
    cfg.mineru.base_url = "http://mineru.b23.test"
    cfg.mineru.backend = "pipeline"
    cfg.mineru.queue_width = 2
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)
    monkeypatch.setattr(parse_service, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline_service, "get_config", lambda: cfg)
    monkeypatch.setattr(file_router, "get_config", lambda: cfg)
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    clear_limiters()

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
        monkeypatch.setattr(parse_service, "get_session_factory", lambda: temp_factory)
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with temp_factory() as s:
            s.add(
                DocType(
                    type_id="default",
                    type_name="默认类型",
                    is_default=1,
                    enabled=1,
                    default_parser="mineru",
                    max_parse_pages=None,
                )
            )
            await s.commit()
        yield temp_factory, temp_engine, cfg, tmp_path
    finally:
        clear_limiters()
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


# ── 1. Schema 版本与指纹纯函数 ────────────────────────────────────


def test_schema_version_6_and_fingerprint_normalization():
    assert init_service.CURRENT_SCHEMA_VERSION >= 6
    pairs = {(t, c) for t, c, _ in init_service._COLUMN_MIGRATIONS}
    assert ("files", "mineru_task_fingerprint") in pairs

    fp1 = compute_mineru_task_fingerprint("http://mineru.local/", "pipeline", None)
    fp2 = compute_mineru_task_fingerprint("http://mineru.local", "pipeline", 0)
    fp_other_url = compute_mineru_task_fingerprint("http://other.local", "pipeline", None)
    fp_other_backend = compute_mineru_task_fingerprint("http://mineru.local", "vlm", None)
    fp_other_pages = compute_mineru_task_fingerprint("http://mineru.local", "pipeline", 5)

    assert len(fp1) == 64
    assert fp1 == fp2
    assert fp1 != fp_other_url
    assert fp1 != fp_other_backend
    assert fp1 != fp_other_pages


# ── 2. 延后清空（隔离 MySQL 库） ──────────────────────────────────


@pytest.mark.asyncio
async def test_deferred_clear_preserves_task_id_on_save_failure_and_resumes(
    isolated_mysql_db, monkeypatch
):
    temp_factory, _, cfg, tmp_path = isolated_mysql_db
    file_id = "fid-deferred-clear"
    pdf_file = tmp_path / f"{file_id}.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 demo")
    expected_fp = compute_mineru_task_fingerprint(
        cfg.mineru.base_url, cfg.mineru.backend, None
    )

    async with temp_factory() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="demo.pdf",
                parser="mineru",
                progress="parsing_failed",
                run_version=1,
            )
        )
        await s.commit()

    post_calls = 0
    resume_seen: list[str | None] = []

    async def handle_post(url, files=None, data=None, timeout=None):
        nonlocal post_calls
        post_calls += 1
        return _MockResponse(202, {"task_id": "t-saved-1"})

    async def handle_get(url, timeout=None):
        if url.endswith("/tasks/t-saved-1"):
            return _MockResponse(200, {"status": "completed"})
        if url.endswith("/tasks/t-saved-1/result"):
            return _MockResponse(
                200,
                {"results": {"demo": {"md_content": "# 延后清空测试", "middle_json": "{}"}}},
            )
        raise AssertionError(url)

    _install_router_client(monkeypatch, handle_post, handle_get)

    orig_parse_pdf = parse_service.parse_pdf

    async def spy_parse_pdf(**kwargs):
        resume_seen.append(kwargs.get("resume_task_id"))
        return await orig_parse_pdf(**kwargs)

    monkeypatch.setattr(parse_service, "parse_pdf", spy_parse_pdf)

    # 第一次：parse_file 成功返回，但 save_file_content 抛异常回滚
    orig_save_once = parse_service._save_file_content_once

    async def broken_save_once(*args, **kwargs):
        raise RuntimeError("simulated DB failure before commit")

    monkeypatch.setattr(parse_service, "_save_file_content_once", broken_save_once)

    async with temp_factory() as s:
        content, middle = await parse_service.parse_file(
            "demo.pdf", pdf_file, file_id, s, run_version=1
        )
        with pytest.raises(RuntimeError, match="simulated DB failure"):
            await parse_service.save_file_content(
                file_id, content, s, middle_json=middle, run_version=1
            )

    # 断言：save_file_content 失败后，mineru_task_id 与指纹仍完好保留
    async with temp_factory() as s:
        row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.mineru_task_id == "t-saved-1"
        assert row.mineru_task_fingerprint == expected_fp

    # 第二次：修复 save_file_content 后重试，必须直接续接且不再 POST /tasks，完成后同事务清空
    monkeypatch.setattr(parse_service, "_save_file_content_once", orig_save_once)
    async with temp_factory() as s:
        content, middle = await parse_service.parse_file(
            "demo.pdf", pdf_file, file_id, s, run_version=1
        )
        await parse_service.save_file_content(
            file_id, content, s, middle_json=middle, page_mapping=[], run_version=1
        )

    assert post_calls == 1
    assert resume_seen == [None, "t-saved-1"]
    async with temp_factory() as s:
        row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        saved_content = (
            await s.execute(select(FileContent).where(FileContent.file_id == file_id))
        ).scalar_one()
        assert saved_content.file_content == "# 延后清空测试"
        assert row.mineru_task_id is None
        assert row.mineru_task_fingerprint is None


# ── 3. 指纹防误续接（参数/地址变更、旧记录无指纹、force_reparse） ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["backend_changed", "pages_changed", "url_changed", "missing_fp", "force_reparse"],
)
async def test_fingerprint_mismatch_or_force_skips_resume(
    isolated_mysql_db, monkeypatch, case
):
    temp_factory, _, cfg, tmp_path = isolated_mysql_db
    file_id = f"fid-fp-{case}"
    pdf_file = tmp_path / f"{file_id}.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 fp")
    current_fp = compute_mineru_task_fingerprint(
        cfg.mineru.base_url, cfg.mineru.backend, None
    )

    if case == "backend_changed":
        stored_fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, "other-backend", None)
    elif case == "pages_changed":
        stored_fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, 10)
    elif case == "url_changed":
        stored_fp = compute_mineru_task_fingerprint("http://other-mineru.test", cfg.mineru.backend, None)
    elif case == "missing_fp":
        stored_fp = None
    else:
        stored_fp = current_fp

    async with temp_factory() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="demo.pdf",
                parser="mineru",
                mineru_task_id="old-stale-task",
                mineru_task_fingerprint=stored_fp,
                progress="parsing_failed",
                run_version=1,
            )
        )
        await s.commit()

    captured = {}

    async def fake_parse_pdf(**kwargs):
        captured.update(kwargs)
        await kwargs["on_task_submitted"]("new-task-id")
        return {"md_content": "# fresh", "middle_json": "{}"}

    monkeypatch.setattr(parse_service, "parse_pdf", fake_parse_pdf)

    async with temp_factory() as s:
        await parse_service.parse_file(
            "demo.pdf",
            pdf_file,
            file_id,
            s,
            run_version=1,
            force_reparse=(case == "force_reparse"),
        )

    assert captured["resume_task_id"] is None
    async with temp_factory() as s:
        row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.mineru_task_id == "new-task-id"
        assert row.mineru_task_fingerprint == current_fp


# ── 4. 401/403 保护（不抛 TerminalError、绝不清 ID） ──────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_error_on_probe_poll_result_and_preserves_task_id(monkeypatch, status_code):
    assert not issubclass(MineruAuthError, MineruTaskTerminalError)
    assert not issubclass(MineruUnknownStateError, MineruTaskTerminalError)

    # 1) _probe_resume_task 遇 401/403 抛 MineruAuthError 而非返回 "miss"
    cleared = []

    async def handle_post(url, files=None, data=None, timeout=None):
        raise AssertionError("401/403 不应重提新任务")

    async def handle_get_auth_probe(url, timeout=None):
        return _MockResponse(status_code, text="unauthorized")

    _install_router_client(monkeypatch, handle_post, handle_get_auth_probe)
    with pytest.raises(MineruAuthError):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=5,
            request_mode="async",
            resume_task_id="t-valid",
            poll_interval=0.001,
            on_task_cleared=lambda: cleared.append(True),
        )
    assert cleared == []

    # 2) 轮询阶段遇 401/403 抛 MineruAuthError
    async def handle_post_ok(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-poll-auth"})

    async def handle_get_auth_poll(url, timeout=None):
        return _MockResponse(status_code, text="forbidden")

    _install_router_client(monkeypatch, handle_post_ok, handle_get_auth_poll)
    with pytest.raises(MineruAuthError):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=5,
            request_mode="async",
            poll_interval=0.001,
        )

    # 3) _fetch_async_result 遇 401/403 抛 MineruAuthError
    async def handle_get_auth_result(url, timeout=None):
        if url.endswith("/result"):
            return _MockResponse(status_code, text="auth expired")
        return _MockResponse(200, {"status": "completed"})

    _install_router_client(monkeypatch, handle_post_ok, handle_get_auth_result)
    with pytest.raises(MineruAuthError):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=5,
            request_mode="async",
            poll_interval=0.001,
        )

    # 4) 编排层失败附加字段不含 mineru_task_id（不误清）
    assert pipeline_service._failure_extra_kwargs("parsing", MineruAuthError("401")) == {}
    assert pipeline_service._failure_extra_kwargs("parsing", MineruUnknownStateError("?")) == {}
    assert pipeline_service._failure_extra_kwargs(
        "parsing", MineruTaskTerminalError("404", status_code=404)
    ) == {"mineru_task_id": None, "mineru_task_fingerprint": None}


@pytest.mark.asyncio
async def test_parse_file_preserves_task_id_on_auth_error(isolated_mysql_db, monkeypatch):
    temp_factory, _, cfg, tmp_path = isolated_mysql_db
    file_id = "fid-auth-preserve"
    pdf_file = tmp_path / f"{file_id}.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 auth")
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)

    async with temp_factory() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="demo.pdf",
                parser="mineru",
                mineru_task_id="t-keep-auth",
                mineru_task_fingerprint=fp,
                progress="parsing_failed",
                run_version=2,
            )
        )
        await s.commit()

    async def auth_fail(**kwargs):
        raise MineruAuthError("HTTP 403 gateway token expired")

    monkeypatch.setattr(parse_service, "parse_pdf", auth_fail)
    async with temp_factory() as s:
        with pytest.raises(MineruAuthError):
            await parse_service.parse_file(
                "demo.pdf", pdf_file, file_id, s, run_version=2
            )

    async with temp_factory() as s:
        row = (
            await s.execute(select(FileModel).where(FileModel.file_id == file_id))
        ).scalar_one()
        assert row.progress == "parsing_failed"
        assert row.mineru_task_id == "t-keep-auth"
        assert row.mineru_task_fingerprint == fp


# ── 5. completed -> 404 自动回落重提交 1 次 & miss 先清死 ID ───────


@pytest.mark.asyncio
async def test_completed_then_result_404_clears_and_resubmits_once(monkeypatch):
    cleared_calls: list[str] = []
    submitted_ids: list[str] = []
    post_count = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        nonlocal post_count
        post_count += 1
        return _MockResponse(202, {"task_id": "t-resubmitted"})

    async def handle_get(url, timeout=None):
        if url.endswith("/tasks/t-old"):
            return _MockResponse(200, {"status": "completed"})
        if url.endswith("/tasks/t-old/result"):
            return _MockResponse(404, text="expired result")
        if url.endswith("/tasks/t-resubmitted"):
            return _MockResponse(200, {"status": "completed"})
        if url.endswith("/tasks/t-resubmitted/result"):
            return _MockResponse(
                200,
                {"results": {"demo": {"md_content": "# resubmitted", "middle_json": "{}"}}},
            )
        raise AssertionError(url)

    _install_router_client(monkeypatch, handle_post, handle_get)

    async def on_cleared():
        cleared_calls.append("cleared")

    result = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        resume_task_id="t-old",
        poll_interval=0.001,
        on_task_submitted=submitted_ids.append,
        on_task_cleared=on_cleared,
    )

    assert result["md_content"] == "# resubmitted"
    assert cleared_calls == ["cleared"]
    assert post_count == 1
    assert submitted_ids == ["t-resubmitted"]


@pytest.mark.asyncio
async def test_probe_miss_invokes_on_task_cleared_before_resubmit(monkeypatch):
    events: list[str] = []

    async def handle_post(url, files=None, data=None, timeout=None):
        events.append("post")
        return _MockResponse(400, text="bad pdf")

    async def handle_get(url, timeout=None):
        return _MockResponse(404)

    _install_router_client(monkeypatch, handle_post, handle_get)

    with pytest.raises(MineruTaskTerminalError):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=10,
            request_mode="async",
            resume_task_id="t-dead",
            poll_interval=0.001,
            on_task_cleared=lambda: events.append("cleared"),
        )

    assert events == ["cleared", "post"]


# ── 6. cancel_remote_task 尽力取消不抛错 ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "behavior,expected",
    [
        ("200", True),
        ("404", False),
        ("405", False),
        ("500", False),
        ("network_error", False),
    ],
)
async def test_cancel_remote_task_swallows_errors(monkeypatch, behavior, expected):
    seen = {}

    class FakeModelClient:
        async def delete(self, url, timeout=None):
            seen["url"] = url
            seen["timeout"] = timeout
            if behavior == "network_error":
                raise httpx.ConnectTimeout("timeout")
            return _MockResponse(int(behavior))

    monkeypatch.setattr(mineru_client, "get_model_client", lambda: FakeModelClient())

    ok = await cancel_remote_task("http://mineru.example/", "task/with space")
    assert ok is expected
    assert seen["url"] == "http://mineru.example/tasks/task%2Fwith%20space"
    assert isinstance(seen["timeout"], httpx.Timeout)
    assert seen["timeout"].read == 2.0


# ── 7. 独立短会话长度校验 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_persist_mineru_task_state_rejects_oversized_id(monkeypatch):
    called = False

    def fail_factory():
        nonlocal called
        called = True
        raise AssertionError("超长 task_id 不应写入数据库")

    monkeypatch.setattr(parse_service, "get_session_factory", fail_factory)
    await parse_service._persist_mineru_task_state(
        "fid-len", 1, "x" * 129, "fp-1", desc="保存"
    )
    assert not called


# ── 8. retry/parsing 缺 PDF 且指纹不匹配：400 且不删旧结果 ────────


@pytest.mark.asyncio
async def test_retry_parsing_missing_pdf_and_mismatched_fp_returns_400_without_deleting(
    isolated_mysql_db,
):
    temp_factory, _, cfg, tmp_path = isolated_mysql_db
    file_id = "fid-retry-fp-guard"
    assert not (tmp_path / f"{file_id}.pdf").exists()

    wrong_fp = compute_mineru_task_fingerprint(
        cfg.mineru.base_url, "different-backend", None
    )
    async with temp_factory() as s:
        s.add(
            FileModel(
                file_id=file_id,
                type_id="default",
                file_name="demo.pdf",
                parser="mineru",
                mineru_task_id="t-old-fp",
                mineru_task_fingerprint=wrong_fp,
                progress="complete",
                run_version=3,
            )
        )
        s.add(FileContent(file_id=file_id, file_content="# old md", middle_json="{}", page_mapping=[]))
        s.add(FileTable(file_id=file_id, table_index=0, total_table=1, table_name="t1", table_content="<table></table>"))
        s.add(FileChunk(file_id=file_id, chunk_id="c1", chunk_index=0, total_chunks=1, chunk_content="chunk1"))
        await s.commit()

    with pytest.raises(HTTPException) as exc_info:
        await file_router.retry_file(
            file_id=file_id,
            stage="parsing",
            background_tasks=BackgroundTasks(),
            mode="async",
            parser=None,
            force_reparse=False,
        )
    assert exc_info.value.status_code == 400

    # 断言旧结果、run_version 与 task_id 均完好保留
    async with temp_factory() as s:
        row = (await s.execute(select(FileModel).where(FileModel.file_id == file_id))).scalar_one()
        content = (await s.execute(select(FileContent).where(FileContent.file_id == file_id))).scalar_one_or_none()
        table = (await s.execute(select(FileTable).where(FileTable.file_id == file_id))).scalar_one_or_none()
        chunk = (await s.execute(select(FileChunk).where(FileChunk.file_id == file_id))).scalar_one_or_none()
        assert row.run_version == 3
        assert row.progress == "complete"
        assert row.mineru_task_id == "t-old-fp"
        assert content is not None and content.file_content == "# old md"
        assert table is not None
        assert chunk is not None
