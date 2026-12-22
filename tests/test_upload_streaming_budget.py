"""Bug 20 回归测试：上传流式分块落盘、零 bytes 路径传参、队列预算控制与重试文件句柄复位。"""

from __future__ import annotations

import asyncio
import importlib
import io
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError
from starlette.datastructures import Headers, UploadFile

from model import database
from service import (
    invocation_log_service,
    mineru_client,
    parse_service,
    pipeline_service,
    retention_service,
    upload_budget,
)
from utils import vl_client
from utils.config import AppConfig, StorageConfig

file_router = importlib.import_module("blue_print.file_router")


class _FakeResult:
    def __init__(self, first_value=None, scalar_value=None):
        self._first = first_value
        self._scalar = scalar_value

    def first(self):
        return self._first

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return []


class _FakeSession:
    """隔离 DB 的桩会话：记录插入的 File 记录及是否发生 commit。"""

    def __init__(self, *, files_store: list | None = None, fail_on_commit: bool = False):
        self.files_store = files_store if files_store is not None else []
        self.fail_on_commit = fail_on_commit
        self.pending: list = []
        self.commits = 0
        self.rollbacks = 0
        self.is_active = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, *args, **kwargs):
        sql = str(stmt)
        if "doc_type" in sql:
            return _FakeResult(first_value=("default", "mineru"))
        return _FakeResult()

    def add(self, obj):
        self.pending.append(obj)

    async def commit(self):
        if self.fail_on_commit:
            raise RuntimeError("模拟 DB commit 失败")
        self.commits += 1
        self.files_store.extend(self.pending)
        self.pending.clear()

    async def rollback(self):
        self.rollbacks += 1
        self.pending.clear()


@pytest.fixture(autouse=True)
def _clean_budget_and_parts():
    upload_budget.reset_upload_budget()
    yield
    upload_budget.reset_upload_budget()


@pytest.fixture
def upload_env(tmp_path, monkeypatch):
    """隔离存储目录、配置、DB 会话工厂与依赖调用的轻量测试环境。"""
    cfg = AppConfig(
        mineru={"max_file_size": 1024},
        storage={
            "max_queued_files": 50,
            "max_queued_bytes": 0,
            "min_free_disk_bytes": 0,
        },
    )
    files_store: list = []
    commit_behavior = {"fail": False}

    def _session_factory():
        return _FakeSession(files_store=files_store, fail_on_commit=commit_behavior["fail"])

    async def _empty_params(type_id, db):
        return []

    async def _fake_snapshot(db, type_id, field_versions=None, rule_versions=None):
        return {"fields": [], "rules": []}

    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)
    monkeypatch.setattr(file_router, "get_config", lambda: cfg)
    monkeypatch.setattr(database, "get_session_factory", lambda: _session_factory)
    monkeypatch.setattr(file_router, "get_session_factory", lambda: _session_factory)
    monkeypatch.setattr(file_router, "resolve_file_config_snapshot", _fake_snapshot)
    monkeypatch.setattr("service.type_param_store.load_type_param_defs", _empty_params)
    monkeypatch.setattr(invocation_log_service, "create_log", AsyncMock(return_value="log-1"))
    monkeypatch.setattr(file_router, "trigger_retention_check", lambda: None)
    monkeypatch.setattr(
        shutil_disk_usage_target := __import__("shutil"),
        "disk_usage",
        lambda _path: SimpleNamespace(total=10**12, used=0, free=10**12),
    )
    del shutil_disk_usage_target
    return SimpleNamespace(
        tmp_path=tmp_path,
        cfg=cfg,
        files_store=files_store,
        commit_behavior=commit_behavior,
    )


def _make_upload(data: bytes, filename: str = "demo.pdf") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename)


class _TrackingUploadFile:
    """记录每次 read(size) 请求的块大小，验证流式 1 MiB 分块读取。"""

    def __init__(self, data: bytes, filename: str = "big.pdf"):
        self._buf = io.BytesIO(data)
        self.filename = filename
        self.read_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return self._buf.read(size)


def _make_request_with_headers(headers: dict[str, str]):
    return SimpleNamespace(
        headers=Headers(headers),
        query_params=SimpleNamespace(multi_items=lambda: []),
        form=AsyncMock(return_value=SimpleNamespace(multi_items=lambda: [])),
    )


