"""parse_service 异步模式、mineru_task_id 持久化/续接与流式进度测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from service import parse_service, pipeline_service
from service.mineru_client import MineruTaskTerminalError
from utils.concurrency import clear_limiters
from utils.config import AppConfig


class _FakeSelectResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _TrackingSession:
    def __init__(self, initial_parser=None, initial_task_id=None):
        self.initial_parser = initial_parser
        self.initial_task_id = initial_task_id
        self.updates: list[dict] = []
        self.rollback_calls = 0
        self.commit_calls = 0

    async def execute(self, stmt):
        params = stmt.compile().params
        if hasattr(stmt, "_values") or any(
            k in params for k in ("progress", "parser", "end_parsing_time", "mineru_task_id")
        ):
            self.updates.append(dict(params))
            return _FakeSelectResult(None)
        return _FakeSelectResult((self.initial_parser, self.initial_task_id))

    async def rollback(self):
        self.rollback_calls += 1

    async def commit(self):
        self.commit_calls += 1


@pytest.fixture(autouse=True)
def _setup_cfg(monkeypatch):
    clear_limiters()
    cfg = AppConfig(mineru={"request_mode": "async", "queue_width": 2})
    monkeypatch.setattr(parse_service, "get_config", lambda: cfg)
    monkeypatch.setattr(
        parse_service,
        "get_file_type_runtime_config",
        AsyncMock(return_value=SimpleNamespace(type_id="default", max_parse_pages=None, default_parser="mineru")),
    )
    yield cfg
    clear_limiters()


@pytest.mark.asyncio
async def test_parse_file_async_saves_and_clears_mineru_task_id(monkeypatch):
    seen_kwargs = {}

    async def fake_parse_pdf(**kwargs):
        seen_kwargs.update(kwargs)
        await kwargs["on_task_submitted"]("task-001")
        # 提交后立即落库并 commit
        assert any(u.get("mineru_task_id") == "task-001" for u in session.updates)
        return {"md_content": "# ok", "middle_json": "{}"}

    monkeypatch.setattr(parse_service, "parse_pdf", fake_parse_pdf)
    session = _TrackingSession(initial_parser="mineru", initial_task_id="old-task")

    content, middle_json = await parse_service.parse_file(
        "demo.pdf", b"%PDF", "fid-1", session
    )

    assert content == "# ok"
    assert middle_json == "{}"
    assert seen_kwargs["request_mode"] == "async"
    assert seen_kwargs["resume_task_id"] == "old-task"
    # 解析成功结束时清空 mineru_task_id
    assert session.updates[-1].get("mineru_task_id") is None
    assert "end_parsing_time" in session.updates[-1]


@pytest.mark.asyncio
async def test_parse_file_async_preserves_task_id_on_timeout_and_clears_on_terminal(monkeypatch):
    monkeypatch.setattr(parse_service, "mark_file_failed", AsyncMock())

    # 1. TimeoutError 保留 mineru_task_id
    async def timeout_parse(**kwargs):
        await kwargs["on_task_submitted"]("task-keep")
        raise TimeoutError("poll timeout")

    monkeypatch.setattr(parse_service, "parse_pdf", timeout_parse)
    session1 = _TrackingSession()
    with pytest.raises(TimeoutError):
        await parse_service.parse_file("demo.pdf", b"%PDF", "fid-2", session1)
    assert session1.updates[-1].get("mineru_task_id") == "task-keep"

    # 2. MineruTaskTerminalError 清空 mineru_task_id
    async def terminal_parse(**kwargs):
        await kwargs["on_task_submitted"]("task-drop")
        raise MineruTaskTerminalError("404 gone")

    monkeypatch.setattr(parse_service, "parse_pdf", terminal_parse)
    session2 = _TrackingSession()
    with pytest.raises(MineruTaskTerminalError):
        await parse_service.parse_file("demo.pdf", b"%PDF", "fid-3", session2)
    assert "mineru_task_id" in session2.updates[-1]
    assert session2.updates[-1]["mineru_task_id"] is None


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
