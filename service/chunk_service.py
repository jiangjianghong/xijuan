"""分块服务：将文档内容按规则分块。"""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from itertools import accumulate
from typing import Dict, List, Optional, Tuple

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from model.tables import FileChunk
from service.stage_status import assert_run_active
from service.table_name_utils import _find_tables
from utils.config import get_config
from utils.file_utils import generate_chunk_id
from utils.page_mapping import lookup_page_num
from utils.tokenizer import (
    active_encoding_name,
    count_tokens,
    encoding_name_for,
    get_encoding,
    truncate_text_to_tokens,
)

# 表格块 embedding token 与 MySQL FileChunk.chunk_content (Text 64KB) 安全上限
MAX_TABLE_EMBEDDING_TOKENS = 8192
MAX_TABLE_CHUNK_BYTES = 60000


def _normalize_chunk_overlap(chunk_size: int, chunk_overlap: int) -> int:
    """归一化 overlap，避免 start 指针不前进导致死循环。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")

    if chunk_overlap <= 0:
        return 0

    # overlap 不能大于等于 chunk_size，否则窗口可能不前进
    return min(chunk_overlap, chunk_size - 1)


def _text_size(text: str, length_unit: str, encoding_name: str | None) -> int:
    return count_tokens(text, encoding_name) if length_unit == "tokens" else len(text)


def _prefix_char_count(text: str, max_size: int, length_unit: str, encoding_name: str | None) -> int:
    if length_unit != "tokens":
        return min(len(text), max_size)
    prefix_length = len(truncate_text_to_tokens(text, max_size, encoding_name=encoding_name))
    return max(1, prefix_length) if text else 0


def _suffix_text(text: str, max_size: int, length_unit: str, encoding_name: str | None) -> str:
    if length_unit == "tokens":
        return truncate_text_to_tokens(text, max_size, side="end", encoding_name=encoding_name)
    return text[-max_size:] if max_size else ""


def _floor_utf8_boundary(raw_bytes: bytes, offset: int) -> int:
    """将字节偏移向下对齐到完整 UTF-8 字符边界。"""
    total = len(raw_bytes)
    if offset <= 0:
        return 0
    if offset >= total:
        return total
    while offset > 0 and (raw_bytes[offset] & 0xC0) == 0x80:
        offset -= 1
    return offset


def _ceil_utf8_boundary(raw_bytes: bytes, offset: int) -> int:
    """将字节偏移向上对齐到完整 UTF-8 字符边界。"""
    total = len(raw_bytes)
    if offset <= 0:
        return 0
    if offset >= total:
        return total
    while offset < total and (raw_bytes[offset] & 0xC0) == 0x80:
        offset += 1
    return offset


def _force_split_by_tokens_with_positions(
    text: str,
    chunk_size: int,
    safe_overlap: int,
    base_offset: int,
    encoding_name: str | None,
) -> List[Tuple[str, int, int]]:
    """单次 encode_ordinary 完成 token 级无分隔长文本切分（O(N)）。"""
    encoding = get_encoding(encoding_name or active_encoding_name())
    token_ids = encoding.encode_ordinary(text)
    n_tokens = len(token_ids)
    if n_tokens <= chunk_size:
        return [(text, base_offset, base_offset + len(text))]

    token_bytes = encoding.decode_tokens_bytes(token_ids)
    # C 级前缀字节偏移表：byte_ends[i] 为前 i 个 token 的累计字节数
    byte_ends = list(accumulate(map(len, token_bytes), initial=0))

    if text.isascii():
        # 纯 ASCII 下字节偏移恒等于字符偏移，省去 UTF-8 编码与边界解码开销
        chunks_with_pos: List[Tuple[str, int, int]] = []
        step = max(1, chunk_size - safe_overlap)
        tok_start = 0
        while tok_start < n_tokens:
            tok_end = min(n_tokens, tok_start + chunk_size)
            char_start = byte_ends[tok_start]
            char_end = byte_ends[tok_end]
            chunks_with_pos.append((
                text[char_start:char_end],
                base_offset + char_start,
                base_offset + char_end,
            ))
            if tok_end >= n_tokens:
                break
            tok_start += step
        return chunks_with_pos

    raw_bytes = text.encode("utf-8")
    total_bytes = len(raw_bytes)

    ptr_byte = 0
    ptr_char = 0

    def _byte_to_char(target_byte: int) -> int:
        if target_byte == ptr_byte:
            return ptr_char
        if target_byte > ptr_byte:
            return ptr_char + len(raw_bytes[ptr_byte:target_byte].decode("utf-8"))
        return ptr_char - len(raw_bytes[target_byte:ptr_byte].decode("utf-8"))

    chunks_with_pos: List[Tuple[str, int, int]] = []
    step = max(1, chunk_size - safe_overlap)
    tok_start = 0
    start_byte = 0
    char_start = 0

    while start_byte < total_bytes and tok_start < n_tokens:
        tok_end = min(n_tokens, tok_start + chunk_size)
        if tok_end >= n_tokens:
            end_byte = total_bytes
        else:
            end_byte = _floor_utf8_boundary(raw_bytes, byte_ends[tok_end])
            if end_byte <= start_byte:
                end_byte = _ceil_utf8_boundary(raw_bytes, byte_ends[tok_end])
            if end_byte <= start_byte:
                end_byte = _ceil_utf8_boundary(raw_bytes, start_byte + 1)

        char_end = _byte_to_char(end_byte)
        ptr_byte, ptr_char = end_byte, char_end
        chunks_with_pos.append((
            text[char_start:char_end],
            base_offset + char_start,
            base_offset + char_end,
        ))

        if end_byte >= total_bytes or tok_end >= n_tokens:
            break

        if safe_overlap > 0:
            cand_tok_start = tok_start + step
            cand_byte = (
                _floor_utf8_boundary(raw_bytes, byte_ends[cand_tok_start])
                if cand_tok_start < n_tokens
                else end_byte
            )
            if cand_byte <= start_byte or cand_byte > end_byte:
                cand_byte = end_byte
                cand_tok_start = tok_end
            if cand_tok_start < n_tokens and byte_ends[cand_tok_start] < cand_byte:
                cand_tok_start = bisect_left(byte_ends, cand_byte, cand_tok_start, n_tokens)
        else:
            cand_byte = end_byte
            cand_tok_start = tok_end
            if cand_tok_start < n_tokens and byte_ends[cand_tok_start] < cand_byte:
                cand_tok_start = bisect_left(byte_ends, cand_byte, cand_tok_start, n_tokens)

        next_char_start = _byte_to_char(cand_byte)
        if next_char_start <= char_start:
            cand_byte = end_byte
            next_char_start = char_end
            cand_tok_start = tok_end

        start_byte = cand_byte
        char_start = next_char_start
        tok_start = cand_tok_start

    return chunks_with_pos


def _split_text_by_max_bytes(
    text: str,
    base_offset: int,
    max_bytes: int,
) -> List[Tuple[str, int, int]]:
    """按 UTF-8 字节上限安全切分文本，保留精确字符偏移。"""
    if max_bytes <= 0 or not text:
        return []
    raw_bytes = text.encode("utf-8")
    total_bytes = len(raw_bytes)
    if total_bytes <= max_bytes:
        return [(text, base_offset, base_offset + len(text))]

    result: List[Tuple[str, int, int]] = []
    start_byte = 0
    char_start = 0
    while start_byte < total_bytes:
        target = min(total_bytes, start_byte + max_bytes)
        end_byte = _floor_utf8_boundary(raw_bytes, target) if target < total_bytes else total_bytes
        if end_byte <= start_byte:
            end_byte = _ceil_utf8_boundary(raw_bytes, start_byte + 1)
        piece = raw_bytes[start_byte:end_byte].decode("utf-8")
        char_end = char_start + len(piece)
        result.append((piece, base_offset + char_start, base_offset + char_end))
        start_byte = end_byte
        char_start = char_end
    return result


def split_text(
    text: str,
    chunk_size: int,
    chunk_overlap: int,
    separators: List[str],
    *,
    length_unit: str = "characters",
    encoding_name: str | None = None,
) -> List[str]:
    """按分隔符优先级递归分块；可按字符或所选编码的 token 计量。

    Args:
        text: 待分块文本。
        chunk_size: 目标分块大小。
        chunk_overlap: 分块重叠大小。
        separators: 分隔符优先级列表。

    Returns:
        分块后的文本列表。
    """
    safe_overlap = _normalize_chunk_overlap(chunk_size, chunk_overlap)

    if not text:
        return []

    has_separator = any(sep in text for sep in separators)
    if length_unit == "tokens" and not has_separator:
        # 避免先 count_tokens 再进入强切分支导致整段重复 encode_ordinary 两次
        return [
            chunk_text
            for chunk_text, _, _ in _force_split_by_tokens_with_positions(
                text, chunk_size, safe_overlap, 0, encoding_name
            )
        ]

    if _text_size(text, length_unit, encoding_name) <= chunk_size:
        return [text]

    # 尝试按当前分隔符分割
    for i, sep in enumerate(separators):
        if sep in text:
            splits = text.split(sep)
            chunks = []
            current_chunk = ""

            for split in splits:
                candidate = current_chunk + (sep if current_chunk else "") + split
                if _text_size(candidate, length_unit, encoding_name) <= chunk_size:
                    current_chunk = candidate
                else:
                    if current_chunk:
                        chunks.append(current_chunk)
                    # 如果单个 split 超过 chunk_size，递归处理
                    if _text_size(split, length_unit, encoding_name) > chunk_size:
                        sub_chunks = split_text(
                            split, chunk_size, chunk_overlap,
                            separators[i + 1:] if i + 1 < len(separators) else [],
                            length_unit=length_unit, encoding_name=encoding_name,
                        )
                        chunks.extend(sub_chunks)
                        current_chunk = ""
                    else:
                        current_chunk = split

            if current_chunk:
                chunks.append(current_chunk)

            # 添加重叠
            if safe_overlap > 0 and len(chunks) > 1:
                overlapped_chunks = []
                for j, chunk in enumerate(chunks):
                    if j > 0:
                        prev_chunk = chunks[j - 1]
                        overlap_text = _suffix_text(prev_chunk, safe_overlap, length_unit, encoding_name)
                        chunk = overlap_text + sep + chunk
                    overlapped_chunks.append(chunk)
                return overlapped_chunks

            return chunks

    # 没有分隔符可用时，按当前长度单位寻找安全的字符边界。
    if length_unit == "tokens":
        return [
            chunk_text
            for chunk_text, _, _ in _force_split_by_tokens_with_positions(
                text, chunk_size, safe_overlap, 0, encoding_name
            )
        ]

    chunks = []
    start = 0
    while start < len(text):
        end = start + min(len(text) - start, chunk_size)
        chunks.append(text[start:end])

        # 到达尾部后立即结束，避免 end 固定在 len(text) 时死循环
        if end >= len(text):
            break

        if safe_overlap > 0:
            next_start = end - safe_overlap
            # 理论兜底：确保游标单调前进
            start = next_start if next_start > start else end
        else:
            start = end

    return chunks


def split_text_with_positions(
    text: str,
    chunk_size: int,
    chunk_overlap: int,
    separators: List[str],
    base_offset: int = 0,
    *,
    length_unit: str = "characters",
    encoding_name: str | None = None,
) -> List[Tuple[str, int, int]]:
    """递归分割文本并返回字符偏移；分块大小可按字符或 token 计量。

    Args:
        text: 待分块文本。
        chunk_size: 目标分块大小。
        chunk_overlap: 分块重叠大小。
        separators: 分隔符优先级列表。
        base_offset: 当前文本在原文中的起始偏移量。

    Returns:
        列表，每项为 (chunk_text, start_pos, end_pos)。
        位置是相对于原始完整文档的绝对位置。
    """
    safe_overlap = _normalize_chunk_overlap(chunk_size, chunk_overlap)

    if not text:
        return []

    has_separator = any(sep in text for sep in separators)
    if length_unit == "tokens" and not has_separator:
        # 避免先 count_tokens 再进入强切分支导致整段重复 encode_ordinary 两次
        return _force_split_by_tokens_with_positions(
            text, chunk_size, safe_overlap, base_offset, encoding_name
        )

    if _text_size(text, length_unit, encoding_name) <= chunk_size:
        return [(text, base_offset, base_offset + len(text))]

    # 尝试按当前分隔符分割
    for i, sep in enumerate(separators):
        if sep in text:
            # 追踪每个片段的位置
            chunks_with_pos: List[Tuple[str, int, int]] = []
            current_chunk = ""
            current_start = 0  # 当前 chunk 在 text 中的起始位置
            pos = 0  # 当前扫描位置

            parts = text.split(sep)
            for j, part in enumerate(parts):
                # 计算这个 part 在 text 中的位置
                part_start = pos
                part_end = pos + len(part)

                candidate = current_chunk + (sep if current_chunk else "") + part
                if _text_size(candidate, length_unit, encoding_name) <= chunk_size:
                    if not current_chunk:
                        current_start = part_start
                    current_chunk = candidate
                else:
                    if current_chunk:
                        # 保存当前 chunk 的结束位置（不含分隔符）
                        chunk_end = pos - len(sep) if j > 0 else part_start
                        chunks_with_pos.append((
                            current_chunk,
                            base_offset + current_start,
                            base_offset + chunk_end
                        ))

                    # 处理超长的 part
                    if _text_size(part, length_unit, encoding_name) > chunk_size:
                        sub_chunks = split_text_with_positions(
                            part, chunk_size, chunk_overlap,
                            separators[i + 1:] if i + 1 < len(separators) else [],
                            base_offset + part_start,
                            length_unit=length_unit, encoding_name=encoding_name,
                        )
                        chunks_with_pos.extend(sub_chunks)
                        current_chunk = ""
                        current_start = part_end
                    else:
                        current_chunk = part
                        current_start = part_start

                pos = part_end + len(sep)  # 跳过分隔符

            if current_chunk:
                chunks_with_pos.append((
                    current_chunk,
                    base_offset + current_start,
                    base_offset + len(text)
                ))

            # 处理 overlap
            if safe_overlap > 0 and len(chunks_with_pos) > 1:
                overlapped: List[Tuple[str, int, int]] = []
                for j, (chunk_text, start, end) in enumerate(chunks_with_pos):
                    if j > 0:
                        prev_chunk, prev_start, prev_end = chunks_with_pos[j - 1]
                        # 仅当相邻两块之间确为当前 sep 时叠加 overlap，避免超长子段递归切分后重复插 sep
                        if prev_end + len(sep) == start:
                            overlap_text = _suffix_text(prev_chunk, safe_overlap, length_unit, encoding_name)
                            new_chunk = overlap_text + sep + chunk_text
                            new_start = prev_end - len(overlap_text)
                            overlapped.append((new_chunk, new_start, end))
                        else:
                            overlapped.append((chunk_text, start, end))
                    else:
                        overlapped.append((chunk_text, start, end))
                return overlapped

            return chunks_with_pos

    # 强制切分仍以字符索引定位，token 单位下整段只编码一次以保持 O(N)。
    if length_unit == "tokens":
        return _force_split_by_tokens_with_positions(
            text, chunk_size, safe_overlap, base_offset, encoding_name
        )

    chunks_with_pos: List[Tuple[str, int, int]] = []
    start = 0
    while start < len(text):
        end = start + min(len(text) - start, chunk_size)
        chunk_text = text[start:end]
        chunks_with_pos.append((
            chunk_text,
            base_offset + start,
            base_offset + end
        ))

        # 到达尾部后立即结束，避免 end 固定在 len(text) 时死循环
        if end >= len(text):
            break

        if safe_overlap > 0:
            next_start = end - safe_overlap
            # 理论兜底：确保游标单调前进
            start = next_start if next_start > start else end
        else:
            start = end

    return chunks_with_pos


def _find_table_positions(content: str) -> List[Tuple[int, int, str]]:
    """找出所有表格的位置（线性扫描，消除未闭合标签退化）。

    Returns:
        列表，每项为 (start, end, table_content)。
    """
    return [(start, end, content[start:end]) for start, end in _find_tables(content)]


def _split_oversized_table(
    table_content: str,
    start: int,
    table_name: str,
    chunk_size: int,
    chunk_overlap: int,
    length_unit: str,
    encoding_name: str | None,
) -> List[Tuple[str, int, int, bool]]:
    """对超长表格先切纯 HTML（保原文坐标精确），再按字节/token 兜底并前置表名。"""
    prefix = f"{table_name}\n" if table_name else ""
    prefix_bytes = len(prefix.encode("utf-8"))
    prefix_tokens = count_tokens(prefix, encoding_name) if prefix else 0
    max_body_bytes = max(1, MAX_TABLE_CHUNK_BYTES - prefix_bytes)
    max_body_tokens = max(1, MAX_TABLE_EMBEDDING_TOKENS - prefix_tokens)

    # 先对纯 table_content 切分，确保 start_pos/end_pos 严格对应原文切片
    raw_sub_chunks = split_text_with_positions(
        table_content,
        chunk_size,
        chunk_overlap,
        ["</tr>", "</td>", "\n"],
        base_offset=start,
        length_unit=length_unit,
        encoding_name=encoding_name,
    )

    result: List[Tuple[str, int, int, bool]] = []
    for sub_text, sub_start, _sub_end in raw_sub_chunks:
        byte_pieces = (
            _split_text_by_max_bytes(sub_text, sub_start, max_body_bytes)
            if len(sub_text.encode("utf-8")) > max_body_bytes
            else [(sub_text, sub_start, _sub_end)]
        )
        for piece, p_start, p_end in byte_pieces:
            if count_tokens(piece, encoding_name) > max_body_tokens:
                tok_pieces = _force_split_by_tokens_with_positions(
                    piece, max_body_tokens, 0, p_start, encoding_name
                )
            else:
                tok_pieces = [(piece, p_start, p_end)]
            for final_piece, f_start, f_end in tok_pieces:
                result.append((f"{prefix}{final_piece}", f_start, f_end, True))
    return result


def _chunk_content_sync(
    file_id: str,
    content: str,
    tables: List[Dict],
    page_mapping: Optional[List],
    chunk_size: int,
    chunk_overlap: int,
    separators: List[str],
    length_unit: str,
    encoding_name: str | None,
) -> List[Dict]:
    """同步分块核心逻辑，供 asyncio.to_thread 在工作线程执行。"""
    # 优先以 (start_pos, end_pos) 作为键，避免同内容不同标题的表格互相覆盖；
    # 仅对缺失坐标的历史/单测入参保留按 table_content 的兜底映射。
    table_name_map: Dict[Tuple[int, int], str] = {}
    table_name_fallback: Dict[str, str] = {}
    for t in tables:
        name = t.get("table_name", "")
        if t.get("start_pos") is not None and t.get("end_pos") is not None:
            table_name_map[(t["start_pos"], t["end_pos"])] = name
        elif "table_content" in t:
            table_name_fallback.setdefault(t["table_content"], name)

    # 找出所有表格位置
    table_positions = _find_table_positions(content)

    # 存储 (chunk_text, start_pos, end_pos, is_table)
    all_chunks: List[Tuple[str, int, int, bool]] = []
    last_end = 0

    for start, end, table_content in table_positions:
        # 处理表格前的文本
        if start > last_end:
            text_before_raw = content[last_end:start]
            text_before = text_before_raw.strip()
            if text_before:
                # 计算 strip 后的实际起始位置
                strip_left = len(text_before_raw) - len(text_before_raw.lstrip())
                actual_start = last_end + strip_left
                text_chunks = split_text_with_positions(
                    text_before, chunk_size, chunk_overlap, separators,
                    base_offset=actual_start, length_unit=length_unit,
                    encoding_name=encoding_name,
                )
                all_chunks.extend((c, s, e, False) for c, s, e in text_chunks)

        # 处理表格（作为独立块，前面加上 table_name）
        if (start, end) in table_name_map:
            table_name = table_name_map[(start, end)]
        else:
            table_name = table_name_fallback.get(table_content, "")
        table_chunk = f"{table_name}\n{table_content}" if table_name else table_content

        # 同时校验 token 与 UTF-8 字节上限（保护 embedding 输入与 FileChunk.chunk_content 64KB Text 列）
        needs_split = (
            len(table_chunk.encode("utf-8")) > MAX_TABLE_CHUNK_BYTES
            or count_tokens(table_chunk, encoding_name) > MAX_TABLE_EMBEDDING_TOKENS
        )
        if needs_split:
            all_chunks.extend(
                _split_oversized_table(
                    table_content=table_content,
                    start=start,
                    table_name=table_name,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                    length_unit=length_unit,
                    encoding_name=encoding_name,
                )
            )
        else:
            all_chunks.append((table_chunk, start, end, True))

        last_end = end

    # 处理最后一个表格后的文本（无表格时 last_end=0，自然只切分全文一次）
    if last_end < len(content):
        text_after_raw = content[last_end:]
        text_after = text_after_raw.strip()
        if text_after:
            strip_left = len(text_after_raw) - len(text_after_raw.lstrip())
            actual_start = last_end + strip_left
            text_chunks = split_text_with_positions(
                text_after, chunk_size, chunk_overlap, separators,
                base_offset=actual_start, length_unit=length_unit,
                encoding_name=encoding_name,
            )
            all_chunks.extend((c, s, e, False) for c, s, e in text_chunks)

    # 构建返回结构
    total_chunks = len(all_chunks)
    result = []
    for chunk_index, (chunk_text, start_pos, end_pos, is_table) in enumerate(all_chunks):
        chunk_id = generate_chunk_id(file_id, chunk_index)
        result.append({
            "file_id": file_id,
            "chunk_id": chunk_id,
            "chunk_index": chunk_index,
            "total_chunks": total_chunks,
            "chunk_content": chunk_text,
            "start_pos": start_pos,
            "end_pos": end_pos,
            "page_num": lookup_page_num(page_mapping or [], start_pos, end_pos),
            "is_table": is_table,
        })

    return result


async def chunk_content(
    file_id: str,
    content: str,
    tables: List[Dict],
    session: AsyncSession,
    page_mapping: Optional[List] = None,
) -> List[Dict]:
    """将文档内容分块（CPU 密集计算卸载到工作线程，避免阻塞事件循环）。

    分块策略：
    1. 识别所有 <table>...</table> 位置
    2. 非表格文本按 chunk_size/overlap 分块
    3. 表格作为独立块，保留完整标签；超长表格先切纯 HTML 再前置 table_name
    4. 表格块前拼接 table_name 作为上下文，并标记 is_table=True

    Args:
        file_id: 文件 ID。
        content: 文档 Markdown 全文。
        tables: 表格信息列表（含 table_name、start_pos、end_pos）。
        session: 数据库会话。
        page_mapping: 页码映射列表（可选）。

    Returns:
        分块列表，每项包含 file_id, chunk_id, chunk_index, total_chunks,
        chunk_content, start_pos, end_pos, page_num, is_table。
    """
    logger.info("开始分块: {}", file_id)

    app_cfg = get_config()
    cfg = app_cfg.chunking
    encoding_name = encoding_name_for(app_cfg)

    result = await asyncio.to_thread(
        _chunk_content_sync,
        file_id,
        content,
        tables,
        page_mapping,
        cfg.chunk_size,
        cfg.chunk_overlap,
        cfg.separators,
        cfg.length_unit,
        encoding_name,
    )

    logger.info("分块完成: {}, 共 {} 个分块", file_id, len(result))
    return result


async def save_chunks(
    chunks: List[Dict],
    session: AsyncSession,
    *,
    run_version: int | None = None,
) -> None:
    """将分块信息批量存入 file_chunk 表（带可选执行版本栅栏，防删除后回写孤儿）。

    Args:
        chunks: 分块列表。
        session: 数据库会话。
        run_version: 可选执行版本栅栏。
    """
    if not chunks:
        return

    if run_version is not None:
        for fid in sorted({str(c["file_id"]) for c in chunks}):
            await assert_run_active(session, fid, run_version, for_update=True)

    for chunk_data in chunks:
        file_chunk = FileChunk(
            file_id=chunk_data["file_id"],
            chunk_id=chunk_data["chunk_id"],
            chunk_index=chunk_data["chunk_index"],
            total_chunks=chunk_data["total_chunks"],
            chunk_content=chunk_data["chunk_content"],
            start_pos=chunk_data.get("start_pos", 0),
            end_pos=chunk_data.get("end_pos", 0),
            page_num=chunk_data.get("page_num", ""),
        )
        session.add(file_chunk)

    await session.commit()
    logger.info("分块已保存: {} 个", len(chunks))