def test_storage_config_budget_defaults_and_validation():
    cfg = StorageConfig()
    assert cfg.max_queued_files == 50
    assert cfg.max_queued_bytes == 4 * 1024 * 1024 * 1024
    assert cfg.min_free_disk_bytes == 2 * 1024 * 1024 * 1024

    # 0 表示不限
    unlimited = StorageConfig(max_queued_bytes=0, min_free_disk_bytes=0)
    assert unlimited.max_queued_bytes == 0
    assert unlimited.min_free_disk_bytes == 0

    with pytest.raises(ValidationError):
        StorageConfig(max_queued_files=0)
    with pytest.raises(ValidationError):
        StorageConfig(max_queued_bytes=-1)
    with pytest.raises(ValidationError):
        StorageConfig(min_free_disk_bytes=-1)


def test_upload_budget_atomic_and_idempotent():
    assert upload_budget.try_reserve_file_slot("t1", max_files=2) is True
    assert upload_budget.try_reserve_file_slot("t2", max_files=2) is True
    assert upload_budget.try_reserve_file_slot("t3", max_files=2) is False

    assert upload_budget.add_reserved_bytes("t1", 60, max_bytes=100) is True
    assert upload_budget.add_reserved_bytes("t2", 50, max_bytes=100) is False
    # 拒绝时不得污染已有字节数
    assert upload_budget.snapshot() == {
        "active_files": 2,
        "reserved_bytes": 60,
        "lease_count": 2,
    }
    assert upload_budget.add_reserved_bytes("t2", 40, max_bytes=100) is True
    assert upload_budget.snapshot()["reserved_bytes"] == 100

    # 重复释放必须幂等
    assert upload_budget.release_budget("t1") is True
    assert upload_budget.release_budget("t1") is False
    assert upload_budget.release_budget("t2") is True
    assert upload_budget.snapshot() == {
        "active_files": 0,
        "reserved_bytes": 0,
        "lease_count": 0,
    }


