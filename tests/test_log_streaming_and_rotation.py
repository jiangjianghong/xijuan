"""Bug 36 专项测试：loguru 异步轮转策略、倒序分块 tail、鉴权节流、订阅上限与句柄及时关闭。"""

from __future__ import annotations

import asyncio
import importlib
import os
import time
import zipfile
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

log_router = importlib.import_module("blue_print.log_router")


def _make_request(
    *,
    identity: str = "admin",
    cookie: str = "tok",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    req_headers = list(headers or [])
    if identity == "admin" and cookie:
        req_headers.append((b"cookie", f"xijuan_session={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/log/stream",
            "headers": req_headers,
            "query_string": b"",
            "client": ("127.0.0.1", 50000),
            "state": {"auth_identity": identity},
        },
        receive,
    )


def _format_line(idx: int, level: str = "INFO", text: str = "测试日志内容") -> str:
    return f"2026-12-23 12:00:00 | {level:<8} | default | file_{idx % 10} | seq={idx} {text}\n"


@pytest.fixture(autouse=True)
def _reset_subscriber_count():
    log_router._active_subscribers = 0
    yield
    log_router._active_subscribers = 0


def test_tail_lines_100mb_performance_and_exact_offset(tmp_path):
    """100 MB 合成日志倒序 tail 200 行耗时 <50ms，内容精确且 end_offset == file_size。"""
    log_file = tmp_path / "app_2026-12-23.log"
    filler_line = "2026-12-23 10:00:00 | INFO     | default | f0 | " + ("A" * 200) + "\n"
    filler_chunk = (filler_line * 400).encode("utf-8")  # ~100 KB / 块
    target_size = 100 * 1024 * 1024
    expected_tail = [_format_line(i, text="尾部中文验证") for i in range(1, 201)]

    with log_file.open("wb") as fh:
        written = 0
        while written < target_size:
            fh.write(filler_chunk)
            written += len(filler_chunk)
        for line in expected_tail:
            fh.write(line.encode("utf-8"))

    file_size = log_file.stat().st_size
    assert file_size > target_size

    start = time.perf_counter()
    lines, end_offset = log_router._tail_lines_with_offset(log_file, 200, chunk_size=65536)
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert end_offset == file_size
    assert lines == expected_tail
    assert elapsed_ms < 50.0, f"100 MB 文件倒序 tail 200 行耗时过长: {elapsed_ms:.2f}ms"


def test_tail_lines_utf8_cross_chunk_boundary_and_long_line(tmp_path):
    """多字节中文 UTF-8 跨 64 KB 块边界及超长单行均不乱码、不截断。"""
    log_file = tmp_path / "app_utf8.log"
    chunk_size = 65536

    # 精确构造让 3 字节汉字「中」跨过末尾 64 KB 边界
    prefix = "2026-12-23 11:00:00 | INFO     | - | - | "
    tail_without_last = "第二行无乱码中文😀结尾\n"
    tail_bytes_len = len(tail_without_last.encode("utf-8"))
    # 让「中」(\xe4\xb8\xad) 的前 1~2 字节落在 chunk_size 之外
    line1_prefix = "a" * (chunk_size - tail_bytes_len - 1)
    content = prefix + line1_prefix + "中" + "尾段中文测试\n" + tail_without_last
    raw = content.encode("utf-8")
    log_file.write_bytes(raw)

    lines, end_offset = log_router._tail_lines_with_offset(log_file, 2, chunk_size=chunk_size)
    assert end_offset == len(raw)
    assert lines == [prefix + line1_prefix + "中" + "尾段中文测试\n", tail_without_last]
    assert "\ufffd" not in "".join(lines)

    # 超长单行（超过 3 个 64 KB 块）
    long_line = "2026-12-23 11:05:00 | INFO     | - | - | " + ("长" * 70000)
    long_file = tmp_path / "app_long.log"
    long_bytes = long_line.encode("utf-8")
    assert len(long_bytes) > chunk_size * 3
    long_file.write_bytes(long_bytes)

    got, offset = log_router._tail_lines_with_offset(long_file, 1, chunk_size=chunk_size)
    assert offset == len(long_bytes)
    assert got == [long_line]


def test_tail_lines_edge_cases(tmp_path):
    """覆盖空文件、lines=0、无末尾换行及 CRLF。"""
    empty = tmp_path / "app_empty.log"
    empty.write_bytes(b"")
    assert log_router._tail_lines_with_offset(empty, 10) == ([], 0)
    assert log_router._tail_lines_with_offset(empty, 0) == ([], 0)

    crlf = tmp_path / "app_crlf.log"
    data = b"l1\r\nl2\r\nl3"
    crlf.write_bytes(data)
    assert log_router._tail_lines_with_offset(crlf, 0) == ([], len(data))
    assert log_router._tail_lines_with_offset(crlf, 2) == (["l2\n", "l3"], len(data))
    assert log_router._tail_lines_with_offset(crlf, 10) == (["l1\n", "l2\n", "l3"], len(data))


async def test_recent_logs_endpoint_and_path_traversal_guard(tmp_path, monkeypatch):
    """/log/recent 返回精确尾部日志且保留路径穿越防护。"""
    monkeypatch.setattr(log_router, "_LOGS_DIR", tmp_path)
    log_file = tmp_path / "app_2026-12-23.log"
    expected = [_format_line(i) for i in range(1, 251)]
    log_file.write_text("".join(expected), encoding="utf-8")

    app = FastAPI()
    app.include_router(log_router.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/log/recent", params={"lines": 200})
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["file"] == log_file.name
        assert len(body["lines"]) == 200
        assert body["lines"][0]["line"] == expected[50].rstrip("\n")
        assert body["lines"][-1]["line"] == expected[-1].rstrip("\n")

        # 防路径穿越
        bad = await client.get("/log/recent", params={"file": "../config.yaml"})
        assert bad.status_code == 400


async def test_stream_auth_throttling_burst_1000_lines(tmp_path, monkeypatch):
    """0.2s 内突发写入 1,000 行日志推送给 /log/stream，session_valid 调用次数 <= 2。"""
    monkeypatch.setattr(log_router, "_LOGS_DIR", tmp_path)
    log_file = tmp_path / "app_2026-12-23.log"
    log_file.write_text("", encoding="utf-8")

    from service import settings_auth_service

    validate_calls = 0

    def spy_validate(token):
        nonlocal validate_calls
        validate_calls += 1
        return token == "tok"

    monkeypatch.setattr(settings_auth_service.settings_auth, "validate", spy_validate)

    req = _make_request(identity="admin", cookie="tok")
    response = await log_router.stream_logs(req, file=None, tail=0)
    it = response.body_iterator
    try:
        ready = await anext(it)
        assert "event: ready" in ready

        # 突发写入 1,000 行日志
        burst = "".join(_format_line(i, text="突发压测") for i in range(1000))
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(burst)

        start = time.perf_counter()
        received = 0
        while received < 1000:
            chunk = await asyncio.wait_for(anext(it), timeout=3.0)
            if "event: line" in chunk:
                received += 1
        elapsed = time.perf_counter() - start
        assert received == 1000
        assert elapsed < 2.0
        assert validate_calls <= 2, f"鉴权未节流: 实际调用 {validate_calls} 次"
    finally:
        await it.aclose()


async def test_stream_subscriber_limit_returns_429_and_recovers(tmp_path, monkeypatch):
    """占满 20 个并发订阅后第 21 个返 HTTP 429，关闭 1 个后恢复可连。"""
    monkeypatch.setattr(log_router, "_LOGS_DIR", tmp_path)
    from service import settings_auth_service

    monkeypatch.setattr(settings_auth_service.settings_auth, "validate", lambda token: True)

    iterators = []
    try:
        for _ in range(log_router.MAX_LOG_SUBSCRIBERS):
            resp = await log_router.stream_logs(_make_request(), tail=0)
            it = resp.body_iterator
            assert "event: ready" in await anext(it)
            iterators.append(it)

        assert log_router._active_subscribers == log_router.MAX_LOG_SUBSCRIBERS

        with pytest.raises(HTTPException) as exc_info:
            await log_router.stream_logs(_make_request(), tail=0)
        assert exc_info.value.status_code == 429

        # 关闭 1 个后恢复可连
        first = iterators.pop(0)
        await first.aclose()
        assert log_router._active_subscribers == log_router.MAX_LOG_SUBSCRIBERS - 1

        recovered = await log_router.stream_logs(_make_request(), tail=0)
        it_new = recovered.body_iterator
        assert "event: ready" in await anext(it_new)
        iterators.append(it_new)
        assert log_router._active_subscribers == log_router.MAX_LOG_SUBSCRIBERS
    finally:
        for it in iterators:
            await it.aclose()
    assert log_router._active_subscribers == 0


async def test_stream_rotates_to_new_file_from_offset_zero(tmp_path, monkeypatch):
    """跟随最新文件时发生轮转，新文件从偏移 0 读取不漏行。"""
    monkeypatch.setattr(log_router, "_LOGS_DIR", tmp_path)
    monkeypatch.setattr(log_router, "_POLL_INTERVAL_SECONDS", 0.05)

    from service import settings_auth_service

    monkeypatch.setattr(settings_auth_service.settings_auth, "validate", lambda token: True)

    old_file = tmp_path / "app_2026-12-22.log"
    old_file.write_text(_format_line(1, text="旧文件行"), encoding="utf-8")
    os.utime(old_file, (1_700_000_000, 1_700_000_000))

    response = await log_router.stream_logs(_make_request(), file=None, tail=1)
    it = response.body_iterator
    try:
        assert "event: ready" in await anext(it)
        first_line = await anext(it)
        assert "旧文件行" in first_line

        # 创建更新的新日志文件，包含 3 行（模拟跨天或大小轮转后新文件立即有写入）
        new_file = tmp_path / "app_2026-12-23.log"
        new_file.write_text(
            _format_line(10, text="新文件第1行")
            + _format_line(11, text="新文件第2行")
            + _format_line(12, text="新文件第3行"),
            encoding="utf-8",
        )
        os.utime(new_file, (1_700_000_100, 1_700_000_100))

        rotated = await asyncio.wait_for(anext(it), timeout=2.0)
        assert "event: rotated" in rotated
        assert new_file.name in rotated

        got_lines = []
        for _ in range(3):
            got_lines.append(await asyncio.wait_for(anext(it), timeout=2.0))
        assert "新文件第1行" in got_lines[0]
        assert "新文件第2行" in got_lines[1]
        assert "新文件第3行" in got_lines[2]
    finally:
        await it.aclose()


def test_read_log_batch_closes_handle_and_handles_truncation(tmp_path):
    """批读后文件句柄已关闭（Windows 下可立即重命名/删除），且截断/换 inode 后重置偏移 0。"""
    log_file = tmp_path / "app_handle.log"
    content = "".join(_format_line(i) for i in range(5))
    log_file.write_text(content, encoding="utf-8")

    rows, pos, inode, rotated, has_more = log_router._read_log_batch(log_file, 0, None, batch_lines=2)
    assert len(rows) == 2
    assert has_more is True
    assert rotated is False

    # 句柄已关闭，Windows 下可直接 rename
    backup = tmp_path / "app_handle.bak"
    log_file.rename(backup)

    # 模拟原地新建同名文件且写入更短的新内容，必须从偏移 0 读取
    log_file.write_text(_format_line(99, text="轮转重建首行"), encoding="utf-8")
    rows2, pos2, inode2, rotated2, has_more2 = log_router._read_log_batch(log_file, pos, inode, batch_lines=10)
    assert rotated2 is True
    assert has_more2 is False
    assert len(rows2) == 1
    assert "轮转重建首行" in rows2[0][0]
    assert pos2 == log_file.stat().st_size
    assert inode2 is not None


async def test_stream_slow_client_does_not_hold_open_file_handle(tmp_path, monkeypatch):
    """慢客户端挂起在 yield 时文件句柄已关闭（不阻塞重命名）。"""
    monkeypatch.setattr(log_router, "_LOGS_DIR", tmp_path)
    monkeypatch.setattr(log_router, "_POLL_INTERVAL_SECONDS", 1.0)
    from service import settings_auth_service

    monkeypatch.setattr(settings_auth_service.settings_auth, "validate", lambda token: True)

    log_file = tmp_path / "app_slow.log"
    log_file.write_text(_format_line(1, text="行1") + _format_line(2, text="行2"), encoding="utf-8")

    response = await log_router.stream_logs(_make_request(), file=log_file.name, tail=2)
    it = response.body_iterator
    try:
        assert "event: ready" in await anext(it)
        # 停在第 1 行 yield 挂起期间，文件句柄必须已关闭
        line1 = await anext(it)
        assert "行1" in line1
        renamed = tmp_path / "app_slow_rotated.log"
        log_file.rename(renamed)
        assert renamed.exists()
    finally:
        await it.aclose()


def test_logs_rotation_size_and_midnight_policy(tmp_path, monkeypatch):
    """验证 logs/__init__.py 双限轮转策略（大小上限 + 跨天 00:00）与 PermissionError 降级。"""
    logs_mod = importlib.import_module("logs")

    class FakeMessage(str):
        def __new__(cls, text: str, dt: datetime):
            obj = super().__new__(cls, text)
            obj.record = {"time": dt}
            return obj

    class FakeFile:
        def __init__(self, path: str, size: int):
            self.name = path
            self._size = size

        def tell(self) -> int:
            return self._size

    log_path = tmp_path / "app_policy.log"
    log_path.write_text("x", encoding="utf-8")
    os.utime(log_path, (datetime(2026, 12, 23, 12, 0).timestamp(),) * 2)

    should_rotate = logs_mod._make_rotation(1024)
    # 1. 空文件不轮转
    assert should_rotate(FakeMessage("hello\n", datetime(2026, 12, 23, 12, 0)), FakeFile(str(log_path), 0)) is False
    # 2. 同天且未超大小上限不轮转
    assert should_rotate(FakeMessage("hello\n", datetime(2026, 12, 23, 12, 1)), FakeFile(str(log_path), 512)) is False
    # 3. 达到大小上限触发轮转
    assert should_rotate(FakeMessage("hello\n", datetime(2026, 12, 23, 12, 2)), FakeFile(str(log_path), 1024)) is True
    # 4. 写入当前条后超过大小上限也触发轮转
    assert should_rotate(FakeMessage("x" * 20, datetime(2026, 12, 23, 12, 3)), FakeFile(str(log_path), 1010)) is True
    # 5. 跨天 00:00 后首条日志触发轮转（即便文件很小）
    assert should_rotate(FakeMessage("new day\n", datetime(2026, 12, 24, 0, 0, 1)), FakeFile(str(log_path), 10)) is True
    # 6. 环境变量解析
    monkeypatch.setenv("APP_LOG_MAX_BYTES", "123456")
    assert logs_mod._resolve_log_max_bytes() == 123456
    monkeypatch.delenv("APP_LOG_MAX_BYTES")
    monkeypatch.setenv("APP_LOG_ROTATION_MB", "10")
    assert logs_mod._resolve_log_max_bytes() == 10 * 1024 * 1024
    monkeypatch.setenv("APP_LOG_LEVEL", "info")
    assert logs_mod._resolve_log_level() == "INFO"

    # 7. _safe_zip_compress 正常压缩 + PermissionError 降级不崩
    ok_file = tmp_path / "app_ok.log"
    ok_file.write_text("compress me\n", encoding="utf-8")
    logs_mod._safe_zip_compress(str(ok_file))
    zip_path = tmp_path / "app_ok.log.zip"
    assert not ok_file.exists()
    assert zip_path.exists()
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.namelist() == ["app_ok.log"]

    locked_file = tmp_path / "app_locked.log"
    locked_file.write_text("locked\n", encoding="utf-8")
    real_remove = os.remove

    def fail_remove(path):
        if str(path).endswith("app_locked.log"):
            raise PermissionError("模拟 Windows WinError 32")
        return real_remove(path)

    monkeypatch.setattr(os, "remove", fail_remove)
    logs_mod._safe_zip_compress(str(locked_file))
    assert locked_file.exists()
    assert not (tmp_path / "app_locked.log.zip").exists()

    # 8. _make_safe_retention 遇 PermissionError 不崩
    cleanup = logs_mod._make_safe_retention(days=30)
    os.utime(locked_file, (time.time() - 40 * 86400,) * 2)
    cleanup([str(locked_file)])
    assert locked_file.exists()
    # 验证 SimpleNamespace 的兼容属性未出错
    assert logs_mod._DEFAULT_LOG_MAX_BYTES == 50 * 1024 * 1024
    assert isinstance(SimpleNamespace(record={"time": datetime(2026, 12, 23)}).record, dict)
