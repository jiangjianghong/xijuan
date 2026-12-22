"""MinerU 异步任务未知状态收敛与总期限约束测试（Bug 21 / N02 回归）。"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from service import mineru_client
from utils.config import MineruConfig


class _MockResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.content = content
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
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


@pytest.mark.anyio
@pytest.mark.parametrize("bad_status", ["expired", ""])
async def test_unknown_state_fails_fast_without_terminal_error(monkeypatch, bad_status):
    """回归 N02：连续未知/空状态在 3 次轮询后抛 MineruUnknownStateError，且不继承 MineruTaskTerminalError。"""
    poll_count = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-n02"})

    async def handle_get(url, timeout=None):
        nonlocal poll_count
        poll_count += 1
        return _MockResponse(200, {"task_id": "t-n02", "status": bad_status})

    _install_router_client(monkeypatch, handle_post, handle_get)

    with pytest.raises(mineru_client.MineruUnknownStateError) as exc_info:
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=10,
            request_mode="async",
            poll_interval=0.001,
        )

    assert not isinstance(exc_info.value, mineru_client.MineruTaskTerminalError)
    assert not issubclass(
        mineru_client.MineruUnknownStateError,
        mineru_client.MineruTaskTerminalError,
    )
    assert poll_count == 3
    assert "t-n02" in str(exc_info.value)


@pytest.mark.anyio
async def test_transient_unknown_state_resets_counter_and_completes(monkeypatch):
    """偶发未知状态后回到合法活跃状态会清零计数，最终正常完成。"""
    states = iter(["", "processing", "", "in_progress", "parsing", "converting", "completed"])
    poll_count = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-jitter"})

    async def handle_get(url, timeout=None):
        nonlocal poll_count
        if url.endswith("/result"):
            return _MockResponse(
                200,
                {"results": {"demo": {"md_content": "ok-after-jitter", "middle_json": ""}}},
            )
        poll_count += 1
        return _MockResponse(200, {"task_id": "t-jitter", "status": next(states)})

    _install_router_client(monkeypatch, handle_post, handle_get)

    result = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        poll_interval=0.001,
    )

    assert result["md_content"] == "ok-after-jitter"
    assert poll_count == 7


@pytest.mark.anyio
@pytest.mark.parametrize("bad_status", ["expired", "", "weird_state"])
async def test_probe_resume_task_returns_unknown_for_unlisted_status(bad_status):
    """_probe_resume_task 遇未收录状态必须返回 'unknown'，不再盲目当作 'active'。"""
    seen_timeout = {}

    class FakeClient:
        async def get(self, url, timeout=None):
            seen_timeout["value"] = timeout
            return _MockResponse(200, {"task_id": "t-old", "status": bad_status})

    outcome, payload = await mineru_client._probe_resume_task(
        FakeClient(),
        base_url="http://mineru.example",
        resume_task_id="t-old",
        poll_timeout=5.0,
    )

    assert outcome == "unknown"
    assert payload is None
    assert isinstance(seen_timeout["value"], httpx.Timeout)


@pytest.mark.anyio
async def test_resume_unknown_state_keeps_task_id_and_converges(monkeypatch):
    """续接探测返回 unknown 时不重提新任务覆盖旧 task_id，且计入连续 3 次未知阈值。"""
    post_count = 0
    get_count = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        nonlocal post_count
        post_count += 1
        return _MockResponse(202, {"task_id": "t-new"})

    async def handle_get(url, timeout=None):
        nonlocal get_count
        get_count += 1
        return _MockResponse(200, {"task_id": "t-old", "status": "expired"})

    _install_router_client(monkeypatch, handle_post, handle_get)

    with pytest.raises(mineru_client.MineruUnknownStateError) as exc_info:
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=10,
            request_mode="async",
            resume_task_id="t-old",
            poll_interval=0.001,
        )

    assert not isinstance(exc_info.value, mineru_client.MineruTaskTerminalError)
    assert post_count == 0
    assert get_count == 3
    assert "t-old" in str(exc_info.value)


@pytest.mark.anyio
async def test_resume_unknown_state_can_recover_on_active(monkeypatch):
    """续接探测偶发 unknown 后若下一次回到 processing -> completed，应保留原 task_id 完成。"""
    post_count = 0
    states = iter(["", "processing", "completed"])

    async def handle_post(url, files=None, data=None, timeout=None):
        nonlocal post_count
        post_count += 1
        return _MockResponse(202, {"task_id": "t-new"})

    async def handle_get(url, timeout=None):
        if url.endswith("/result"):
            return _MockResponse(
                200,
                {"results": {"demo": {"md_content": "recovered", "middle_json": ""}}},
            )
        return _MockResponse(200, {"task_id": "t-old", "status": next(states)})

    _install_router_client(monkeypatch, handle_post, handle_get)

    res = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        resume_task_id="t-old",
        poll_interval=0.001,
    )

    assert post_count == 0
    assert res["md_content"] == "recovered"


@pytest.mark.anyio
async def test_submit_slow_response_bounded_by_total_deadline(monkeypatch):
    """提交慢响应受总 deadline 约束：timeout=0.3s、submit_timeout=5s 时应在 ~0.3s 抛 TimeoutError。"""
    seen_timeout = {}

    async def handle_post(url, files=None, data=None, timeout=None):
        seen_timeout["value"] = timeout
        await asyncio.sleep(5.0)
        return _MockResponse(202, {"task_id": "t-slow-submit"})

    async def handle_get(url, timeout=None):
        raise AssertionError("不应进入轮询")

    _install_router_client(monkeypatch, handle_post, handle_get)

    start = time.monotonic()
    with pytest.raises(TimeoutError, match="MinerU 异步解析超时"):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=0.3,
            submit_timeout=5,
            result_timeout=5,
            request_mode="async",
            poll_interval=0.05,
        )
    elapsed = time.monotonic() - start

    assert isinstance(seen_timeout["value"], httpx.Timeout)
    assert seen_timeout["value"].read <= 0.35
    assert 0.2 <= elapsed < 1.0


@pytest.mark.anyio
async def test_fetch_result_slow_response_bounded_by_total_deadline(monkeypatch):
    """拉取结果慢响应受总 deadline 约束：timeout=0.3s、result_timeout=5s 时应在 ~0.3s 抛 TimeoutError。"""
    seen_timeout = {}

    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-slow-result"})

    async def handle_get(url, timeout=None):
        if url.endswith("/result"):
            seen_timeout["value"] = timeout
            await asyncio.sleep(5.0)
            return _MockResponse(200, {"results": {}})
        return _MockResponse(200, {"task_id": "t-slow-result", "status": "completed"})

    _install_router_client(monkeypatch, handle_post, handle_get)

    start = time.monotonic()
    with pytest.raises(TimeoutError, match="MinerU 异步解析超时"):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=0.3,
            submit_timeout=5,
            result_timeout=5,
            request_mode="async",
            poll_interval=0.01,
        )
    elapsed = time.monotonic() - start

    assert isinstance(seen_timeout["value"], httpx.Timeout)
    assert seen_timeout["value"].read <= 0.35
    assert 0.2 <= elapsed < 1.0


@pytest.mark.anyio
async def test_submit_and_result_retry_respect_expired_deadline(monkeypatch):
    """提交和拉取重试遇到剩余 deadline<=0 时立即抛 TimeoutError，且退避 sleep 被 remaining 截断。"""
    monkeypatch.setattr(mineru_client, "_SUBMIT_RETRY_DELAYS", (10.0, 10.0))
    monkeypatch.setattr(mineru_client, "_RESULT_RETRY_DELAYS", (10.0, 10.0))

    class FlakyClient:
        async def post(self, url, files=None, data=None, timeout=None):
            return _MockResponse(503)

        async def get(self, url, timeout=None):
            return _MockResponse(502)

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await mineru_client._submit_async_task(
            FlakyClient(),
            base_url="http://mineru.example",
            file_name="demo.pdf",
            file_content=b"%PDF",
            file_id="fid",
            max_parse_pages=None,
            backend=None,
            submit_timeout=5,
            deadline=time.monotonic() + 0.1,
        )
    assert time.monotonic() - start < 0.8

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await mineru_client._fetch_async_result(
            FlakyClient(),
            base_url="http://mineru.example",
            task_id="t-1",
            result_timeout=5,
            deadline=time.monotonic() + 0.1,
        )
    assert time.monotonic() - start < 0.8


def test_mineru_config_allows_large_parse_timeout():
    """parse_timeout=90000 必须继续合法通过校验，不被缩小或加小上限。"""
    cfg = MineruConfig(parse_timeout=90000)
    assert cfg.parse_timeout == 90000
