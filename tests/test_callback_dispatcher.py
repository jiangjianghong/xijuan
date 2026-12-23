"""Bug 35 测试：纯内存有界异步保序回调分发器、full 无损保序、大载荷线程池序列化、熔断与终态重试。"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from loguru import logger
from pydantic import ValidationError

from utils import callback as callback_mod
from utils.config import AppConfig, CallbackConfig, get_config, replace_config


@pytest.fixture
def restore_config():
    """测试结束后恢复原始配置快照，避免污染其他测试。"""
    original = get_config()
    try:
        yield
    finally:
        replace_config(original)


def _set_callback_config(**kwargs) -> None:
    cfg = get_config().model_copy(
        update={"callback": CallbackConfig(**kwargs)}
    )
    replace_config(cfg)


# ── CallbackConfig 配置与边界 ─────────────────────────────────


def test_callback_config_defaults_and_bounds():
    cfg = CallbackConfig()
    assert cfg.timeout == 2.5
    assert cfg.queue_maxsize == 2000
    assert cfg.max_concurrency_per_host == 4
    assert cfg.serialize_thread_threshold_bytes == 1024 * 1024
    assert cfg.terminal_retry_count == 3
    assert cfg.circuit_fail_threshold == 5
    assert cfg.circuit_cooldown_seconds == 15.0

    for bad in (
        {"timeout": 0.4},
        {"timeout": 60.1},
        {"queue_maxsize": 99},
        {"queue_maxsize": 50001},
        {"max_concurrency_per_host": 0},
        {"max_concurrency_per_host": 33},
        {"serialize_thread_threshold_bytes": 65535},
        {"terminal_retry_count": -1},
        {"terminal_retry_count": 6},
        {"circuit_fail_threshold": 1},
        {"circuit_fail_threshold": 51},
        {"circuit_cooldown_seconds": 0.5},
    ):
        with pytest.raises(ValidationError):
            CallbackConfig(**bad)


def test_is_terminal_callback_classification():
    assert callback_mod.is_terminal_callback({"file_id": "f1", "status": "parsing"}) is False
    assert callback_mod.is_terminal_callback(
        {"file_id": "f1", "status": "extracting", "event": "field_done", "data": {}}
    ) is False
    assert callback_mod.is_terminal_callback(
        {"file_id": "f1", "status": "analyzing", "event": "rule_done", "data": {}}
    ) is False
    assert callback_mod.is_terminal_callback(
        {"file_id": "f1", "status": "parsing", "event": "stage_done", "data": {}}
    ) is True
    assert callback_mod.is_terminal_callback(
        {"file_id": "f1", "status": "extracting", "event": "stage_failed", "data": {}}
    ) is True
    assert callback_mod.is_terminal_callback({"file_id": "f1", "status": "complete"}) is True
    assert callback_mod.is_terminal_callback({"file_id": "f1", "status": "parsing_failed"}) is True
    assert callback_mod.is_terminal_callback(
        {"task_id": "t1", "status": "complete", "event": "task_done", "data": {}}
    ) is True
    assert callback_mod.is_terminal_callback(
        {"task_id": "t1", "status": "failed", "event": "task_failed", "data": {}}
    ) is True


# ── full 明细无损与按 key FIFO 保序 ───────────────────────────


@pytest.mark.asyncio
async def test_full_payload_preserved_and_fifo_per_scope(monkeypatch, restore_config):
    _set_callback_config(queue_maxsize=500, max_concurrency_per_host=4)
    received: list[dict] = []

    class FakeClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            # 轻微随机/交替延迟验证即便并发，同 file_id 依然严格 FIFO
            idx = json.get("data", {}).get("index", 0)
            if idx % 3 == 0:
                await asyncio.sleep(0.002)
            received.append(json)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: FakeClient())
    try:
        url = "http://receiver.local/cb"
        await callback_mod.notify_callback(url, "file-1", "extracting")
        for i in range(50):
            await callback_mod.notify_callback(
                url,
                "file-1",
                "extracting",
                event="field_done",
                data={
                    "field_id": f"f_{i}",
                    "field_name": f"字段{i}",
                    "value": f"值-{i}",
                    "reason": f"推理依据-{i}",
                    "source_refs": {"chunk": [f"c_{i}"]},
                    "source_pages": [i + 1],
                    "success": True,
                    "index": i + 1,
                    "total": 50,
                },
            )
        await callback_mod.notify_callback(
            url,
            "file-1",
            "extracting",
            event="stage_done",
            data={"total": 50, "succeeded": 50, "failed": 0, "results": []},
        )
        await callback_mod.notify_callback(url, "file-1", "complete")

        assert await callback_mod.flush_callback_queue(timeout=5.0) is True
        assert len(received) == 53
        assert received[0] == {"file_id": "file-1", "status": "extracting"}
        for i in range(50):
            item = received[i + 1]
            assert item["event"] == "field_done"
            assert item["data"] == {
                "field_id": f"f_{i}",
                "field_name": f"字段{i}",
                "value": f"值-{i}",
                "reason": f"推理依据-{i}",
                "source_refs": {"chunk": [f"c_{i}"]},
                "source_pages": [i + 1],
                "success": True,
                "index": i + 1,
                "total": 50,
            }
        assert received[51]["event"] == "stage_done"
        assert received[52] == {"file_id": "file-1", "status": "complete"}
    finally:
        await callback_mod.drain_callback_queue(timeout=2.0)


# ── 黑洞接收端非阻塞入队 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_slow_receiver_does_not_block_caller_enqueue(monkeypatch, restore_config):
    _set_callback_config(timeout=2.5, max_concurrency_per_host=4, circuit_fail_threshold=50)
    gate = asyncio.Event()

    class BlackholeClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            await gate.wait()
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: BlackholeClient())
    try:
        t0 = time.perf_counter()
        for i in range(50):
            await callback_mod.notify_callback(
                "http://blackhole.local/cb",
                "file-slow",
                "extracting",
                event="field_done",
                data={"field_id": f"f_{i}", "value": i, "index": i + 1, "total": 50},
            )
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5, f"50 次异步回调入队耗时过长: {elapsed:.3f}s"

        metrics = callback_mod.get_callback_metrics()
        assert metrics["enqueued_total"] == 50
        assert metrics["sent_total"] == 0
    finally:
        gate.set()
        await callback_mod.drain_callback_queue(timeout=2.0)


# ── 满队：非终态丢弃+告警+计数，终态 100ms 反压优先保送 ────────


@pytest.mark.asyncio
async def test_queue_full_drops_non_terminal_and_delivers_terminal(monkeypatch, restore_config):
    _set_callback_config(queue_maxsize=100, max_concurrency_per_host=1)
    gate = asyncio.Event()
    worker_blocked = asyncio.Event()
    received: list[dict] = []
    warnings: list[str] = []
    sink_id = logger.add(lambda m: warnings.append(str(m)), level="WARNING")

    class BlockedClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            worker_blocked.set()
            await gate.wait()
            received.append(json)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: BlockedClient())
    try:
        url = "http://full.local/cb"
        # 先发 1 条并等待 worker 彻底卡在网络请求上，确保后续满队无法再腾出槽位
        await callback_mod.notify_callback(
            url, "file-full", "extracting", event="field_done", data={"field_id": "f_head"}
        )
        await asyncio.wait_for(worker_blocked.wait(), timeout=2.0)

        # 再塞满队列：100 条排队中，后续 10 条非终态应被快速丢弃
        for i in range(110):
            await callback_mod.notify_callback(
                url,
                "file-full",
                "extracting",
                event="field_done",
                data={"field_id": f"f_{i}"},
            )

        metrics_before = callback_mod.get_callback_metrics()
        assert metrics_before["dropped_queue_full"] == 10
        assert metrics_before["callback_dropped_total"] == 10
        assert any("丢弃非终态事件" in w for w in warnings)

        # 发送终态 complete：反压最多 ~100ms 后破例保送，不挂死主管线
        t0 = time.perf_counter()
        await callback_mod.notify_callback(url, "file-full", "complete")
        terminal_elapsed = time.perf_counter() - t0
        assert 0.08 <= terminal_elapsed < 0.8

        metrics_after = callback_mod.get_callback_metrics()
        assert metrics_after["terminal_overflow_enqueued"] == 1

        gate.set()
        assert await callback_mod.flush_callback_queue(timeout=5.0) is True
        assert any(r.get("status") == "complete" for r in received)
    finally:
        logger.remove(sink_id)
        gate.set()
        await callback_mod.drain_callback_queue(timeout=2.0)


# ── 大载荷 to_thread 序列化与主循环探针 ───────────────────────


@pytest.mark.asyncio
async def test_large_payload_serialized_in_thread_without_blocking_loop(
    monkeypatch, restore_config
):
    _set_callback_config(serialize_thread_threshold_bytes=1024 * 1024)
    sent_raw: list[tuple[bytes, dict]] = []

    class RawClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            assert json is None
            assert isinstance(content, (bytes, bytearray))
            sent_raw.append((bytes(content), dict(headers or {})))
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: RawClient())
    max_jitter = 0.0
    stop_probe = asyncio.Event()

    async def probe_loop():
        nonlocal max_jitter
        while not stop_probe.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.01)
            jitter = (time.perf_counter() - t0) - 0.01
            if jitter > max_jitter:
                max_jitter = jitter

    try:
        probe_task = asyncio.create_task(probe_loop())
        big_middle_json = '{"text": "' + ("a" * (5 * 1024 * 1024)) + '"}'
        await callback_mod.notify_callback(
            "http://large.local/cb",
            "file-large",
            "parsing",
            event="stage_done",
            data={"content": "# big", "middle_json": big_middle_json, "page_mapping": []},
        )
        assert await callback_mod.flush_callback_queue(timeout=5.0) is True
        stop_probe.set()
        await probe_task

        assert len(sent_raw) == 1
        raw_bytes, headers = sent_raw[0]
        assert headers.get("Content-Type") == "application/json"
        decoded = json.loads(raw_bytes.decode("utf-8"))
        assert decoded["event"] == "stage_done"
        assert decoded["data"]["middle_json"] == big_middle_json
        assert max_jitter < 0.05, f"主循环探针最大抖动过高: {max_jitter*1000:.1f}ms"
    finally:
        stop_probe.set()
        await callback_mod.drain_callback_queue(timeout=2.0)


# ── per-host 并发限流 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_per_host_semaphore_limits_concurrency(monkeypatch, restore_config):
    _set_callback_config(max_concurrency_per_host=2)
    inflight_per_host: dict[str, int] = {}
    peak_per_host: dict[str, int] = {}

    class SlowHostClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            host = "h1" if "h1.local" in url else "h2"
            inflight_per_host[host] = inflight_per_host.get(host, 0) + 1
            peak_per_host[host] = max(peak_per_host.get(host, 0), inflight_per_host[host])
            try:
                await asyncio.sleep(0.03)
                return httpx.Response(200, request=httpx.Request("POST", url))
            finally:
                inflight_per_host[host] -= 1

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: SlowHostClient())
    try:
        # 不同 file_id 并发打同一 host
        for i in range(6):
            await callback_mod.notify_callback(
                "http://h1.local/cb", f"f_{i}", "extracting", event="field_done", data={"i": i}
            )
        for i in range(3):
            await callback_mod.notify_callback(
                "http://h2.local/cb", f"g_{i}", "extracting", event="field_done", data={"i": i}
            )
        assert await callback_mod.flush_callback_queue(timeout=5.0) is True
        assert peak_per_host["h1"] == 2
        assert peak_per_host["h2"] == 2
    finally:
        await callback_mod.drain_callback_queue(timeout=2.0)


# ── 熔断器 + 终态穿透重试 + HTTP >=400 warning ────────────────


@pytest.mark.asyncio
async def test_circuit_breaker_skips_non_terminal_and_terminal_retries_to_success(
    monkeypatch, restore_config
):
    _set_callback_config(
        circuit_fail_threshold=5,
        circuit_cooldown_seconds=15.0,
        terminal_retry_count=3,
    )
    calls: list[dict] = []
    warnings: list[str] = []
    sink_id = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    state = {"mode": "fail_503", "terminal_attempts": 0}

    class FlakyClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            calls.append(json)
            if json.get("status") == "complete":
                state["terminal_attempts"] += 1
                # 第 1、2 次 503，第 3 次恢复 200
                if state["terminal_attempts"] < 3:
                    return httpx.Response(503, request=httpx.Request("POST", url))
                return httpx.Response(200, request=httpx.Request("POST", url))
            if state["mode"] == "fail_503":
                return httpx.Response(503, request=httpx.Request("POST", url))
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: FlakyClient())
    monkeypatch.setattr(callback_mod, "compute_retry_delay", lambda *a, **kw: 0.0)
    try:
        url = "http://flaky.local/cb"
        # 前 5 条非终态触发熔断
        for i in range(5):
            await callback_mod.notify_callback(
                url, "file-cb", "extracting", event="field_done", data={"i": i}
            )
        assert await callback_mod.flush_callback_queue(timeout=2.0) is True
        assert callback_mod.get_callback_metrics()["open_circuits"] == 1
        assert any("status_code=503" in w for w in warnings)
        assert any("触发短熔断" in w for w in warnings)

        # 熔断期间非终态事件被快速跳过
        before_calls = len(calls)
        await callback_mod.notify_callback(
            url, "file-cb", "extracting", event="field_done", data={"i": 99}
        )
        assert await callback_mod.flush_callback_queue(timeout=2.0) is True
        assert len(calls) == before_calls
        assert callback_mod.get_callback_metrics()["skipped_circuit_open"] == 1

        # 熔断打开时终态 complete 仍穿透熔断并退避重试直到成功，成功后熔断恢复
        await callback_mod.notify_callback(url, "file-cb", "complete")
        assert await callback_mod.flush_callback_queue(timeout=2.0) is True
        assert state["terminal_attempts"] == 3
        assert callback_mod.get_callback_metrics()["retried_total"] == 2
        assert callback_mod.get_callback_metrics()["open_circuits"] == 0

        # 熔断已恢复，后续非终态可正常发送
        state["mode"] = "ok"
        await callback_mod.notify_callback(
            url, "file-cb", "analyzing", event="rule_done", data={"rule_id": "r1"}
        )
        assert await callback_mod.flush_callback_queue(timeout=2.0) is True
        assert calls[-1]["event"] == "rule_done"
    finally:
        logger.remove(sink_id)
        await callback_mod.drain_callback_queue(timeout=2.0)


@pytest.mark.asyncio
async def test_http_4xx_logs_warning_without_retry_or_circuit_open(monkeypatch, restore_config):
    _set_callback_config(circuit_fail_threshold=2, terminal_retry_count=3)
    calls = 0
    warnings: list[str] = []
    sink_id = logger.add(lambda m: warnings.append(str(m)), level="WARNING")

    class Client404:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            nonlocal calls
            calls += 1
            return httpx.Response(404, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: Client404())
    try:
        for _ in range(3):
            await callback_mod.notify_callback("http://bad.local/cb", "f1", "complete")
        assert await callback_mod.flush_callback_queue(timeout=2.0) is True
        assert calls == 3
        metrics = callback_mod.get_callback_metrics()
        assert metrics["retried_total"] == 0
        assert metrics["failed_total"] == 3
        assert metrics["open_circuits"] == 0
        assert any("status_code=404" in w for w in warnings)
    finally:
        logger.remove(sink_id)
        await callback_mod.drain_callback_queue(timeout=2.0)


# ── 热配置 timeout 快照、drain 拒绝新事件、多 loop 隔离 ────────


@pytest.mark.asyncio
async def test_hot_timeout_snapshot_per_enqueued_event(monkeypatch, restore_config):
    seen_timeouts: list[httpx.Timeout] = []

    class RecordingClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            seen_timeouts.append(timeout)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: RecordingClient())
    try:
        _set_callback_config(timeout=2.5)
        await callback_mod.notify_callback("http://to.local/cb", "f1", "parsing")
        _set_callback_config(timeout=6.0)
        await callback_mod.notify_callback("http://to.local/cb", "f1", "complete")
        assert await callback_mod.flush_callback_queue(timeout=2.0) is True
        assert seen_timeouts[0] == httpx.Timeout(connect=2.0, pool=2.0, write=2.5, read=2.5)
        assert seen_timeouts[1] == httpx.Timeout(connect=2.0, pool=2.0, write=6.0, read=6.0)
    finally:
        await callback_mod.drain_callback_queue(timeout=2.0)


@pytest.mark.asyncio
async def test_drain_rejects_new_events_and_cancels_on_timeout(monkeypatch, restore_config):
    _set_callback_config(max_concurrency_per_host=1)
    release = asyncio.Event()

    class HangingClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            await release.wait()
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: HangingClient())
    dispatcher = callback_mod.get_callback_dispatcher()
    assert await dispatcher.enqueue("http://hang.local/cb", {"file_id": "f1", "status": "parsing"}) is True
    assert await dispatcher.enqueue("http://hang.local/cb", {"file_id": "f1", "status": "complete"}) is True

    # 超时强制清理
    drained = await dispatcher.drain(timeout=0.05)
    assert drained is False
    assert await dispatcher.enqueue("http://hang.local/cb", {"file_id": "f2", "status": "parsing"}) is False
    metrics = dispatcher.get_metrics()
    assert metrics["accepting"] is False
    assert metrics["pending"] == 0
    assert metrics["active_scopes"] == 0
    assert metrics["dropped_draining"] >= 1
    release.set()
    await callback_mod.drain_callback_queue(timeout=1.0)


def test_dispatcher_isolated_across_event_loops(monkeypatch):
    seen_ids: list[int] = []

    class OkClient:
        async def post(self, url, json=None, content=None, headers=None, timeout=None):
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(callback_mod, "get_callback_client", lambda: OkClient())

    async def worker():
        d = callback_mod.get_callback_dispatcher()
        seen_ids.append(id(d))
        await callback_mod.notify_callback("http://loop.local/cb", "f1", "complete")
        assert await callback_mod.flush_callback_queue(timeout=2.0) is True
        assert await callback_mod.drain_callback_queue(timeout=2.0) is True

    asyncio.run(worker())
    asyncio.run(worker())
    assert len(seen_ids) == 2
