"""子块切分：向量检索的匹配单元。

父块（512 字，存 file_chunk 表）是喂给 LLM 的返回单元；子块（128 字，只进
Milvus）是向量匹配单元。两者解耦的原因：512 字块压成一个向量时，目标（如
「项目名称：XX污水处理厂」）只占十几个字，信号被另外 500 字稀释，余弦上不去；
但单纯把块切小又会丢上下文，LLM 分不清哪个「名称」才是要的。

子块不落 MySQL：它纯粹是「向量化实现细节」，只活在 embedding → Milvus 这一段，
命中后靠 parent_chunk_id 映射回父块取文本。
"""

from __future__ import annotations

import asyncio
from typing import Dict, List

from service.chunk_service import split_text_with_positions
from utils.tokenizer import count_tokens

# 子块目标长度。取父块 512 的 1/4：足够让单个语义单元独占一个向量，
# 又不至于短到只剩孤立词组。
SUBCHUNK_SIZE = 128

# 子块切分边界。父块已按 chunking.separators 粗切过一轮，这里只在句内再细分，
# 故用更细的句读边界。不加 overlap——子块只负责匹配，上下文由父块提供。
SUBCHUNK_SEPARATORS = ["\n", "。", "；", "！", "？", "，", " "]


# Milvus chunk_content 列上限为 VARCHAR(65535) 字节，子块写入前必须按 UTF-8 字节安全截断。
MAX_CHUNK_CONTENT_BYTES = 65535


def truncate_utf8_bytes(text: str, max_bytes: int = MAX_CHUNK_CONTENT_BYTES) -> str:
    """按 UTF-8 字节上限安全截断字符串，绝不截断多字节 UTF-8 字符中间。"""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _is_table_chunk(chunk_content: str) -> bool:
    """表格块判定：含 <table> 标签。

    表格整体是一个语义单元，切碎后行与表头分离，匹配和阅读都会失真，
    故保持 chunk_service 里「整表作为独立块」的既有语义不变。
    """
    return "<table>" in chunk_content.lower()


def split_into_subchunks(
    parent_chunks: List[Dict],
    *,
    length_unit: str = "characters",
    encoding_name: str | None = None,
) -> List[Dict]:
    """把父块切成子块，供向量化使用。

    Args:
        parent_chunks: chunk_service.chunk_content() 产出的父块列表。

    Returns:
        子块列表。每项含 chunk_id（子块 id，形如 {父块id}_s{序号}）、
        parent_chunk_id、file_id、chunk_content（子块文本），以及从父块
        **继承**的 chunk_index / total_chunks / start_pos / end_pos / page_num
        —— 溯源与 bbox 一律按父块口径，下游 _build_text_source_refs 因此无需改动。
        空白父块不产出子块。
    """
    subs: List[Dict] = []

    for parent in parent_chunks:
        text = parent.get("chunk_content") or ""
        if not text.strip():
            continue

        parent_id = parent["chunk_id"]

        # 优先使用 chunk_service 显式标注的 is_table，防止大表拆出的续片（不含 <table>）被误碎切
        if "is_table" in parent and parent["is_table"] is not None:
            is_table = bool(parent["is_table"])
        else:
            is_table = _is_table_chunk(text)
        text_size = count_tokens(text, encoding_name) if length_unit == "tokens" else len(text)
        if is_table or text_size <= SUBCHUNK_SIZE:
            pieces = [text]
        else:
            pieces = [
                piece
                for piece, _start, _end in split_text_with_positions(
                    text, SUBCHUNK_SIZE, 0, SUBCHUNK_SEPARATORS,
                    length_unit=length_unit, encoding_name=encoding_name,
                )
                if piece.strip()
            ]

        for index, piece in enumerate(pieces):
            safe_piece = truncate_utf8_bytes(piece)
            subs.append({
                "chunk_id": f"{parent_id}_s{index}",
                "parent_chunk_id": parent_id,
                # file_id 用 get：缺失时 embed_chunks 的 task_id 为 None，
                # 退化成只受 global_embedding 约束（chunk_id 则是父块映射的
                # 结构性依赖，缺了必须炸，不能静默产出无法映射的向量）
                "file_id": parent.get("file_id"),
                "chunk_index": parent.get("chunk_index", 0),
                "total_chunks": parent.get("total_chunks", 0),
                "chunk_content": safe_piece,
                "start_pos": parent.get("start_pos", 0),
                "end_pos": parent.get("end_pos", 0),
                "page_num": parent.get("page_num", ""),
            })

    return subs


async def split_into_subchunks_async(
    parent_chunks: List[Dict],
    *,
    length_unit: str = "characters",
    encoding_name: str | None = None,
) -> List[Dict]:
    """split_into_subchunks 的异步封装：将 CPU 密集切分移入工作线程。"""
    return await asyncio.to_thread(
        split_into_subchunks,
        parent_chunks,
        length_unit=length_unit,
        encoding_name=encoding_name,
    )
