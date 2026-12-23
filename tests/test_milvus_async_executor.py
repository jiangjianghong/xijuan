"""Bug 30 阶段 1 专项测试：有界专用线程池隔离、移除强制 flush、失败脏批回滚与纯分析零 Milvus 调用。"""

from __future__ import annotations

import ast
import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from service import pipeline_service
from utils import milvus_client as mc_module
from utils.config import MilvusConfig, get_config, replace_config
from utils.milvus_client import (
    MilvusClient,
    close_milvus_client,
    run_in_milvus_executor,
    shutdown_milvus_executor,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def reset_milvus_runtime():
    orig_cfg = get_config()
    orig_singleton = mc_module._singleton
    mc_module._singleton = None
    shutdown_milvus_executor()
    yield
    shutdown_milvus_executor()
    mc_module._singleton = orig_singleton
    replace_config(orig_cfg)


def _sample_rows(count: int, dim: int = 16, file_id: str = "file-rollback"):
    return [
        {
            "chunk_id": f"c_{i}",
            "file_id": file_id,
            "parent_chunk_id": f"p_{i}",
            "chunk_index": i,
            "total_chunks": count,
            "chunk_content": "x" * 20,
            "start_pos": i,
            "end_pos": i + 20,
            "page_num": "1",
            "embedding": [0.1] * dim,
        }
        for i in range(count)
    ]


def test_milvus_config_executor_and_consistency_defaults():
    cfg = MilvusConfig()
    assert cfg.thread_pool_size == 8
    assert cfg.consistency_level == "Bounded"

    for bad_size in (0, -1, 65):
        with pytest.raises(Exception):
            MilvusConfig(thread_pool_size=bad_size)
    with pytest.raises(Exception):
        MilvusConfig(consistency_level="InvalidLevel")


@pytest.mark.asyncio
async def test_e12_slow_insert_does_not_block_event_loop_or_default_pool():
    """回归 E12：150ms 模拟同步 insert 在 milvus-io 专用线程池运行，不阻塞事件循环与默认线程池。"""
    cfg = get_config().model_copy(
        update={"milvus": get_config().milvus.model_copy(update={"thread_pool_size": 2})}
    )
    replace_config(cfg)

    seen_threads: list[str] = []

    class SlowCollection:
        def __init__(self):
            self.flush_count = 0

        def insert(self, data, timeout=None):
            seen_threads.append(threading.current_thread().name)
            time.sleep(0.15)

        def flush(self, timeout=None):
            self.flush_count += 1

    col = SlowCollection()
    client = MilvusClient()
    client._collection = col
    rows = _sample_rows(2)

    max_timer_delay_ms = 0.0
    stop = False

    async def timer_probe():
        nonlocal max_timer_delay_ms
        while not stop:
            t0 = time.perf_counter()
            await asyncio.sleep(0.01)
            delay_ms = (time.perf_counter() - t0) * 1000.0
            if delay_ms > max_timer_delay_ms:
                max_timer_delay_ms = delay_ms

    probe = asyncio.create_task(timer_probe())
    try:
        # 故意打满 Milvus 专用线程池（max_workers=2，并发投递 3 个 150ms 阻塞 insert）
        insert_tasks = [asyncio.create_task(client.ainsert(rows)) for _ in range(3)]
        await asyncio.sleep(0.02)

        # 同时在 asyncio 默认线程池运行普通任务，验证未被 milvus-io 阻塞影响
        t_default = time.perf_counter()
        default_result = await asyncio.to_thread(lambda: "ok")
        default_elapsed_ms = (time.perf_counter() - t_default) * 1000.0

        await asyncio.gather(*insert_tasks)
    finally:
        stop = True
        await probe

    assert default_result == "ok"
    assert default_elapsed_ms < 50.0, f"默认线程池被 Milvus 阻塞影响: {default_elapsed_ms:.2f} ms"
    assert max_timer_delay_ms < 30.0, f"事件循环 10ms 定时器延迟过大: {max_timer_delay_ms:.2f} ms"
    assert seen_threads and all(name.startswith("milvus-io") for name in seen_threads)
    assert col.flush_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["extracting", "analyzing"])
