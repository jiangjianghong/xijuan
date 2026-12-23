"""Bug 32 回归测试：检索参数防 Milvus 注入、UTF-8 安全截断、BM25 缓存与惰性估算。"""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from blue_print.search_router import router as search_router
from model.schemas import SearchRequest
from model.tables import ExtractionField
from service import bm25_search, extraction_snapshot, search_service
from service.bm25_search import BM25Index, build_bm25_index, search_bm25
from service.extraction_service import extract_text_field
from service.extraction_snapshot import ChunkRow, FileExtractionSnapshot
from service.subchunk_service import (
    MAX_CHUNK_CONTENT_BYTES,
    split_into_subchunks,
    truncate_utf8_bytes,
)
from utils import llm_client, rerank_client, tokenizer, vl_client
from utils.config import AppConfig
from utils.milvus_client import _file_id_expr, _file_ids_expr
from utils.model_config import model_config_context
from utils.token_usage import token_usage_scope


# ── N05: SearchRequest 严格校验与 Milvus 过滤表达式安全转义 ─────────────


@pytest.mark.parametrize(
    "payload",
    [
        {"query": "合同", "file_id": 'a" or file_id != "'},
        {"query": "合同", "file_id": "abc123\n"},
        {"query": "合同", "file_id": "a" * 65},
        {"query": "合同", "top_k": 500},
        {"query": "合同", "top_k": 0},
        {"query": ""},
        {"query": "x" * 4001},
        {"query": "合同", "score_threshold": float("nan")},
        {"query": "合同", "score_threshold": float("inf")},
        {"query": "合同", "score_threshold": float("-inf")},
    ],
)
def test_search_request_rejects_invalid_and_injection_inputs(payload):
    with pytest.raises(ValidationError):
        SearchRequest(**payload)


def test_search_request_accepts_valid_inputs():
    req = SearchRequest(
        query="投标保证金",
        file_id="file_id-01_ABC",
        top_k=100,
        score_threshold=0.5,
    )
    assert req.file_id == "file_id-01_ABC"
    assert req.top_k == 100
    assert req.score_threshold == 0.5


@pytest.mark.parametrize(
    "json_body",
    [
        {"query": "合同", "file_id": 'a" or file_id != "'},
        {"query": "合同", "file_id": "abc\n"},
        {"query": "合同", "top_k": 500},
        {"query": ""},
        {"query": "合同", "score_threshold": "NaN"},
    ],
)
async def test_search_api_returns_422_for_injection_and_boundary_violations(json_body):
    test_app = FastAPI()
    test_app.include_router(search_router)
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as ac:
        resp = await ac.post("/search", json=json_body)
    assert resp.status_code == 422


def test_milvus_file_id_expr_safely_escapes_quotes():
    malicious = 'a" or file_id != "'
    expr = _file_id_expr(malicious)
    assert expr == f"file_id == {json.dumps(malicious, ensure_ascii=False)}"
    assert '\\"' in expr

    list_expr = _file_ids_expr([malicious, "normal_id"])
    assert list_expr == (
        f"file_id in [{json.dumps(malicious, ensure_ascii=False)}, "
        f"{json.dumps('normal_id', ensure_ascii=False)}]"
    )
    assert _file_ids_expr(["only_one"]) == 'file_id == "only_one"'


async def test_search_service_truncates_logged_query(monkeypatch):
    logged_queries = []

    monkeypatch.setattr(
        search_service.logger,
        "info",
        lambda msg, *args: logged_queries.append((msg, args)),
    )

    async def fake_embeddings(_texts):
        return []

    monkeypatch.setattr(search_service, "get_embeddings", fake_embeddings)
    long_query = "甲" * 500
    result = await search_service.search(long_query, top_k=5)
    assert result == []
    assert logged_queries
    assert logged_queries[0][1][0] == long_query[:200]
    assert len(logged_queries[0][1][0]) == 200


