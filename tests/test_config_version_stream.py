"""配置版本在调试流式响应中的回归测试。"""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest

from model.schemas import ExtractionTestRequest

extraction_router = importlib.import_module("blue_print.extraction_router")
file_router = importlib.import_module("blue_print.file_router")


def test_analysis_result_display_uses_matching_rule_version():
    result = SimpleNamespace(rule_id="validity", rule_version=1)
    file_snapshot = {"version": 2, "rule_name": "当前规则", "rule_type": "calc"}
    history = {
        ("validity", 1): {"version": 1, "rule_name": "旧规则", "rule_type": "judge"},
    }

    selected = file_router._analysis_result_display_config(result, file_snapshot, history)
    assert selected == history[("validity", 1)]

    result.rule_version = 2
    selected = file_router._analysis_result_display_config(result, file_snapshot, history)
    assert selected == file_snapshot


@pytest.mark.anyio
async def test_extraction_debug_stream_returns_selected_version(monkeypatch):
    field = SimpleNamespace(version=4)

    async def load_debug_field(_request, _db):
        return field

    async def resolve_params(_file_id, _params, _db):
        return {}

    async def fake_extraction_stream(*_args):
        yield {"event": "done", "data": {"extracted_value": "123"}}

    async def passthrough_model_config(stream, _overrides):
        async for item in stream:
            yield item

    def render_params(current_field, _params):
        return current_field, {}

    from contextlib import asynccontextmanager
    from model import database
    from service import type_params

    @asynccontextmanager
    async def fake_session():
        yield object()

    monkeypatch.setattr(database, "get_session_factory", lambda: fake_session)
    monkeypatch.setattr(extraction_router, "_load_debug_field", load_debug_field)
    monkeypatch.setattr(extraction_router, "resolve_debug_params", resolve_params)
    monkeypatch.setattr(extraction_router, "test_field_extraction_stream", fake_extraction_stream)
    monkeypatch.setattr(extraction_router, "model_config_stream", passthrough_model_config)
    monkeypatch.setattr(type_params, "render_field_params", render_params)

    request = ExtractionTestRequest(file_id="file-1", field_id="metric", version=4)
    response = await extraction_router.test_extraction_stream(request)
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)

    event_text = "".join(chunks)
    data_line = next(line for line in event_text.splitlines() if line.startswith("data: "))
    assert json.loads(data_line.removeprefix("data: ")) == {
        "extracted_value": "123",
        "version": 4,
    }
