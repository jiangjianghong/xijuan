"""Bug 42 回归测试：表格校验窗口截取、线性扫描、取消收尾、无表去重、token O(N) 切分与大表 4 缺陷。"""

from __future__ import annotations

import asyncio
import threading
import time
import tracemalloc

import pytest

import service.chunk_service as chunk_service
import service.table_service as table_service
from service.subchunk_service import split_into_subchunks, split_into_subchunks_async
from service.table_name_utils import (
    _build_llm_context_text,
    _extract_last_line,
    _find_tables,
    _resolve_continuation_names,
)
from utils.concurrency import _task_limiters
from utils.config import AppConfig, get_config, replace_config
from utils.tokenizer import get_encoding


def test_find_tables_linear_with_unclosed_tags_and_case_insensitive():
    """大量未闭合 <table> 必须线性终止，不发生二次回溯退化，且忽略大小写。"""
    valid = "<TABLE><tr><td>A</td></tr></Table>"
    unclosed = "<table>" * 5000 + "没有闭合标签的正文" * 100
    content = f"前言\n{valid}\n中间\n{unclosed}"

    start = time.perf_counter()
    spans = _find_tables(content)
    elapsed_ms = (time.perf_counter() - start) * 1000

    assert len(spans) == 1
    assert content[spans[0][0]:spans[0][1]] == valid
    assert elapsed_ms < 50
    assert chunk_service._find_table_positions(content) == [
        (spans[0][0], spans[0][1], valid)
    ]


def test_table_name_utils_window_helpers_and_tuple_spans():
    """反向行扫描与 _resolve_continuation_names 兼容 (start, end) 坐标元组。"""
    preceding = (
        "第1章 总论\n"
        "<table><tr><td>旧表</td></tr></table>\n"
        "表 1-2 新表标题\n"
        "单位：万元\n"
    )
    assert _extract_last_line(preceding) == "表 1-2 新表标题"
    assert _build_llm_context_text(preceding, max_lines=3) == "表 1-2 新表标题\n单位：万元"

    content = (
        "<table><tr><td>1</td></tr></table>\n"
        "<table><tr><td>2</td></tr></table>\n"
        "表 2 独立表\n"
        "<table><tr><td>3</td></tr></table>"
    )
    spans = _find_tables(content)
    names = _resolve_continuation_names(["表 1 主表", "", "表 2 独立表"], content, spans, ["1", "2", "3"])
    assert names == ["表 1 主表", "表 1 主表", "表 2 独立表"]


