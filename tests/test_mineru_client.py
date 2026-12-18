"""MinerU 客户端参数组装测试。"""

from __future__ import annotations

import pytest

from service import mineru_client


@pytest.mark.anyio
async def test_parse_pdf_max_parse_pages_sets_end_page(monkeypatch):
    seen = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"results": {"demo": {"md_content": "ok", "middle_json": {}}}}

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, files, data):
            seen["url"] = url
            seen["data"] = data
            return FakeResponse()

    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", FakeAsyncClient)

    result = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        file_id="fid",
        base_url="http://mineru.example",
        timeout=1,
        max_parse_pages=3,
    )

    assert result["md_content"] == "ok"
    assert seen["url"] == "http://mineru.example/file_parse"
    assert seen["data"]["start_page_id"] == "0"
    assert seen["data"]["end_page_id"] == "2"


@pytest.mark.anyio
async def test_parse_pdf_without_max_parse_pages_parses_all(monkeypatch):
    seen = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"results": {"demo": {"md_content": "ok", "middle_json": ""}}}

    class FakeAsyncClient:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, files, data):
            seen["data"] = data
            return FakeResponse()

    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", FakeAsyncClient)

    await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        file_id="fid",
        base_url="http://mineru.example",
        timeout=1,
    )

    assert seen["data"]["end_page_id"] == "99999"


class _MockResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.content = content
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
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
async def test_parse_pdf_async_full_lifecycle(monkeypatch):
    submitted_ids = []
    progress_events = []
    seen_post = {}
    poll_states = iter(["queued", "processing", "completed"])

    async def handle_post(url, files=None, data=None, timeout=None):
        seen_post["url"] = url
        seen_post["data"] = data
        return _MockResponse(
            202,
            {
                "task_id": "t-123",
                "status": "pending",
                "status_url": "http://internal-only:8000/tasks/t-123",
                "result_url": "http://internal-only:8000/tasks/t-123/result",
            },
        )

    async def handle_get(url, timeout=None):
        if url == "http://mineru.example/tasks/t-123":
            return _MockResponse(200, {"task_id": "t-123", "status": next(poll_states)})
        if url == "http://mineru.example/tasks/t-123/result":
            return _MockResponse(
                200,
                {"results": {"demo": {"md_content": "# 标题", "middle_json": {"pdf_info": [1]}}}},
            )
        raise AssertionError(f"意外请求 URL: {url}")

    _install_router_client(monkeypatch, handle_post, handle_get)

    async def on_submitted(tid):
        submitted_ids.append(tid)

    async def on_progress(tid, st):
        progress_events.append((tid, st))

    result = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        file_id="fid",
        base_url="http://mineru.example/",
        timeout=10,
        max_parse_pages=2,
        request_mode="async",
        backend="",
        poll_interval=0.001,
        on_task_submitted=on_submitted,
        on_progress=on_progress,
    )

    assert seen_post["url"] == "http://mineru.example/tasks"
    assert "backend" not in seen_post["data"]
    assert seen_post["data"]["end_page_id"] == "1"
    assert submitted_ids == ["t-123"]
    assert progress_events == [("t-123", "queued"), ("t-123", "processing")]
    assert result["md_content"] == "# 标题"
    assert result["middle_json"] == '{"pdf_info": [1]}'


@pytest.mark.anyio
async def test_parse_pdf_async_zip_result_fallback(monkeypatch):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/auto/demo.md", "# ZIP Markdown")
        zf.writestr("demo/auto/demo_middle.json", '{"pdf_info": []}')
    zip_bytes = buf.getvalue()

    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-zip"})

    async def handle_get(url, timeout=None):
        if url.endswith("/tasks/t-zip"):
            return _MockResponse(200, {"status": "completed"})
        return _MockResponse(
            200,
            content=zip_bytes,
            headers={"content-type": "application/zip"},
        )

    _install_router_client(monkeypatch, handle_post, handle_get)

    result = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        poll_interval=0.001,
    )
    assert result["md_content"] == "# ZIP Markdown"
    assert result["middle_json"] == '{"pdf_info": []}'


@pytest.mark.anyio
async def test_parse_pdf_async_poll_tolerates_transient_errors_and_fails_at_limit(monkeypatch):
    import httpx

    attempts = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-flaky"})

    async def handle_get_recover(url, timeout=None):
        nonlocal attempts
        if url.endswith("/result"):
            return _MockResponse(200, {"results": {"d": {"md_content": "ok", "middle_json": ""}}})
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timeout")
        if attempts == 2:
            return _MockResponse(502)
        return _MockResponse(200, {"status": "completed"})

    _install_router_client(monkeypatch, handle_post, handle_get_recover)
    res = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        poll_interval=0.001,
        poll_max_consecutive_errors=3,
    )
    assert res["md_content"] == "ok"

    async def handle_get_always_502(url, timeout=None):
        return _MockResponse(502)

    _install_router_client(monkeypatch, handle_post, handle_get_always_502)
    with pytest.raises(RuntimeError, match="连续返回 HTTP 502"):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=10,
            request_mode="async",
            poll_interval=0.001,
            poll_max_consecutive_errors=2,
        )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["404", "failed"])
