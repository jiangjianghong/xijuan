"""全局共享 HTTP 连接池、分阶段超时、退避抖动与联网搜索限流测试。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from utils import callback, concurrency, http_pool, llm_client, vl_client, web_search
from utils.config import AppConfig, get_config, replace_config


@pytest.fixture
def isolated_http_config():
    """隔离测试配置与限流器，并在测试结束后关闭共享池。"""
    previous = get_config()
    yield previous
    replace_config(previous)
    concurrency.clear_limiters()


async def _start_keepalive_server(handler):
    """启动支持 HTTP/1.1 Keep-Alive 并统计真实 TCP 连接数的本地模拟服务。"""
    stats = {"connections": 0, "requests": 0}

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        stats["connections"] += 1
        try:
            while True:
                request_line = await reader.readline()
                if not request_line:
                    break
                headers: dict[str, str] = {}
                while True:
                    line = await reader.readline()
                    if not line or line in (b"\r\n", b"\n"):
                        break
                    name, _, val = line.decode("latin-1").partition(":")
                    headers[name.strip().lower()] = val.strip()
                content_length = int(headers.get("content-length", "0"))
                if content_length > 0:
                    await reader.readexactly(content_length)
                stats["requests"] += 1
                body_bytes = handler(request_line.decode("latin-1").strip(), stats["requests"])
                response = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body_bytes)}\r\n".encode("ascii")
                    + b"Connection: keep-alive\r\n\r\n"
                    + body_bytes
                )
                writer.write(response)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}", stats


async def test_shared_pools_reuse_tcp_connections_and_disable_trust_env(
    monkeypatch, isolated_http_config
):
    await http_pool.close_http_pools()
    http_pool.init_http_pools()

    model_client = http_pool.get_model_client()
    callback_client = http_pool.get_callback_client()
    assert model_client is http_pool.get_model_client()
    assert callback_client is http_pool.get_callback_client()
    assert model_client._trust_env is False
    assert callback_client._trust_env is False
    assert model_client.follow_redirects is False
    assert callback_client.follow_redirects is False

    # 监控调用过程中不得再新建 AsyncClient
    created = 0
    real_async_client = httpx.AsyncClient

    def counting_client(*args, **kwargs):
        nonlocal created
        created += 1
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", counting_client)

    def make_body(request_line: str, _idx: int) -> bytes:
        if "/chat/completions" in request_line:
            return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")
        return b'{"ok": true}'

    server, base_url, stats = await _start_keepalive_server(make_body)
    try:
        cfg = AppConfig(
            extraction={
                "base_url": f"{base_url}/v1",
                "model": "pool-test",
                "api_key": "k",
                "timeout": 10,
                "retry_count": 1,
            },
            callback={"timeout": 2.5},
        )
        replace_config(cfg)
        concurrency.clear_limiters()

        for _ in range(50):
            assert await llm_client.chat_completion("ping") == "ok"
            await callback.notify_callback(f"{base_url}/cb", "f1", "complete")
        await callback.flush_callback_queue(timeout=5.0)

        assert created == 0
        assert stats["requests"] == 100
        # 50 次 LLM + 50 次回调共两条共享池，正常仅建立 2 条 keep-alive 连接
        assert stats["connections"] <= 4
    finally:
        await callback.drain_callback_queue(timeout=5.0)
        await http_pool.close_http_pools()
        server.close()
        await server.wait_closed()


def test_http_pool_isolates_clients_across_event_loops():
    seen: list[httpx.AsyncClient] = []

    async def worker():
        http_pool.init_http_pools()
        client = http_pool.get_model_client()
        assert not client.is_closed
        seen.append(client)
        await http_pool.close_http_pools()
        assert client.is_closed

    asyncio.run(worker())
    asyncio.run(worker())
    assert len(seen) == 2
    assert seen[0] is not seen[1]


def test_build_httpx_timeout_stages():
    model_to = http_pool.build_httpx_timeout(60.0)
    assert model_to.connect == 10.0
    assert model_to.pool == 10.0
    assert model_to.write == 30.0
    assert model_to.read == 60.0

    cb_to = http_pool.build_httpx_timeout(2.5, connect_timeout=min(2.5, 2.0))
    assert cb_to.connect == 2.0
    assert cb_to.pool == 2.0
    assert cb_to.write == 2.5
    assert cb_to.read == 2.5

    tiny_to = http_pool.build_httpx_timeout(0.5, connect_timeout=min(0.5, 2.0))
    assert tiny_to.connect == 0.5
    assert tiny_to.pool == 0.5
    assert tiny_to.write == 0.5
    assert tiny_to.read == 0.5


def test_compute_retry_delay_retry_after_and_full_jitter():
    assert http_pool.compute_retry_delay(0, "3") == 3.0
    assert http_pool.compute_retry_delay(0, "999", cap=30.0) == 30.0
    assert http_pool.compute_retry_delay(0, "0", cap=30.0) == 0.1

    future = datetime.now(timezone.utc) + timedelta(seconds=5)
    parsed = http_pool.compute_retry_delay(0, format_datetime(future, usegmt=True), cap=30.0)
    assert 3.0 <= parsed <= 6.0

    past = datetime.now(timezone.utc) - timedelta(seconds=10)
    assert http_pool.compute_retry_delay(0, format_datetime(past, usegmt=True), cap=30.0) == 0.1

    upper = min(30.0, 1.0 * (2 ** 2))
    samples = [http_pool.compute_retry_delay(2, None, base=1.0, cap=30.0) for _ in range(20)]
    assert all(0.0 <= s <= upper for s in samples)
    assert len(set(samples)) > 1

    bad_samples = [http_pool.compute_retry_delay(1, "not-a-date", base=1.0, cap=30.0) for _ in range(20)]
    assert all(0.0 <= s <= 2.0 for s in bad_samples)
    assert len(set(bad_samples)) > 1


async def test_web_search_empty_config_fails_fast_without_http(monkeypatch, isolated_http_config):
    called = False

    class ForbiddenClient:
        async def post(self, *args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("空配置下不应发起 HTTP 请求")

    monkeypatch.setattr(web_search, "get_model_client", lambda: ForbiddenClient())

    # 空 api_key
    replace_config(AppConfig(web_search={"base_url": "https://search.test/v1", "api_key": "  "}))
    with pytest.raises(ValueError):
        await web_search.bocha_web_search("测试查询")
    assert called is False

    # 空 base_url
    replace_config(AppConfig(web_search={"base_url": "", "api_key": "secret"}))
    with pytest.raises(ValueError):
        await web_search.bocha_web_search("测试查询")
    assert called is False


async def test_web_search_respects_global_limit_and_releases_before_backoff(
    monkeypatch, isolated_http_config
):
    replace_config(
        AppConfig(
            web_search={
                "base_url": "https://search.test/v1",
                "api_key": "secret",
                "retry_count": 2,
                "timeout": 5,
            },
            concurrency={"global_web_search": 2},
        )
    )
    concurrency.clear_limiters()

    active = 0
    peak = 0

    class FakeResponse:
        def __init__(self, status_code: int, payload=None, headers=None):
            self.status_code = status_code
            self._payload = payload or {"data": {"webPages": {"value": []}}}
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("POST", "https://search.test/v1")
                raise httpx.HTTPStatusError(
                    "429",
                    request=req,
                    response=httpx.Response(self.status_code, request=req, headers=self.headers),
                )

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self):
            self.calls = 0

        async def post(self, url, **kwargs):
            nonlocal active, peak
            self.calls += 1
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return FakeResponse(200)

    monkeypatch.setattr(web_search, "get_model_client", lambda: FakeClient())
    await asyncio.gather(*(web_search.bocha_web_search(f"q-{i}") for i in range(10)))
    assert peak == 2

    # 429 退避期间不得占用 global_web_search 槽位
    limiter = concurrency.get_limiter("global_web_search", 2)
    observed_active_during_sleep: list[int] = []
    observed_sleeps: list[float] = []
    attempts = 0

    class RetryClient:
        async def post(self, url, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return FakeResponse(429, headers={"Retry-After": "3"})
            return FakeResponse(200)

    async def fake_sleep(seconds: float):
        observed_sleeps.append(seconds)
        observed_active_during_sleep.append(limiter.snapshot()["active"])

    monkeypatch.setattr(web_search, "get_model_client", lambda: RetryClient())
    monkeypatch.setattr(web_search.asyncio, "sleep", fake_sleep)
    await web_search.bocha_web_search("retry-q")

    assert attempts == 2
    assert observed_sleeps == [3.0]
    assert observed_active_during_sleep == [0]


async def test_vl_chat_releases_limiter_before_resp_json(monkeypatch, isolated_http_config):
    replace_config(
        AppConfig(
            vl_model={
                "base_url": "http://vl.test/v1",
                "model": "vl",
                "api_key": "secret",
                "timeout": 10,
            },
            concurrency={"global_vl": 2},
        )
    )
    concurrency.clear_limiters()
    limiter = concurrency.get_limiter("global_vl", 2)
    active_during_json: list[int] = []
    client_gets = 0

    class SlowJsonResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            active_during_json.append(limiter.snapshot()["active"])
            return {"choices": [{"message": {"content": "ok"}}]}

    class FakeClient:
        async def post(self, url, **kwargs):
            assert isinstance(kwargs["timeout"], httpx.Timeout)
            return SlowJsonResponse()

    fake = FakeClient()

    def get_client():
        nonlocal client_gets
        client_gets += 1
        return fake

    monkeypatch.setattr(vl_client, "get_model_client", get_client)
    res = await vl_client.vl_chat([{"role": "user", "content": "hi"}], max_retries=2)
    assert res["choices"][0]["message"]["content"] == "ok"
    assert active_during_json == [0]
    assert client_gets == 1


async def test_callback_hot_timeout_passes_staged_timeout_to_shared_client(
    monkeypatch, isolated_http_config
):
    seen_timeouts: list[httpx.Timeout] = []

    class FakeClient:
        async def post(self, url, json, timeout):
            seen_timeouts.append(timeout)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback, "get_callback_client", lambda: FakeClient())

    replace_config(AppConfig(callback={"timeout": 2.5}))
    await callback.notify_callback("http://cb.test/hook", "f1", "parsing")
    replace_config(AppConfig(callback={"timeout": 6.0}))
    await callback.notify_callback("http://cb.test/hook", "f1", "complete")
    await callback.flush_callback_queue(timeout=5.0)

    assert seen_timeouts[0] == httpx.Timeout(connect=2.0, pool=2.0, write=2.5, read=2.5)
    assert seen_timeouts[1] == httpx.Timeout(connect=2.0, pool=2.0, write=6.0, read=6.0)
