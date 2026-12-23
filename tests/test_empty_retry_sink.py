"""Bug 34：空值重试下沉推理层、确定性失败早停、总超时与 VL 封顶回归测试。"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from model.schemas import ExportFieldItem, ExtractionFieldCreate
from model.tables import ExtractionField
from service import extraction_service as svc
from service.extraction_snapshot import FileExtractionSnapshot, TableRow
from service.vl_service import locate as vl_locate_module
from service.vl_service import model as vl_model_module
from service.vl_service import progressive as vl_progressive_module
from utils.empty_retry import (
    EmptyRetryConfig,
    is_empty_retry_active,
    mark_retry_failure,
    retry_backoff_delay,
    retry_budget,
    retry_empty,
    retry_empty_stream,
    retry_failure_boundary,
    retry_temperature,
    run_with_empty_retry,
)


async def test_text_vector_retry_sinks_to_llm_only(monkeypatch):
    """vector_db + rerank + embedding 仅执行 1 次，最终 LLM 推理执行 3 次。"""
    embed_calls = 0
    milvus_calls = 0
    rerank_calls = 0
    llm_temps = []

    async def fake_search_vector_db(file_id, cfg, vector_index, candidate_only=True):
        nonlocal embed_calls, milvus_calls
        embed_calls += 1
        milvus_calls += 1
        return [
            {
                "keyword": "融资金额",
                "chunk_id": "c1",
                "chunk_index": 0,
                "chunk_content": "融资金额为 500 万元",
                "start_pos": 0,
                "end_pos": 12,
                "page_num": 1,
            }
        ]

    async def fake_rerank(field, search_type, search_config, results):
        nonlocal rerank_calls
        rerank_calls += 1
        return results

    async def fake_chat(*args, **kwargs):
        llm_temps.append(retry_temperature(0.7))
        if len(llm_temps) < 3:
            return '{"value": null, "reason": "暂未找到"}'
        return '{"value": "500万元", "reason": "正文第1页", "pages": [1]}'

    monkeypatch.setattr(svc, "search_vector_db", fake_search_vector_db)
    monkeypatch.setattr(svc, "_rerank_text_candidates", fake_rerank)
    monkeypatch.setattr(svc, "chat_completion", fake_chat)

    field = ExtractionField(
        field_id="f_vec",
        source_type="text",
        search_type="vector_db",
        search_config={"queries": ["融资金额"]},
        text_extract_prompt="请提取：<search_result>融资金额</search_result>",
        empty_retry_enabled=True,
        empty_retry_count=3,
    )
    snapshot = FileExtractionSnapshot(
        file_id="doc1",
        type_id="default",
        content="融资金额为 500 万元",
        page_mapping=[{"page_num": 1, "start_pos": 0, "end_pos": 12}],
        page_contents={1: "融资金额为 500 万元"},
        tables=(),
        chunks=(),
    )

    value, reason, refs, pages = await svc.extract_text_field("doc1", field, snapshot)
    assert value == "500万元"
    assert pages == [1]
    assert embed_calls == 1
    assert milvus_calls == 1
    assert rerank_calls == 1
    assert llm_temps == [0.7, 0.8, 0.8]
    assert refs is not None and "融资金额" in refs


async def test_text_bm25_retry_sinks_to_llm_only(monkeypatch):
    """BM25 检索与索引构建仅执行 1 次，最终 LLM 调用 3 次。"""
    bm25_calls = 0
    rerank_calls = 0
    llm_calls = 0

    def fake_search_bm25(*args, **kwargs):
        nonlocal bm25_calls
        bm25_calls += 1
        return [
            {
                "keyword": "违约金",
                "chunk_id": "c1",
                "chunk_index": 0,
                "chunk_content": "违约金为 10%",
                "start_pos": 0,
                "end_pos": 8,
                "page_num": 1,
            }
        ]

    async def fake_rerank(field, search_type, search_config, results):
        nonlocal rerank_calls
        rerank_calls += 1
        return results

    async def fake_chat(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return '{"value": ""}' if llm_calls < 3 else '{"value": "10%"}'

    monkeypatch.setattr(svc, "search_bm25", fake_search_bm25)
    monkeypatch.setattr(svc, "_rerank_text_candidates", fake_rerank)
    monkeypatch.setattr(svc, "chat_completion", fake_chat)

    field = ExtractionField(
        field_id="f_bm25",
        source_type="text",
        search_type="bm25",
        search_config={"keywords": ["违约金"]},
        text_extract_prompt="提取：<search_result>违约金</search_result>",
        empty_retry_enabled=True,
        empty_retry_count=3,
    )
    snapshot = FileExtractionSnapshot(
        file_id="doc1",
        type_id="default",
        content="违约金为 10%",
        page_mapping=[{"page_num": 1, "start_pos": 0, "end_pos": 8}],
        page_contents={1: "违约金为 10%"},
        tables=(),
        chunks=(),
    )

    value, _, _, _ = await svc.extract_text_field("doc1", field, snapshot)
    assert value == "10%"
    assert bm25_calls == 1
    assert rerank_calls == 1
    assert llm_calls == 3


async def test_table_llm_match_and_rerank_run_once(monkeypatch):
    """表格 LLM 匹配与重排各仅执行 1 次，最终提取 LLM 执行 3 次。"""
    match_calls = 0
    rerank_calls = 0
    extract_calls = 0

    async def fake_chat(prompt, *args, **kwargs):
        nonlocal match_calls, extract_calls
        if "<table>" not in prompt and "1. 资产负债表" in prompt:
            match_calls += 1
            return "1"
        extract_calls += 1
        return '{"value": null}' if extract_calls < 3 else '{"value": "100万"}'

    async def fake_rerank(items, **kwargs):
        nonlocal rerank_calls
        rerank_calls += 1
        return items

    monkeypatch.setattr(svc, "chat_completion", fake_chat)
    monkeypatch.setattr(svc, "_rerank_and_truncate", fake_rerank)

    field = ExtractionField(
        field_id="f_tbl",
        source_type="table",
        table_match_type="llm",
        table_match_keywords=["资产负债表"],
        table_name_pattern="资产表",
        table_extract_prompt="提取：<search_result>资产表</search_result>",
        empty_retry_enabled=True,
        empty_retry_count=3,
    )
    snapshot = FileExtractionSnapshot(
        file_id="doc1",
        type_id="default",
        content="",
        page_mapping=[],
        page_contents={},
        tables=(TableRow(0, "资产负债表", "<table>100万</table>", 0, 20, 1),),
        chunks=(),
    )

    value, _, _, _ = await svc.extract_table_field("doc1", field, snapshot)
    assert value == "100万"
    assert match_calls == 1
    assert rerank_calls == 1
    assert extract_calls == 3


async def test_hybrid_union_runs_channels_once_and_retries_llm(monkeypatch):
    """混合检索各通道仅运行 1 次，仅重试最终 LLM 调用。"""
    channel_calls = 0
    llm_calls = 0

    async def fake_channel(*args, **kwargs):
        nonlocal channel_calls
        channel_calls += 1
        return "命中原文", "", {"k": [{"type": "context", "text": "命中原文"}]}, []

    async def fake_chat(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return '{"value": ""}' if llm_calls < 3 else '{"value": "最终值"}'

    monkeypatch.setattr(svc, "_hybrid_run_search_item", fake_channel)
    monkeypatch.setattr(svc, "chat_completion", fake_chat)

    field = ExtractionField(
        field_id="f_hyb",
        source_type="text",
        search_type="hybrid",
        use_llm=1,
        text_extract_prompt="提取：<search_result>混合检索结果</search_result>",
        search_config={
            "strategy": "union",
            "items": [{"id": "c1", "source_type": "text", "method": "context", "config": {}}],
        },
        empty_retry_enabled=True,
        empty_retry_count=3,
    )
    value, _, _, _ = await svc.extract_hybrid_field("doc1", field, SimpleNamespace(page_mapping=[]))
    assert value == "最终值"
    assert channel_calls == 1
    assert llm_calls == 3


async def test_debug_stream_runs_retrieval_once_and_retries_llm_only(monkeypatch):
    """调试流中 DB 与检索仅执行 1 次，仅重试 LLM 流式推理。"""
    search_calls = 0
    llm_calls = 0

    async def fake_search_context(*args, **kwargs):
        nonlocal search_calls
        search_calls += 1
        return [{"keyword": "金额", "context": "金额100元", "start_pos": 0, "end_pos": 6}]

    async def fake_chat_stream(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        content = '{"value": ""}' if llm_calls < 3 else '{"value": "100元"}'
        yield {"type": "content", "content": content}

    monkeypatch.setattr(svc, "search_context", fake_search_context)
    monkeypatch.setattr(svc, "chat_completion_stream_events", fake_chat_stream)
    monkeypatch.setattr(
        svc,
        "load_extraction_snapshot",
        AsyncMock(return_value=SimpleNamespace(chunks=(), get_chunk_projections=lambda *a, **kw: ())),
    )

    fc = SimpleNamespace(
        file_content="金额100元",
        page_mapping=[{"page_num": 1, "start_pos": 0, "end_pos": 6}],
        middle_json=None,
    )
    db = AsyncMock()
    db_result = MagicMock()
    db_result.scalar_one_or_none.return_value = fc
    db.execute.return_value = db_result

    field = ExtractionField(
        field_id="f_dbg",
        source_type="text",
        search_type="context",
        search_config={"keywords": ["金额"]},
        text_extract_prompt="提取：<search_result>金额</search_result>",
        empty_retry_enabled=True,
        empty_retry_count=3,
    )
    events = [e async for e in svc.test_field_extraction_stream("doc1", field, db)]
    assert search_calls == 1
    assert llm_calls == 3
    assert db.execute.call_count == 1
    assert [e["event"] for e in events].count("retry") == 2
    assert [e["event"] for e in events].count("result") == 1
    assert events[-1]["event"] == "done"
    result_evt = next(e for e in events if e["event"] == "result")
    assert result_evt["data"]["extracted_value"] == "100元"


async def test_vl_model_renders_once_and_caps_retries_at_two(monkeypatch):
    """vl_model 仅渲染 1 次；即使传入 empty_retry_count=5 也严格封顶为 2 次重试（共 3 次调用）。"""
    render_calls = 0
    vl_calls = 0
    temps = []

    async def fake_run_pdf_task(fn, *args):
        nonlocal render_calls
        if fn is vl_model_module.worker_get_page_count:
            return 2
        if fn is vl_model_module.worker_render_pages:
            render_calls += 1
            return ["b64"]
        raise AssertionError(f"unexpected fn: {fn}")

    async def fake_vl_chat(messages, **kwargs):
        nonlocal vl_calls
        vl_calls += 1
        temps.append(retry_temperature(0.2))
        return {
            "choices": [{"message": {"content": '{"reason": "空", "value": null}'}}],
            "usage": {"total_tokens": 10},
        }

    monkeypatch.setattr(vl_model_module, "run_pdf_task", fake_run_pdf_task)
    monkeypatch.setattr(vl_model_module, "vl_chat", fake_vl_chat)

    val, _, refs = await vl_model_module.vl_model_extract(
        "dummy.pdf", "提取", None, empty_retry_count=5
    )
    assert val == ""
    assert render_calls == 1
    assert vl_calls == 3  # 1 首次 + 最多 2 次重试
    assert temps == [0.2, 0.3, 0.3]
    assert refs["vl_total_tokens"] == 30


async def test_vl_locate_runs_grid_once_and_caps_final_retries_at_two(monkeypatch):
    """vl_locate 网格定位与高清渲染各仅 1 次，仅重试最终高清推理且封顶 2 次。"""
    grid_render_calls = 0
    hires_render_calls = 0
    locate_vl_calls = 0
    extract_vl_calls = 0

    async def fake_run_pdf_task(fn, *args):
        nonlocal grid_render_calls, hires_render_calls
        if fn is vl_locate_module.worker_get_page_count:
            return 4
        if fn is vl_locate_module.worker_render_grid:
            grid_render_calls += 1
            return "grid_b64"
        if fn is vl_locate_module.worker_render_pages:
            hires_render_calls += 1
            return ["hires_b64"]
        raise AssertionError(f"unexpected fn: {fn}")

    async def fake_vl_chat(messages, max_tokens=None, **kwargs):
        nonlocal locate_vl_calls, extract_vl_calls
        if max_tokens == 512:
            locate_vl_calls += 1
            return {
                "choices": [{"message": {"content": '{"found_pages": [2]}'}}],
                "usage": {"total_tokens": 5},
            }
        extract_vl_calls += 1
        return {
            "choices": [{"message": {"content": '{"reason": "空", "value": ""}'}}],
            "usage": {"total_tokens": 10},
        }

    monkeypatch.setattr(vl_locate_module, "run_pdf_task", fake_run_pdf_task)
    monkeypatch.setattr(vl_locate_module, "vl_chat", fake_vl_chat)

    val, _, refs = await vl_locate_module.vl_locate_extract(
        "dummy.pdf", "提取", None, field_hints="金额", empty_retry_count=5
    )
    assert val == ""
    assert grid_render_calls == 1
    assert hires_render_calls == 1
    assert locate_vl_calls == 1
    assert extract_vl_calls == 3  # 1 首次 + 最多 2 次重试
    assert refs["vl_total_tokens"] == 35


async def test_vl_progressive_scans_once_and_caps_aggregation_retries_at_two(monkeypatch):
    """vl_progressive 逐批渲染与扫描各仅 1 次，仅重试最终文本聚合且封顶 2 次。"""
    render_calls = 0
    batch_vl_calls = 0
    agg_vl_calls = 0

    async def fake_run_pdf_task(fn, *args):
        nonlocal render_calls
        if fn is vl_progressive_module.worker_get_page_count:
            return 2
        if fn is vl_progressive_module.worker_render_pages:
            render_calls += 1
            return ["page_b64"]
        raise AssertionError(f"unexpected fn: {fn}")

    async def fake_vl_chat(messages, **kwargs):
        nonlocal batch_vl_calls, agg_vl_calls
        content = messages[-1]["content"]
        if isinstance(content, list):
            batch_vl_calls += 1
            return {
                "choices": [{"message": {"content": "第1页发现金额相关信息"}}],
                "usage": {"total_tokens": 8},
            }
        agg_vl_calls += 1
        return {
            "choices": [{"message": {"content": '{"reason": "空", "value": null}'}}],
            "usage": {"total_tokens": 12},
        }

    monkeypatch.setattr(vl_progressive_module, "run_pdf_task", fake_run_pdf_task)
    monkeypatch.setattr(vl_progressive_module, "vl_chat", fake_vl_chat)

    val, _, refs = await vl_progressive_module.vl_progressive_extract(
        "dummy.pdf", "提取", None, field_hints="金额", batch_size=2, empty_retry_count=5
    )
    assert val == ""
    assert render_calls == 1
    assert batch_vl_calls == 1
    assert agg_vl_calls == 3  # 1 首次 + 最多 2 次重试
    assert refs["vl_total_tokens"] == 44


async def test_extract_vl_field_caps_budget_and_stops_on_missing_pdf(monkeypatch, tmp_path):
    """extract_vl_field：缺 PDF 立即标 mark_retry_failure() 早停；有 PDF 时封顶 <=2。"""
    missing = tmp_path / "missing.pdf"
    monkeypatch.setattr(svc.vl_client, "pdf_path", lambda fid: missing)
    field = ExtractionField(
        field_id="f_vl",
        source_type="vl",
        vl_method="vl_model",
        vl_extract_prompt="提取",
        empty_retry_enabled=True,
        empty_retry_count=5,
    )
    with retry_failure_boundary() as state:
        val, reason, refs, _ = await svc.extract_vl_field("missing", field)
    assert val == ""
    assert "不存在" in reason
    assert refs is None
    assert state["failed"] is True
    assert state["stop_retry"] is True

    existing = tmp_path / "ok.pdf"
    existing.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(svc.vl_client, "pdf_path", lambda fid: existing)
    captured = {}

    async def fake_vl_model_extract(*args, **kwargs):
        captured["empty_retry_count"] = kwargs.get("empty_retry_count")
        return "ok", "", {"method": "vl_model"}

    monkeypatch.setattr(svc.vl_service, "vl_model_extract", fake_vl_model_extract)
    await svc.extract_vl_field("ok", field)
    assert captured["empty_retry_count"] == 2


async def test_deterministic_empty_stops_immediately_without_marking_hybrid_error(monkeypatch):
    """无检索命中 / 无表 / 非法 page_range：早停重试（stop_retry=True），但不将 hybrid 通道标为 error。"""
    search_calls = 0
    llm_calls = 0

    async def fake_search(*args, **kwargs):
        nonlocal search_calls
        search_calls += 1
        return []

    async def fake_chat(*args, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return '{"value": "should_not_run"}'

    monkeypatch.setattr(svc, "search_context", fake_search)
    monkeypatch.setattr(svc, "chat_completion", fake_chat)

    field = ExtractionField(
        field_id="f_empty",
        source_type="text",
        search_type="context",
        search_config={"keywords": ["不存在"]},
        text_extract_prompt="<search_result>不存在</search_result>",
        empty_retry_enabled=True,
        empty_retry_count=5,
    )
    snapshot = FileExtractionSnapshot("doc1", "default", "正文内容", [], {}, (), ())

    with retry_failure_boundary() as state:
        val, _, refs, _ = await svc.extract_text_field("doc1", field, snapshot)
    assert val == ""
    assert refs is None
    assert search_calls == 1
    assert llm_calls == 0
    assert state["stop_retry"] is True
    assert state["failed"] is False

    # 无表早停
    table_field = ExtractionField(
        field_id="f_no_tbl",
        source_type="table",
        table_match_keywords=["资产"],
        table_extract_prompt="<search_result>表格</search_result>",
        empty_retry_enabled=True,
        empty_retry_count=5,
    )
    with retry_failure_boundary() as tbl_state:
        await svc.extract_table_field("doc1", table_field, snapshot)
    assert tbl_state["stop_retry"] is True
    assert tbl_state["failed"] is False

    # 非法 page_range 早停
    page_field = ExtractionField(
        field_id="f_bad_pg",
        source_type="text",
        search_type="page",
        search_config={"page_range": "invalid"},
        text_extract_prompt="<search_result>page_content</search_result>",
        empty_retry_enabled=True,
        empty_retry_count=5,
    )
    with retry_failure_boundary() as pg_state:
        await svc.extract_text_field("doc1", page_field, snapshot)
    assert pg_state["stop_retry"] is True
    assert pg_state["failed"] is False


async def test_vl_stream_missing_or_unreadable_pdf_marks_failure(monkeypatch, tmp_path):
    """_vl_field_extraction_stream：PDF 缺失或读取失败时调用 mark_retry_failure()。"""
    missing = tmp_path / "missing.pdf"
    monkeypatch.setattr(svc.vl_client, "pdf_path", lambda fid: missing)
    field = ExtractionField(
        field_id="f_vl_s",
        source_type="vl",
        vl_method="vl_model",
        vl_extract_prompt="提取",
        empty_retry_enabled=True,
        empty_retry_count=5,
    )
    with retry_failure_boundary() as state1:
        events = [e async for e in svc._vl_field_extraction_stream("missing", field)]
    assert events[0]["event"] == "error"
    assert state1["failed"] is True

    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"bad")
    monkeypatch.setattr(svc.vl_client, "pdf_path", lambda fid: corrupt)

    async def fail_open(*args):
        raise OSError("磁盘读取失败")

    import utils.pdf_process_pool as pdf_pool
    monkeypatch.setattr(pdf_pool, "run_pdf_task", fail_open)

    with retry_failure_boundary() as state2:
        events = [e async for e in svc._vl_field_extraction_stream("corrupt", field)]
    assert events[0]["event"] == "error"
    assert state2["failed"] is True


async def test_total_timeout_stops_retry_and_preserves_last_result():
    """total_timeout_seconds=0.2、每次耗时 0.15s 返回空时，~0.2s 内结束并保留最后合法结果。"""
    calls = 0

    async def slow_empty():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.15)
        return "", f"attempt-{calls}", {"k": [calls]}, []

    field = SimpleNamespace(field_id="f_to", empty_retry_enabled=True, empty_retry_count=5)
    t0 = time.monotonic()
    result = await run_with_empty_retry(
        field,
        slow_empty,
        total_timeout_seconds=0.2,
        backoff_base=0.2,
    )
    elapsed = time.monotonic() - t0
    assert result[0] == ""
    assert result[1] == "attempt-1"
    assert calls == 1
    assert elapsed < 0.45


async def test_total_timeout_cancels_followup_attempt_without_backoff():
    """无退避时 total_timeout_seconds=0.2 也会中止超时中的后续尝试并保留第 1 次结果。"""
    calls = 0

    async def slow_empty():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.15)
        return "", f"attempt-{calls}", None, []

    field = SimpleNamespace(field_id="f_to2", empty_retry_enabled=True, empty_retry_count=5)
    t0 = time.monotonic()
    result = await run_with_empty_retry(
        field,
        slow_empty,
        total_timeout_seconds=0.2,
        backoff_base=0.0,
    )
    elapsed = time.monotonic() - t0
    assert result[1] == "attempt-1"
    assert calls <= 2
    assert elapsed < 0.45


async def test_stream_decorator_total_timeout_stops_safely():
    """retry_empty_stream 触发总超时后不泄漏上下文、输出最终 result/done。"""
    calls = 0

    @retry_empty_stream(total_timeout_seconds=0.2, backoff_base=0.2)
    async def gen(file_id, field):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.15)
        yield {"event": "result", "data": {"extracted_value": "", "reason": f"a-{calls}"}}
        yield {"event": "done", "data": {}}

    field = SimpleNamespace(field_id="f_sto", empty_retry_enabled=True, empty_retry_count=5)
    t0 = time.monotonic()
    events = [e async for e in gen("doc", field)]
    elapsed = time.monotonic() - t0
    assert calls == 1
    assert elapsed < 0.45
    assert any(e["event"] == "result" for e in events)
    assert events[-1]["event"] == "done"
    assert not is_empty_retry_active()


def test_backoff_jitter_and_budget_caps():
    """抖动退避处于预期区间；schema 拒绝 >5；retry_budget 兼容存量 >5 并支持 stage 封顶。"""
    for retry_idx in (1, 2, 3):
        samples = [retry_backoff_delay(retry_idx, 0.2) for _ in range(50)]
        low = 0.2 * retry_idx * 0.5
        high = 0.2 * retry_idx * 1.5
        assert all(low <= s <= high for s in samples)
        assert len(set(round(s, 6) for s in samples)) > 1

    assert retry_backoff_delay(100, 0.2) <= 7.5
    assert retry_backoff_delay(1, 0.0) == 0.0

    data = dict(field_id="f", field_name="字段", source_type="text", use_llm=0, empty_retry_count=6)
    for schema in (ExtractionFieldCreate, ExportFieldItem, EmptyRetryConfig):
        with pytest.raises(ValidationError):
            schema(**data)

    legacy = SimpleNamespace(field_id="legacy", empty_retry_enabled=True, empty_retry_count=8)
    assert retry_budget(legacy) == 5
    assert retry_budget(legacy, max_retries=2) == 2


async def test_nested_context_and_external_cancellation():
    """嵌套调用不叠加预算；外部取消正常传播 CancelledError 并清理上下文。"""
    calls = 0

    @retry_empty(backoff_base=0.0)
    async def outer(file_id, field):
        return await run_with_empty_retry(field, inner, backoff_base=0.0)

    async def inner():
        nonlocal calls
        calls += 1
        return "", "", None, []

    field = SimpleNamespace(field_id="f_nest", empty_retry_enabled=True, empty_retry_count=2)
    await outer("doc", field)
    assert calls == 3

    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.sleep(10)
        return "", "", None, []

    task = asyncio.create_task(
        run_with_empty_retry(field, blocked, total_timeout_seconds=180.0, backoff_base=0.0)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not is_empty_retry_active()