async def test_parse_pdf_async_terminal_errors(monkeypatch, mode):
    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-term"})

    async def handle_get(url, timeout=None):
        if mode == "404":
            return _MockResponse(404, text="not found")
        return _MockResponse(200, {"status": "failed", "error": "OOM"})

    _install_router_client(monkeypatch, handle_post, handle_get)
    with pytest.raises(mineru_client.MineruTaskTerminalError):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=10,
            request_mode="async",
            poll_interval=0.001,
        )


@pytest.mark.anyio
async def test_parse_pdf_async_total_timeout(monkeypatch):
    async def handle_post(url, files=None, data=None, timeout=None):
        return _MockResponse(202, {"task_id": "t-slow"})

    async def handle_get(url, timeout=None):
        return _MockResponse(200, {"status": "processing"})

    _install_router_client(monkeypatch, handle_post, handle_get)
    with pytest.raises(TimeoutError, match="MinerU 异步解析超时"):
        await mineru_client.parse_pdf(
            "demo.pdf",
            b"%PDF",
            base_url="http://mineru.example",
            timeout=0.02,
            request_mode="async",
            poll_interval=0.005,
        )


@pytest.mark.anyio
async def test_parse_pdf_async_resume_completed_active_and_miss(monkeypatch):
    # 1. 已完成直接拉取结果，不重传
    post_calls = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        nonlocal post_calls
        post_calls += 1
        return _MockResponse(202, {"task_id": "t-new"})

    async def handle_get_completed(url, timeout=None):
        if url.endswith("/tasks/t-old"):
            return _MockResponse(200, {"status": "completed"})
        if url.endswith("/tasks/t-old/result"):
            return _MockResponse(200, {"results": {"d": {"md_content": "cached", "middle_json": ""}}})
        raise AssertionError(url)

    _install_router_client(monkeypatch, handle_post, handle_get_completed)
    res1 = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        resume_task_id="t-old",
        poll_interval=0.001,
    )
    assert res1["md_content"] == "cached"
    assert post_calls == 0

    # 2. 处理中继续轮询，不重传
    states = iter(["processing", "completed"])

    async def handle_get_active(url, timeout=None):
        if url.endswith("/tasks/t-old"):
            return _MockResponse(200, {"status": next(states)})
        if url.endswith("/tasks/t-old/result"):
            return _MockResponse(200, {"results": {"d": {"md_content": "resumed", "middle_json": ""}}})
        raise AssertionError(url)

    _install_router_client(monkeypatch, handle_post, handle_get_active)
    res2 = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        resume_task_id="t-old",
        poll_interval=0.001,
    )
    assert res2["md_content"] == "resumed"
    assert post_calls == 0

    # 3. 404 失踪后回落重新提交并回调新 task_id
    new_ids = []

    async def handle_get_miss(url, timeout=None):
        if url.endswith("/tasks/t-old"):
            return _MockResponse(404)
        if url.endswith("/tasks/t-new"):
            return _MockResponse(200, {"status": "completed"})
        if url.endswith("/tasks/t-new/result"):
            return _MockResponse(200, {"results": {"d": {"md_content": "fresh", "middle_json": ""}}})
        raise AssertionError(url)

    _install_router_client(monkeypatch, handle_post, handle_get_miss)
    res3 = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        resume_task_id="t-old",
        poll_interval=0.001,
        on_task_submitted=new_ids.append,
    )
    assert res3["md_content"] == "fresh"
    assert post_calls == 1
    assert new_ids == ["t-new"]


@pytest.mark.anyio
async def test_parse_pdf_async_submit_and_result_retries(monkeypatch):
    import httpx

    monkeypatch.setattr(mineru_client, "_SUBMIT_RETRY_DELAYS", (0.001, 0.001))
    monkeypatch.setattr(mineru_client, "_RESULT_RETRY_DELAYS", (0.001, 0.001))

    post_attempts = 0
    result_attempts = 0

    async def handle_post(url, files=None, data=None, timeout=None):
        nonlocal post_attempts
        post_attempts += 1
        if post_attempts == 1:
            return _MockResponse(503)
        return _MockResponse(202, {"task_id": "t-retry"})

    async def handle_get(url, timeout=None):
        nonlocal result_attempts
        if url.endswith("/tasks/t-retry"):
            return _MockResponse(200, {"status": "completed"})
        result_attempts += 1
        if result_attempts == 1:
            raise httpx.ReadTimeout("result timeout")
        return _MockResponse(200, {"results": {"d": {"md_content": "after-retry", "middle_json": ""}}})

    _install_router_client(monkeypatch, handle_post, handle_get)

    res = await mineru_client.parse_pdf(
        "demo.pdf",
        b"%PDF",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="async",
        poll_interval=0.001,
    )
    assert post_attempts == 2
    assert result_attempts == 2
    assert res["md_content"] == "after-retry"