# ── UTF-8 安全截断 ────────────────────────────────────────────────────


def test_truncate_utf8_bytes_handles_multibyte_chinese_and_emoji():
    unit = "中文字段😀合同金额📊"
    raw = unit * (85 * 1024 // len(unit.encode("utf-8")) + 1)
    assert len(raw.encode("utf-8")) > 80 * 1024

    truncated = truncate_utf8_bytes(raw)
    encoded = truncated.encode("utf-8")
    assert len(encoded) <= MAX_CHUNK_CONTENT_BYTES
    assert encoded.decode("utf-8") == truncated

    # 大表格子块也必须受 65535 字节上限约束且无解码错误
    table_text = f"<table><tr><td>{raw}</td></tr></table>"
    subs = split_into_subchunks(
        [
            {
                "chunk_id": "p0",
                "file_id": "f1",
                "chunk_index": 0,
                "total_chunks": 1,
                "chunk_content": table_text,
                "start_pos": 0,
                "end_pos": len(table_text),
                "page_num": "1",
            }
        ]
    )
    assert len(subs) == 1
    sub_text = subs[0]["chunk_content"]
    sub_bytes = sub_text.encode("utf-8")
    assert len(sub_bytes) <= MAX_CHUNK_CONTENT_BYTES
    assert sub_bytes.decode("utf-8") == sub_text


# ── BM25 缓存、线程安全、k1/b 语义与候选上限 ───────────────────────────


async def test_bm25_index_cached_once_across_ten_field_extractions(monkeypatch):
    build_calls = 0
    real_build = bm25_search.build_bm25_index

    def counting_build(chunks):
        nonlocal build_calls
        build_calls += 1
        return real_build(chunks)

    monkeypatch.setattr(extraction_snapshot, "build_bm25_index", counting_build)

    chunks = (
        ChunkRow("c0", 0, "投标保证金退还期限为三十天。", 0, 15, 1),
        ChunkRow("c1", 1, "保证金金额按合同约定执行。", 16, 30, 2),
        ChunkRow("c2", 2, "工程质量应满足国家标准。", 31, 45, 3),
    )
    snapshot = FileExtractionSnapshot(
        file_id="f1",
        type_id="default",
        content="投标保证金退还期限为三十天。",
        page_mapping=[],
        page_contents={},
        tables=(),
        chunks=chunks,
    )

    for idx in range(10):
        field = ExtractionField(
            field_id=f"f_{idx}",
            field_name=f"字段{idx}",
            source_type="text",
            use_llm=0,
            search_type="bm25",
            search_config={"query_text": "保证金退还期限", "top_k": 2},
        )
        value, _, refs, _ = await extract_text_field("f1", field, snapshot)
        assert "投标保证金退还期限" in value
        assert refs["保证金退还期限"][0]["chunk_id"] == "c0"

    assert build_calls == 1
    assert isinstance(snapshot.bm25_index, BM25Index)
    # 只读轻量索引不应保留原始 token 列表属性
    assert not hasattr(snapshot.bm25_index, "documents")
    assert all(isinstance(v, tuple) for v in snapshot.bm25_index.postings.values())


def test_bm25_index_preserves_k1_b_parameters_and_ranking():
    chunks = (
        SimpleNamespace(
            chunk_id="short",
            chunk_index=0,
            chunk_content="保证金金额为十万元。",
            start_pos=0,
            end_pos=10,
            page_num="1",
        ),
        SimpleNamespace(
            chunk_id="long",
            chunk_index=1,
            chunk_content="保证金" + "合同条款说明" * 40 + "保证金",
            start_pos=11,
            end_pos=260,
            page_num="2",
        ),
    )
    index = build_bm25_index(chunks)
    r_high_b = search_bm25("f1", {"query_text": "保证金", "k1": 1.2, "b": 0.9}, chunks, index=index)
    r_zero_b = search_bm25("f1", {"query_text": "保证金", "k1": 1.2, "b": 0.0}, chunks, index=index)
    r_direct = search_bm25("f1", {"query_text": "保证金", "k1": 1.2, "b": 0.9}, chunks)

    assert r_high_b == r_direct
    assert r_high_b[0]["chunk_id"] == "short"
    # b=0 取消长度惩罚，长文档两次命中应反超短文档
    assert r_zero_b[0]["chunk_id"] == "long"


def test_bm25_index_thread_safe_lazy_init(monkeypatch):
    build_calls = 0
    lock = threading.Lock()
    real_build = bm25_search.build_bm25_index

    def slow_build(chunks):
        nonlocal build_calls
        with lock:
            build_calls += 1
        return real_build(chunks)

    monkeypatch.setattr(extraction_snapshot, "build_bm25_index", slow_build)
    snapshot = FileExtractionSnapshot(
        file_id="f1",
        type_id="default",
        content="",
        page_mapping=[],
        page_contents={},
        tables=(),
        chunks=(ChunkRow("c0", 0, "项目名称测试文档", 0, 8, 1),),
    )
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(snapshot.get_bm25_index()))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert build_calls == 1
    assert len({id(item) for item in results}) == 1