async def test_e03_retry_extracting_or_analyzing_zero_milvus_calls(monkeypatch, stage: str):
    """回归 E03：纯 extracting/analyzing 重试触发零 Milvus 连接与删除调用。"""
    calls = {"connect": 0, "delete": 0}

    def fail_get_client():
        calls["connect"] += 1
        raise AssertionError(f"retry/{stage} 不应连接 Milvus")

    monkeypatch.setattr(pipeline_service, "get_milvus_client", fail_get_client)

    await pipeline_service._cleanup_milvus_after_prepare("f-e03", stage, session=object())

    # 再经由 run_from_stage 主路径验证（仅 mock _prepare_retry_transaction 与下游执行函数）
    async def fake_prepare(*args, **kwargs):
        return (
            1,
            {},
            SimpleNamespace(page_mapping=[], file_content="正文"),
            [],
            "doc.pdf",
        )

    fake_session = SimpleNamespace(
        execute=AsyncMock(),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    monkeypatch.setattr(pipeline_service, "_prepare_retry_transaction", fake_prepare)
    monkeypatch.setattr(pipeline_service, "run_extraction", AsyncMock(return_value={}))
    monkeypatch.setattr(pipeline_service, "run_analysis", AsyncMock(return_value={}))
    monkeypatch.setattr(pipeline_service, "_update_file_for_run", AsyncMock())
    monkeypatch.setattr(pipeline_service, "notify_callback", AsyncMock())
    monkeypatch.setattr(pipeline_service, "_commit_pipeline_complete", AsyncMock())
    monkeypatch.setattr(
        pipeline_service, "_emit_extraction_stage_done_callback", AsyncMock()
    )

    await pipeline_service.run_from_stage("f-e03", stage, fake_session)

    assert calls["connect"] == 0
    assert calls["delete"] == 0


@pytest.mark.asyncio
async def test_cleanup_skipped_when_type_embedding_disabled_and_runs_when_enabled(monkeypatch):
    """向量阶段重试时：enable_embedding=False 零调用；enable_embedding=True 走专用线程池异步删除。"""
    deleted: list[tuple[str, str]] = []

    class FakeClient:
        async def adelete_by_file_id(self, file_id: str) -> None:
            deleted.append((file_id, threading.current_thread().name))

    monkeypatch.setattr(pipeline_service, "get_milvus_client", lambda: FakeClient())

    monkeypatch.setattr(
        pipeline_service,
        "get_file_type_runtime_config",
        AsyncMock(return_value=SimpleNamespace(type_id="no-emb", enable_embedding=False)),
    )
    await pipeline_service._cleanup_milvus_after_prepare("f1", "parsing", session=object())
    assert deleted == []

    monkeypatch.setattr(
        pipeline_service,
        "get_file_type_runtime_config",
        AsyncMock(return_value=SimpleNamespace(type_id="with-emb", enable_embedding=True)),
    )
    await pipeline_service._cleanup_milvus_after_prepare("f1", "parsing", session=object())
    assert len(deleted) == 1
    assert deleted[0][0] == "f1"


@pytest.mark.asyncio
async def test_insert_multi_batch_failure_rolls_back_previous_batches(monkeypatch):
    """3 批 insert 第 2 批抛错时，自动调用 delete_by_file_id 清理第 1 批脏向量并上抛原异常。"""
    events: list[tuple[str, object]] = []

    class FlakyCollection:
        def __init__(self):
            self.calls = 0
            self.flush_count = 0

        def insert(self, payload, timeout=None):
            self.calls += 1
            events.append(("insert", self.calls))
            if self.calls == 2:
                raise RuntimeError("mock batch 2 grpc error")

        def flush(self, timeout=None):
            self.flush_count += 1

        def delete(self, expr, timeout=None):
            events.append(("delete", expr))

    rows = _sample_rows(3, dim=16, file_id="dirty-file-1")
    # 强制切成 3 批（每行约 350 字节）
    cfg = MilvusConfig(max_insert_bytes=1)
    col = FlakyCollection()
    client = MilvusClient(config=cfg)
    client._collection = col

    with pytest.raises(RuntimeError, match="mock batch 2 grpc error"):
        await client.ainsert(rows)

    assert events == [
        ("insert", 1),
        ("insert", 2),
        ("delete", 'file_id == "dirty-file-1"'),
    ]
    assert col.flush_count == 0


@pytest.mark.asyncio
async def test_insert_first_batch_failure_skips_redundant_delete():
    """第 1 批即失败时无前序脏批，不发起多余 delete。"""
    events: list[str] = []

    class FailFirstCollection:
        def insert(self, payload, timeout=None):
            events.append("insert")
            raise RuntimeError("batch 1 failed")

        def delete(self, expr, timeout=None):
            events.append("delete")

    client = MilvusClient(config=MilvusConfig(max_insert_bytes=1))
    client._collection = FailFirstCollection()

    with pytest.raises(RuntimeError, match="batch 1 failed"):
        await client.ainsert(_sample_rows(2, file_id="f-first-fail"))

    assert events == ["insert"]


@pytest.mark.asyncio
async def test_search_and_candidates_pass_consistency_level():
    """search 与 search_candidates 透传 consistency_level 配置。"""
    captured = {}

    class EmptyIter:
        def next(self):
            return []

        def close(self):
            return None

    class ConsistencyCollection:
        def search(self, **kwargs):
            captured["search_consistency"] = kwargs.get("consistency_level")
            return [[]]

        def search_iterator(self, **kwargs):
            captured["iter_consistency"] = kwargs.get("consistency_level")
            return EmptyIter()

    client = MilvusClient(config=MilvusConfig(consistency_level="Session"))
    client._collection = ConsistencyCollection()

    await client.asearch([1.0, 0.0], top_k=5, file_id="f1")
    await client.asearch_candidates([1.0, 0.0], file_id="f1")

    assert captured["search_consistency"] == "Session"
    assert captured["iter_consistency"] == "Session"


@pytest.mark.asyncio
async def test_delete_by_file_ids_chunks_by_100():
    """超过 100 个 file_id 时按每批 100 个拼接删除表达式。"""
    exprs: list[str] = []

    class FakeCol:
        def delete(self, expr, timeout=None):
            exprs.append(expr)

    client = MilvusClient(config=MilvusConfig())
    client._collection = FakeCol()

    ids = [f"f-{i}" for i in range(250)]
    await client.adelete_by_file_ids(ids)

    assert len(exprs) == 3
    assert exprs[0].startswith("file_id in [")
    assert exprs[1].startswith("file_id in [")
    assert exprs[2].startswith("file_id in [")


@pytest.mark.asyncio
async def test_close_milvus_client_disconnects_and_shuts_down_executor(monkeypatch):
    disconnected = []
    monkeypatch.setattr(mc_module.connections, "disconnect", lambda alias: disconnected.append(alias))

    client = MilvusClient()
    mc_module._singleton = client
    name = await run_in_milvus_executor(lambda: threading.current_thread().name)
    assert name.startswith("milvus-io")
    assert mc_module._executor is not None

    await close_milvus_client()

    assert mc_module._singleton is None
    assert mc_module._executor is None
    assert disconnected == ["default"]


def test_no_experimental_async_milvus_client_in_repo():
    """确认生产代码未启用 EXPERIMENTAL 类 AsyncMilvusClient。"""
    scan_dirs = [ROOT / "utils", ROOT / "service", ROOT / "blue_print", ROOT / "xijuan_agent"]
    files = [ROOT / "app.py"]
    for directory in scan_dirs:
        if directory.exists():
            files.extend(directory.rglob("*.py"))

    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "AsyncMilvusClient":
                pytest.fail(f"{path}:{node.lineno} 严禁启用实验类 AsyncMilvusClient")
            if isinstance(node, ast.alias) and node.name == "AsyncMilvusClient":
                pytest.fail(f"{path}:{node.lineno} 严禁导入实验类 AsyncMilvusClient")
