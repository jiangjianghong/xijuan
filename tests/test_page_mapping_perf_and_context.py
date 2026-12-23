"""Bug 43 回归测试：页码映射性能/边界/防错配与上下文查询上限保护。"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from pydantic import ValidationError

from app import app
from model.database import get_db
from model.schemas import FileContextQueryRequest
from service.file_context_service import (
    _count_chunk_hits_indexed,
    build_file_context_response,
    query_file_context,
)
from utils import page_mapping as pm
from utils.page_mapping import (
    PageMappingIndex,
    _collect_block_probes,
    _is_continuation_table_block,
    _iter_table_end_positions,
    _unique_find,
    build_page_mapping,
    build_page_mapping_with_meta,
    lookup_bboxes,
    lookup_page_num,
    lookup_section_page_range,
    split_span_by_pages,
)

_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "page_mapping_sample"
_REAL_SAMPLE_BASELINE_SHA256 = (
    "1f4fcba72d640ebc1a4e4900eb794b50f32f9abf281b43f8c6fa283ee56ef5e2"
)


def _text_block(content: str, bbox=None) -> dict:
    block = {"type": "text", "lines": [{"spans": [{"content": content}]}]}
    if bbox is not None:
        block["bbox"] = bbox
    return block


def test_real_sample_exact_regression_hash():
    """真实 14 页样本的映射结果须与基线 100% 字节一致。"""
    md = (_FIXTURE_DIR / "1.md").read_text(encoding="utf-8")
    middle = json.loads((_FIXTURE_DIR / "middle.json").read_text(encoding="utf-8"))
    mapping = build_page_mapping(md, middle)
    digest = hashlib.sha256(
        json.dumps(mapping, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    assert digest == _REAL_SAMPLE_BASELINE_SHA256


def test_collect_block_probes_caps_at_five_and_reports_truncation():
    """单块超过 5 个有效片段时应截断至最长前 5 个、跳过 <8 字并报告 truncated。"""
    spans = [
        {"content": "短词"},                        # <8 跳过
        {"content": "片段零号长度为十二个字符"},      # 12
        {"content": "片段一号长度为十四字符测试"},    # 12
        {"content": "片段二号" + "A" * 10},          # 14
        {"content": "片段三号" + "B" * 20},          # 24
        {"content": "片段四号" + "C" * 30},          # 34
        {"content": "片段五号" + "D" * 40},          # 44
        {"content": "片段六号" + "E" * 50},          # 54
        {"content": "片段七号" + "F" * 15},          # 19
    ]
    block = {"type": "text", "bbox": [0, 0, 100, 20], "lines": [{"spans": spans}]}
    probes, bbox, truncated = _collect_block_probes(block)

    assert bbox == [0, 0, 100, 20]
    assert truncated is True
    # 整体探针 + 最多 5 个最长有效片段
    assert len(probes) == 6
    kept = probes[1:]
    assert "短词" not in kept
    # 保留长度最长的 5 个片段，且恢复块内原始顺序
    assert kept == [
        "片段三号" + "B" * 20,
        "片段四号" + "C" * 30,
        "片段五号" + "D" * 40,
        "片段六号" + "E" * 50,
        "片段七号" + "F" * 15,
    ]
    # build_page_mapping_with_meta 应报告截断块计数，同时保留固定双锚窗口回退
    left = "第一页开头可靠固定左边界内容"
    right = "第三页结尾可靠固定右边界内容"
    target = " ".join(s["content"] for s in spans)
    md = "\n\n".join([left, target, right])
    middle = {
        "pdf_info": [
            {"page_idx": 0, "para_blocks": [_text_block(left)]},
            {"page_idx": 1, "para_blocks": [block]},
            {"page_idx": 2, "para_blocks": [_text_block(right)]},
        ]
    }
    mapping, meta = build_page_mapping_with_meta(md, middle)
    assert meta["truncated_blocks"] == 1
    assert lookup_page_num(mapping, md.index(target), md.index(target) + 10) == "2"


def test_unique_find_cursor_window_never_accepts_non_global_unique():
    """局部窗口内唯一不等于全文唯一：窗口外及跨界重复页眉页脚必须判为歧义。"""
    repeated = "本报告第页通用页眉保密声明信息"  # 14 字
    # 场景 1：窗口内出现 1 次，窗口右侧远端再出现 1 次
    md1 = ("甲" * 100) + repeated + ("乙" * 80000) + repeated
    assert _unique_find(md1, [repeated], hint_pos=100) == (-1, 0)

    # 场景 2：窗口内出现 1 次，第二次恰好跨 win_end 边界（win_end = 100 + 65536）
    win_end = 100 + 65536
    cross_pos = win_end - 5
    prefix = ("甲" * 200) + repeated
    filler_len = cross_pos - len(prefix)
    md2 = prefix + ("乙" * filler_len) + repeated + "丙丙丙"
    assert md2.find(repeated, cross_pos) == cross_pos
    assert _unique_find(md2, [repeated], hint_pos=100) == (-1, 0)

    # 场景 3：窗口内出现 1 次，第二次恰好跨 win_start 边界（win_start = hint_pos - 2048）
    hint_pos = 10000
    win_start = hint_pos - 2048
    cross_left_pos = win_start - 5
    md3 = (
        ("丁" * cross_left_pos)
        + repeated
        + ("戊" * (hint_pos - (cross_left_pos + len(repeated))))
        + repeated
        + ("己" * 2000)
    )
    assert _unique_find(md3, [repeated], hint_pos=hint_pos) == (-1, 0)

    # 场景 4：窗口外左侧唯一命中（跨 win_start）
    md4 = ("丁" * cross_left_pos) + repeated + ("戊" * 12000)
    assert _unique_find(md4, [repeated], hint_pos=hint_pos) == (cross_left_pos, len(repeated))

    # 场景 5：全局确实唯一且位于窗口内
    md5 = ("甲" * 500) + repeated + ("乙" * 80000)
    assert _unique_find(md5, [repeated], hint_pos=500) == (500, len(repeated))


def test_continuation_table_block_lazy_short_circuit_and_no_concat():
    """_is_continuation_table_block 应惰性短路返回，不调用整表探针拼接。"""
    big_table = {
        "type": "table",
        "blocks": [
            {
                "type": "table_body",
                "lines": [{"spans": [{"html": "<table><tr><td>内容</td></tr></table>"}]}],
            }
        ],
    }
    shell_table = {
        "type": "table",
        "blocks": [{"type": "table_body", "lines": [], "lines_deleted": True}],
    }
    empty_no_body = {"type": "table", "bbox": [1, 2, 3, 4]}

    orig = pm._block_probes_and_bbox

    def _boom(*args, **kwargs):
        raise AssertionError("_is_continuation_table_block 不应再拼接整表探针")

    pm._block_probes_and_bbox = _boom
    try:
        assert _is_continuation_table_block(big_table) is False
        assert _is_continuation_table_block(shell_table) is True
        assert _is_continuation_table_block(empty_no_body) is False
    finally:
        pm._block_probes_and_bbox = orig


def test_iter_table_end_positions_linear_on_unclosed_and_mixed_case():
    """线性表格扫描应正确处理大小写混合并在大量未闭合 <table> 下快速结束。"""
    md = "前文<TABLE><tr><td>1</td></tr></table>中间<table><tr><td>2</td></tr></Table>后文<table>未闭合"
    ends = _iter_table_end_positions(md)
    assert ends == [
        md.index("</table>") + len("</table>"),
        md.index("</Table>") + len("</Table>"),
    ]

    evil = "<table>" * 20000
    t0 = time.perf_counter()
    assert _iter_table_end_positions(evil) == []
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 200, f"未闭合 <table> 扫描耗时过高: {elapsed_ms:.2f}ms"


def test_lookup_functions_match_index_and_have_no_slice_copy():
    """4 个 lookup_* 在 list 与 PageMappingIndex 下结果一致，且零重复重建/切片拷贝。"""
    md = (
        "# 第一章 概述\n\n"
        + ("甲" * 150)
        + "\n\n## 第二章 明细\n\n"
        + ("乙" * 250)
        + "\n\n第三页结尾内容"
    )
    mapping = [
        {"start_pos": 0, "end_pos": 8, "page_num": 1, "bbox": [1, 2, 30, 10], "page_size": [600, 800]},
        {"start_pos": md.index("## 第二章"), "end_pos": md.index("## 第二章") + 8, "page_num": 2, "bbox": [1, 20, 30, 30], "page_size": [600, 800]},
        {"start_pos": md.index("第三页结尾"), "end_pos": len(md), "page_num": 3, "bbox": [1, 40, 30, 50], "page_size": [600, 800]},
    ]
    index = PageMappingIndex(mapping)

    for start, end in [(0, 10), (5, md.index("第三页结尾") + 2), (20, len(md))]:
        assert lookup_page_num(mapping, start, end) == index.lookup_page_num(start, end)
        assert lookup_bboxes(mapping, start, end) == index.lookup_bboxes(start, end)
        assert split_span_by_pages(mapping, start, end) == index.split_span_by_pages(start, end)
        assert lookup_section_page_range(md, mapping, start, end) == index.lookup_section_page_range(md, start, end)

    # AST 检查：lookup_* 中不得重建 [m["start_pos"] for m in mapping] 或切片 mapping[idx:]
    src = Path(pm.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in {
            "lookup_page_num",
            "lookup_bboxes",
            "split_span_by_pages",
            "lookup_section_page_range",
        }:
            for sub in ast.walk(node):
                assert not isinstance(sub, ast.ListComp), f"{node.name} 不应包含列表推导重建 positions"
                if isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Slice):
                    target_name = sub.value.id if isinstance(sub.value, ast.Name) else ""
                    assert target_name not in {"mapping", "entries"}, (
                        f"{node.name} 不应对映射列表做切片浅拷贝"
                    )


@pytest.mark.anyio
async def test_big_doc_build_page_mapping_runs_off_event_loop():
    """合成 500 页 / ~1MB / 1000 张表样本在 to_thread 下运行，不阻塞事件循环。"""
    pages = []
    md_parts = []
    for p in range(500):
        blocks = []
        for k in range(2):
            text = f"第{p + 1}页第{k + 1}段唯一说明" + ("甲乙丙丁戊" * 70)
            blocks.append(_text_block(text, bbox=[10, 10, 500, 50]))
            md_parts.append(text)
        for j in range(2):
            html = f"<table><tr><td>页{p + 1}表{j + 1}</td><td>" + ("数" * 200) + "</td></tr></table>"
            blocks.append(
                {
                    "type": "table",
                    "bbox": [10, 60, 500, 300],
                    "blocks": [{"type": "table_body", "lines": [{"spans": [{"html": html}]}]}],
                }
            )
            md_parts.append(html)
        pages.append({"page_idx": p, "page_size": [612, 792], "para_blocks": blocks})

    big_md = "\n\n".join(md_parts)
    big_middle = {"pdf_info": pages}

    t0 = time.perf_counter()
    ticks = 0

    async def _ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(_ticker())
    try:
        mapping, _ = await asyncio.to_thread(build_page_mapping_with_meta, big_md, big_middle)
    finally:
        ticker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ticker

    elapsed = time.perf_counter() - t0
    assert len(mapping) == 2000
    assert mapping[0]["page_num"] == 1
    assert mapping[-1]["page_num"] == 500
    assert elapsed < 5.0, f"500 页大文档构建耗时过长: {elapsed:.2f}s"
    assert ticks >= 1, "事件循环在 to_thread 构建期间未能调度其他协程"


@pytest.mark.parametrize(
    "payload",
    [
        {"file_id": "f1", "query": "1", "context_before": 100000},
        {"file_id": "f1", "query": "1", "context_after": 100000},
        {"file_id": "f1", "query": "1", "max_matches": 501},
        {"file_id": "f1", "query": "1", "max_matches": 0},
        {"file_id": "a" * 65, "query": "1"},
        {"file_id": "f1", "query": "a" * 2001},
    ],
)
@pytest.mark.anyio
async def test_context_query_rejects_out_of_bounds_params_with_422(
    client: AsyncClient,
    payload: dict,
):
    """超限参数应被 schema 拒绝并返回 HTTP 422。"""
    with pytest.raises(ValidationError):
        FileContextQueryRequest(**payload)

    resp = await client.post("/file/context_query", json=payload)
    assert resp.status_code == 422


def test_context_query_truncates_high_freq_hits_and_counts_chunks_by_bisect():
    """1MB 文档高频词查询应按 max_matches 截断并正确置 truncated=True，且分块计数等价于暴力解。"""
    content = "1 " * 500_000  # 1,000,000 chars, 500,000 hits of "1"
    chunks = [
        SimpleNamespace(
            file_id="f1",
            chunk_id=f"c_{i}",
            chunk_index=i,
            total_chunks=20,
            chunk_content=content[i * 500 : (i + 1) * 500],
            start_pos=i * 500,
            end_pos=(i + 1) * 500,
            page_num="1",
        )
        for i in range(20)
    ]
    req = FileContextQueryRequest(
        file_id="f1",
        query="1",
        context_before=20,
        context_after=20,
        max_matches=500,
    )
    data = build_file_context_response(req, content, [], chunks)

    assert data["matched"] is True
    assert data["match_count"] == 500
    assert data["truncated"] is True
    assert len(data["matches"]) == 500
    # 前 2 个 chunk（0..1000）各包含 500 个 "1"（位置 0,2,4,...,998），后 18 个为 0
    assert data["chunks"][0]["hit_count"] == 250
    assert data["chunks"][1]["hit_count"] == 250
    assert all(c["hit_count"] == 0 and c["hit"] is False for c in data["chunks"][2:])

    # 边界交叉验证 _count_chunk_hits_indexed vs 暴力计数
    match_starts = [0, 5, 10, 15, 25]
    match_ends = [3, 10, 12, 20, 30]
    for c_start, c_end in [(0, 5), (3, 5), (5, 10), (9, 11), (10, 10), (2, 16), (30, 40)]:
        expected = sum(
            1 for ms, me in zip(match_starts, match_ends) if ms < c_end and me > c_start
        )
        got = _count_chunk_hits_indexed(
            SimpleNamespace(start_pos=c_start, end_pos=c_end),
            match_starts,
            match_ends,
        )
        assert got == expected


@pytest.mark.anyio
async def test_query_file_context_excludes_middle_json_and_runs_in_thread(
    monkeypatch: pytest.MonkeyPatch,
):
    """query_file_context 必须显式列投影排除 middle_json 并在工作线程执行计算。"""
    captured_sql: list[str] = []
    main_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []

    class _FakeRow:
        file_content = "第一页合同金额100万元，第二页合同金额200万元。"
        page_mapping = [{"start_pos": 0, "end_pos": 5, "page_num": 1}]

    class _FakeResult:
        def one_or_none(self):
            return _FakeRow()

    class _FakeSession:
        async def execute(self, stmt):
            captured_sql.append(str(stmt))
            return _FakeResult()

    orig_build = build_file_context_response

    def _spy_build(*args, **kwargs):
        worker_thread_ids.append(threading.get_ident())
        return orig_build(*args, **kwargs)

    import service.file_context_service as fcs

    monkeypatch.setattr(fcs, "build_file_context_response", _spy_build)

    req = FileContextQueryRequest(
        file_id="f1",
        query="合同金额",
        include_all_chunks=False,
    )
    data = await query_file_context(req, _FakeSession())

    assert captured_sql, "应执行 SQL 查询"
    sql = captured_sql[0].lower()
    assert "middle_json" not in sql, f"SQL 不应拉取 middle_json 列: {captured_sql[0]}"
    assert "file_content" in sql and "page_mapping" in sql
    assert worker_thread_ids and worker_thread_ids[0] != main_thread_id
    assert data["match_count"] == 2
    assert data["truncated"] is False


@pytest.mark.anyio
async def test_context_query_route_returns_truncated_field(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """路由层应正确透传 truncated 字段。"""
    import importlib

    file_router_module = importlib.import_module("blue_print.file_router")

    async def _fake_db():
        yield object()

    async def _fake_query(request, session):
        return {
            "file_id": request.file_id,
            "query": request.query,
            "query_type": request.query_type,
            "matched": True,
            "match_count": 1,
            "truncated": True,
            "matches": [
                {
                    "match_index": 1,
                    "keyword": request.query,
                    "position": 0,
                    "match_start_pos": 0,
                    "match_end_pos": 1,
                    "context_start_pos": 0,
                    "context_end_pos": 1,
                    "context": "1",
                    "page_num": "1",
                    "bboxes": [],
                }
            ],
            "chunks": [],
        }

    app.dependency_overrides[get_db] = _fake_db
    monkeypatch.setattr(file_router_module, "query_file_context", _fake_query)
    try:
        resp = await client.post(
            "/file/context_query",
            json={"file_id": "f1", "query": "1", "max_matches": 1},
        )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200
    assert resp.json()["data"]["truncated"] is True