def test_bm25_candidate_only_caps_hits_for_rerank():
    chunks = tuple(
        SimpleNamespace(
            chunk_id=f"c{i}",
            chunk_index=i,
            chunk_content=f"合同保证金条款第{i}条。",
            start_pos=i * 20,
            end_pos=i * 20 + 12,
            page_num="1",
        )
        for i in range(1000)
    )
    index = build_bm25_index(chunks)

    hits_default = search_bm25(
        "f1", {"query_text": "保证金", "top_k": 10}, chunks, candidate_only=True, index=index
    )
    assert len(hits_default) == 50

    hits_larger = search_bm25(
        "f1", {"query_text": "保证金", "top_k": 20}, chunks, candidate_only=True, index=index
    )
    assert len(hits_larger) == 100


# ── 惰性 token 估算 ───────────────────────────────────────────────────


async def test_llm_chat_skips_estimation_when_full_usage_returned(monkeypatch):
    config = AppConfig.model_validate(
        {"extraction": {"base_url": "http://model.test/v1", "model": "m", "retry_count": 1}}
    )
    monkeypatch.setattr(llm_client, "get_config", lambda: config)

    def handler(_request):
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_client, "get_model_client", lambda: client)

    estimate_calls = 0
    count_calls = 0

    def spy_estimate(*_args, **_kwargs):
        nonlocal estimate_calls
        estimate_calls += 1
        return 99

    def spy_count(*_args, **_kwargs):
        nonlocal count_calls
        count_calls += 1
        return 99

    monkeypatch.setattr(llm_client, "estimate_messages_tokens", spy_estimate)
    monkeypatch.setattr(llm_client, "count_tokens", spy_count)

    async with token_usage_scope("request") as usage:
        result = await llm_client.chat_completion("hello")
    await client.aclose()

    assert result == "ok"
    assert estimate_calls == 0
    assert count_calls == 0
    assert usage.snapshot()["actual"]["total_tokens"] == 13
    assert usage.snapshot()["estimated_calls"] == 0


