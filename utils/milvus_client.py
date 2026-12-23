"""Milvus 连接与操作封装。"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, TypeVar

from loguru import logger
from pymilvus import Collection, CollectionSchema, DataType, FieldSchema, connections, utility

from utils.config import AppConfig, MilvusConfig, get_config

_T = TypeVar("_T")


# insert 的列顺序。schema 字段顺序、INSERT_COLUMNS、insert_data 三者必须一致，
# 错位不会报错、只会让向量与文本静默对不上。
INSERT_COLUMNS = [
    "chunk_id",
    "file_id",
    "parent_chunk_id",
    "chunk_index",
    "total_chunks",
    "chunk_content",
    "start_pos",
    "end_pos",
    "page_num",
    "embedding",
]

# 检索结果回填的标量字段（不含 embedding）。
OUTPUT_FIELDS = [c for c in INSERT_COLUMNS if c != "embedding"]
SEARCH_CANDIDATE_FIELDS = ["parent_chunk_id"]

# protobuf 每行还有字段标签、长度和列级元数据。这里按行额外预留空间，
# 再配合默认 32 MiB 预算，共同保证实际请求明显低于 64 MiB 服务端上限。
_INSERT_ROW_OVERHEAD_BYTES = 256
# 批量删除单批 file_id 上限，避免表达式过长
_DELETE_BATCH_SIZE = 100


def _supports_kwarg(func: Any, name: str) -> bool:
    """检查目标可调用对象是否显式接受指定关键字参数或 **kwargs。"""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _file_id_expr(file_id: str) -> str:
    """使用 JSON 双引号转义构造安全的 Milvus file_id 等值过滤表达式。"""
    return f"file_id == {json.dumps(str(file_id), ensure_ascii=False)}"


def _file_ids_expr(file_ids: List[str]) -> str:
    """使用 JSON 双引号转义构造安全的 Milvus file_id 列表过滤表达式。"""
    cleaned = [str(fid) for fid in file_ids if fid]
    if len(cleaned) == 1:
        return _file_id_expr(cleaned[0])
    values = ", ".join(json.dumps(fid, ensure_ascii=False) for fid in cleaned)
    return f"file_id in [{values}]"


def _extract_single_file_id(data: List[Dict[str, Any]]) -> Optional[str]:
    """从待插入行列表提取唯一非空 file_id；为空或跨多个文件时返回 None。"""
    file_ids = {str(row.get("file_id") or "").strip() for row in data}
    file_ids.discard("")
    if len(file_ids) == 1:
        return next(iter(file_ids))
    return None


# ── Milvus 专用有界线程池（与 asyncio 默认共享线程池隔离）──────────────────

_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()


def _get_milvus_executor() -> ThreadPoolExecutor:
    """懒初始化 Milvus 专用有界线程池（thread_name_prefix='milvus-io'）。"""
    global _executor
    if _executor is not None:
        return _executor
    with _executor_lock:
        if _executor is not None:
            return _executor
        max_workers = max(1, int(get_config().milvus.thread_pool_size))
        _executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="milvus-io",
        )
        return _executor


async def run_in_milvus_executor(
    func: Callable[..., _T], *args: Any, **kwargs: Any
) -> _T:
    """在 Milvus 专用有界线程池中异步执行同步调用，避免阻塞主事件循环或耗尽默认线程池。"""
    loop = asyncio.get_running_loop()
    executor = _get_milvus_executor()
    if kwargs:
        call = functools.partial(func, *args, **kwargs)
        return await loop.run_in_executor(executor, call)
    return await loop.run_in_executor(executor, func, *args)


def shutdown_milvus_executor() -> None:
    """停机安全关闭 Milvus 专用线程池（不阻塞等待悬挂 RPC）。"""
    global _executor
    with _executor_lock:
        executor = _executor
        _executor = None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


def estimate_row_bytes(row: Dict[str, Any]) -> int:
    """保守估算一条 Milvus insert 记录的序列化体积。"""
    size = _INSERT_ROW_OVERHEAD_BYTES
    for name in INSERT_COLUMNS:
        value = row.get(name)
        if name == "embedding":
            size += len(value or []) * 4
        elif isinstance(value, str):
            size += len(value.encode("utf-8"))
        elif value is not None:
            size += 8
    return size


def plan_insert_batches(
    data: List[Dict[str, Any]], max_bytes: int
) -> List[List[Dict[str, Any]]]:
    """按估算报文体积切分 insert 批次，保持原始行顺序。"""
    if not data:
        return []

    batches: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    current_bytes = 0

    for row in data:
        row_bytes = estimate_row_bytes(row)
        if current and current_bytes + row_bytes > max_bytes:
            batches.append(current)
            current = []
            current_bytes = 0
        current.append(row)
        current_bytes += row_bytes

    if current:
        batches.append(current)
    return batches


def build_collection_schema(dim: int) -> CollectionSchema:
    """构造子块 collection 的 schema。

    chunk_id 是**子块** id，parent_chunk_id 指回 file_chunk 表里的父块——
    检索单元（子块）与返回单元（父块）解耦，命中子块后取父块文本喂 LLM。
    """
    fields = [
        FieldSchema(name="chunk_id", dtype=DataType.VARCHAR, is_primary=True, max_length=64),
        FieldSchema(name="file_id", dtype=DataType.VARCHAR, max_length=64),
        FieldSchema(name="parent_chunk_id", dtype=DataType.VARCHAR, max_length=64),
        FieldSchema(name="chunk_index", dtype=DataType.INT64),
        FieldSchema(name="total_chunks", dtype=DataType.INT64),
        FieldSchema(name="chunk_content", dtype=DataType.VARCHAR, max_length=65535),
        FieldSchema(name="start_pos", dtype=DataType.INT64),
        FieldSchema(name="end_pos", dtype=DataType.INT64),
        FieldSchema(name="page_num", dtype=DataType.VARCHAR, max_length=20),
        FieldSchema(name="embedding", dtype=DataType.FLOAT_VECTOR, dim=dim),
    ]
    return CollectionSchema(fields=fields, description="file_subchunks")


class MilvusSchemaMismatchError(RuntimeError):
    """已存在的 collection 与当前代码的 schema 不一致。

    典型成因：`milvus.collection_name` 指向了父子分块改造前建的旧库（9 字段、
    无 parent_chunk_id）。不校验就复用，错误会一路潜伏到 embedding 末尾的
    insert 才爆成 `expect 9 list, got 10`——既看不出是配置指错了库，
    又白烧了一整轮 embedding 调用。
    """


def _vector_dim(field: Any) -> Optional[int]:
    """取向量字段声明的维度，非向量字段返回 None。"""
    return (getattr(field, "params", None) or {}).get("dim")


def describe_schema_mismatch(existing_fields: List[Any], expected_fields: List[Any]) -> Optional[str]:
    """比对已存在 collection 与期望 schema 的字段，一致返回 None。

    顺序也必须一致：insert 按 INSERT_COLUMNS 行转列，pymilvus 按 schema 字段
    顺序对位，顺序错了**不报错**、只会让向量与文本静默对不上。

    Args:
        existing_fields: 已存在 collection 的 schema.fields。
        expected_fields: build_collection_schema() 的 fields。

    Returns:
        人类可读的差异描述；完全一致时返回 None。
    """
    existing_names = [f.name for f in existing_fields]
    expected_names = [f.name for f in expected_fields]

    if existing_names != expected_names:
        missing = [n for n in expected_names if n not in existing_names]
        extra = [n for n in existing_names if n not in expected_names]
        parts = []
        if missing:
            parts.append(f"缺少字段 {missing}")
        if extra:
            parts.append(f"多出字段 {extra}")
        if not parts:
            parts.append(f"字段顺序不一致（现有 {existing_names}，期望 {expected_names}）")
        return "；".join(parts)

    existing_by_name = {f.name: f for f in existing_fields}
    for expected in expected_fields:
        expected_dim = _vector_dim(expected)
        if expected_dim is None:
            continue
        actual_dim = _vector_dim(existing_by_name[expected.name])
        # actual 读不到时不报警：pymilvus 从服务端还原 schema 的表示可能没带 dim，
        # 误判会让守卫自己变成故障源（向量化 / 检索全线不可用）。真实的维度不符
        # 一律带得出整数，读不到就交给 insert 自己报维度错。
        if actual_dim is None:
            logger.warning("无法读取已存在字段 {} 的向量维度，跳过维度校验", expected.name)
            continue
        if actual_dim != expected_dim:
            return f"字段 {expected.name} 的向量维度不一致（现有 {actual_dim}，期望 {expected_dim}）"

    return None


def _is_collection_missing_error(exc: Exception) -> bool:
    """判断异常是否属于集合不存在/被重建/未加载，用于触发一次 force_refresh 重试。"""
    code = getattr(exc, "code", None)
    if code in (100, 101):
        return True
    msg = str(exc).lower()
    markers = (
        "collection not found",
        "can't find collection",
        "cannot find collection",
        "collection dropped",
        "collection was dropped",
        "collection not loaded",
        "not loaded",
    )
    return any(marker in msg for marker in markers)


class MilvusClient:
    """Milvus 向量数据库客户端封装。"""

    def __init__(self, config: Optional[MilvusConfig] = None) -> None:
        self._config_override: Optional[MilvusConfig] = config
        self._use_live_config: bool = config is None
        self.config = config or get_config().milvus
        self._collection: Optional[Collection] = None
        self._lock = threading.RLock()
        self._connected_keepalive: Optional[tuple[int, int]] = None
        self._needs_reconnect: bool = False
        _ensure_config_hook_registered()

    def _get_lock(self) -> threading.RLock:
        """兼容单测通过 MilvusClient.__new__ 绕过 __init__ 构造的测试桩。"""
        lock = getattr(self, "_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._lock = lock
        return lock

    def _live_config(self) -> MilvusConfig:
        """返回当前生效的 MilvusConfig；默认实例每次现读进程配置以实现热更新即时生效。"""
        if getattr(self, "_use_live_config", False):
            return get_config().milvus
        override = getattr(self, "_config_override", None)
        if override is not None:
            return override
        return self.config

    def mark_reconnect_needed(self) -> None:
        """标记连接参数已变更，下次 RPC 前自动断开并按需重连。"""
        with self._get_lock():
            self._needs_reconnect = True

    def connect(self) -> None:
        """建立 Milvus 连接。

        注：pymilvus 2.6.8 的 connections.connect() 仅实际消费 timeout 与 keep_alive(bool)；
        GrpcHandler._setup_grpc_channel() 硬编码 grpc.keepalive_time_ms=55000，不支持通过
        connect kwargs 覆盖自定义 keepalive 毫秒参数（传入 channel= 会因内部 deepcopy 崩溃）。
        """
        with self._get_lock():
            cfg = self._live_config()
            was_reconnect = getattr(self, "_needs_reconnect", False)
            if was_reconnect:
                try:
                    connections.disconnect("default")
                except Exception as exc:
                    logger.warning("Milvus 重连前断开旧连接失败，继续尝试重建连接: {}", exc)

            connect_kwargs: Dict[str, Any] = {
                "alias": "default",
                "host": cfg.host,
                "port": cfg.port,
                "timeout": cfg.connect_timeout,
                "keep_alive": True,
            }
            if cfg.user:
                connect_kwargs["user"] = cfg.user
            if cfg.password:
                connect_kwargs["password"] = cfg.password
            connections.connect(**connect_kwargs)

            self._connected_keepalive = (cfg.keep_alive_time_ms, cfg.keep_alive_timeout_ms)
            self._needs_reconnect = False
            if was_reconnect:
                self._collection = None

    def ensure_collection(
        self,
        embedding_dim: Optional[int] = None,
        force_refresh: bool = False,
    ) -> Collection:
        """确保 Collection 存在，不存在则创建；已存在则校验 schema 后缓存复用。

        Args:
            embedding_dim: 向量维度，默认从 embedding 配置读取。
            force_refresh: 为 True 时跳过内存缓存，强制重新执行控制面校验与 load。

        Returns:
            Milvus Collection 对象。

        Raises:
            MilvusSchemaMismatchError: 同名 collection 已存在但 schema 与当前
                代码不一致（如指向了改造前的旧库）。
        """
        if (
            not force_refresh
            and not getattr(self, "_needs_reconnect", False)
            and self._collection is not None
        ):
            return self._collection

        with self._get_lock():
            if getattr(self, "_needs_reconnect", False):
                self.connect()
            if not force_refresh and self._collection is not None:
                return self._collection

            cfg = self._live_config()
            rpc_timeout = cfg.rpc_timeout
            dim = embedding_dim or get_config().embedding.embedding_dim
            name = cfg.collection_name
            schema = build_collection_schema(dim)

            if utility.has_collection(name, timeout=rpc_timeout):
                collection = Collection(name)
                # 已存在不等于可用：schema 不匹配必须当场炸，别留到 insert
                mismatch = describe_schema_mismatch(collection.schema.fields, schema.fields)
                if mismatch:
                    raise MilvusSchemaMismatchError(
                        f"Milvus collection '{name}' 的 schema 与当前代码不一致：{mismatch}。"
                        f"这通常是 milvus.collection_name 指向了父子分块改造前建的旧库"
                        f"（9 字段、无 parent_chunk_id）。处理方式二选一："
                        f"①把 configs/config.yaml 的 milvus.collection_name 换成一个全新的名字，"
                        f"重启后会自动按当前 schema 建库；"
                        f"②先 uv run python scripts/drop_milvus_collection.py 删掉旧库再重启。"
                        f"两种方式下存量文件都需 POST /file/{{file_id}}/retry/embedding "
                        f"重新切分并灌入子块向量。"
                    )
                collection.load(timeout=rpc_timeout)
                self._collection = collection
                return collection

            collection = Collection(name=name, schema=schema)

            index_params = {
                "index_type": cfg.index_type,
                "metric_type": cfg.metric_type,
                "params": {"nlist": cfg.nlist},
            }
            collection.create_index(
                field_name="embedding",
                index_params=index_params,
                timeout=rpc_timeout,
            )
            logger.info("Milvus collection '{}' 创建完成，索引已建立", name)
            collection.load(timeout=rpc_timeout)
            self._collection = collection
            return collection

    def _run_with_collection(self, operation: Callable[[Collection], _T]) -> _T:
        """获取缓存集合并执行操作；若遇集合不存在/被重建异常，强制刷新后仅重试一次。"""
        force_next = getattr(self, "_needs_reconnect", False)
        collection = self.ensure_collection(force_refresh=force_next)
        try:
            return operation(collection)
        except Exception as exc:
            if not _is_collection_missing_error(exc):
                raise
            logger.warning("Milvus 集合状态异常，触发一次强制刷新后重试: {}", exc)
            refreshed = self.ensure_collection(force_refresh=True)
            return operation(refreshed)

    def insert(self, data: List[Dict[str, Any]]) -> None:
        """批量插入数据（已移除末尾强制 flush()，多批失败时尽力回滚前序脏批）。

        Args:
            data: 待插入记录列表，每条记录包含 chunk_id, file_id, chunk_index,
                  total_chunks, chunk_content, embedding。
        """
        if not data:
            return

        cfg = self._live_config()
        batches = plan_insert_batches(data, cfg.max_insert_bytes)
        logger.info(
            "Milvus 准备分 {} 批插入 {} 条记录，单批预算 {} MiB",
            len(batches),
            len(data),
            cfg.max_insert_bytes // (1024 * 1024),
        )
        inserted_batches = 0
        try:
            for batch_index, batch in enumerate(batches, start=1):
                # 行转列，列顺序严格按 INSERT_COLUMNS
                columns: Dict[str, List[Any]] = {name: [] for name in INSERT_COLUMNS}
                for row in batch:
                    for key in INSERT_COLUMNS:
                        columns[key].append(row[key])
                payload = [columns[name] for name in INSERT_COLUMNS]
                insert_timeout = self._live_config().insert_timeout
                self._run_with_collection(
                    lambda col, p=payload, t=insert_timeout: col.insert(p, timeout=t)
                )
                inserted_batches += 1
                logger.info(
                    "Milvus 插入批次 {}/{} 完成，本批 {} 条",
                    batch_index,
                    len(batches),
                    len(batch),
                )
        except Exception as exc:
            if inserted_batches > 0:
                rollback_file_id = _extract_single_file_id(data)
                if rollback_file_id:
                    try:
                        logger.warning(
                            "Milvus 第 {}/{} 批插入失败，尽力回滚前序脏批: file_id={}, error={}",
                            inserted_batches + 1,
                            len(batches),
                            rollback_file_id,
                            exc,
                        )
                        self.delete_by_file_id(rollback_file_id)
                    except Exception as rollback_exc:
                        logger.warning(
                            "Milvus 脏批回滚失败: file_id={}, error={}",
                            rollback_file_id,
                            rollback_exc,
                        )
            raise

        logger.info("Milvus 插入 {} 条记录（无强制 flush）", len(data))

    def search(
        self,
        query_vector: List[float],
        top_k: int = 10,
        file_id: Optional[str] = None,
        score_threshold: Optional[float] = None,
        nprobe: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """向量检索。

        Args:
            query_vector: 查询向量。
            top_k: 返回条数。
            file_id: 限定文件 ID。
            score_threshold: 分数阈值过滤。
            nprobe: 可选覆盖 IVF 探簇数；未传时读取配置 milvus.ann_nprobe。

        Returns:
            检索结果列表。
        """
        cfg = self._live_config()
        effective_nprobe = max(1, int(nprobe if nprobe is not None else getattr(cfg, "ann_nprobe", 64)))
        search_params = {
            "metric_type": cfg.metric_type,
            "params": {"nprobe": effective_nprobe},
        }
        expr = _file_id_expr(file_id) if file_id else None
        rpc_timeout = cfg.rpc_timeout
        consistency_level = getattr(cfg, "consistency_level", "Bounded")

        def _do_search(col: Collection) -> Any:
            kwargs: Dict[str, Any] = {
                "data": [query_vector],
                "anns_field": "embedding",
                "param": search_params,
                "limit": top_k,
                "expr": expr,
                "output_fields": OUTPUT_FIELDS,
                "timeout": rpc_timeout,
            }
            if _supports_kwarg(col.search, "consistency_level"):
                kwargs["consistency_level"] = consistency_level
            return col.search(**kwargs)

        results = self._run_with_collection(_do_search)

        hits = []
        for result in results:
            for hit in result:
                score = hit.distance
                # COSINE 相似度：越大越相似，低于阈值则丢弃
                if score_threshold is not None and score < score_threshold:
                    continue
                hits.append({name: hit.entity.get(name) for name in OUTPUT_FIELDS} | {"score": score})

        return hits

    def search_candidates(
        self,
        query_vector: List[float],
        file_id: Optional[str] = None,
        score_threshold: Optional[float] = None,
        score_ratio: float = 0.0,
        batch_size: int = 1000,
        nprobe: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """按阈值分批收集 ANN 候选，避免单次 search 的 top-k 上限。"""
        cfg = self._live_config()
        effective_nprobe = max(1, int(nprobe if nprobe is not None else getattr(cfg, "ann_nprobe", 64)))
        expr = _file_id_expr(file_id) if file_id else None
        rpc_timeout = cfg.rpc_timeout
        consistency_level = getattr(cfg, "consistency_level", "Bounded")
        param = {
            "metric_type": cfg.metric_type,
            "params": {"nprobe": effective_nprobe},
        }

        def _open_iterator(col: Collection) -> Any:
            kwargs: Dict[str, Any] = {
                "data": [query_vector],
                "anns_field": "embedding",
                "param": param,
                "batch_size": batch_size,
                "limit": -1,
                "expr": expr,
                "output_fields": SEARCH_CANDIDATE_FIELDS,
                "timeout": rpc_timeout,
            }
            if _supports_kwarg(col.search_iterator, "consistency_level"):
                kwargs["consistency_level"] = consistency_level
            return col.search_iterator(**kwargs)

        iterator = self._run_with_collection(_open_iterator)

        hits: List[Dict[str, Any]] = []
        best_score: Optional[float] = None
        minimum_score = score_threshold
        try:
            while True:
                page = iterator.next()
                if not page:
                    break

                below_threshold = False
                for hit in page:
                    score = float(hit.distance)
                    if best_score is None:
                        best_score = score
                        if score_ratio > 0:
                            ratio_floor = best_score * score_ratio
                            minimum_score = (
                                ratio_floor if minimum_score is None
                                else max(minimum_score, ratio_floor)
                            )

                    if minimum_score is not None and score < minimum_score:
                        below_threshold = True
                        break

                    hits.append({
                        "parent_chunk_id": hit.entity.get("parent_chunk_id"),
                        "score": score,
                    })

                if below_threshold:
                    break
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()

        return hits

    def delete_by_file_id(self, file_id: str) -> None:
        """删除指定 file_id 的所有记录。

        Args:
            file_id: 文件 ID。
        """
        self.delete_by_file_ids([file_id])

    def delete_by_file_ids(self, file_ids: List[str]) -> None:
        """批量删除指定 file_id 列表的所有记录（每批 100 个，JSON 安全转义）。"""
        cleaned = [str(fid) for fid in file_ids if fid]
        if not cleaned:
            return

        rpc_timeout = self._live_config().rpc_timeout
        for start in range(0, len(cleaned), _DELETE_BATCH_SIZE):
            batch = cleaned[start : start + _DELETE_BATCH_SIZE]
            expr = _file_ids_expr(batch)
            self._run_with_collection(lambda col, e=expr: col.delete(e, timeout=rpc_timeout))
        logger.info("Milvus 批量删除 {} 个文件的所有记录", len(cleaned))

    def query_file_vectors(
        self,
        file_id: str,
        output_fields: List[str],
        *,
        batch_size: int = 1000,
        limit: Optional[int] = None,
    ) -> tuple[List[Dict[str, Any]], bool]:
        """按 file_id 迭代拉取子块向量，超 limit 时立即停拉并关闭迭代器。"""
        collection = self.ensure_collection()
        rpc_timeout = self._live_config().rpc_timeout
        kwargs: Dict[str, Any] = {
            "batch_size": batch_size,
            "expr": _file_id_expr(file_id),
            "output_fields": output_fields,
        }
        if _supports_kwarg(collection.query_iterator, "timeout"):
            kwargs["timeout"] = rpc_timeout
        iterator = collection.query_iterator(**kwargs)
        rows: List[Dict[str, Any]] = []
        exceeded = False
        try:
            while True:
                batch = iterator.next()
                if not batch:
                    break
                if limit is not None and len(rows) + len(batch) > limit:
                    rows.clear()
                    exceeded = True
                    break
                rows.extend(batch)
            return rows, exceeded
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()

    def close(self) -> None:
        """断开底层 Milvus 连接并清空集合缓存。"""
        with self._get_lock():
            self._collection = None
            self._connected_keepalive = None
            self._needs_reconnect = False
            try:
                connections.disconnect("default")
            except Exception as exc:
                logger.warning("断开 Milvus 连接时出现异常: {}", exc)

    # ── 异步接口（统一派发至有界专用线程池 milvus-io）──────────────────────

    async def aconnect(self) -> None:
        await run_in_milvus_executor(self.connect)

    async def aensure_collection(
        self,
        embedding_dim: Optional[int] = None,
        force_refresh: bool = False,
    ) -> Collection:
        return await run_in_milvus_executor(
            self.ensure_collection,
            embedding_dim=embedding_dim,
            force_refresh=force_refresh,
        )

    async def ainsert(self, data: List[Dict[str, Any]]) -> None:
        await run_in_milvus_executor(self.insert, data)

    async def asearch(
        self,
        query_vector: List[float],
        top_k: int = 10,
        file_id: Optional[str] = None,
        score_threshold: Optional[float] = None,
        nprobe: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return await run_in_milvus_executor(
            self.search,
            query_vector=query_vector,
            top_k=top_k,
            file_id=file_id,
            score_threshold=score_threshold,
            nprobe=nprobe,
        )

    async def asearch_candidates(
        self,
        query_vector: List[float],
        file_id: Optional[str] = None,
        score_threshold: Optional[float] = None,
        score_ratio: float = 0.0,
        batch_size: int = 1000,
        nprobe: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return await run_in_milvus_executor(
            self.search_candidates,
            query_vector=query_vector,
            file_id=file_id,
            score_threshold=score_threshold,
            score_ratio=score_ratio,
            batch_size=batch_size,
            nprobe=nprobe,
        )

    async def adelete_by_file_id(self, file_id: str) -> None:
        await run_in_milvus_executor(self.delete_by_file_id, file_id)

    async def adelete_by_file_ids(self, file_ids: List[str]) -> None:
        await run_in_milvus_executor(self.delete_by_file_ids, file_ids)

    async def aquery_file_vectors(
        self,
        file_id: str,
        output_fields: List[str],
        *,
        batch_size: int = 1000,
        limit: Optional[int] = None,
    ) -> tuple[List[Dict[str, Any]], bool]:
        return await run_in_milvus_executor(
            self.query_file_vectors,
            file_id,
            output_fields,
            batch_size=batch_size,
            limit=limit,
        )


_singleton: Optional["MilvusClient"] = None
_singleton_lock = threading.Lock()
_hook_registered = False
_hook_lock = threading.Lock()


def _on_config_swapped(new_cfg: AppConfig) -> None:
    """配置热替换回调：若 keepalive 参数发生变化，则标记单例在下次 RPC 前按需重连。"""
    client = _singleton
    if client is None:
        return
    new_keepalive = (
        new_cfg.milvus.keep_alive_time_ms,
        new_cfg.milvus.keep_alive_timeout_ms,
    )
    if client._connected_keepalive is not None and client._connected_keepalive != new_keepalive:
        logger.info(
            "检测到 Milvus keepalive 配置变更 {} -> {}，已标记下次 RPC 按需重连",
            client._connected_keepalive,
            new_keepalive,
        )
        client.mark_reconnect_needed()


def _ensure_config_hook_registered() -> None:
    """幂等注册配置热替换回调（延迟导入避免循环依赖）。"""
    global _hook_registered
    if _hook_registered:
        return
    with _hook_lock:
        if _hook_registered:
            return
        from service.settings_service import register_config_swapped_hook

        register_config_swapped_hook(_on_config_swapped)
        _hook_registered = True


def get_milvus_client() -> "MilvusClient":
    """返回进程级 Milvus 客户端单例（线程安全双检锁）。

    首次调用会 connect + ensure_collection，后续调用直接返回缓存实例。
    创建过程中抛错则不缓存，下次调用会重试。
    """
    global _singleton
    _ensure_config_hook_registered()
    if _singleton is not None:
        return _singleton

    with _singleton_lock:
        if _singleton is not None:
            return _singleton
        client = MilvusClient()
        client.connect()
        client.ensure_collection()
        _singleton = client
        return _singleton


async def aget_milvus_client() -> "MilvusClient":
    """异步获取进程级 Milvus 单例（冷启动建连与 ensure_collection 走专用线程池）。"""
    if _singleton is not None:
        return _singleton
    return await run_in_milvus_executor(get_milvus_client)


async def close_milvus_client() -> None:
    """停机安全关闭 Milvus 单例连接与专用有界线程池（供 app.py lifespan 调用）。"""
    global _singleton
    with _singleton_lock:
        client = _singleton
        _singleton = None
    try:
        if client is not None:
            client.close()
    except Exception as exc:
        logger.warning("关闭 Milvus 客户端连接失败: {}", exc)
    finally:
        shutdown_milvus_executor()
