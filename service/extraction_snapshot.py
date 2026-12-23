"""提取阶段的只读快照。

AsyncSession 非并发安全，而字段提取要并发跑，所以并发开始前把该文件的
只读数据（正文 / 表格 / 分块）一次性取出冻结，并发段只读快照不碰 session。
写库仍回到主协程串行执行。此模式与 analysis_run_service.FileFieldSnapshot 一致。
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field as dataclass_field
import threading
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.engine import Result as SAResult
from sqlalchemy.ext.asyncio import AsyncSession

from loguru import logger

from model.database import release_read_transaction
from model.tables import FileChunk, FileContent, FileTable
from service.bm25_search import BM25Index, build_bm25_index
from service.file_vector_index import FileVectorIndex, load_file_vector_index
from service.text_matching import TextProjection
from utils.page_mapping import build_page_projection


# 需要分块数据的文本检索方式（context/rule 也依赖 chunks 计算关键词 IDF 权重，
# vector_db 依赖 chunks 构建父块查找表）。
_CHUNK_TEXT_METHODS = frozenset({"context", "rule", "chunk_db", "bm25", "vector_db"})


@dataclass(frozen=True)
class SnapshotRequirements:
    """按字段集合推导出的只读快照按需加载清单。"""

    need_content: bool = True
    need_page_mapping: bool = True
    need_page_projection: bool = True
    need_tables: bool = True
    need_chunks: bool = True
    need_vectors: bool = False


def resolve_snapshot_requirements(
    fields: Iterable[Any],
    *,
    include_middle_json: bool = True,
) -> SnapshotRequirements:
    """根据待执行字段集合推导快照按需加载项。

    规则遵循抽取执行器真实分派（``hybrid`` 优先于 ``source_type``）：
    - 纯 ``vl`` 字段直接读取本地 PDF，零查 ``file_content``/``file_table``/``file_chunk``；
    - ``table`` 字段保留 ``tables`` 与 ``page_mapping``（用于 bbox 定位），不拉取 ``middle_json`` 与分块；
    - ``text`` 字段按具体检索方法按需启用 ``page_projection`` / ``chunks`` / ``vectors``；
    - 进阶字段解析引用后仍走同一套检索核心，按其自身配置计入需求。
    """
    need_content = False
    need_page_mapping = False
    need_page_projection = False
    need_tables = False
    need_chunks = False
    need_vectors = False

    def _apply_text_method(raw_method: Any) -> None:
        nonlocal need_content, need_page_mapping, need_page_projection
        nonlocal need_chunks, need_vectors
        need_content = True
        need_page_mapping = True
        method = raw_method or "context"
        if method == "page":
            if include_middle_json:
                need_page_projection = True
        elif method == "vector_db":
            need_chunks = True
            need_vectors = True
        elif method == "section":
            # 章节检索只读正文与页映射，不使用分块或页级投影。
            pass
        elif method in _CHUNK_TEXT_METHODS:
            need_chunks = True
        else:
            # 未知检索方法保守加载分块，避免遗漏。
            need_chunks = True

    for f in fields:
        search_type = getattr(f, "search_type", None)
        source_type = getattr(f, "source_type", None) or "text"

        if search_type == "hybrid":
            search_config = getattr(f, "search_config", None) or {}
            items = search_config.get("items", []) if isinstance(search_config, Mapping) else ()
            if not isinstance(items, (list, tuple)):
                continue
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                item_source = item.get("source_type")
                if item_source == "table":
                    need_tables = True
                    need_page_mapping = True
                elif item_source == "vl":
                    # VL 通道直接读本地 PDF，不依赖数据库快照表。
                    continue
                else:
                    _apply_text_method(item.get("method"))
        elif source_type == "vl":
            continue
        elif source_type == "table":
            need_tables = True
            need_page_mapping = True
        else:
            _apply_text_method(search_type)

    return SnapshotRequirements(
        need_content=need_content,
        need_page_mapping=need_page_mapping,
        need_page_projection=need_page_projection,
        need_tables=need_tables,
        need_chunks=need_chunks,
        need_vectors=need_vectors,
    )


def _read_single_row(result: Any) -> Any:
    """兼容真实 SQLAlchemy Result（列投影需 one_or_none）与单测桩对象。"""
    if isinstance(result, SAResult):
        return result.one_or_none()
    return result.scalar_one_or_none()


def _read_all_rows(result: Any) -> Any:
    """兼容真实 SQLAlchemy Result（列投影需 all）与单测桩对象。"""
    if isinstance(result, SAResult):
        return result.all()
    return result.scalars().all()


@dataclass(frozen=True)
class TableRow:
    """file_table 的只读投影，只保留提取链路真正用到的列。

    不直接持有 ORM 实例：会话关闭后 ORM 属性访问会触发 lazy load，
    在并发段等价于隐式 session 访问。
    """

    table_index: int
    table_name: str | None
    table_content: str | None
    start_pos: int | None
    end_pos: int | None
    page_num: Any


@dataclass(frozen=True)
class ChunkRow:
    """file_chunk 的只读投影。"""

    chunk_id: str
    chunk_index: int
    chunk_content: str
    start_pos: int | None
    end_pos: int | None
    page_num: Any


@dataclass(frozen=True)
class FileExtractionSnapshot:
    """一次字段提取所需的全部只读数据。"""

    file_id: str
    type_id: str
    content: str
    page_mapping: List[Dict[str, Any]]
    page_contents: Dict[Any, str]
    tables: Tuple[TableRow, ...]
    chunks: Tuple[ChunkRow, ...]
    # 该文件提交时的入参快照（files.input_params）。并发段只读，随快照透传，
    # 避免为了几个字符串在整条并发链路上加参数。
    params: Dict[str, str] = dataclass_field(default_factory=dict)
    # 单文件全部子块向量。仅当该类型确实有 vector_db 字段时加载
    # （拉取可达上百 MB，无谓加载代价太大）；未加载或加载失败为 None。
    vector_index: FileVectorIndex | None = None
    # middle_json 的页级文本投影。None 表示存量记录缺失或结构数据损坏；
    # 空 tuple 表示结构有效但所请求页面没有可提取文本。
    page_projection: Tuple[Dict[str, Any], ...] | None = None
    # 懒构建的只读 BM25 索引缓存（线程安全双检锁）。
    _bm25_index: BM25Index | None = dataclass_field(
        default=None, init=False, repr=False, compare=False
    )
    _bm25_lock: threading.Lock = dataclass_field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )
    # 懒构建的只读分块投影缓存，按 ignore_whitespace 区分（线程安全双检锁）。
    _chunk_projections: Dict[bool, Tuple[TextProjection, ...]] = dataclass_field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _chunk_projections_lock: threading.Lock = dataclass_field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )

    def get_bm25_index(self) -> BM25Index:
        """懒构建并缓存当前快照的只读 BM25Index（线程安全）。"""
        cached = self._bm25_index
        if cached is not None:
            return cached
        with self._bm25_lock:
            cached = self._bm25_index
            if cached is None:
                cached = build_bm25_index(self.chunks)
                object.__setattr__(self, "_bm25_index", cached)
            return cached

    @property
    def bm25_index(self) -> BM25Index:
        """返回缓存的只读 BM25Index（首次访问时懒构建）。"""
        return self.get_bm25_index()

    def get_chunk_projections(
        self, ignore_whitespace: bool = False
    ) -> Tuple[TextProjection, ...]:
        """懒构建并缓存按 ignore_whitespace 区分的只读分块投影（线程安全）。

        按需构建：仅当存在 ignore_whitespace=True 的检索需求时才建立空白压缩投影。
        返回元组与 ``self.chunks`` 按位置严格一一对应。
        """
        key = bool(ignore_whitespace)
        cached = self._chunk_projections.get(key)
        if cached is not None:
            return cached
        with self._chunk_projections_lock:
            cached = self._chunk_projections.get(key)
            if cached is None:
                cached = tuple(
                    TextProjection.build(c.chunk_content or "", key)
                    for c in self.chunks
                )
                self._chunk_projections[key] = cached
            return cached

    @property
    def chunk_projections(self) -> Tuple[TextProjection, ...]:
        """返回默认（ignore_whitespace=False）的只读分块投影缓存。"""
        return self.get_chunk_projections(False)


async def load_extraction_snapshot(
    file_id: str,
    session: AsyncSession,
    type_id: str = "default",
    *,
    need_vectors: bool = False,
    params: Optional[Mapping[str, str]] = None,
    requirements: Optional[SnapshotRequirements] = None,
    include_middle_json: bool = True,
    release_transaction: bool = False,
) -> FileExtractionSnapshot:
    """按需一次性读出字段提取所需的只读数据，并转为脱离 ORM 会话的纯 dataclass。

    必须在并发开始之前调用。

    Args:
        file_id: 文件 ID。
        session: 数据库会话（仅在此函数内使用）。
        type_id: 文件归属类型，随快照透传，避免并发段回查 files 表。
        need_vectors: True 时额外拉取该文件的全部子块向量（供 vector_db
            检索的单文件全量打分）。调用方应按「该类型是否存在 vector_db
            字段」决定，避免无谓的上百 MB 传输。
        params: 该文件的入参快照（files.input_params），用于渲染配置里的
            <param> 占位符。
        requirements: 按需加载清单（可由 ``resolve_snapshot_requirements`` 推导）；
            为 None 时保持默认全量加载（向后兼容 Agent 等调用方）。
        include_middle_json: 为 False 时不查询 ``middle_json`` 列也不构建页级投影。
        release_transaction: 为 True 时在全部 SQL 查询结束并转纯数据后立即释放只读事务，
            确保后续 CPU 解析与 Milvus 向量拉取不再持有数据库连接。

    Returns:
        冻结的 FileExtractionSnapshot。未加载或未解析项为空串/空容器/None。
    """
    if requirements is None:
        req = SnapshotRequirements(
            need_content=True,
            need_page_mapping=True,
            need_page_projection=bool(include_middle_json),
            need_tables=True,
            need_chunks=True,
            need_vectors=bool(need_vectors),
        )
    else:
        effective_need_vectors = bool(need_vectors or requirements.need_vectors)
        req = SnapshotRequirements(
            need_content=bool(requirements.need_content),
            need_page_mapping=bool(requirements.need_page_mapping),
            need_page_projection=bool(
                requirements.need_page_projection and include_middle_json
            ),
            need_tables=bool(requirements.need_tables),
            # vector_db 需要父块构建查找表
            need_chunks=bool(requirements.need_chunks or effective_need_vectors),
            need_vectors=effective_need_vectors,
        )

    content = ""
    page_mapping: List[Dict[str, Any]] = []
    middle_json: Any = None
    if req.need_content or req.need_page_mapping or req.need_page_projection:
        cols = []
        if req.need_content:
            cols.append(FileContent.file_content)
        if req.need_page_mapping:
            cols.append(FileContent.page_mapping)
        if req.need_page_projection:
            cols.append(FileContent.middle_json)
        fc_res = await session.execute(
            select(*cols).where(FileContent.file_id == file_id)
        )
        fc_row = _read_single_row(fc_res)
        if fc_row is not None:
            if req.need_content:
                content = getattr(fc_row, "file_content", None) or ""
            if req.need_page_mapping:
                raw_pm = getattr(fc_row, "page_mapping", None)
                page_mapping = (
                    copy.deepcopy(raw_pm)
                    if isinstance(raw_pm, list)
                    else (list(raw_pm) if raw_pm else [])
                )
            if req.need_page_projection:
                middle_json = getattr(fc_row, "middle_json", None)

    tables: Tuple[TableRow, ...] = ()
    if req.need_tables:
        table_res = await session.execute(
            select(
                FileTable.table_index,
                FileTable.table_name,
                FileTable.table_content,
                FileTable.start_pos,
                FileTable.end_pos,
                FileTable.page_num,
            ).where(FileTable.file_id == file_id)
        )
        table_rows = _read_all_rows(table_res)
        tables = tuple(
            TableRow(
                table_index=t.table_index,
                table_name=t.table_name,
                table_content=t.table_content,
                start_pos=t.start_pos,
                end_pos=t.end_pos,
                page_num=t.page_num,
            )
            for t in table_rows
        )

    chunks: Tuple[ChunkRow, ...] = ()
    if req.need_chunks:
        chunk_res = await session.execute(
            select(
                FileChunk.chunk_id,
                FileChunk.chunk_index,
                FileChunk.chunk_content,
                FileChunk.start_pos,
                FileChunk.end_pos,
                FileChunk.page_num,
            ).where(FileChunk.file_id == file_id)
        )
        chunk_rows = _read_all_rows(chunk_res)
        chunks = tuple(
            ChunkRow(
                chunk_id=c.chunk_id,
                chunk_index=c.chunk_index,
                chunk_content=c.chunk_content,
                start_pos=c.start_pos,
                end_pos=c.end_pos,
                page_num=c.page_num,
            )
            for c in chunk_rows
        )

    detached_params = copy.deepcopy(dict(params or {}))

    # 全部 SQL 数据已拷贝为纯 Python 对象，按调用方要求立即归还 DB 连接，
    # 避免跨后续 CPU 解析（middle_json/切页）及 Milvus 向量拉取长期占连接。
    if release_transaction:
        await release_read_transaction(session)

    page_projection: Tuple[Dict[str, Any], ...] | None = None
    if req.need_page_projection and middle_json is not None:
        projected_pages = await asyncio.to_thread(build_page_projection, middle_json)
        page_projection = (
            tuple(projected_pages) if projected_pages is not None else None
        )

    page_contents: Dict[Any, str] = {}
    if req.need_content and content:
        # 延迟导入避免与 extraction_service 循环依赖
        from service.extraction_service import split_md_by_pages

        page_items = await asyncio.to_thread(split_md_by_pages, content, page_mapping)
        page_contents = {p["page_num"]: p["content"] for p in page_items}

    vector_index = None
    if req.need_vectors:
        try:
            vector_index = await load_file_vector_index(file_id, chunks)
        except Exception as e:
            # Milvus 不可用不该拖垮整个提取阶段：vector_db 字段各自失败即可，
            # 其他 search_type 的字段照常跑。
            logger.error("file_id={} 载入子块向量失败，vector_db 字段将无命中: {}", file_id, e)

    return FileExtractionSnapshot(
        file_id=file_id,
        type_id=type_id,
        content=content,
        page_mapping=page_mapping,
        page_contents=page_contents,
        tables=tables,
        chunks=chunks,
        params=detached_params,
        vector_index=vector_index,
        page_projection=page_projection,
    )
