"""Bug 29 专项测试：超限即停、原地归一化、后台线程卸载、ANN 语义对齐与 Agent 零常驻矩阵。"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from service import extraction_service, file_vector_index
from service.file_vector_index import (
    FileVectorIndex,
    l2_normalize,
    load_file_vector_index,
    select_parent_hits,
    select_parent_hits_async,
)
from utils.config import MilvusConfig
from utils.milvus_client import MilvusClient
from xijuan_agent import tools as agent_tools
from xijuan_agent.tools import AgentFileContext, AgentToolContext, execute_tool


def _make_parent(chunk_id: str, index: int = 0):
    return SimpleNamespace(
        chunk_id=chunk_id,
        chunk_index=index,
        chunk_content=f"父块正文-{chunk_id}",
        start_pos=index * 100,
        end_pos=index * 100 + 20,
        page_num=str(index + 1),
    )


def test_milvus_config_bounds():
    cfg = MilvusConfig()
    assert cfg.max_bruteforce_subchunks == 4000
    assert cfg.ann_nprobe == 64

    assert MilvusConfig(max_bruteforce_subchunks=0).max_bruteforce_subchunks == 0
    with pytest.raises(Exception):
        MilvusConfig(max_bruteforce_subchunks=-1)
    with pytest.raises(Exception):
        MilvusConfig(max_bruteforce_subchunks=20001)
    with pytest.raises(Exception):
        MilvusConfig(ann_nprobe=7)
    with pytest.raises(Exception):
        MilvusConfig(ann_nprobe=4097)


def test_l2_normalize_is_in_place_and_safe_for_zero_vector():
    matrix = np.array([[3.0, 4.0], [0.0, 0.0], [1.0, 1.0]], dtype=np.float32)
    out = l2_normalize(matrix)

    assert out is matrix
    assert np.shares_memory(out, matrix)
    assert not np.isnan(out).any()
    assert np.allclose(out[0], [0.6, 0.8])
    assert np.allclose(out[1], [0.0, 0.0])
    assert np.allclose(np.linalg.norm(out[2]), 1.0)


def test_select_parent_hits_does_not_mutate_caller_query_vector():
    matrix = l2_normalize(np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32))
    index = FileVectorIndex(
        file_id="f1",
        sub_ids=("s0", "s1"),
        parent_ids=("p0", "p1"),
        matrix=matrix,
        parents={},
        degraded=False,
    )
    query = np.array([3.0, 4.0], dtype=np.float32)
    snapshot = query.copy()

    select_parent_hits(
        index,
        query,
        score_threshold=None,
        score_ratio=0.0,
        top_k=None,
        max_results=10,
    )
    assert np.array_equal(query, snapshot)


@pytest.mark.asyncio
async def test_drain_iterator_stops_immediately_when_over_limit_and_closes(monkeypatch):
    """构造 10 批 × 1000 = 10,000 子块，limit=4000 时必须在第 5 批立即停拉并关闭。"""
    state = {"next_calls": 0, "closed": False}

    class CountingIterator:
        def next(self):
            state["next_calls"] += 1
            if state["next_calls"] > 10:
                return []
            return [
                {"chunk_id": f"s_{state['next_calls']}_{i}", "parent_chunk_id": "p0", "embedding": [1.0, 0.0]}
                for i in range(1000)
            ]

        def close(self):
            state["closed"] = True

    class FakeCollection:
        def query_iterator(self, **_kwargs):
            return CountingIterator()

    class FakeClient:
        def ensure_collection(self):
            return FakeCollection()

    monkeypatch.setattr(file_vector_index, "get_milvus_client", lambda: FakeClient())
    monkeypatch.setattr(file_vector_index, "_max_subchunks", lambda: 4000)

    index = await load_file_vector_index("big-file", [_make_parent("p0")])

    assert index.degraded is True
    assert index.matrix is None
    assert index.sub_ids == ()
    assert index.parent_ids == ()
    assert state["next_calls"] == 5  # 4000 后第 5 批达到 5000 > 4000 即停，不拉第 6~10 批
    assert state["closed"] is True


@pytest.mark.asyncio
async def test_zero_threshold_skips_milvus_load_and_routes_to_ann(monkeypatch):
    """max_bruteforce_subchunks=0 时零 query_iterator 拉取，并直接进入 ANN 路径。"""
    def fail_milvus():
        raise AssertionError("阈值 0 时不应连接 Milvus 拉取 query_iterator")

    monkeypatch.setattr(file_vector_index, "get_milvus_client", fail_milvus)
    monkeypatch.setattr(file_vector_index, "_max_subchunks", lambda: 0)

    parent = _make_parent("p1")
    index = await load_file_vector_index("f-zero", [parent])
    assert index.degraded is True
    assert index.size == 0
    assert index.matrix is None

    called = {"ann": False}

    async def fake_ann(file_id, config, query_texts, idx, *, candidate_only=False):
        called["ann"] = True
        assert file_id == "f-zero"
        assert query_texts == ["合同金额"]
        assert idx is index
        return [{"chunk_id": "p1"}]

    monkeypatch.setattr(extraction_service, "_search_vector_db_ann", fake_ann)
    out = await extraction_service.search_vector_db("f-zero", {"query_text": "合同金额"}, index)
    assert called["ann"] is True
    assert out == [{"chunk_id": "p1"}]


@pytest.mark.asyncio
async def test_load_and_score_run_off_event_loop_thread(monkeypatch):
    """验证拆箱、原地归一化与打分点积全部在工作线程运行，10ms 定时器不被冻结。"""
    main_thread_id = threading.get_ident()
    seen_threads: dict[str, int] = {}

    orig_norm = file_vector_index.l2_normalize
    orig_select = file_vector_index.select_parent_hits

    def tracked_norm(mat):
        seen_threads["normalize"] = threading.get_ident()
        return orig_norm(mat)

    def tracked_select(*args, **kwargs):
        seen_threads["select"] = threading.get_ident()
        return orig_select(*args, **kwargs)

    monkeypatch.setattr(file_vector_index, "l2_normalize", tracked_norm)
    monkeypatch.setattr(file_vector_index, "select_parent_hits", tracked_select)

    dim = 4096
    row_count = 4000
    rng = np.random.default_rng(7)
    base_vec = rng.standard_normal((dim,), dtype=np.float32)

    class SingleBatchIterator:
        def __init__(self):
            self.done = False

        def next(self):
            if self.done:
                return []
            self.done = True
            # 复用同一份 list 对象降低单测构造耗时，仍真实触发 4000×4096 float32 np.array 拆箱与归一化
            row_vec = base_vec.tolist()
            return [
                {"chunk_id": f"s{i}", "parent_chunk_id": f"p{i % 200}", "embedding": row_vec}
                for i in range(row_count)
            ]

        def close(self):
            return None

    class FakeCollection:
        def query_iterator(self, **_kwargs):
            return SingleBatchIterator()

    class FakeClient:
        def ensure_collection(self):
            return FakeCollection()

    monkeypatch.setattr(file_vector_index, "get_milvus_client", lambda: FakeClient())
    monkeypatch.setattr(file_vector_index, "_max_subchunks", lambda: 4000)

    parents = [_make_parent(f"p{i}", i) for i in range(200)]

    max_jitter_ms = 0.0
    stop = False

    async def heartbeat():
        nonlocal max_jitter_ms
        while not stop:
            t0 = time.perf_counter()
            await asyncio.sleep(0.01)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            jitter = max(0.0, elapsed_ms - 10.0)
            if jitter > max_jitter_ms:
                max_jitter_ms = jitter

    timer_task = asyncio.create_task(heartbeat())
    try:
        index = await load_file_vector_index("perf-f1", parents)
        hits = await select_parent_hits_async(
            index,
            base_vec,
            score_threshold=None,
            score_ratio=0.85,
            top_k=5,
            max_results=20,
        )
    finally:
        stop = True
        await timer_task

    assert index.matrix is not None
    assert index.matrix.shape == (row_count, dim)
    assert len(hits) == 5
    assert seen_threads["normalize"] != main_thread_id
    assert seen_threads["select"] != main_thread_id
    assert max_jitter_ms < 30.0, f"事件循环定时器抖动过大: {max_jitter_ms:.2f} ms"


@pytest.mark.asyncio
async def test_ann_search_parity_dedupe_threshold_ratio_truncate(monkeypatch):
    """非 candidate_only 分支必须执行：扩大拉取 → 父块去重(取最高分) → 阈值 → score_ratio → 截断。"""
    parents = {
        "pa": _make_parent("pa", 0),
        "pb": _make_parent("pb", 1),
        "pc": _make_parent("pc", 2),
        "pd": _make_parent("pd", 3),
    }
    captured = {}

    class FakeClient:
        def search(self, query_vector, top_k, file_id=None, score_threshold=None, nprobe=None):
            captured.update(
                top_k=top_k,
                file_id=file_id,
                score_threshold=score_threshold,
                nprobe=nprobe,
            )
            return [
                {"parent_chunk_id": "ghost", "score": 0.99},  # 孤儿向量，不应污染 score_ratio 基准
                {"parent_chunk_id": "pa", "score": 0.75},     # 同一父块低分
                {"parent_chunk_id": "pa", "score": 0.90},     # 同一父块高分（应取 0.90）
                {"parent_chunk_id": "pb", "score": 0.80},     # 0.80 >= 0.90*0.85=0.765 且 >=0.70 保留
                {"parent_chunk_id": "pc", "score": 0.72},     # 0.72 < 0.765 被 score_ratio 淘汰
                {"parent_chunk_id": "pd", "score": 0.65},     # 0.65 < 0.70 被绝对阈值淘汰
            ]

    async def fake_embeddings(texts):
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(extraction_service, "get_embeddings", fake_embeddings)
    monkeypatch.setattr(extraction_service, "get_milvus_client", lambda: FakeClient())
    monkeypatch.setattr(
        extraction_service,
        "get_config",
        lambda: SimpleNamespace(milvus=MilvusConfig(max_results=20, score_ratio=0.85, ann_nprobe=96)),
    )

    results = await extraction_service.search_vector_db_ann(
        "f-ann",
        {"query_text": "金额", "top_k": 5, "score_threshold": 0.70},
        parents=parents,
    )

    assert captured["file_id"] == "f-ann"
    assert captured["top_k"] > 5  # 扩大子块拉取量
    assert captured["nprobe"] == 96
    assert [(r["chunk_id"], r["score"]) for r in results] == [("pa", 0.90), ("pb", 0.80)]


@pytest.mark.asyncio
async def test_milvus_client_uses_ann_nprobe_config():
    captured = {}

    class FakeCollection:
        def search(self, **kwargs):
            captured["search_param"] = kwargs["param"]
            return [[]]

        def search_iterator(self, **kwargs):
            captured["iter_param"] = kwargs["param"]

            class EmptyIter:
                def next(self):
                    return []

                def close(self):
                    return None

            return EmptyIter()

    client = MilvusClient.__new__(MilvusClient)
    client.config = MilvusConfig(metric_type="COSINE", ann_nprobe=128)
    client._collection = FakeCollection()

    client.search([1.0, 0.0], top_k=5, file_id="f1")
    client.search_candidates([1.0, 0.0], file_id="f1")

    assert captured["search_param"]["params"]["nprobe"] == 128
    assert captured["iter_param"]["params"]["nprobe"] == 128


@pytest.mark.asyncio
async def test_agent_20_files_vector_search_keeps_zero_vector_index_cache(monkeypatch):
    """Agent 引用 20 个文件并发向量检索时，不加载、不缓存任何 FileVectorIndex。"""
    files = {}
    for i in range(20):
        fid = f"file-{i}"
        snapshot = SimpleNamespace(
            file_id=fid,
            type_id="default",
            content="正文",
            page_mapping=[],
            page_contents={},
            tables=(),
            chunks=(_make_parent(f"{fid}-p0", 0),),
            params={},
        )
        files[fid] = AgentFileContext(file_id=fid, file_name=f"文件{i}.pdf", snapshot=snapshot)

    ann_files = []

    async def fake_ann(file_id, config, *, parents, candidate_only=False):
        ann_files.append(file_id)
        parent = next(iter(parents.values()))
        return [{
            "keyword": config["query_text"],
            "chunk_id": parent.chunk_id,
            "chunk_index": 0,
            "chunk_content": parent.chunk_content,
            "start_pos": 0,
            "end_pos": 10,
            "page_num": "1",
            "score": 0.8 + (int(file_id.split("-")[1]) * 0.001),
        }]

    monkeypatch.setattr(agent_tools, "search_vector_db_ann", fake_ann)
    context = AgentToolContext(files=files)

    output = await execute_tool(
        "search_vector_db",
        {"file_ids": list(files.keys()), "query_text": "付款条件", "top_k": 5},
        context,
    )

    import json

    assert len(ann_files) == 20
    assert not hasattr(context, "vector_index")
    for item in context.iter_files():
        assert not hasattr(item, "vector_index")
        assert not hasattr(item, "vector_index_loaded")
    payload = json.loads(output.content)
    assert payload["errors"] == []
    assert len(payload["results"]) == 5
