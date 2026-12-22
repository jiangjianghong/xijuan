"""parse_service 异步模式、mineru_task_id 持久化/续接与流式进度测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from service import parse_service, pipeline_service
from service.mineru_client import MineruTaskTerminalError, compute_mineru_task_fingerprint
from utils.concurrency import clear_limiters
from utils.config import AppConfig


class _FakeSelectResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _TrackingSession:
    def __init__(self, initial_parser=None, initial_task_id=None, initial_fingerprint=None):
        self.initial_parser = initial_parser
        self.initial_task_id = initial_task_id
        self.initial_fingerprint = initial_fingerprint
        self.updates: list[dict] = []
        self.rollback_calls = 0
        self.commit_calls = 0

    async def execute(self, stmt):
        params = stmt.compile().params
        if hasattr(stmt, "_values") or any(
            k in params
            for k in (
                "progress",
                "parser",
                "end_parsing_time",
                "mineru_task_id",
                "mineru_task_fingerprint",
            )
        ):
            self.updates.append(dict(params))
            return _FakeSelectResult(None)
        sql = str(stmt)
        if "mineru_task_id" in sql:
            return _FakeSelectResult((self.initial_task_id, self.initial_fingerprint))
        return _FakeSelectResult((self.initial_parser,))

    async def rollback(self):
        self.rollback_calls += 1

    async def commit(self):
        self.commit_calls += 1


class _FactoryAdapter:
    def __init__(self, session: _TrackingSession):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return None


@pytest.fixture(autouse=True)
def _setup_cfg(monkeypatch):
    clear_limiters()
    cfg = AppConfig(mineru={"request_mode": "async", "queue_width": 2})
    monkeypatch.setattr(parse_service, "get_config", lambda: cfg)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(
            return_value=SimpleNamespace(
                type_id="default", max_parse_pages=None, default_parser="mineru"
            )
        ),
    )
    yield cfg
    clear_limiters()


@pytest.mark.asyncio
async def test_parse_file_async_saves_in_separate_session_and_defers_clear(monkeypatch, _setup_cfg):
    cfg = _setup_cfg
    fp = compute_mineru_task_fingerprint(cfg.mineru.base_url, cfg.mineru.backend, None)
    outer_session = _TrackingSession(initial_parser="mineru")
    side_session = _TrackingSession(
        initial_parser="mineru", initial_task_id="old-task", initial_fingerprint=fp
    )
    monkeypatch.setattr(
        parse_service, "get_session_factory", lambda: (lambda: _FactoryAdapter(side_session))
    )

    seen_kwargs = {}

    async def fake_parse_pdf(**kwargs):
        seen_kwargs.update(kwargs)
        await kwargs["on_task_submitted"]("task-001")
        # 提交后通过独立短会话立即落库并携带参数指纹，不触碰外层 session
        assert any(
            u.get("mineru_task_id") == "task-001" and u.get("mineru_task_fingerprint") == fp
            for u in side_session.updates
        )
        assert not any("mineru_task_id" in u for u in outer_session.updates)
        return {"md_content": "# ok", "middle_json": "{}"}

    monkeypatch.setattr(parse_service, "parse_pdf", fake_parse_pdf)

    content, middle_json = await parse_service.parse_file(
        "demo.pdf", b"%PDF", "fid-1", outer_session
    )

    assert content == "# ok"
    assert middle_json == "{}"
    assert seen_kwargs["request_mode"] == "async"
    assert seen_kwargs["resume_task_id"] == "old-task"
    # Bug 23 延后清空：parse_file 返回前仅写 end_parsing_time，不提前清空 mineru_task_id
    assert "end_parsing_time" in outer_session.updates[-1]
    assert "mineru_task_id" not in outer_session.updates[-1]
    assert "mineru_task_fingerprint" not in outer_session.updates[-1]


@pytest.mark.asyncio
async def test_parse_file_async_preserves_task_id_on_timeout_and_clears_atomically_on_terminal(
    monkeypatch,
):
    mark_mock = AsyncMock()
    monkeypatch.setattr(parse_service, "mark_file_failed", mark_mock)

    # 1. TimeoutError 保留 mineru_task_id
    side1 = _TrackingSession()
    monkeypatch.setattr(
        parse_service, "get_session_factory", lambda: (lambda: _FactoryAdapter(side1))
    )

    async def timeout_parse(**kwargs):
        await kwargs["on_task_submitted"]("task-keep")
        raise TimeoutError("poll timeout")

    monkeypatch.setattr(parse_service, "parse_pdf", timeout_parse)
    session1 = _TrackingSession()
    with pytest.raises(TimeoutError):
        await parse_service.parse_file("demo.pdf", b"%PDF", "fid-2", session1)
    assert side1.updates[-1].get("mineru_task_id") == "task-keep"
    assert "mineru_task_id" not in mark_mock.call_args.kwargs

    # 2. MineruTaskTerminalError 不单独发 UPDATE，随 mark_file_failed 原子清空
    side2 = _TrackingSession()
    monkeypatch.setattr(
        parse_service, "get_session_factory", lambda: (lambda: _FactoryAdapter(side2))
    )

    async def terminal_parse(**kwargs):
        await kwargs["on_task_submitted"]("task-drop")
        raise MineruTaskTerminalError("404 gone", status_code=404)

    monkeypatch.setattr(parse_service, "parse_pdf", terminal_parse)
    session2 = _TrackingSession()
    with pytest.raises(MineruTaskTerminalError):
        await parse_service.parse_file("demo.pdf", b"%PDF", "fid-3", session2)
    assert side2.updates[-1].get("mineru_task_id") == "task-drop"
    assert mark_mock.call_args.kwargs["mineru_task_id"] is None
    assert mark_mock.call_args.kwargs["mineru_task_fingerprint"] is None


@pytest.mark.asyncio
async def test_pipeline_stream_helper_forwards_parsing_progress(monkeypatch):
    async def fake_parse_file(file_path, file_bytes, file_id, session, parser=None, on_progress=None):
        assert on_progress is not None
        await on_progress("t-stream", "queued")
        await on_progress("t-stream", "processing")
        return "# stream md", "{}"

    monkeypatch.setattr(pipeline_service, "parse_file", fake_parse_file)

    items = []
    async for kind, payload in pipeline_service._parse_file_with_stream_progress(
        "demo.pdf", b"%PDF", "fid-4", _TrackingSession()
    ):
        items.append((kind, payload))

    events = [p for k, p in items if k == "event"]
    results = [p for k, p in items if k == "result"]
    assert len(events) == 2
    assert "event: parsing_progress" in events[0]
    assert '"task_status": "queued"' in events[0]
    assert '"task_status": "processing"' in events[1]
    assert results == [("# stream md", "{}")]
