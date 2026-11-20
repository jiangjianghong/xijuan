"""chunk_service 纯函数测试。"""

from __future__ import annotations

from service.chunk_service import split_text, split_text_with_positions
from utils.tokenizer import count_tokens


def test_split_text_force_split_tail_progress():
    """强制字符分割在尾段应正确结束，不应死循环。"""
    text = "a" * 520

    chunks = split_text(
        text=text,
        chunk_size=512,
        chunk_overlap=50,
        separators=["\n\n"],  # 不命中分隔符，走强制字符分割分支
    )

    assert len(chunks) == 2
    assert len(chunks[0]) == 512
    assert len(chunks[1]) == 58


def test_split_text_with_positions_overlap_ge_chunk_size_is_safe():
    """当 overlap >= chunk_size 时应自动收敛，且位置单调前进。"""
    text = "abcdefghij"

    chunks = split_text_with_positions(
        text=text,
        chunk_size=4,
        chunk_overlap=4,
        separators=["\n\n"],  # 不命中分隔符，走强制字符分割分支
        base_offset=0,
    )

    assert chunks
    assert chunks[-1][2] == len(text)
    assert len(chunks) <= len(text)

    starts = [start for _, start, _ in chunks]
    assert starts == sorted(starts)
    assert len(set(starts)) == len(starts)


def test_split_text_token_unit_uses_selected_encoding_and_bounds_chunks():
    text = "这是需要按 token 长度切分的中文内容。" * 100
    chunks = split_text(
        text,
        chunk_size=48,
        chunk_overlap=8,
        separators=["。"],
        length_unit="tokens",
        encoding_name="o200k_base",
    )

    assert len(chunks) > 1
    assert max(count_tokens(chunk, "o200k_base") for chunk in chunks) <= 57


def test_split_text_token_positions_remain_character_offsets():
    text = "A段内容用于检验字符偏移。" * 30
    chunks = split_text_with_positions(
        text,
        chunk_size=24,
        chunk_overlap=3,
        separators=["。"],
        base_offset=120,
        length_unit="tokens",
        encoding_name="o200k_base",
    )

    assert chunks
    assert all(120 <= start <= end <= 120 + len(text) for _, start, end in chunks)
    assert [start for _, start, _ in chunks] == sorted(start for _, start, _ in chunks)


async def test_table_embedding_split_threshold_is_always_measured_in_tokens():
    from service.chunk_service import chunk_content
    from utils.config import AppConfig, get_config, replace_config

    previous = get_config()
    replace_config(AppConfig())
    table = f"<table><tr><td>{chr(0x13000) * 2500}</td></tr></table>"
    try:
        assert count_tokens(table, "o200k_base") > 8192
        chunks = await chunk_content(
            "file-token-table",
            table,
            [{"table_content": table, "table_name": "大表"}],
            session=None,
        )
    finally:
        replace_config(previous)

    assert len(chunks) > 1