async def test_parse_tables_e07_bounded_memory_while_queued(monkeypatch):
    """E07 回归：20 万字符、160 张表并发排队期间，tracemalloc 在用增量应 < 1 MiB。"""
    previous = get_config()
    replace_config(AppConfig(concurrency={"global_table_validation": 1, "task_table_validation": 1}))

    parts = []
    for i in range(160):
        parts.append("背景说明" * 300)  # ~1200 字符
        parts.append(f"\n表 {i + 1} 汇总表\n<table><tr><td>{i}</td></tr></table>\n")
    content = "".join(parts)
    assert len(content) >= 190_000

    first_entered = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def slow_chat(prompt, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_entered.set()
            await release.wait()
        return '{"table_name":"汇总表"}'

    monkeypatch.setattr(table_service, "chat_completion", slow_chat)
    try:
        tracemalloc.start()
        try:
            task = asyncio.create_task(table_service.parse_tables(content, "e07-mem-test"))
            await asyncio.wait_for(first_entered.wait(), timeout=5)
            # 让其余 159 个任务全部启动并进入信号量等待态
            await asyncio.sleep(0.05)
            current_bytes, _peak_bytes = tracemalloc.get_traced_memory()
            release.set()
            tables = await asyncio.wait_for(task, timeout=10)
        finally:
            tracemalloc.stop()
    finally:
        replace_config(previous)

    assert len(tables) == 160
    assert current_bytes < 1 * 1024 * 1024, f"排队期间在用内存增量过高: {current_bytes / 1024 / 1024:.2f} MiB"


async def test_parse_tables_cancellation_drains_children_before_unregister(monkeypatch):
    """取消 parse_tables 时必须等待全部子任务真正收尾后再注销局部 limiter。"""
    previous = get_config()
    replace_config(AppConfig(concurrency={"global_table_validation": 2, "task_table_validation": 2}))

    content = (
        "表 1\n<table><tr><td>A</td></tr></table>\n"
        "表 2\n<table><tr><td>B</td></tr></table>\n"
        "表 3\n<table><tr><td>C</td></tr></table>\n"
    )
    started = asyncio.Event()
    child_exited = asyncio.Event()
    limiter_present_when_child_exited = False

    async def fake_chat(prompt, **kwargs):
        nonlocal limiter_present_when_child_exited
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            # 模拟异步清理收尾期间需要让出事件循环
            await asyncio.sleep(0.03)
            loop_id = id(asyncio.get_running_loop())
            key = (loop_id, "task_table_validation", "cancel-drain-test")
            limiter_present_when_child_exited = key in _task_limiters
            child_exited.set()
            raise

    monkeypatch.setattr(table_service, "chat_completion", fake_chat)
    try:
        task = asyncio.create_task(table_service.parse_tables(content, "cancel-drain-test"))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        # 故意短时间后再取消一次，验证收尾期间不会提前退出 scope
        await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert child_exited.is_set()
        assert limiter_present_when_child_exited is True
        loop_id = id(asyncio.get_running_loop())
        assert (loop_id, "task_table_validation", "cancel-drain-test") not in _task_limiters
    finally:
        replace_config(previous)


async def test_chunk_content_e08_no_table_splits_once(monkeypatch):
    """E08 回归：无表正文仅调用 1 次 split_text_with_positions。"""
    previous = get_config()
    replace_config(AppConfig())

    original_split = chunk_service.split_text_with_positions
    calls = 0

    def counting_split(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_split(*args, **kwargs)

    monkeypatch.setattr(chunk_service, "split_text_with_positions", counting_split)
    try:
        chunks = await chunk_service.chunk_content(
            "e08-no-table",
            "这是一段没有表格的正文内容。" * 80,
            tables=[],
            session=None,
        )
    finally:
        replace_config(previous)

    assert calls == 1
    assert chunks
    assert all(c["is_table"] is False for c in chunks)


async def test_oversized_english_html_table_and_duplicate_content_tables():
    """超大 100KB 英文 HTML 表格 + 同内容不同标题双表的 4 缺陷完整回归。"""
    previous = get_config()
    replace_config(AppConfig(chunking={"chunk_size": 512, "chunk_overlap": 50, "length_unit": "characters"}))

    # 100KB+ 英文 HTML 表格
    row = "<tr><td>Item Alpha Beta Gamma Delta</td><td>1234567890.00 USD</td></tr>"
    big_table = "<table>" + row * 1500 + "</table>"
    assert len(big_table.encode("utf-8")) > 100_000

    # 两张内容完全相同但标题不同的表格
    dup_table = "<table><tr><td>Same</td><td>Value</td></tr></table>"
    content = (
        f"Intro text.\n\n{big_table}\n\n"
        f"Title One\n{dup_table}\n\n"
        f"Title Two\n{dup_table}\n\n"
        "Outro text."
    )

    big_start = content.index(big_table)
    big_end = big_start + len(big_table)
    dup1_start = content.index(dup_table, big_end)
    dup1_end = dup1_start + len(dup_table)
    dup2_start = content.index(dup_table, dup1_end)
    dup2_end = dup2_start + len(dup_table)

    tables_meta = [
        {"table_name": "Big English Table", "table_content": big_table, "start_pos": big_start, "end_pos": big_end},
        {"table_name": "表甲-收入表", "table_content": dup_table, "start_pos": dup1_start, "end_pos": dup1_end},
        {"table_name": "表乙-支出表", "table_content": dup_table, "start_pos": dup2_start, "end_pos": dup2_end},
    ]

    try:
        chunks = await chunk_service.chunk_content("big-table-file", content, tables_meta, session=None)
    finally:
        replace_config(previous)

    # 1. 无超 60000 字节块
    assert all(len(c["chunk_content"].encode("utf-8")) <= 60000 for c in chunks)

    # 2. 同内容两表标题互不覆盖
    dup1_chunks = [c for c in chunks if c["start_pos"] == dup1_start and c["end_pos"] == dup1_end]
    dup2_chunks = [c for c in chunks if c["start_pos"] == dup2_start and c["end_pos"] == dup2_end]
    assert len(dup1_chunks) == 1 and dup1_chunks[0]["chunk_content"].startswith("表甲-收入表\n")
    assert len(dup2_chunks) == 1 and dup2_chunks[0]["chunk_content"].startswith("表乙-支出表\n")
    assert dup1_chunks[0]["is_table"] is True
    assert dup2_chunks[0]["is_table"] is True

    # 3. 大表拆出的所有子块 is_table=True，所有 start_pos/end_pos 精准切片回原文
    big_chunks = [c for c in chunks if c["start_pos"] >= big_start and c["end_pos"] <= big_end]
    assert len(big_chunks) > 1
    assert any("<table>" not in c["chunk_content"].lower() for c in big_chunks[1:])
    for c in big_chunks:
        assert c["is_table"] is True
        prefix = "Big English Table\n"
        assert c["chunk_content"].startswith(prefix)
        body = c["chunk_content"][len(prefix):]
        assert body == content[c["start_pos"]:c["end_pos"]]

    # 4. 续片不含 <table>，但因 is_table=True 不被 subchunk_service 碎切
    subs = split_into_subchunks(big_chunks)
    assert len(subs) == len(big_chunks)
    for parent, sub in zip(big_chunks, subs):
        assert sub["chunk_content"] == parent["chunk_content"]


def test_oversized_single_cell_table_enforces_60000_byte_limit():
    """无标签/无换行的单一 100KB 英文单元格也必须严格不超过 60000 字节且坐标精确。"""
    big_table = "<table><tr><td>" + ("X" * 100_000) + "</td></tr></table>"
    chunks = chunk_service._chunk_content_sync(
        file_id="single-cell",
        content=big_table,
        tables=[{"table_name": "LongCell", "table_content": big_table, "start_pos": 0, "end_pos": len(big_table)}],
        page_mapping=None,
        chunk_size=100_000,
        chunk_overlap=0,
        separators=["\n\n"],
        length_unit="characters",
        encoding_name="o200k_base",
    )
    assert len(chunks) >= 2
    for c in chunks:
        assert c["is_table"] is True
        assert len(c["chunk_content"].encode("utf-8")) <= 60000
        body = c["chunk_content"].removeprefix("LongCell\n")
        assert body == big_table[c["start_pos"]:c["end_pos"]]


def test_token_force_split_200kb_base64_linear_performance():
    """200 KB 无分隔 base64 串在 length_unit='tokens' 下应 O(N) 完成（<50ms，预热后）。"""
    get_encoding("o200k_base")
    text = ("AbCdEfGh0123456789+/" * 10_000)  # 200 KB
    assert len(text) == 200_000

    t0 = time.perf_counter()
    chunks = chunk_service.split_text_with_positions(
        text,
        chunk_size=512,
        chunk_overlap=50,
        separators=["\n\n"],
        base_offset=10,
        length_unit="tokens",
        encoding_name="o200k_base",
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert len(chunks) > 1
    assert elapsed_ms < 50, f"200KB token 强切耗时过长: {elapsed_ms:.2f}ms"
    assert chunks[0][1] == 10
    assert chunks[-1][2] == 10 + len(text)
    for chunk_text, start, end in chunks:
        assert chunk_text == text[start - 10:end - 10]
    starts = [s for _, s, _ in chunks]
    assert starts == sorted(starts)
    assert len(set(starts)) == len(starts)


def test_token_force_split_multibyte_unicode_preserves_exact_slices():
    """无分隔中文/4字节 emoji 混排在 token 强切下不碎切 UTF-8 字符且坐标精确。"""
    text = ("测试文本" + chr(0x13000)) * 400
    chunks = chunk_service.split_text_with_positions(
        text,
        chunk_size=64,
        chunk_overlap=10,
        separators=["\n\n"],
        base_offset=5,
        length_unit="tokens",
        encoding_name="o200k_base",
    )
    assert len(chunks) > 1
    assert chunks[0][1] == 5
    assert chunks[-1][2] == 5 + len(text)
    for chunk_text, start, end in chunks:
        assert chunk_text == text[start - 5:end - 5]
        chunk_text.encode("utf-8")


def test_split_text_with_positions_recursive_overlap_exact():
    """超长子段触发递归切分后，后续块不得插入虚假分隔符，偏移须与原文一致。"""
    text = ("A" * 600) + "\n" + ("B" * 100) + "\n" + ("C" * 100)
    chunks = chunk_service.split_text_with_positions(
        text,
        chunk_size=512,
        chunk_overlap=50,
        separators=["\n"],
        base_offset=0,
    )
    assert len(chunks) >= 2
    for chunk_text, start, end in chunks:
        assert chunk_text == text[start:end]


async def test_chunk_and_subchunk_async_run_in_worker_thread(monkeypatch):
    """chunk_content 与 split_into_subchunks_async 均应卸载到非事件循环线程。"""
    loop_thread_id = threading.get_ident()
    seen_chunk_thread = None
    seen_subchunk_thread = None

    orig_chunk_sync = chunk_service._chunk_content_sync
    orig_subchunk_sync = split_into_subchunks

    def spy_chunk_sync(*args, **kwargs):
        nonlocal seen_chunk_thread
        seen_chunk_thread = threading.get_ident()
        return orig_chunk_sync(*args, **kwargs)

    def spy_subchunk_sync(*args, **kwargs):
        nonlocal seen_subchunk_thread
        seen_subchunk_thread = threading.get_ident()
        return orig_subchunk_sync(*args, **kwargs)

    import service.subchunk_service as subchunk_mod

    monkeypatch.setattr(chunk_service, "_chunk_content_sync", spy_chunk_sync)
    monkeypatch.setattr(subchunk_mod, "split_into_subchunks", spy_subchunk_sync)

    parents = await chunk_service.chunk_content("thr-test", "正文内容。" * 50, [], session=None)
    subs = await split_into_subchunks_async(parents)

    assert parents and subs
    assert seen_chunk_thread is not None and seen_chunk_thread != loop_thread_id
    assert seen_subchunk_thread is not None and seen_subchunk_thread != loop_thread_id