async def test_llm_stream_skips_estimation_when_full_usage_returned(monkeypatch):
    config = AppConfig.model_validate(
        {"extraction": {"base_url": "http://model.test/v1", "model": "m", "retry_count": 1}}
    )
    monkeypatch.setattr(llm_client, "get_config", lambda: config)

    def make_handler(include_done: bool):
        def handler(_request):
            chunks = [
                {"choices": [{"delta": {"content": "answer"}}]},
                {
                    "choices": [],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
                },
            ]
            body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
            if include_done:
                body += "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

        return handler

    estimate_calls = 0

    def spy_estimate(*_args, **_kwargs):
        nonlocal estimate_calls
        estimate_calls += 1
        return 99

    monkeypatch.setattr(llm_client, "estimate_messages_tokens", spy_estimate)

    for include_done in (True, False):
        client = httpx.AsyncClient(transport=httpx.MockTransport(make_handler(include_done)))
        monkeypatch.setattr(llm_client, "get_model_client", lambda c=client: c)
        async with token_usage_scope("request") as usage:
            events = [e async for e in llm_client.chat_completion_stream_events("prompt")]
        await client.aclose()
        assert events == [{"type": "content", "content": "answer"}]
        assert usage.snapshot()["actual"]["total_tokens"] == 15

    assert estimate_calls == 0


async def test_vl_chat_skips_estimation_when_full_usage_returned(monkeypatch):
    config = AppConfig.model_validate(
        {"vl_model": {"base_url": "http://vl.test/v1", "model": "vl"}}
    )
    monkeypatch.setattr(vl_client, "get_config", lambda: config)

    def handler(_request):
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "vl-ok"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(vl_client, "get_model_client", lambda: client)

    est_calls = 0
    count_calls = 0

    def spy_est(*_args, **_kwargs):
        nonlocal est_calls
        est_calls += 1
        return 99

    def spy_count(*_args, **_kwargs):
        nonlocal count_calls
        count_calls += 1
        return 99

    monkeypatch.setattr(vl_client, "estimate_multimodal_messages_tokens", spy_est)
    monkeypatch.setattr(vl_client, "count_tokens", spy_count)

    async with token_usage_scope("request") as usage:
        resp = await vl_client.vl_chat([{"role": "user", "content": [{"type": "text", "text": "hi"}]}])
    await client.aclose()

    assert resp["choices"][0]["message"]["content"] == "vl-ok"
    assert est_calls == 0
    assert count_calls == 0
    assert usage.snapshot()["actual"]["total_tokens"] == 25


# ── rerank_client retry_count=0 保底尝试 1 次 ─────────────────────────


async def test_rerank_client_attempts_at_least_once_when_retry_count_zero(monkeypatch):
    config = AppConfig()
    attempts = 0

    class Client:
        async def post(self, url, *, json, headers, timeout):
            nonlocal attempts
            attempts += 1
            request = httpx.Request("POST", url)
            return httpx.Response(
                200,
                request=request,
                json={"results": [{"index": 0, "relevance_score": 0.9}]},
            )

    class Limiter:
        @asynccontextmanager
        async def context(self, _context):
            yield

    monkeypatch.setattr(rerank_client, "get_config", lambda: config)
    monkeypatch.setattr(rerank_client, "get_model_client", lambda: Client())
    monkeypatch.setattr(rerank_client, "get_limiter", lambda _n, _l: Limiter())

    # RerankConfig 本身约束 retry_count>=1，这里模拟底层直接覆盖为 0 时仍保底尝试 1 次
    real_override = rerank_client.model_override
    monkeypatch.setattr(
        rerank_client,
        "model_override",
        lambda group, field, default=None: 0
        if (group, field) == ("rerank", "retry_count")
        else real_override(group, field, default),
    )

    with model_config_context(
        {
            "rerank": {
                "base_url": "https://rerank.test/v2",
                "model": "r",
            }
        }
    ):
        indexes = await rerank_client.rerank_indices("q", ["doc0", "doc1"], 1)

    assert attempts == 1
    assert indexes == [0]


# ── tokenizer get_encoding 并发冷加载锁 ───────────────────────────────


def test_tokenizer_get_encoding_concurrent_cold_load():
    tokenizer.get_encoding.cache_clear()
    encodings = []
    errors = []

    def load():
        try:
            encodings.append(tokenizer.get_encoding("o200k_base"))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=load) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(encodings) == 8
    assert len({id(enc) for enc in encodings}) == 1
    assert tokenizer.get_encoding.cache_info().misses == 1
