"""Bug 31 专项测试：Embedding TaskGroup 零孤儿收尾、流式窗口写 Milvus、日志截断与版本守卫。"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock

import httpx
import pytest
from loguru import logger

from service import embedding_service
from service.stage_status import StaleRunError
from utils import concurrency, llm_client
from utils.config import AppConfig, EmbeddingConfig, get_config, replace_config
from utils.token_usage import token_usage_scope


class _JsonResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture
def taskgroup_embedding_cfg():
    previous = get_config()
    replace_config(
        AppConfig(
            embedding={
                "base_url": "http://embedding.test/v1",
                "model": "embedding",
                "timeout": 10,
                "retry_count": 2,
                "batch_size": 1,
                "milvus_flush_window": 1000,
            },
            concurrency={
                "global_embedding": 8,
                "task_embedding": 8,
            },
        )
    )
    concurrency.clear_limiters()
    yield
    replace_config(previous)
    concurrency.clear_limiters()


def _make_chunks(count: int, file_id: str = "file-win-1"):
    return [
        {
            "file_id": file_id,
            "chunk_id": f"p_{i}",
            "chunk_index": i,
            "total_chunks": count,
            "chunk_content": f"短内容{i}",
            "start_pos": i,
            "end_pos": i + 5,
            "page_num": "1",
        }
        for i in range(count)
    ]


def test_embedding_config_milvus_flush_window_defaults_and_bounds():
    cfg = EmbeddingConfig()
    assert cfg.milvus_flush_window == 1000

    assert EmbeddingConfig(milvus_flush_window=100).milvus_flush_window == 100
    assert EmbeddingConfig(milvus_flush_window=5000).milvus_flush_window == 5000
    for bad in (0, 99, 5001):
        with pytest.raises(Exception):
            EmbeddingConfig(milvus_flush_window=bad)


@pytest.mark.asyncio
async def test_e11_taskgroup_cancels_all_sibling_batches_and_unwraps_value_error(
    monkeypatch, taskgroup_embedding_cfg
):
    """回归 E11：8 个并发批次中第 1 批抛 ValueError，解包抛出原始异常且其余 7 个任务全部 cancelled/done。"""
    loop = asyncio.get_running_loop()
    loop_errors: list[dict] = []
    prev_handler = loop.get_exception_handler()

    def _capture_handler(_loop, context):
        loop_errors.append(context)

    loop.set_exception_handler(_capture_handler)
    try:
        all_siblings_started = asyncio.Event()
        entered = 0
        sibling_tasks: dict[str, asyncio.Task] = {}
        cancelled_batches: list[str] = []

        async def fake_post(self, url, **kwargs):
            nonlocal entered
            text = kwargs["json"]["input"][0]
            task = asyncio.current_task()
            assert task is not None
            sibling_tasks[text] = task
            entered += 1
            if entered == 8:
                all_siblings_started.set()
            await all_siblings_started.wait()
            if text == "item-0":
                raise ValueError("batch-0 boom")
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled_batches.append(text)
                raise
            return _JsonResponse({"data": [{"embedding": [1.0]}]})

        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        with pytest.raises(ValueError, match="batch-0 boom") as exc_info:
            await llm_client.get_embeddings(
                [f"item-{i}" for i in range(8)],
                batch_size=1,
                max_retries=1,
                task_id="e11-file",
            )

        assert type(exc_info.value) is ValueError
        assert len(sibling_tasks) == 8
        pending = [
            name for name, task in sibling_tasks.items() if not task.done()
        ]
        assert pending == [], f"存在未收尾孤儿批次: {pending}"
        assert len(cancelled_batches) == 7
        assert all(
            sibling_tasks[f"item-{i}"].done() for i in range(1, 8)
        )
        # 触发一次调度确保不会出现 Task exception was never retrieved
        await asyncio.sleep(0)
        never_retrieved = [
            ctx
            for ctx in loop_errors
            if "never retrieved" in str(ctx.get("message", ""))
        ]
        assert never_retrieved == []
    finally:
        loop.set_exception_handler(prev_handler)


@pytest.mark.asyncio
async def test_streaming_window_inserts_then_rolls_back_on_window_3_failure(
    monkeypatch, taskgroup_embedding_cfg
):
    """5,000 子块按 milvus_flush_window=1000 流式写入，第 3 窗失败时前 2 窗已插且立即 delete_by_file_id。"""
    events: list[tuple[str, object]] = []
    embed_calls = 0

    async def fake_get_embeddings(texts, **kwargs):
        nonlocal embed_calls
        embed_calls += 1
        events.append(("embed", (embed_calls, len(texts))))
        return [[0.1, 0.2] for _ in texts]

    class FakeMilvusClient:
        def __init__(self):
            self.insert_calls = 0

        async def ainsert(self, rows):
            self.insert_calls += 1
            events.append(("insert", (self.insert_calls, len(rows))))
            if self.insert_calls == 3:
                raise RuntimeError("milvus window 3 failed")

        async def adelete_by_file_id(self, file_id: str):
            events.append(("delete", file_id))

    client = FakeMilvusClient()
    monkeypatch.setattr(embedding_service, "get_embeddings", fake_get_embeddings)
    monkeypatch.setattr(embedding_service, "get_milvus_client", lambda: client)

    chunks = _make_chunks(5000, file_id="f-5000")
    with pytest.raises(RuntimeError, match="milvus window 3 failed"):
        await embedding_service.embed_and_submit_chunks(chunks, file_id="f-5000")

    assert events == [
        ("delete", "f-5000"),
        ("embed", (1, 1000)),
        ("insert", (1, 1000)),
        ("embed", (2, 1000)),
        ("insert", (2, 1000)),
        ("embed", (3, 1000)),
        ("insert", (3, 1000)),
        ("delete", "f-5000"),
    ]


@pytest.mark.asyncio
async def test_streaming_window_fallback_to_sync_milvus_methods(
    monkeypatch, taskgroup_embedding_cfg
):
    """兼容旧 fake client 无 adelete_by_file_id/ainsert 时通过 run_in_milvus_executor 调用同步方法。"""
    events: list[tuple[str, object]] = []

    class LegacySyncClient:
        def delete_by_file_id(self, file_id: str):
            events.append(("sync_delete", file_id))

        def insert(self, rows):
            events.append(("sync_insert", len(rows)))

    async def fake_get_embeddings(texts, **kwargs):
        return [[1.0] for _ in texts]

    monkeypatch.setattr(embedding_service, "get_embeddings", fake_get_embeddings)
    monkeypatch.setattr(embedding_service, "get_milvus_client", lambda: LegacySyncClient())

    written = await embedding_service.embed_and_submit_chunks(
        _make_chunks(250, file_id="f-sync"),
        flush_window=100,
    )
    assert written == 250
    assert events == [
        ("sync_delete", "f-sync"),
        ("sync_insert", 100),
        ("sync_insert", 100),
        ("sync_insert", 50),
    ]


@pytest.mark.asyncio
async def test_streaming_window_cancelled_error_triggers_shielded_cleanup(
    monkeypatch, taskgroup_embedding_cfg
):
    """窗 1 写入后在窗 2 被 CancelledError 取消时，shield_async 保护的清理仍执行且取消原样传播。"""
    events: list[tuple[str, object]] = []
    window_2_started = asyncio.Event()

    class FakeMilvusClient:
        async def ainsert(self, rows):
            events.append(("insert", len(rows)))

        async def adelete_by_file_id(self, file_id: str):
            await asyncio.sleep(0.01)
            events.append(("delete", file_id))

    call_no = 0

    async def fake_get_embeddings(texts, **kwargs):
        nonlocal call_no
        call_no += 1
        if call_no == 2:
            window_2_started.set()
            await asyncio.sleep(10)
        return [[1.0] for _ in texts]

    monkeypatch.setattr(embedding_service, "get_embeddings", fake_get_embeddings)
    monkeypatch.setattr(embedding_service, "get_milvus_client", lambda: FakeMilvusClient())

    task = asyncio.create_task(
        embedding_service.embed_and_submit_chunks(
            _make_chunks(200, file_id="f-cancel"),
            flush_window=100,
        )
    )
    await window_2_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert events == [
        ("delete", "f-cancel"),
        ("insert", 100),
        ("delete", "f-cancel"),
    ]


@pytest.mark.asyncio
async def test_error_log_truncates_100kb_html_502_body(monkeypatch, taskgroup_embedding_cfg):
    """返回 100 KB HTML 502 错页时，重试与最终失败日志中的响应体均被截断至 <= 500 字符。"""
    html_body = "<html>" + ("X" * (100 * 1024)) + "</html>"
    logs: list[str] = []
    sink_id = logger.add(lambda msg: logs.append(str(msg)), format="{message}")
    try:
        async def fake_post(self, url, **kwargs):
            request = httpx.Request("POST", url)
            response = httpx.Response(502, request=request, text=html_body)
            raise httpx.HTTPStatusError("502 Bad Gateway", request=request, response=response)

        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
        real_sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", lambda *_: real_sleep(0))

        with pytest.raises(httpx.HTTPStatusError):
            await llm_client.get_embeddings(["chunk-0"], max_retries=2)

        assert len(logs) >= 2
        for entry in logs:
            if "响应:" in entry:
                body_part = entry.split("响应:", 1)[1].split(", 等待", 1)[0].strip()
                assert len(body_part) <= 500, f"日志响应体未截断: len={len(body_part)}"
                assert body_part.startswith("<html>")
                assert "</html>" not in body_part
    finally:
        logger.remove(sink_id)


@pytest.mark.asyncio
async def test_stale_run_version_stops_subsequent_windows_without_deleting_new_run(
    monkeypatch, taskgroup_embedding_cfg
):
    """窗口写入前 run_version 变更时抛 StaleRunError，停止写后续窗口且不误删新任务的向量。"""
    events: list[tuple[str, object]] = []
    state = {"active_version": 1, "check_count": 0}

    async def fake_assert_run_active(session, file_id, run_version, **kwargs):
        state["check_count"] += 1
        if state["active_version"] != run_version:
            raise StaleRunError(file_id, run_version, state["active_version"])
        return run_version

    class FakeMilvusClient:
        async def ainsert(self, rows):
            events.append(("insert", len(rows)))
            # 窗 1 写完后模拟新任务接管，run_version 递增
            state["active_version"] = 2

        async def adelete_by_file_id(self, file_id: str):
            events.append(("delete", file_id))

    async def fake_get_embeddings(texts, **kwargs):
        events.append(("embed", len(texts)))
        return [[0.5] for _ in texts]

    monkeypatch.setattr(embedding_service, "assert_run_active", fake_assert_run_active)
    monkeypatch.setattr(embedding_service, "get_embeddings", fake_get_embeddings)
    monkeypatch.setattr(embedding_service, "get_milvus_client", lambda: FakeMilvusClient())

    with pytest.raises(StaleRunError):
        await embedding_service.embed_and_submit_chunks(
            _make_chunks(300, file_id="f-stale"),
            file_id="f-stale",
            session=object(),
            run_version=1,
            flush_window=100,
        )

    assert events == [
        ("delete", "f-stale"),
        ("embed", 100),
        ("insert", 100),
        ("embed", 100),
    ]
    # 写窗 2 前即中断，且未发起任何二次 delete 误伤新 run
    assert state["check_count"] == 3


@pytest.mark.asyncio
async def test_truncation_runs_in_worker_thread_and_usage_skips_estimation_when_complete(
    monkeypatch, taskgroup_embedding_cfg
):
    """截断在后台线程执行；API 返回完整 usage 时不重复调用 count_tokens。"""
    main_thread_id = threading.get_ident()
    truncate_threads: list[int] = []
    count_calls = 0

    def fake_truncate(text, max_tokens, encoding_name=None):
        truncate_threads.append(threading.get_ident())
        return text

    def fake_count(text, encoding_name=None):
        nonlocal count_calls
        count_calls += 1
        return 42

    async def fake_post(self, url, **kwargs):
        return _JsonResponse({
            "data": [{"embedding": [1.0]} for _ in kwargs["json"]["input"]],
            "usage": {"prompt_tokens": 12, "total_tokens": 12},
        })

    monkeypatch.setattr(llm_client, "truncate_text_to_tokens", fake_truncate)
    monkeypatch.setattr(llm_client, "count_tokens", fake_count)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    async with token_usage_scope("test") as scope:
        vectors = await llm_client.get_embeddings(["a", "b"], batch_size=2, max_retries=1)

    assert vectors == [[1.0], [1.0]]
    assert truncate_threads and all(tid != main_thread_id for tid in truncate_threads)
    assert count_calls == 0
    snap = scope.snapshot()
    assert snap["actual"]["prompt_tokens"] == 12
    assert snap["estimated_calls"] == 0

    # 空输入快速返回
    assert await llm_client.get_embeddings([]) == []

    # 无 usage 时才估算 token
    async def fake_post_no_usage(self, url, **kwargs):
        return _JsonResponse({"data": [{"embedding": [1.0]}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post_no_usage)
    async with token_usage_scope("test_est") as est_scope:
        await llm_client.get_embeddings(["a"], batch_size=1, max_retries=1)

    assert count_calls == 1
    assert est_scope.snapshot()["estimated"]["prompt_tokens"] == 42
