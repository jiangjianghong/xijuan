"""指定阶段异步重试的回调地址可选，覆盖实际 HTTP 与后台任务调度。"""

from contextlib import asynccontextmanager
import importlib
from types import SimpleNamespace

import pytest


@pytest.mark.anyio
@pytest.mark.parametrize("stage", [
    "tableing", "table_name_validating", "chunking", "embedding", "extracting", "analyzing",
])
@pytest.mark.parametrize("callback_url", [None, "http://callback.local/result"])
async def test_retry_async_callback_optional(client, monkeypatch, stage, callback_url):
    from app import app
    from model import database
    from model.database import get_db
    from service import invocation_log_service
    router = importlib.import_module("blue_print.file_router")
    calls = []

    class Session:
        async def execute(self, stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(
                file_id="file-1", file_name="example.pdf", type_id="default",
            ))

        async def commit(self):
            pass

    async def dependency():
        yield Session()

    @asynccontextmanager
    async def session_factory():
        yield Session()

    @asynccontextmanager
    async def slot(*args, **kwargs):
        yield

    async def run(file_id, requested_stage, session, **kwargs):
        calls.append((file_id, requested_stage, kwargs))

    async def empty_snapshot(session, type_id, field_versions=None, rule_versions=None):
        return {"fields": [], "rules": []}

    async def empty_configs(session, type_id, versions=None):
        return []

    async def create_log(**kwargs):
        return kwargs["log_id"]

    # 本用例只验证可选回调与后台调度；配置解析和日志持久化由各自测试覆盖。
    monkeypatch.setattr(database, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(router, "pipeline_slot", slot)
    monkeypatch.setattr(router, "run_from_stage", run)
    monkeypatch.setattr(router, "resolve_file_config_snapshot", empty_snapshot)
    monkeypatch.setattr(router, "resolve_field_configs", empty_configs)
    monkeypatch.setattr(router, "resolve_rule_configs", empty_configs)
    monkeypatch.setattr(router, "track_file_call", slot)
    monkeypatch.setattr(invocation_log_service, "create_log", create_log)
    app.dependency_overrides[get_db] = dependency
    try:
        params = {"mode": "async"}
        if callback_url:
            params["callback_url"] = callback_url
        response = await client.post(f"/file/file-1/retry/{stage}", params=params)
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200
    assert response.json()["code"] == 200
    expected_stage = "tableing" if stage == "table_name_validating" else stage
    assert len(calls) == 1
    assert calls[0][0] == "file-1"
    assert calls[0][1] == expected_stage
    assert calls[0][2]["callback_url"] == callback_url
    assert calls[0][2]["callback_mode"] == "full"