async def test_e19_oversized_upload_returns_413_and_cleans_part_file(upload_env):
    """回归 E19：max_file_size=1024，上传 1025 字节返 HTTP 413、删 .part、DB 无记录、预算归零。"""
    bg = BackgroundTasks()
    upload = _make_upload(b"%PDF-" + b"x" * 1020)  # 1025 字节

    with pytest.raises(HTTPException) as exc_info:
        await file_router.parse_file(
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

    assert exc_info.value.status_code == 413
    assert bg.tasks == []
    assert upload_env.files_store == []
    assert list(upload_env.tmp_path.glob("*.pdf")) == []
    tmp_dir = upload_env.tmp_path / ".tmp"
    assert not tmp_dir.exists() or list(tmp_dir.glob("*.part")) == []
    assert upload_budget.snapshot() == {
        "active_files": 0,
        "reserved_bytes": 0,
        "lease_count": 0,
    }


async def test_content_length_header_rejects_413_before_reading(upload_env):
    """请求头 Content-Length 超过 max_file_size + 10 MiB 时未读正文直接返 413。"""
    bg = BackgroundTasks()
    upload = _TrackingUploadFile(b"%PDF-small")
    req = _make_request_with_headers({"content-length": str(1024 + 10 * 1024 * 1024 + 1)})

    with pytest.raises(HTTPException) as exc_info:
        await file_router.parse_file(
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
            request=req,
        )

    assert exc_info.value.status_code == 413
    assert upload.read_sizes == []
    assert upload_budget.snapshot()["active_files"] == 0


async def test_e05_background_and_pipeline_receive_only_path_no_bytes(upload_env, monkeypatch):
    """回归 E05：后台任务与管线仅传 pdf_path: Path（无 bytes），且按 1 MiB 分块并登记活跃 .part。"""
    upload_env.cfg.mineru.max_file_size = 5 * 1024 * 1024
    pdf_bytes = b"%PDF-1.4\n" + b"A" * (2 * 1024 * 1024 + 123)
    upload = _TrackingUploadFile(pdf_bytes, "large.pdf")

    part_events: list[tuple[str, str]] = []
    orig_reg = file_router.register_active_upload_part
    orig_unreg = file_router.unregister_active_upload_part

    def _track_reg(p):
        part_events.append(("reg", Path(p).name))
        orig_reg(p)

    def _track_unreg(p):
        part_events.append(("unreg", Path(p).name))
        orig_unreg(p)

    monkeypatch.setattr(file_router, "register_active_upload_part", _track_reg)
    monkeypatch.setattr(file_router, "unregister_active_upload_part", _track_unreg)

    captured_pipeline_args: list[tuple] = []

    async def _fake_run_pipeline(*args, **kwargs):
        captured_pipeline_args.append((args, kwargs))
        return None

    monkeypatch.setattr(file_router, "run_pipeline", _fake_run_pipeline)

    bg = BackgroundTasks()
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
    assert len(bg.tasks) == 1

    # 校验分块读取每块均为 1 MiB，且写入期间登记/解除了活跃 .part
    assert upload.read_sizes and all(sz == 1024 * 1024 for sz in upload.read_sizes)
    assert len(part_events) == 2
    assert part_events[0][0] == "reg" and part_events[1][0] == "unreg"
    assert part_events[0][1].endswith(".part")

    # 校验 BackgroundTasks 参数中没有任何 bytes 对象，且含 Path
    task = bg.tasks[0]
    for a in task.args:
        assert not isinstance(a, (bytes, bytearray)), f"后台参数不应包含 bytes: {type(a)}"
    for v in task.kwargs.values():
        assert not isinstance(v, (bytes, bytearray)), f"后台 kwargs 不应包含 bytes: {type(v)}"
    assert any(isinstance(a, Path) for a in task.args)

    # 执行前预算已预占 1 件 + 实际字节数
    assert upload_budget.snapshot() == {
        "active_files": 1,
        "reserved_bytes": len(pdf_bytes),
        "lease_count": 1,
    }

    # 执行后台任务完成后预算必须归零，且 run_pipeline 收到 Path 而非 bytes
    await task()
    assert len(captured_pipeline_args) == 1
    pipe_args, _ = captured_pipeline_args[0]
    assert isinstance(pipe_args[2], Path)
    assert pipe_args[2].read_bytes() == pdf_bytes
    assert upload_budget.snapshot() == {
        "active_files": 0,
        "reserved_bytes": 0,
        "lease_count": 0,
    }


async def test_budget_limits_429_and_disk_full_503(upload_env, monkeypatch):
    """验证件数满 429+Retry-After、字节预算超限 429+Retry-After、磁盘不足 503。"""
    upload_env.cfg.storage.max_queued_files = 2
    upload_env.cfg.storage.max_queued_bytes = 500

    # 1. 占满件数上限
    assert upload_budget.try_reserve_file_slot("held-1", 2) is True
    assert upload_budget.try_reserve_file_slot("held-2", 2) is True
    with pytest.raises(HTTPException) as exc_429_files:
        await file_router.parse_file(
            background_tasks=BackgroundTasks(),
            file=_make_upload(b"%PDF-1"),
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
    assert exc_429_files.value.status_code == 429
    assert exc_429_files.value.headers and "Retry-After" in exc_429_files.value.headers

    # 2. 释放件数，验证字节预算超限返回 429 并清理 .part
    upload_budget.release_budget("held-1")
    upload_budget.release_budget("held-2")
    with pytest.raises(HTTPException) as exc_429_bytes:
        await file_router.parse_file(
            background_tasks=BackgroundTasks(),
            file=_make_upload(b"%PDF-" + b"b" * 600),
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
    assert exc_429_bytes.value.status_code == 429
    assert exc_429_bytes.value.headers and "Retry-After" in exc_429_bytes.value.headers
    assert list(upload_env.tmp_path.glob("*.pdf")) == []
    assert upload_budget.snapshot()["active_files"] == 0
    assert upload_budget.snapshot()["reserved_bytes"] == 0

    # 3. 模拟 disk_usage.free 低于阈值返 503
    upload_env.cfg.storage.min_free_disk_bytes = 2 * 1024 * 1024 * 1024
    monkeypatch.setattr(
        __import__("shutil"),
        "disk_usage",
        lambda _p: SimpleNamespace(total=10**10, used=10**10 - 1024, free=1024),
    )
    with pytest.raises(HTTPException) as exc_503:
        await file_router.parse_file(
            background_tasks=BackgroundTasks(),
            file=_make_upload(b"%PDF-1"),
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
    assert exc_503.value.status_code == 503
    assert upload_budget.snapshot()["active_files"] == 0


async def test_db_commit_failure_unlinks_pdf_and_releases_budget(upload_env):
    """DB 写入失败时必须删除已落位 PDF 并归还预算，不留孤儿文件或泄漏配额。"""
    upload_env.commit_behavior["fail"] = True
    with pytest.raises(RuntimeError, match="模拟 DB commit 失败"):
        await file_router.parse_file(
            background_tasks=BackgroundTasks(),
            file=_make_upload(b"%PDF-db-fail"),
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

    assert list(upload_env.tmp_path.glob("*.pdf")) == []
    assert upload_budget.snapshot() == {
        "active_files": 0,
        "reserved_bytes": 0,
        "lease_count": 0,
    }


async def test_budget_released_on_cancel_and_stream_exit(upload_env, monkeypatch):
    """后台任务取消或流式提前关闭均必须归还预算。"""
    entered = asyncio.Event()

    async def _slow_pipeline(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def _slow_stream(*args, **kwargs):
        yield "data: start\n\n"
        await asyncio.Event().wait()

    monkeypatch.setattr(file_router, "run_pipeline", _slow_pipeline)
    monkeypatch.setattr(file_router, "run_pipeline_stream", _slow_stream)

    # 1. async 取消
    bg = BackgroundTasks()
    await file_router.parse_file(
        background_tasks=bg,
        file=_make_upload(b"%PDF-cancel"),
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
    t = asyncio.create_task(bg.tasks[0]())
    await entered.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert upload_budget.snapshot()["active_files"] == 0
    assert upload_budget.snapshot()["reserved_bytes"] == 0

    # 2. stream 提前关闭
    resp = await file_router.parse_file(
        background_tasks=BackgroundTasks(),
        file=_make_upload(b"%PDF-stream"),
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
    it = resp.body_iterator
    first = await anext(it)
    assert "start" in first
    await it.aclose()
    assert upload_budget.snapshot()["active_files"] == 0
    assert upload_budget.snapshot()["reserved_bytes"] == 0


async def test_mineru_submit_retry_reopens_pdf_path_handle(tmp_path, monkeypatch):
    """重试 POST /tasks 时每次必须重新 open(pdf_path, 'rb')，第 2 次实际上传完整字节数（非 0）。"""
    pdf_bytes = b"%PDF-1.4\n" + b"Z" * 4096
    pdf_file = tmp_path / "retry.pdf"
    pdf_file.write_bytes(pdf_bytes)

    uploaded_lengths: list[int] = []
    seen_handles: list = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = ""

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, timeout=None):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, files, data, timeout=None):
            self.calls += 1
            _, file_obj, _ = files["files"]
            seen_handles.append(file_obj)
            content = file_obj.read()
            uploaded_lengths.append(len(content))
            if self.calls == 1:
                raise httpx.ConnectError("simulated transient connect error")
            return _FakeResp(200, {"task_id": "task-ok"})

        async def get(self, url, timeout=None):
            if url.endswith("/result"):
                return _FakeResp(200, {"md_content": "# ok", "middle_json": "{}"})
            return _FakeResp(200, {"status": "completed"})

    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(mineru_client, "_SUBMIT_RETRY_DELAYS", (0.01,))

    res = await mineru_client.parse_pdf(
        "retry.pdf",
        pdf_path=pdf_file,
        file_id="fid-retry",
        base_url="http://mineru.example",
        request_mode="async",
        timeout=5,
        poll_interval=0.01,
    )

    assert res["md_content"] == "# ok"
    assert uploaded_lengths == [len(pdf_bytes), len(pdf_bytes)]
    assert all(h.closed for h in seen_handles)


async def test_mineru_sync_streams_from_pdf_path(tmp_path, monkeypatch):
    """同步模式传 pdf_path 时流式打开并读完整内容，结束后句柄关闭。"""
    pdf_bytes = b"%PDF-1.4 sync"
    pdf_file = tmp_path / "sync.pdf"
    pdf_file.write_bytes(pdf_bytes)
    seen = {}

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"results": {"doc": {"md_content": "# sync", "middle_json": {}}}}

    class _FakeClient:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, files, data):
            _, file_obj, _ = files["files"]
            seen["handle"] = file_obj
            seen["data"] = file_obj.read()
            return _FakeResp()

    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", _FakeClient)

    res = await mineru_client.parse_pdf(
        "sync.pdf",
        pdf_path=pdf_file,
        file_id="fid-sync",
        base_url="http://mineru.example",
        request_mode="sync",
        timeout=5,
    )
    assert res["md_content"] == "# sync"
    assert seen["data"] == pdf_bytes
    assert seen["handle"].closed is True


async def test_retry_parsing_passes_path_without_read_bytes(tmp_path, monkeypatch):
    """run_from_stage('parsing') 传 Path 不整文件 read_bytes()。"""
    pdf_file = tmp_path / "fid_r.pdf"
    pdf_file.write_bytes(b"%PDF-retry-path")
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)

    def _forbid_read_bytes(self):
        raise AssertionError("retry/parsing 不应调用 read_bytes()")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)

    seen_sources = []

    async def _fake_parse_file(file_path, source, file_id, session, **kwargs):
        seen_sources.append(source)
        return "# ok", None

    class _FakeMilvus:
        def connect(self):
            pass

        def delete_by_file_id(self, fid):
            pass

    monkeypatch.setattr(pipeline_service, "parse_file", _fake_parse_file)
    monkeypatch.setattr(pipeline_service, "save_file_content", AsyncMock())
    monkeypatch.setattr(pipeline_service, "parse_tables", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(pipeline_service, "embed_chunks", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(pipeline_service, "submit_to_milvus", AsyncMock())
    monkeypatch.setattr(pipeline_service, "run_extraction", AsyncMock(return_value={"total": 0}))
    monkeypatch.setattr(pipeline_service, "run_analysis", AsyncMock(return_value={"total": 0}))
    monkeypatch.setattr(pipeline_service, "notify_callback", AsyncMock())
    monkeypatch.setattr(pipeline_service, "mark_file_failed_with_retry", AsyncMock(return_value=True))
    monkeypatch.setattr(pipeline_service, "MilvusClient", _FakeMilvus)
    monkeypatch.setattr(
        pipeline_service,
        "get_file_type_runtime_config",
        AsyncMock(return_value=SimpleNamespace(type_id="default", enable_embedding=False)),
    )

    class _RetryResult(_FakeResult):
        def __init__(self, scalar_value=None, all_items=None):
            super().__init__(scalar_value=scalar_value)
            self._all = all_items if all_items is not None else []

        def all(self):
            return list(self._all)

    class _RetrySession(_FakeSession):
        async def execute(self, stmt, *args, **kwargs):
            sql = str(stmt)
            if "file_chunk" in sql:
                return _RetryResult(
                    all_items=[
                        SimpleNamespace(
                            file_id="fid_r",
                            chunk_id="c1",
                            chunk_index=0,
                            total_chunks=1,
                            chunk_content="ok",
                        )
                    ]
                )
            return _RetryResult(
                scalar_value=SimpleNamespace(
                    file_id="fid_r",
                    file_name="orig.pdf",
                    run_version=1,
                    config_snapshot={"fields": [], "rules": []},
                    mineru_task_id=None,
                    file_content="# ok",
                    page_mapping=[],
                )
            )

    await pipeline_service.run_from_stage("fid_r", "parsing", _RetrySession(), run_version=1)
    assert seen_sources == [pdf_file]
    assert not isinstance(seen_sources[0], (bytes, bytearray))


async def test_get_file_pdf_registers_and_releases_active_pdf_scope(tmp_path, monkeypatch):
    """GET /file/{file_id}/pdf 登记活跃读者并在响应后台任务执行后释放。"""
    pdf_file = tmp_path / "preview_001.pdf"
    pdf_file.write_bytes(b"%PDF-preview")
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)

    resp = await file_router.get_file_pdf("preview_001")
    assert retention_service._is_active_pdf("preview_001") is True
    assert resp.background is not None
    await resp.background()
    assert retention_service._is_active_pdf("preview_001") is False

    # 不存在时不得泄漏活跃登记
    with pytest.raises(HTTPException) as exc_404:
        await file_router.get_file_pdf("nonexistent_002")
    assert exc_404.value.status_code == 404
    assert retention_service._is_active_pdf("nonexistent_002") is False
