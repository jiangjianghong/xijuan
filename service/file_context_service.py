"""文件片段上下文查询服务。"""

from __future__ import annotations

import asyncio
import re
from bisect import bisect_left, bisect_right
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from model.schemas import FileContextQueryRequest
from model.tables import FileChunk, FileContent
from utils.page_mapping import MappingLike, PageMappingIndex, lookup_bboxes, lookup_page_num


def _lookup_page_for_half_open_range(
    page_mapping: MappingLike,
    start_pos: int,
    end_pos: int,
) -> str:
    """按 Python 半开区间 [start, end) 查页码，避免命中刚好止于下一页起点。"""
    if end_pos <= start_pos:
        return lookup_page_num(page_mapping, start_pos, end_pos)
    return lookup_page_num(page_mapping, start_pos, end_pos - 1)


def _lookup_bboxes_for_half_open_range(
    page_mapping: MappingLike,
    start_pos: int,
    end_pos: int,
) -> List[Dict[str, Any]]:
    if end_pos <= start_pos:
        return lookup_bboxes(page_mapping, start_pos, end_pos)
    return lookup_bboxes(page_mapping, start_pos, end_pos - 1)


def _find_context_matches_with_truncation(
    content: str,
    query: str,
    context_before: int,
    context_after: int,
    case_sensitive: bool,
    page_mapping: List[Dict[str, Any]],
    max_matches: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """在 MinerU Markdown 全文中查找 query，支持按 max_matches 截断并返回 truncated 标记。"""
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.compile(re.escape(query), flags)
    mapping_index = PageMappingIndex(page_mapping)

    matches: List[Dict[str, Any]] = []
    truncated = False
    for index, match in enumerate(pattern.finditer(content), 1):
        if max_matches is not None and index > max_matches:
            truncated = True
            break
        match_start = match.start()
        match_end = match.end()
        context_start = max(0, match_start - context_before)
        context_end = min(len(content), match_end + context_after)
        bboxes = _lookup_bboxes_for_half_open_range(mapping_index, match_start, match_end)

        matches.append(
            {
                "match_index": index,
                "keyword": query,
                "position": match_start,
                "match_start_pos": match_start,
                "match_end_pos": match_end,
                "context_start_pos": context_start,
                "context_end_pos": context_end,
                "context": content[context_start:context_end],
                "page_num": _lookup_page_for_half_open_range(
                    mapping_index, match_start, match_end
                ),
                "bboxes": bboxes,
            }
        )

    return matches, truncated


def find_context_matches(
    content: str,
    query: str,
    context_before: int,
    context_after: int,
    case_sensitive: bool,
    page_mapping: List[Dict[str, Any]],
    max_matches: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """在 MinerU Markdown 全文中查找 query，并返回命中的上下文。"""
    matches, _ = _find_context_matches_with_truncation(
        content=content,
        query=query,
        context_before=context_before,
        context_after=context_after,
        case_sensitive=case_sensitive,
        page_mapping=page_mapping,
        max_matches=max_matches,
    )
    return matches


def _count_chunk_hits_indexed(
    chunk: Any,
    match_starts: Sequence[int],
    match_ends: Sequence[int],
) -> int:
    """利用非重叠有序匹配区间的起止数组，O(log M) 计算与分块半开区间的相交命中数。"""
    if not match_starts or chunk.end_pos <= chunk.start_pos:
        return 0
    lo = bisect_right(match_ends, chunk.start_pos)
    hi = bisect_left(match_starts, chunk.end_pos)
    return max(0, hi - lo)


def _count_chunk_hits(chunk: Any, matches: List[Dict[str, Any]]) -> int:
    if not matches or chunk.end_pos <= chunk.start_pos:
        return 0
    match_starts = [m["match_start_pos"] for m in matches]
    match_ends = [m["match_end_pos"] for m in matches]
    return _count_chunk_hits_indexed(chunk, match_starts, match_ends)


def build_file_context_response(
    request: FileContextQueryRequest,
    content: str,
    page_mapping: List[Dict[str, Any]],
    chunks: Sequence[Any],
) -> Dict[str, Any]:
    """根据全文、页码映射和分块对象组装上下文查询响应。

    当命中数超过 request.max_matches 时截断 matches 并置 truncated=True；
    分块 hit/hit_count 按返回的 matches 集合统计，保持前后端结果自洽。
    """
    matches, truncated = _find_context_matches_with_truncation(
        content=content,
        query=request.query,
        context_before=request.context_before,
        context_after=request.context_after,
        case_sensitive=request.case_sensitive,
        page_mapping=page_mapping,
        max_matches=request.max_matches,
    )

    chunk_items: List[Dict[str, Any]] = []
    if request.include_all_chunks:
        match_starts = [m["match_start_pos"] for m in matches]
        match_ends = [m["match_end_pos"] for m in matches]
        for chunk in chunks:
            hit_count = _count_chunk_hits_indexed(chunk, match_starts, match_ends)
            chunk_items.append(
                {
                    "file_id": chunk.file_id,
                    "chunk_id": chunk.chunk_id,
                    "chunk_index": chunk.chunk_index,
                    "total_chunks": chunk.total_chunks,
                    "chunk_content": chunk.chunk_content,
                    "start_pos": chunk.start_pos,
                    "end_pos": chunk.end_pos,
                    "page_num": chunk.page_num or "",
                    "hit": hit_count > 0,
                    "hit_count": hit_count,
                }
            )

    return {
        "file_id": request.file_id,
        "query": request.query,
        "query_type": request.query_type,
        "matched": bool(matches),
        "match_count": len(matches),
        "truncated": truncated,
        "matches": matches,
        "chunks": chunk_items,
    }


async def query_file_context(
    request: FileContextQueryRequest,
    session: AsyncSession,
) -> Dict[str, Any]:
    """按 file_id + 文本片段查询上下文、页码，并返回该文件全部分块。"""
    # 显式列投影，彻底排除体积巨大的 middle_json 列
    stmt = select(FileContent.file_content, FileContent.page_mapping).where(
        FileContent.file_id == request.file_id
    )
    result = await session.execute(stmt)
    row = result.one_or_none()
    if not row or not row.file_content:
        raise HTTPException(status_code=404, detail="文件内容不存在或尚未解析完成")

    content = row.file_content
    page_mapping = row.page_mapping or []

    chunks: Sequence[FileChunk] = []
    if request.include_all_chunks:
        chunk_stmt = (
            select(FileChunk)
            .where(FileChunk.file_id == request.file_id)
            .order_by(FileChunk.chunk_index)
        )
        chunk_result = await session.execute(chunk_stmt)
        chunks = chunk_result.scalars().all()

    return await asyncio.to_thread(
        build_file_context_response, request, content, page_mapping, chunks
    )
