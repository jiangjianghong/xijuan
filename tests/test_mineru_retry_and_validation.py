"""Bug 22 回归测试：MinerU 异步轮询抖动退避、响应容错、URL 编码、配置校验与快照一致性。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from blue_print.settings_router import get_settings_auth, get_settings_service, router as settings_router
from service import mineru_client, parse_service
from service.settings_auth_service import SettingsAuthService
from service.settings_service import SettingsService
from utils import config as config_module
from utils.concurrency import clear_limiters
from utils.config import AppConfig, MineruConfig


class _MockResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data=None,
        content: bytes = b"",
        headers: dict | None = None,
        text: str = "",
        json_error: Exception | None = None,
    ):
        self.status_code = status_code
        self._json_data = json_data
        self._json_error = json_error
        self.content = content
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        # 复刻 httpx 0.28.1 行为：非 2xx（含 3xx 重定向）均抛出 HTTPStatusError。
        if not (200 <= self.status_code < 300):
            req = httpx.Request("GET", "http://mineru.example")
            resp = httpx.Response(self.status_code, request=req, text=self.text, headers=self.headers)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

    def json(self):
        if self._json_error is not None:
            raise self._json_error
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


# ── 1. MineruConfig 配置校验与 PATCH /settings/config 422 ─────────


def test_mineru_config_validation_boundaries():
    # 默认值与超大 parse_timeout 均合法
    default_cfg = MineruConfig()
    assert default_cfg.poll_interval == 2.0
    assert default_cfg.poll_max_consecutive_errors == 8

    large_cfg = MineruConfig(parse_timeout=90000)
    assert large_cfg.parse_timeout == 90000

    # poll_interval 下限/上限
    with pytest.raises(ValidationError):
        MineruConfig(poll_interval=0.01)
    with pytest.raises(ValidationError):
        MineruConfig(poll_interval=1e-6)
    with pytest.raises(ValidationError):
        MineruConfig(poll_interval=60.1)

    # poll_max_consecutive_errors 边界
    with pytest.raises(ValidationError):
        MineruConfig(poll_max_consecutive_errors=0)
    with pytest.raises(ValidationError):
        MineruConfig(poll_max_consecutive_errors=51)

    # base_url 协议与主机校验
    for bad_url in ("ftp://x", "mineru.local:8888", "http://", "https://", ""):
        with pytest.raises(ValidationError):
            MineruConfig(base_url=bad_url)

    # 跨字段超时关系校验
    with pytest.raises(ValidationError, match="submit_timeout"):
        MineruConfig(parse_timeout=30, submit_timeout=60, poll_timeout=10, result_timeout=10)
    with pytest.raises(ValidationError, match="poll_timeout"):
        MineruConfig(parse_timeout=30, submit_timeout=10, poll_timeout=40, result_timeout=10)
    with pytest.raises(ValidationError, match="result_timeout"):
        MineruConfig(parse_timeout=30, submit_timeout=10, poll_timeout=10, result_timeout=50)


@pytest.mark.asyncio
async def test_patch_settings_config_rejects_micro_poll_interval_422(tmp_path: Path, monkeypatch):
    cfg_data = {
        "mineru": {
            "base_url": "http://mineru.test",
            "backend": "auto",
            "queue_width": 1,
            "parse_timeout": 1200,
            "submit_timeout": 60,
            "poll_interval": 2.0,
            "poll_timeout": 15,
            "result_timeout": 120,
            "poll_max_consecutive_errors": 8,
            "max_file_size": 104857600,
        },
        "settings": {
            "password": "admin-password",
            "session_minutes": 30,
            "secure_cookie": False,
        },
    }
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    cfg = AppConfig.model_validate(cfg_data)
    monkeypatch.setattr(config_module, "_current_config", cfg)

    settings_service = SettingsService(cfg_path)
    auth_service = SettingsAuthService(
        password_provider=lambda: "admin-password",
        session_minutes_provider=lambda: 30,
    )
    app = FastAPI()
    app.include_router(settings_router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login_res = await client.post(
            "/settings/login",
            json={"username": "admin", "password": "admin-password"},
        )
        assert login_res.status_code == 200
        version = (await client.get("/settings/config")).json()["data"]["version"]

        patch_res = await client.patch(
            "/settings/config",
            json={
                "base_version": version,
                "changes": {"mineru": {"poll_interval": 1e-6}},
            },
        )
        assert patch_res.status_code == 422


# ── 2. 轮询瞬断容错（502 + HTML 200 + 302）与 jitter 退避 ───────────


@pytest.mark.asyncio
async def test_poll_tolerates_502_html_200_and_302_then_completes(monkeypatch):
    retry_calls = []

    def fake_compute_retry_delay(attempt, retry_after_header=None, base=1.0, cap=30.0):
        retry_calls.append((attempt, retry_after_header, base, cap))
        return 0.001

    monkeypatch.setattr(mineru_client, "compute_retry_delay", fake_compute_retry_delay)
    poll_count = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-rollout"})

    async def handle_get(url, timeout=None):
        nonlocal poll_count
        if url.endswith("/result"):
            return _MockResponse(
                200,
                {"results": {"demo": {"md_content": "# survived", "middle_json": "{}"}}},
            )
        poll_count += 1
        if poll_count <= 4:
            headers = {"retry-after": "12"} if poll_count == 2 else {}
            return _MockResponse(502, headers=headers, text="Bad Gateway")
        if poll_count == 5:
            return _MockResponse(
                200,
                text="<html>maintenance</html>",
                headers={"content-type": "text/html"},
                json_error=json.JSONDecodeError("Expecting value", "<html>", 0),
            )
        if poll_count == 6:
            return _MockResponse(
                302,
                text="Found",
                headers={"location": "/maintenance"},
            )
        return _MockResponse(200, {"status": "completed"})

    _install_router_client(monkeypatch, handle_post, handle_get)

    res = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        poll_interval=0.005,
        poll_max_consecutive_errors=8,
    )

    assert res["md_content"] == "# survived"
    assert poll_count == 7
    assert len(retry_calls) == 6
    assert [c[0] for c in retry_calls] == [0, 1, 2, 3, 4, 5]
    assert retry_calls[1][1] == "12"
    assert all(c[2] == 0.005 and c[3] == 30.0 for c in retry_calls)


@pytest.mark.asyncio
async def test_probe_resume_task_lightweight_retries_and_404_no_retry(monkeypatch):
    monkeypatch.setattr(mineru_client, "_PROBE_RETRY_DELAYS", (0.001, 0.001))
    monkeypatch.setattr(mineru_client, "compute_retry_delay", lambda *a, **kw: 0.001)

    attempts = 0

    class FlakyProbeClient:
        async def get(self, url, timeout=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ConnectError("reset")
            if attempts == 2:
                return _MockResponse(502, text="bad gateway")
            return _MockResponse(200, {"status": "completed"})

    outcome, _ = await mineru_client._probe_resume_task(
        FlakyProbeClient(),
        base_url="http://mineru.example",
        resume_task_id="t-resume",
        poll_timeout=5.0,
    )
    assert outcome == "completed"
    assert attempts == 3

    # 404 不应触发重试
    miss_attempts = 0

    class MissProbeClient:
        async def get(self, url, timeout=None):
            nonlocal miss_attempts
            miss_attempts += 1
            return _MockResponse(404)

    miss_outcome, _ = await mineru_client._probe_resume_task(
        MissProbeClient(),
        base_url="http://mineru.example",
        resume_task_id="t-gone",
        poll_timeout=5.0,
    )
    assert miss_outcome == "miss"
    assert miss_attempts == 1


# ── 3. URL task_id 编码、未知 JSON 抛错与显式 0 参数不被吞掉 ───────


@pytest.mark.asyncio
async def test_task_id_is_url_encoded_in_probe_poll_and_result(monkeypatch):
    raw_task_id = "a/b?c=1"
    encoded = "a%2Fb%3Fc%3D1"
    seen_urls: list[str] = []
    states = iter(["processing", "completed"])

    async def handle_post(url, files=None, data=None, timeout=None):
        raise AssertionError("resume 不应提交新任务")

    async def handle_get(url, timeout=None):
        seen_urls.append(url)
        if url == f"http://mineru.example/tasks/{encoded}":
            return _MockResponse(200, {"status": next(states)})
        if url == f"http://mineru.example/tasks/{encoded}/result":
            return _MockResponse(200, {"md_content": "# encoded", "middle_json": ""})
        raise AssertionError(f"未正确编码 task_id: {url}")

    _install_router_client(monkeypatch, handle_post, handle_get)

    res = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        resume_task_id=raw_task_id,
        poll_interval=0.001,
    )
    assert res["md_content"] == "# encoded"
    assert seen_urls == [
        f"http://mineru.example/tasks/{encoded}",
        f"http://mineru.example/tasks/{encoded}",
        f"http://mineru.example/tasks/{encoded}/result",
    ]


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"foo": "bar"},
        {"results": {}},
        ["unexpected-list"],
        None,
    ],
)
def test_parse_response_payload_rejects_unknown_json_structure(bad_payload):
    resp = _MockResponse(200, bad_payload)
    with pytest.raises(RuntimeError, match="无法识别"):
        mineru_client._parse_response_payload(resp)


@pytest.mark.asyncio
async def test_parse_pdf_does_not_swallow_explicit_zero_timeouts(monkeypatch):
    captured = {}

    async def fake_async(**kwargs):
        captured.update(kwargs)
        return {"md_content": "ok", "middle_json": ""}

    monkeypatch.setattr(mineru_client, "_parse_pdf_async", fake_async)

    await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        request_mode="async",
        timeout=0,
        submit_timeout=0,
        poll_timeout=0,
        result_timeout=0,
        poll_max_consecutive_errors=0,
    )

    assert captured["timeout"] == 0
    assert captured["submit_timeout"] == 0
    assert captured["poll_timeout"] == 0
    assert captured["result_timeout"] == 0
    assert captured["poll_max_consecutive_errors"] == 0


# ── 4. 排队后一次性抓取完整配置快照 ───────────────────────────────


class _FakeSelectResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeSession:
    async def execute(self, stmt):
        params = stmt.compile().params
        if hasattr(stmt, "_values") or any(
            k in params for k in ("progress", "parser", "end_parsing_time", "mineru_task_id")
        ):
            return _FakeSelectResult(None)
        return _FakeSelectResult(("mineru", None))

    async def rollback(self):
        return None

    async def commit(self):
        return None


class _FakeSessionFactory:
    async def __aenter__(self):
        return _FakeSession()

    async def __aexit__(self, exc_type, exc, tb):
        return None


@pytest.mark.asyncio
async def test_parse_file_captures_single_mineru_snapshot_after_token(monkeypatch):
    clear_limiters()
    try:
        initial_cfg = AppConfig(
            mineru={
                "request_mode": "async",
                "base_url": "http://initial.example",
                "backend": "auto",
                "queue_width": 1,
                "parse_timeout": 120,
                "submit_timeout": 20,
                "poll_interval": 1.0,
                "poll_timeout": 10,
                "result_timeout": 30,
                "poll_max_consecutive_errors": 6,
            }
        )
        token_cfg = AppConfig(
            mineru={
                "request_mode": "async",
                "base_url": "http://snapshot.example",
                "backend": "pipeline-v2",
                "queue_width": 1,
                "parse_timeout": 600,
                "submit_timeout": 45,
                "poll_interval": 3.5,
                "poll_timeout": 25,
                "result_timeout": 90,
                "poll_max_consecutive_errors": 12,
            }
        )
        later_cfg = AppConfig(
            mineru={
                "request_mode": "async",
                "base_url": "http://later.example",
                "backend": "pipeline-v3",
                "queue_width": 1,
                "parse_timeout": 999,
                "submit_timeout": 99,
                "poll_interval": 9.0,
                "poll_timeout": 55,
                "result_timeout": 150,
                "poll_max_consecutive_errors": 20,
            }
        )
        state = {"cfg": initial_cfg}
        monkeypatch.setattr(parse_service, "get_config", lambda: state["cfg"])
        monkeypatch.setattr(
            parse_service,
            "get_file_type_runtime_config",
            AsyncMock(
                return_value=SimpleNamespace(
                    type_id="default",
                    max_parse_pages=None,
                    default_parser="mineru",
                )
            ),
        )

        monkeypatch.setattr(parse_service, "get_session_factory", lambda: _FakeSessionFactory)
        gate = asyncio.Event()
        holder_acquired = asyncio.Event()
        captured_kwargs: dict = {}

        async def fake_parse_pdf(**kwargs):
            captured_kwargs.update(kwargs)
            # 模拟执行期间配置再次热更，不应影响已传入的参数
            state["cfg"] = later_cfg
            return {"md_content": "# snap", "middle_json": "{}"}

        monkeypatch.setattr(parse_service, "parse_pdf", fake_parse_pdf)

        limiter = parse_service.get_limiter("mineru_parse", 1)

        async def hold_slot():
            async with limiter.context({"file_id": "holder", "stage": "parsing"}):
                holder_acquired.set()
                await gate.wait()

        holder_task = asyncio.create_task(hold_slot())
        await holder_acquired.wait()

        parse_task = asyncio.create_task(
            parse_service.parse_file("demo.pdf", b"%PDF", "fid-snap", _FakeSession())
        )
        await asyncio.sleep(0.05)
        # 排队期间热更配置为 token_cfg，随后放行令牌
        state["cfg"] = token_cfg
        gate.set()

        await holder_task
        content, middle = await parse_task

        assert content == "# snap"
        assert middle == "{}"
        assert captured_kwargs["base_url"] == "http://snapshot.example"
        assert captured_kwargs["backend"] == "pipeline-v2"
        assert captured_kwargs["timeout"] == 600
        assert captured_kwargs["submit_timeout"] == 45
        assert captured_kwargs["poll_interval"] == 3.5
        assert captured_kwargs["poll_timeout"] == 25
        assert captured_kwargs["result_timeout"] == 90
        assert captured_kwargs["poll_max_consecutive_errors"] == 12
    finally:
        clear_limiters()
