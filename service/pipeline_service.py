"""文件处理管线编排：串联 parse → chunk → embed → extract → analyze。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Dict, List

import anyio

from loguru import logger
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from model.tables import (
    AnalysisResult,
    ExtractionResult,
    File,
    FileChunk,
    FileContent,
    FileTable,
)
from service.analysis_service import run_analysis, run_analysis_stream
from service.chunk_service import chunk_content, save_chunks
from service.embedding_service import embed_chunks, submit_to_milvus
from service.extraction_service import run_extraction, run_extraction_stream
from service.mineru_client import (
    DeferredRemoteParsing,
    MineruTaskTerminalError,
    compute_mineru_task_fingerprint,
)
from service.parse_service import notify_remote_slot_released, parse_file, save_file_content
from service.stage_status import (
    StaleRunError,
    assert_run_active,
    mark_file_failed_shielded,
    mark_file_failed_with_retry,
)
from service.table_service import parse_tables, save_tables
from service.type_config_service import get_file_type_runtime_config, resolve_effective_parser
from utils.callback import notify_callback
from utils.config import get_config
from utils.errors import format_exception as _format_exception
from utils.milvus_client import MilvusClient, get_milvus_client, run_in_milvus_executor
from utils.page_mapping import build_page_mapping
from utils.model_config import with_model_config

EMBEDDING_DISABLED_MESSAGE = "配置已关闭此文件的向量化，直接进行下一步"


def _build_page_mapping_with_metrics(
    file_id: str, content: str, middle_json: str | dict | None
) -> list:
    """构建页码映射并记录耗时，帮助区分 CPU 计算与数据库写入耗时。"""
    started = time.perf_counter()
    page_mapping = build_page_mapping(content, middle_json)
    elapsed = time.perf_counter() - started
    if isinstance(middle_json, dict):
        middle_json_kind = "dict"
        middle_json_size = len(middle_json)
    elif isinstance(middle_json, str):
        middle_json_kind = "str"
        middle_json_size = len(middle_json)
    else:
        middle_json_kind = "none"
        middle_json_size = 0
    logger.info(
        "页码映射构建完成: file_id={}, elapsed_seconds={:.3f}, mapping_items={}, "
        "content_chars={}, middle_json_type={}, middle_json_size={}",
        file_id,
        elapsed,
        len(page_mapping),
        len(content),
        middle_json_kind,
        middle_json_size,
    )
    return page_mapping


def _unpack_parse_result(
    result: tuple[Any, ...],
) -> tuple[str, str, dict | None, list | None]:
    """兼容旧二元组、三元组 (..., middle_json_obj) 与四元组 (..., middle_json_obj, page_mapping)。"""
    if len(result) == 4:
        content, middle_json_str, middle_json_obj, page_mapping = result
        clean_mapping = (
            page_mapping
            if isinstance(page_mapping, list) and len(page_mapping) > 0
            else None
        )
        return (
            content,
            middle_json_str,
            middle_json_obj if isinstance(middle_json_obj, dict) else None,
            clean_mapping,
        )
    if len(result) == 3:
        content, middle_json_str, middle_json_obj = result
        return (
            content,
            middle_json_str,
            middle_json_obj if isinstance(middle_json_obj, dict) else None,
            None,
        )
    content, middle_json_str = result
    return content, middle_json_str, None, None


async def _resolve_page_mapping_async(
    file_id: str,
    content: str,
    middle_json_str: str,
    middle_json_obj: dict | None,
    precomputed_page_mapping: list | None,
) -> list:
    """复用快速解析产出的非空预计算页码映射；否则走既有 build_page_mapping 构建。"""
    if precomputed_page_mapping:
        logger.info(
            "复用快速解析预计算页码映射: file_id={}, mapping_items={}, content_chars={}",
            file_id,
            len(precomputed_page_mapping),
            len(content),
        )
        return precomputed_page_mapping
    middle_for_mapping = (
        middle_json_obj if isinstance(middle_json_obj, dict) else middle_json_str
    )
    return await asyncio.to_thread(
        _build_page_mapping_with_metrics,
        file_id,
        content,
        middle_for_mapping,
    )


def _supports_kwarg(fn: Any, name: str) -> bool:
    """检测目标函数是否接受指定关键字参数（兼容轻量测试替身）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )


def _sse_event(event: str, data: Dict[str, Any]) -> str:
    """格式化 SSE 事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _failure_extra_kwargs(current_stage: str, exc: BaseException) -> Dict[str, Any]:
    """编排层原子终态清理：仅 parsing 阶段遇 MineruTaskTerminalError 才清空 task_id 与指纹。"""
    if current_stage == "parsing" and isinstance(exc, MineruTaskTerminalError):
        return {"mineru_task_id": None, "mineru_task_fingerprint": None}
    return {}


def _failure_update_kwargs(current_stage: str, exc: BaseException) -> Dict[str, Any]:
    """写入失败态时的附加字段：parsing 阶段失败一律清空 parsing_substage。"""
    extra = _failure_extra_kwargs(current_stage, exc)
    if current_stage == "parsing":
        return {**extra, "parsing_substage": None}
    return extra


async def _parse_file_with_stream_progress(
    file_path: str,
    file_content_bytes: bytes | Path | str | None,
    file_id: str,
    session: AsyncSession,
    parser: str | None = None,
    run_version: int | None = None,
    force_reparse: bool = False,
    defer_remote_polling: bool = False,
) -> AsyncGenerator[tuple[str, Any], None]:
    """执行 parse_file 并在异步轮询期间转发 parsing_progress SSE 事件。"""
    progress_queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()

    async def _on_progress(task_id: str, task_status: str) -> None:
        await progress_queue.put((task_id, task_status))

    async def _runner() -> tuple[str, str]:
        try:
            sig = inspect.signature(parse_file)
            has_varkw = any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in sig.parameters.values()
            )
            extra_kwargs: Dict[str, Any] = {}
            if "on_progress" in sig.parameters or has_varkw:
                extra_kwargs["on_progress"] = _on_progress
            if run_version is not None and ("run_version" in sig.parameters or has_varkw):
                extra_kwargs["run_version"] = run_version
            if "mark_on_failure" in sig.parameters or has_varkw:
                extra_kwargs["mark_on_failure"] = False
            if force_reparse and ("force_reparse" in sig.parameters or has_varkw):
                extra_kwargs["force_reparse"] = True
            if "return_parsed_middle" in sig.parameters or has_varkw:
                extra_kwargs["return_parsed_middle"] = True
            if "return_page_mapping" in sig.parameters or has_varkw:
                extra_kwargs["return_page_mapping"] = True
            if defer_remote_polling and ("defer_remote_polling" in sig.parameters or has_varkw):
                extra_kwargs["defer_remote_polling"] = True
            return await parse_file(
                file_path,
                file_content_bytes,
                file_id,
                session,
                parser=parser,
                **extra_kwargs,
            )
        finally:
            await progress_queue.put(None)

    task = asyncio.create_task(_runner())
    try:
        while True:
            item = await progress_queue.get()
            if item is None:
                break
            task_id, task_status = item
            yield (
                "event",
                _sse_event(
                    "parsing_progress",
                    {
                        "file_id": file_id,
                        "stage": "parsing",
                        "task_id": task_id,
                        "task_status": task_status,
                        "message": f"MinerU 解析状态: {task_status}",
                    },
                ),
            )
        result = await task
        yield ("result", result)
    except BaseException:
        if not task.done():
            task.cancel()
        with anyio.move_on_after(_STREAM_FINALIZE_TIMEOUT, shield=True) as scope:
            await asyncio.gather(task, return_exceptions=True)
        if scope.cancelled_caught:
            logger.warning(
                "关闭解析进度子任务超时: file_id={}, task_done={}",
                file_id,
                task.done(),
            )
        raise


_RETRY_STAGES = ("parsing", "tableing", "chunking", "embedding", "extracting", "analyzing")


_MILVUS_CLEANUP_STAGES: frozenset[str] = frozenset(
    {"parsing", "tableing", "chunking", "embedding"}
)

_STAGE_DELETE_MODELS: Dict[str, tuple[Any, ...]] = {
    "parsing": (AnalysisResult, ExtractionResult, FileChunk, FileTable, FileContent),
    "tableing": (AnalysisResult, ExtractionResult, FileChunk, FileTable),
    "chunking": (AnalysisResult, ExtractionResult, FileChunk),
    "embedding": (AnalysisResult, ExtractionResult),
    "extracting": (AnalysisResult, ExtractionResult),
    "analyzing": (AnalysisResult,),
}


def _stage_time_reset_values(stage: str) -> Dict[str, None]:
    """retry 清理用：该阶段及下游所有阶段的 start/end 时间戳置空，避免旧时间残留导致耗时统计错乱。"""
    idx = _RETRY_STAGES.index(stage)
    return {
        f"{prefix}_{s}_time": None
        for s in _RETRY_STAGES[idx:]
        for prefix in ("start", "end")
    }


def _stage_run_kwargs(
    config_snapshot: dict | None,
    run_version: int | None,
) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if config_snapshot is not None:
        kwargs["config_snapshot"] = config_snapshot
    if run_version is not None:
        kwargs["run_version"] = int(run_version)
    return kwargs


def _version_kwarg(run_version: int | None) -> Dict[str, Any]:
    return {"run_version": int(run_version)} if run_version is not None else {}


async def _resolve_initial_run_state(
    session: AsyncSession,
    file_id: str,
    run_version: int | None,
    frozen_config_snapshot: dict | None,
) -> tuple[int | None, dict | None]:
    """解析执行版本与冻结配置快照（未传时兼容回退读 DB）。"""
    file_row = (
        await session.execute(select(File).where(File.file_id == file_id))
    ).scalar_one_or_none()
    if run_version is not None:
        if file_row is None:
            raise StaleRunError(file_id, int(run_version), None)
        actual_ver = getattr(file_row, "run_version", None)
        if actual_ver is not None and int(actual_ver) != int(run_version):
            raise StaleRunError(file_id, int(run_version), int(actual_ver))
        effective_version: int | None = int(run_version)
    else:
        raw_ver = getattr(file_row, "run_version", None) if file_row is not None else None
        effective_version = int(raw_ver) if isinstance(raw_ver, int) else None

    effective_snapshot = (
        frozen_config_snapshot
        if frozen_config_snapshot is not None
        else (getattr(file_row, "config_snapshot", None) if file_row is not None else None)
    )
    return effective_version, effective_snapshot


async def _update_file_for_run(
    session: AsyncSession,
    file_id: str,
    run_version: int | None,
    **values: Any,
) -> None:
    """带执行版本守卫的 files 表更新；版本不匹配或文件被删立即回滚并抛 StaleRunError。"""
    conditions = [File.file_id == file_id]
    if run_version is not None:
        conditions.append(File.run_version == int(run_version))
    result = await session.execute(update(File).where(*conditions).values(**values))
    if run_version is not None and (getattr(result, "rowcount", None) == 0):
        actual = (
            await session.execute(
                select(File.run_version).where(File.file_id == file_id)
            )
        ).scalar_one_or_none()
        if actual is None or int(actual) != int(run_version):
            await session.rollback()
            raise StaleRunError(
                file_id,
                int(run_version),
                None if actual is None else int(actual),
            )
    await session.commit()


async def _commit_pipeline_complete(
    session: AsyncSession,
    file_id: str,
    run_version: int | None,
) -> None:
    """管线完成态唯一原子提交：带 run_version 栅栏，释放租约并清空 error。"""
    conditions = [File.file_id == file_id]
    if run_version is not None:
        conditions.append(File.run_version == int(run_version))
    result = await session.execute(
        update(File)
        .where(*conditions)
        .values(
            progress="complete",
            end_analyzing_time=datetime.now(),
            lease_owner=None,
            lease_expires_at=None,
            retry_from_stage=None,
            last_stable_progress="complete",
            error=None,
        )
    )
    if run_version is not None and (getattr(result, "rowcount", None) == 0):
        await session.rollback()
        raise StaleRunError(
            file_id,
            int(run_version),
            None,
            message=(
                f"完成态提交未命中有效执行版本: file_id={file_id}, "
                f"run_version={run_version}"
            ),
        )
    await session.commit()


async def _emit_extraction_stage_done_callback(
    callback_url: str | None,
    file_id: str,
    extraction_summary: Dict[str, Any] | None,
) -> None:
    """在 end_extracting_time 提交后发送 extracting stage_done 回调。"""
    try:
        await notify_callback(
            callback_url,
            file_id,
            "extracting",
            event="stage_done",
            data=extraction_summary,
        )
    except Exception as exc:
        logger.warning(
            "提取完成 stage_done 回调失败（不影响主流程）: file_id={}, error={}",
            file_id,
            _format_exception(exc),
        )


async def _emit_completion_callbacks(
    callback_url: str | None,
    file_id: str,
    analysis_summary: Dict[str, Any] | None,
) -> None:
    """在 complete 终态原子提交后发送 analyzing stage_done 与 complete 回调。

    普通异常仅记录日志，绝不影响已完成终态；CancelledError 保持向上传播。
    """
    try:
        await notify_callback(
            callback_url,
            file_id,
            "analyzing",
            event="stage_done",
            data=analysis_summary,
        )
    except Exception as exc:
        logger.warning(
            "完成态 analyzing stage_done 回调失败（不影响 complete 终态）: file_id={}, error={}",
            file_id,
            _format_exception(exc),
        )
    try:
        await notify_callback(callback_url, file_id, "complete")
    except Exception as exc:
        logger.warning(
            "完成态 complete 回调失败（不影响 complete 终态）: file_id={}, error={}",
            file_id,
            _format_exception(exc),
        )


async def _prepare_retry_transaction(
    session: AsyncSession,
    file_id: str,
    stage: str,
    run_version: int | None,
    frozen_config_snapshot: dict | None,
    *,
    parser: str | None = None,
    force_reparse: bool = False,
) -> tuple[int | None, dict | None, FileContent | None, List[Dict[str, Any]], str]:
    """单事务原子执行：校验 run_version + 前置数据校验 + 按序删下游表 + 重置时间戳 + 切换 progress。

    若前置校验失败或版本过期，直接抛出异常且不删除任何既有数据。
    """
    if stage not in _STAGE_DELETE_MODELS:
        raise ValueError(f"无效的阶段: {stage}")

    # 1) 锁定 files 行并校验 run_version
    file_row = (
        await session.execute(
            select(File).where(File.file_id == file_id).with_for_update()
        )
    ).scalar_one_or_none()

    if run_version is not None:
        if file_row is None:
            await session.rollback()
            raise StaleRunError(file_id, int(run_version), None)
        actual_ver = getattr(file_row, "run_version", None)
        if actual_ver is None or int(actual_ver) != int(run_version):
            await session.rollback()
            raise StaleRunError(
                file_id,
                int(run_version),
                None if actual_ver is None else int(actual_ver),
            )
        effective_version: int | None = int(run_version)
    else:
        raw_ver = getattr(file_row, "run_version", None) if file_row is not None else None
        effective_version = int(raw_ver) if isinstance(raw_ver, int) else None

    effective_snapshot = (
        frozen_config_snapshot
        if frozen_config_snapshot is not None
        else (getattr(file_row, "config_snapshot", None) if file_row is not None else None)
    )
    orig_name = (
        (getattr(file_row, "file_name", None) if file_row is not None else None)
        or f"{file_id}.pdf"
    )
    mineru_task_id = (
        getattr(file_row, "mineru_task_id", None) if file_row is not None else None
    )
    mineru_task_fingerprint = (
        getattr(file_row, "mineru_task_fingerprint", None) if file_row is not None else None
    )
    has_mineru_task = isinstance(mineru_task_id, str) and bool(mineru_task_id.strip())
    has_mineru_fp = (
        isinstance(mineru_task_fingerprint, str) and bool(mineru_task_fingerprint.strip())
    )

    # 2) 前置数据校验（必须在任何 DELETE 之前完成）
    file_content: FileContent | None = None
    if stage == "parsing":
        from utils import vl_client as _vl_client_for_retry

        pdf_file = _vl_client_for_retry.pdf_path(file_id)
        if not pdf_file.exists():
            can_resume = False
            if has_mineru_task and has_mineru_fp and not force_reparse:
                cfg = get_config().mineru
                type_cfg = await get_file_type_runtime_config(file_id, session)
                effective_parser = resolve_effective_parser(
                    parser or getattr(file_row, "parser", None),
                    getattr(type_cfg, "default_parser", None),
                )
                is_async_mineru = (
                    effective_parser == "mineru"
                    and (getattr(cfg, "request_mode", "sync") or "sync").strip().lower() == "async"
                )
                if is_async_mineru:
                    current_fp = compute_mineru_task_fingerprint(
                        cfg.base_url,
                        cfg.backend,
                        getattr(type_cfg, "max_parse_pages", None),
                    )
                    can_resume = mineru_task_fingerprint.strip() == current_fp
            if not can_resume:
                await session.rollback()
                raise FileNotFoundError("原始 PDF 文件不存在或已被清理，且无参数指纹匹配的 MinerU 任务可续接，请重新上传")
    elif stage in ("tableing", "chunking"):
        file_content = (
            await session.execute(
                select(FileContent).where(FileContent.file_id == file_id)
            )
        ).scalar_one_or_none()
        if not file_content:
            await session.rollback()
            raise ValueError(f"缺少文件内容，无法从 {stage} 阶段开始")
    elif stage == "embedding":
        has_chunk = (
            await session.execute(
                select(FileChunk.chunk_id).where(FileChunk.file_id == file_id).limit(1)
            )
        ).scalar_one_or_none()
        if not has_chunk:
            await session.rollback()
            raise ValueError("缺少分块数据，无法从 embedding 阶段开始")

    # 提前读取后续阶段所需上游数据
    tables: List[Dict[str, Any]] = []
    if stage == "chunking":
        tables_orm = (
            await session.execute(select(FileTable).where(FileTable.file_id == file_id))
        ).scalars().all()
        tables = [
            {
                "file_id": t.file_id,
                "table_index": t.table_index,
                "total_table": t.total_table,
                "table_name": t.table_name,
                "table_content": t.table_content,
                "page_num": t.page_num or "",
            }
            for t in tables_orm
        ]

    # 3) 按固定顺序删除目标阶段及下游 DB 表
    for model_cls in _STAGE_DELETE_MODELS[stage]:
        await session.execute(delete(model_cls).where(model_cls.file_id == file_id))

    # 4) 同一事务重置对应 start/end 时间戳并切换 progress = target_stage, error = None
    reset_values: Dict[str, Any] = _stage_time_reset_values(stage)
    reset_values["progress"] = stage
    reset_values["error"] = None
    update_conds = [File.file_id == file_id]
    if effective_version is not None:
        update_conds.append(File.run_version == int(effective_version))
    update_res = await session.execute(
        update(File).where(*update_conds).values(**reset_values)
    )
    if effective_version is not None and (getattr(update_res, "rowcount", None) == 0):
        actual = (
            await session.execute(
                select(File.run_version).where(File.file_id == file_id)
            )
        ).scalar_one_or_none()
        if actual is None or int(actual) != int(effective_version):
            await session.rollback()
            raise StaleRunError(
                file_id,
                int(effective_version),
                None if actual is None else int(actual),
            )

    await session.commit()
    return effective_version, effective_snapshot, file_content, tables, orig_name


_DEFAULT_MILVUS_CLS = MilvusClient


def _cleanup_milvus_sync(file_id: str) -> None:
    # 生产路径统一走 get_milvus_client() 单例；仅在历史单测 monkeypatch 替换类对象时兼容回退。
    cls = MilvusClient
    if cls is not _DEFAULT_MILVUS_CLS:
        client = cls()
        client.connect()
        client.delete_by_file_id(file_id)
        return
    get_milvus_client().delete_by_file_id(file_id)


async def _cleanup_milvus_after_prepare(
    file_id: str,
    stage: str,
    session: AsyncSession | None = None,
) -> None:
    """事务提交后异步清理 Milvus（仅在向量相关阶段且类型启用向量化时触发）。"""
    if stage not in _MILVUS_CLEANUP_STAGES:
        return
    try:
        if session is not None:
            type_cfg = await get_file_type_runtime_config(file_id, session)
            if not type_cfg.enable_embedding:
                logger.debug(
                    "跳过 Milvus 清理（文档类型未启用向量化）: file_id={}, type_id={}, stage={}",
                    file_id,
                    type_cfg.type_id,
                    stage,
                )
                return
        if MilvusClient is not _DEFAULT_MILVUS_CLS:
            await run_in_milvus_executor(_cleanup_milvus_sync, file_id)
            return
        client = await run_in_milvus_executor(get_milvus_client)
        adelete = getattr(client, "adelete_by_file_id", None)
        if callable(adelete):
            await adelete(file_id)
        else:
            await run_in_milvus_executor(client.delete_by_file_id, file_id)
    except Exception as exc:
        logger.warning(
            "Milvus 清理失败（重试 DB 事务已提交，继续执行）: file_id={}, stage={}, error={}",
            file_id,
            stage,
            exc,
        )


_STREAM_FINALIZE_TIMEOUT = 3.0


async def _finalize_aborted_stream(
    session: AsyncSession,
    file_id: str,
    stage: str,
    exc: BaseException,
    run_version: int | None,
) -> None:
    """在原任务上下文内带 shield 与短超时收尾中断的流式管线，绝不 yield。"""
    del session  # 收尾写库使用独立短会话，避免阻塞在共享会话上
    extra = {"parsing_substage": None} if stage == "parsing" else {}
    await mark_file_failed_shielded(
        file_id,
        f"{stage}_failed",
        exc,
        run_version=run_version,
        timeout=_STREAM_FINALIZE_TIMEOUT,
        **extra,
    )
    if stage == "parsing":
        notify_remote_slot_released()


@with_model_config
async def run_pipeline_stream(
    file_id: str,
    file_path: str,
    file_content_bytes: bytes | Path | str | None,
    session: AsyncSession,
    parser: str | None = None,
    run_version: int | None = None,
    frozen_config_snapshot: dict | None = None,
    deferred_holder: dict[str, Any] | None = None,
) -> AsyncGenerator[str, None]:
    """流式文件处理管线，每个阶段完成后 yield SSE 事件。

    事件类型：
    - parsing: MinerU 解析完成
    - content_saved: MD 存储完成
    - md_content: MD 文档内容（包含完整 MD 文本）
    - tableing_start: AI 校验表格名称开始
    - tableing: AI 校验表格名称完成
    - chunking: 分块完成
    - chunks_saved: 分块存储完成
    - embedding: 向量化完成
    - milvus_submitted: Milvus 提交完成
    - tasks_loaded: 获取提取/分析任务完成
    - field_extracted: 单个字段提取完成（每个字段独立发送）
    - extraction: 全部关键词提取完成
    - rule_analyzed: 单条规则分析完成（每条规则独立发送）
    - analysis: 全部逻辑分析完成
    - complete: 全部完成
    - error: 发生错误
    """
    logger.info("开始流式处理管线: {}", file_id)
    current_stage = "parsing"
    completed = False
    finalized = False
    abort_exc: BaseException | None = None
    effective_run_version = run_version
    effective_snapshot = frozen_config_snapshot

    try:
        effective_run_version, effective_snapshot = await _resolve_initial_run_state(
            session, file_id, run_version, frozen_config_snapshot
        )
        # ── 阶段 1: MinerU 解析 ──────────────────────────────────────
        yield _sse_event("parsing_start", {
            "file_id": file_id,
            "stage": "parsing_start",
            "message": "开始 MinerU 解析",
        })

        content, middle_json_str, middle_json_obj, precomputed_page_mapping = "", "", None, None
        deferred_parse: DeferredRemoteParsing | None = None
        async with contextlib.aclosing(
            _parse_file_with_stream_progress(
                file_path, file_content_bytes, file_id, session, parser=parser,
                run_version=effective_run_version,
                defer_remote_polling=(deferred_holder is not None),
            )
        ) as parse_stream:
            async for kind, payload in parse_stream:
                if kind == "event":
                    yield payload
                elif isinstance(payload, DeferredRemoteParsing):
                    deferred_parse = payload
                else:
                    content, middle_json_str, middle_json_obj, precomputed_page_mapping = (
                        _unpack_parse_result(payload)
                    )
        if deferred_parse is not None:
            if deferred_holder is not None:
                deferred_holder["deferred"] = deferred_parse
            finalized = True
            yield _sse_event("parsing_progress", {
                "file_id": file_id,
                "stage": "parsing",
                "task_id": deferred_parse.task_id,
                "task_status": "remote_polling",
                "parsing_substage": "remote_polling",
                "message": "MinerU 异步任务已提交，等待后台轮询完成",
            })
            return
        page_mapping = await _resolve_page_mapping_async(
            file_id,
            content,
            middle_json_str,
            middle_json_obj,
            precomputed_page_mapping,
        )
        middle_json_obj = None
        precomputed_page_mapping = None
        yield _sse_event("parsing", {
            "file_id": file_id,
            "stage": "parsing",
            "message": "文档解析完成",
            "content_length": len(content),
        })

        # 存储 MD 到数据库
        await save_file_content(
            file_id, content, session, middle_json=middle_json_str,
            page_mapping=page_mapping, **_version_kwarg(effective_run_version),
        )
        yield _sse_event("content_saved", {
            "file_id": file_id,
            "stage": "content_saved",
            "message": "MD 内容已存储",
        })

        # 发送 MD 文档内容事件
        yield _sse_event("md_content", {
            "file_id": file_id,
            "stage": "md_content",
            "message": "MD 文档内容",
            "content": content,
        })

        # ── 阶段 2: AI 校验表格名称 ───────────────────────────────
        current_stage = "tableing"
        yield _sse_event("tableing_start", {
            "file_id": file_id,
            "stage": "tableing_start",
            "message": "开始 AI 校验表格名称",
        })

        await _update_file_for_run(
            session, file_id, effective_run_version,
            progress="tableing", start_tableing_time=datetime.now(), error=None,
        )

        tables = await parse_tables(content, file_id, page_mapping=page_mapping)
        await save_tables(tables, session, **_version_kwarg(effective_run_version))

        await _update_file_for_run(
            session, file_id, effective_run_version,
            end_tableing_time=datetime.now(),
        )

        yield _sse_event("tableing", {
            "file_id": file_id,
            "stage": "tableing",
            "message": "AI 校验表格名称完成",
            "table_count": len(tables),
        })

        # ── 阶段 3: 分块 ──────────────────────────────────────────
        current_stage = "chunking"
        yield _sse_event("chunking_start", {
            "file_id": file_id,
            "stage": "chunking_start",
            "message": "开始分块",
        })

        await _update_file_for_run(
            session, file_id, effective_run_version,
            progress="chunking", start_chunking_time=datetime.now(), error=None,
        )

        chunks = await chunk_content(file_id, content, tables, session, page_mapping=page_mapping)
        yield _sse_event("chunking", {
            "file_id": file_id,
            "stage": "chunking",
            "message": "分块完成",
            "chunk_count": len(chunks),
        })

        yield _sse_event("chunks_saving", {
            "file_id": file_id,
            "stage": "chunks_saving",
            "message": "开始存储分块到数据库",
        })

        await save_chunks(chunks, session, **_version_kwarg(effective_run_version))
        yield _sse_event("chunks_saved", {
            "file_id": file_id,
            "stage": "chunks_saved",
            "message": "分块已存储到数据库",
        })

        await _update_file_for_run(
            session, file_id, effective_run_version,
            end_chunking_time=datetime.now(),
        )

        # ── 阶段 4: 向量化 ────────────────────────────────────────
        current_stage = "embedding"
        yield _sse_event("embedding_start", {
            "file_id": file_id,
            "stage": "embedding_start",
            "message": "开始向量化",
        })

        type_cfg = await get_file_type_runtime_config(file_id, session)
        embedding_started_at = datetime.now()
        await _update_file_for_run(
            session, file_id, effective_run_version,
            progress="embedding",
            start_embedding_time=embedding_started_at,
            error=None,
        )

        if not type_cfg.enable_embedding:
            logger.info(
                "{}: file_id={}, type_id={}",
                EMBEDDING_DISABLED_MESSAGE,
                file_id,
                type_cfg.type_id,
            )
            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_embedding_time=datetime.now(),
            )
            yield _sse_event("embedding_skipped", {
                "file_id": file_id,
                "stage": "embedding_skipped",
                "message": EMBEDDING_DISABLED_MESSAGE,
            })
        else:
            sub_chunks, embeddings = await embed_chunks(chunks)
            yield _sse_event("embedding", {
                "file_id": file_id,
                "stage": "embedding",
                "message": "向量化完成",
                "embedding_count": len(embeddings),
            })

            yield _sse_event("milvus_submitting", {
                "file_id": file_id,
                "stage": "milvus_submitting",
                "message": "开始提交向量到 Milvus",
            })

            await assert_run_active(session, file_id, effective_run_version)
            await submit_to_milvus(sub_chunks, embeddings)
            yield _sse_event("milvus_submitted", {
                "file_id": file_id,
                "stage": "milvus_submitted",
                "message": "向量已提交到 Milvus",
            })

            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_embedding_time=datetime.now(),
            )

        # ── 阶段 5: 字段提取 ──────────────────────────────────────
        current_stage = "extracting"
        yield _sse_event("tasks_loading", {
            "file_id": file_id,
            "stage": "tasks_loading",
            "message": "开始获取关键词提取及逻辑分析任务",
        })

        await _update_file_for_run(
            session, file_id, effective_run_version,
            progress="extracting", start_extracting_time=datetime.now(), error=None,
        )

        # 获取提取/分析任务信息
        yield _sse_event("tasks_loaded", {
            "file_id": file_id,
            "stage": "tasks_loaded",
            "message": "已获取关键词提取及逻辑分析任务",
        })

        yield _sse_event("extraction_start", {
            "file_id": file_id,
            "stage": "extraction_start",
            "message": "开始关键词提取",
        })

        # 使用流式版本，每提取完一个字段发送一个事件
        async with contextlib.aclosing(
            run_extraction_stream(
                file_id,
                session,
                emit_stage_done=False,
                **_stage_run_kwargs(effective_snapshot, effective_run_version),
            )
        ) as extraction_stream:
            async for field_result in extraction_stream:
                yield _sse_event("field_extracted", {
                    "file_id": file_id,
                    "stage": "field_extracted",
                    "message": f"字段提取完成: {field_result.get('field_name', '')}",
                    "field_id": field_result.get("field_id"),
                    "field_name": field_result.get("field_name"),
                    "extracted_value": field_result.get("extracted_value"),
                    "reason": field_result.get("reason"),
                    "success": field_result.get("success"),
                    "current": field_result.get("current"),
                    "total": field_result.get("total"),
                })

        await _update_file_for_run(
            session, file_id, effective_run_version,
            end_extracting_time=datetime.now(),
        )

        yield _sse_event("extraction", {
            "file_id": file_id,
            "stage": "extraction",
            "message": "关键词提取完成",
        })

        # ── 阶段 6: 逻辑分析 ──────────────────────────────────────
        current_stage = "analyzing"
        yield _sse_event("analysis_start", {
            "file_id": file_id,
            "stage": "analysis_start",
            "message": "开始逻辑分析",
        })

        await _update_file_for_run(
            session, file_id, effective_run_version,
            progress="analyzing", start_analyzing_time=datetime.now(), error=None,
        )

        # 使用流式版本，每分析完一条规则发送一个事件
        async with contextlib.aclosing(
            run_analysis_stream(
                file_id,
                session,
                emit_stage_done=False,
                mark_complete=False,
                **_stage_run_kwargs(effective_snapshot, effective_run_version),
            )
        ) as analysis_stream:
            async for rule_result in analysis_stream:
                yield _sse_event("rule_analyzed", {
                    "file_id": file_id,
                    "stage": "rule_analyzed",
                    "message": f"规则分析完成: {rule_result.get('rule_name', '')}",
                    "rule_id": rule_result.get("rule_id"),
                    "rule_name": rule_result.get("rule_name"),
                    "rule_type": rule_result.get("rule_type"),
                    "result_value": rule_result.get("result_value"),
                    "input_values": rule_result.get("input_values"),
                    "reason": rule_result.get("reason"),
                    "success": rule_result.get("success"),
                    "current": rule_result.get("current"),
                    "total": rule_result.get("total"),
                })

        await _commit_pipeline_complete(session, file_id, effective_run_version)
        completed = True

    except StaleRunError as e:
        finalized = True
        logger.warning(
            "执行版本已失效，静默退出流式管线: file_id={}, stage={}, error={}",
            file_id, current_stage, e,
        )
        return
    except (asyncio.CancelledError, GeneratorExit) as e:
        abort_exc = e
        raise
    except Exception as e:
        if completed:
            raise
        finalized = True
        logger.error("流式处理管线失败: {}, error={}", file_id, _format_exception(e))
        await mark_file_failed_with_retry(
            None, file_id, f"{current_stage}_failed", e,
            run_version=effective_run_version,
            **_failure_update_kwargs(current_stage, e),
        )
        yield _sse_event("error", {
            "file_id": file_id,
            "stage": "error",
            "message": _format_exception(e),
        })
        return
    finally:
        # 绝不在 finally / GeneratorExit 中 yield；StaleRunError 与已完成态绝不标记失败
        if not completed and not finalized:
            await _finalize_aborted_stream(
                session,
                file_id,
                current_stage,
                abort_exc or asyncio.CancelledError("流式连接关闭，管线已中断"),
                effective_run_version,
            )

    # 终态已原子提交，独立于失败标记分支之外发送完成事件
    yield _sse_event("analysis", {
        "file_id": file_id,
        "stage": "analysis",
        "message": "逻辑分析完成",
    })
    yield _sse_event("complete", {
        "file_id": file_id,
        "stage": "complete",
        "message": "文件处理完成",
    })

    logger.info("流式处理管线完成: {}", file_id)


async def _run_downstream_from_tableing(
    file_id: str,
    content: str,
    page_mapping: list,
    session: AsyncSession,
    *,
    callback_url: str | None = None,
    callback_mode: str | None = None,
    effective_snapshot: dict | None = None,
    effective_run_version: int | None = None,
    stage_state: dict[str, str] | None = None,
) -> tuple[str, Dict[str, Any] | None]:
    """执行 tableing → chunking → embedding → extracting → analyzing → complete。

    返回 `(final_stage, analysis_summary)`；调用方负责统一异常处理与终态回调。
    若传入 `stage_state`，每个阶段入口会实时写入 `stage_state["stage"]`，
    确保中途抛出异常或取消时外层能准确归因到当前阶段而非停留在 `parsing`。
    """
    def _enter_stage(stage_name: str) -> str:
        if stage_state is not None:
            stage_state["stage"] = stage_name
        return stage_name

    # ── 阶段 2: AI 校验表格名称 ───────────────────────────────
    current_stage = _enter_stage("tableing")
    await _update_file_for_run(
        session, file_id, effective_run_version,
        progress="tableing", start_tableing_time=datetime.now(), error=None,
    )

    await notify_callback(callback_url, file_id, "tableing")
    tables = await parse_tables(content, file_id, page_mapping=page_mapping)
    await save_tables(tables, session, **_version_kwarg(effective_run_version))

    await _update_file_for_run(
        session, file_id, effective_run_version,
        end_tableing_time=datetime.now(),
    )

    await notify_callback(
        callback_url,
        file_id,
        "tableing",
        event="stage_done",
        data={"total": len(tables), "tables": tables},
    )

    # ── 阶段 3: 分块 ──────────────────────────────────────────
    current_stage = _enter_stage("chunking")
    await _update_file_for_run(
        session, file_id, effective_run_version,
        progress="chunking", start_chunking_time=datetime.now(), error=None,
    )

    await notify_callback(callback_url, file_id, "chunking")
    chunks = await chunk_content(file_id, content, tables, session, page_mapping=page_mapping)
    await save_chunks(chunks, session, **_version_kwarg(effective_run_version))

    await _update_file_for_run(
        session, file_id, effective_run_version,
        end_chunking_time=datetime.now(),
    )

    await notify_callback(
        callback_url,
        file_id,
        "chunking",
        event="stage_done",
        data={"total": len(chunks), "chunks": chunks},
    )

    # ── 阶段 4: 向量化 ────────────────────────────────────────
    current_stage = _enter_stage("embedding")
    type_cfg = await get_file_type_runtime_config(file_id, session)
    await _update_file_for_run(
        session, file_id, effective_run_version,
        progress="embedding", start_embedding_time=datetime.now(), error=None,
    )

    await notify_callback(callback_url, file_id, "embedding")
    if not type_cfg.enable_embedding:
        logger.info(
            "{}: file_id={}, type_id={}",
            EMBEDDING_DISABLED_MESSAGE,
            file_id,
            type_cfg.type_id,
        )
        await _update_file_for_run(
            session, file_id, effective_run_version,
            end_embedding_time=datetime.now(),
        )
    else:
        sub_chunks, embeddings = await embed_chunks(chunks)
        await assert_run_active(session, file_id, effective_run_version)
        await submit_to_milvus(sub_chunks, embeddings)

        await _update_file_for_run(
            session, file_id, effective_run_version,
            end_embedding_time=datetime.now(),
        )

    # embedding stage_done 不携带数据，仅作完成信号
    await notify_callback(callback_url, file_id, "embedding", event="stage_done")

    # ── 阶段 5: 字段提取 ──────────────────────────────────────
    current_stage = _enter_stage("extracting")
    await _update_file_for_run(
        session, file_id, effective_run_version,
        progress="extracting", start_extracting_time=datetime.now(), error=None,
    )

    await notify_callback(callback_url, file_id, "extracting")
    extraction_summary = await run_extraction(
        file_id,
        session,
        callback_url=callback_url,
        callback_mode=callback_mode,
        emit_stage_done=False,
        **_stage_run_kwargs(effective_snapshot, effective_run_version),
    )

    await _update_file_for_run(
        session, file_id, effective_run_version,
        end_extracting_time=datetime.now(),
    )

    await _emit_extraction_stage_done_callback(
        callback_url, file_id, extraction_summary
    )

    # ── 阶段 6: 逻辑分析 ──────────────────────────────────────
    current_stage = _enter_stage("analyzing")
    await _update_file_for_run(
        session, file_id, effective_run_version,
        progress="analyzing", start_analyzing_time=datetime.now(), error=None,
    )

    await notify_callback(callback_url, file_id, "analyzing")
    analysis_summary = await run_analysis(
        file_id,
        session,
        callback_url=callback_url,
        callback_mode=callback_mode,
        emit_stage_done=False,
        mark_complete=False,
        **_stage_run_kwargs(effective_snapshot, effective_run_version),
    )

    await _commit_pipeline_complete(session, file_id, effective_run_version)
    return current_stage, analysis_summary


async def persist_remote_parsing_result(
    file_id: str,
    content: str,
    middle_json_str: str,
    page_mapping: list,
    session: AsyncSession,
    *,
    callback_url: str | None = None,
    run_version: int | None = None,
    frozen_config_snapshot: dict | None = None,
) -> tuple[int | None, dict | None]:
    """落库异步 MinerU 解析结果、清空 parsing_substage 释放远端名额并发送 parsing stage_done 回调。"""
    effective_run_version, effective_snapshot = await _resolve_initial_run_state(
        session, file_id, run_version, frozen_config_snapshot
    )
    await _update_file_for_run(
        session,
        file_id,
        effective_run_version,
        end_parsing_time=datetime.now(),
        retry_from_stage="tableing",
    )
    await save_file_content(
        file_id,
        content,
        session,
        middle_json=middle_json_str,
        page_mapping=page_mapping,
        **_version_kwarg(effective_run_version),
    )
    await notify_callback(
        callback_url,
        file_id,
        "parsing",
        event="stage_done",
        data={
            "content": content,
            "middle_json": middle_json_str,
            "page_mapping": page_mapping,
        },
    )
    return effective_run_version, effective_snapshot


@with_model_config
async def resume_pipeline_from_tableing(
    file_id: str,
    content: str,
    middle_json_str: str,
    page_mapping: list,
    session: AsyncSession,
    *,
    callback_url: str | None = None,
    callback_mode: str | None = None,
    run_version: int | None = None,
    frozen_config_snapshot: dict | None = None,
    parsing_already_saved: bool = False,
) -> None:
    """后台 MinerU 轮询器拉取完解析结果后，从 tableing 推进至 complete。"""
    stage_state: dict[str, str] = {"stage": "tableing" if parsing_already_saved else "parsing"}
    completed = False
    analysis_summary: Dict[str, Any] | None = None
    effective_run_version = run_version
    effective_snapshot = frozen_config_snapshot
    try:
        if parsing_already_saved:
            effective_run_version, effective_snapshot = await _resolve_initial_run_state(
                session, file_id, run_version, frozen_config_snapshot
            )
        else:
            effective_run_version, effective_snapshot = await persist_remote_parsing_result(
                file_id,
                content,
                middle_json_str,
                page_mapping,
                session,
                callback_url=callback_url,
                run_version=run_version,
                frozen_config_snapshot=frozen_config_snapshot,
            )
        _, analysis_summary = await _run_downstream_from_tableing(
            file_id,
            content,
            page_mapping,
            session,
            callback_url=callback_url,
            callback_mode=callback_mode,
            effective_snapshot=effective_snapshot,
            effective_run_version=effective_run_version,
            stage_state=stage_state,
        )
        completed = True
    except StaleRunError as e:
        current_stage = stage_state["stage"]
        logger.warning(
            "执行版本已失效，静默退出异步续接管线: file_id={}, stage={}, error={}",
            file_id, current_stage, e,
        )
        return
    except asyncio.CancelledError as e:
        current_stage = stage_state["stage"]
        if not completed:
            await mark_file_failed_shielded(
                file_id, f"{current_stage}_failed", e,
                run_version=effective_run_version,
                **({"parsing_substage": None} if current_stage == "parsing" else {}),
            )
            if current_stage == "parsing":
                notify_remote_slot_released()
        raise
    except Exception as e:
        if completed:
            raise
        current_stage = stage_state["stage"]
        logger.error("异步续接管线失败: file_id={}, stage={}, error={}", file_id, current_stage, _format_exception(e))
        await mark_file_failed_with_retry(
            None, file_id, f"{current_stage}_failed", e,
            run_version=effective_run_version,
            **_failure_update_kwargs(current_stage, e),
        )
        if current_stage == "parsing":
            notify_remote_slot_released()
        await notify_callback(
            callback_url,
            file_id,
            f"{current_stage}_failed",
            event="stage_failed",
            data={"stage": current_stage, "error": _format_exception(e)},
        )
        raise

    await _emit_completion_callbacks(callback_url, file_id, analysis_summary)
    logger.info("异步续接管线完成: {}", file_id)


@with_model_config
async def run_pipeline(
    file_id: str,
    file_path: str,
    file_content_bytes: bytes | Path | str | None,
    session: AsyncSession,
    callback_url: str | None = None,
    callback_mode: str | None = None,
    parser: str | None = None,
    run_version: int | None = None,
    frozen_config_snapshot: dict | None = None,
    defer_remote_polling: bool = False,
) -> DeferredRemoteParsing | None:
    """完整文件处理管线。

    按顺序执行：
    1. MinerU 解析 + 存 md
    2. AI 校验表格名称
    3. 分块 + 存数据库
    4. 向量化 + 提交 Milvus
    5. 字段提取
    6. 逻辑分析

    Args:
        file_id: 文件 ID。
        file_path: 文件路径/文件名。
        file_content_bytes: 持久化 PDF 路径（Path，推荐）或兼容旧调用方的字节内容。
        session: 数据库会话。
        callback_url: 可选回调地址，每个阶段完成后 POST 状态通知。
        callback_mode: 回调粒度。`simple` 时抽取/分析阶段不发 field_done / rule_done。
    """
    logger.info("开始处理管线: {}", file_id)

    # 失败回调归因用的阶段跟踪,新增阶段时同步更新
    stage_state: dict[str, str] = {"stage": "parsing"}
    completed = False
    analysis_summary: Dict[str, Any] | None = None
    effective_run_version = run_version
    effective_snapshot = frozen_config_snapshot

    try:
        effective_run_version, effective_snapshot = await _resolve_initial_run_state(
            session, file_id, run_version, frozen_config_snapshot
        )
        # ── 阶段 1: 解析 ──────────────────────────────────────────
        await notify_callback(callback_url, file_id, "parsing")
        parse_extra_kwargs: Dict[str, Any] = {
            "mark_on_failure": False,
            **_version_kwarg(effective_run_version),
        }
        if _supports_kwarg(parse_file, "return_parsed_middle"):
            parse_extra_kwargs["return_parsed_middle"] = True
        if _supports_kwarg(parse_file, "return_page_mapping"):
            parse_extra_kwargs["return_page_mapping"] = True
        if defer_remote_polling and _supports_kwarg(parse_file, "defer_remote_polling"):
            parse_extra_kwargs["defer_remote_polling"] = True
        parse_res = await parse_file(
            file_path, file_content_bytes, file_id, session, parser=parser,
            **parse_extra_kwargs,
        )
        if isinstance(parse_res, DeferredRemoteParsing):
            return parse_res
        content, middle_json_str, middle_json_obj, precomputed_page_mapping = (
            _unpack_parse_result(parse_res)
        )
        page_mapping = await _resolve_page_mapping_async(
            file_id,
            content,
            middle_json_str,
            middle_json_obj,
            precomputed_page_mapping,
        )
        middle_json_obj = None
        precomputed_page_mapping = None
        await save_file_content(
            file_id, content, session, middle_json=middle_json_str,
            page_mapping=page_mapping, **_version_kwarg(effective_run_version),
        )

        await notify_callback(
            callback_url,
            file_id,
            "parsing",
            event="stage_done",
            data={
                "content": content,
                "middle_json": middle_json_str,
                "page_mapping": page_mapping,
            },
        )

        _, analysis_summary = await _run_downstream_from_tableing(
            file_id,
            content,
            page_mapping,
            session,
            callback_url=callback_url,
            callback_mode=callback_mode,
            effective_snapshot=effective_snapshot,
            effective_run_version=effective_run_version,
            stage_state=stage_state,
        )
        completed = True

    except StaleRunError as e:
        current_stage = stage_state["stage"]
        logger.warning(
            "执行版本已失效，静默退出管线: file_id={}, stage={}, error={}",
            file_id, current_stage, e,
        )
        return
    except asyncio.CancelledError as e:
        current_stage = stage_state["stage"]
        if not completed:
            await mark_file_failed_shielded(
                file_id, f"{current_stage}_failed", e,
                run_version=effective_run_version,
                **({"parsing_substage": None} if current_stage == "parsing" else {}),
            )
            if current_stage == "parsing":
                notify_remote_slot_released()
        raise
    except Exception as e:
        if completed:
            raise
        current_stage = stage_state["stage"]
        logger.error("处理管线失败: {}, error={}", file_id, _format_exception(e))
        await mark_file_failed_with_retry(
            None, file_id, f"{current_stage}_failed", e,
            run_version=effective_run_version,
            **_failure_update_kwargs(current_stage, e),
        )
        if current_stage == "parsing":
            notify_remote_slot_released()
        await notify_callback(
            callback_url,
            file_id,
            f"{current_stage}_failed",
            event="stage_failed",
            data={"stage": current_stage, "error": _format_exception(e)},
        )
        raise

    await _emit_completion_callbacks(callback_url, file_id, analysis_summary)
    logger.info("处理管线完成: {}", file_id)


@with_model_config
async def run_from_stage_stream(
    file_id: str,
    stage: str,
    session: AsyncSession,
    parser: str | None = None,
    run_version: int | None = None,
    frozen_config_snapshot: dict | None = None,
    force_reparse: bool = False,
    deferred_holder: dict[str, Any] | None = None,
) -> AsyncGenerator[str, None]:
    """从指定阶段重新开始处理（流式版本）。

    Args:
        file_id: 文件 ID。
        stage: 起始阶段 (parsing/tableing/chunking/embedding/extracting/analyzing)。
        session: 数据库会话。
        parser: 仅 stage=parsing 时可选传入，用于切换解析器。

    Yields:
        SSE 事件字符串。
    """
    logger.info("从 {} 阶段流式重新开始: {}", stage, file_id)

    if stage == "table_name_validating":
        stage = "tableing"

    # 阶段顺序和名称映射
    stage_order = ["parsing", "tableing", "chunking", "embedding", "extracting", "analyzing"]
    stage_names = {
        "parsing": "文档解析",
        "tableing": "AI 校验表格名称",
        "chunking": "分块",
        "embedding": "向量化",
        "extracting": "字段提取",
        "analyzing": "逻辑分析",
    }

    # 计算已完成的阶段
    stage_index = stage_order.index(stage)
    completed_stages = stage_order[:stage_index]
    completed_names = [stage_names[s] for s in completed_stages]

    # 发送恢复提示事件
    if completed_names:
        completed_msg = "、".join(completed_names)
        yield _sse_event("resume", {
            "file_id": file_id,
            "stage": "resume",
            "message": f"已完成: {completed_msg}，从「{stage_names[stage]}」阶段继续",
            "completed_stages": completed_stages,
            "resume_stage": stage,
        })
    else:
        yield _sse_event("resume", {
            "file_id": file_id,
            "stage": "resume",
            "message": f"从「{stage_names[stage]}」阶段开始",
            "completed_stages": [],
            "resume_stage": stage,
        })

    current_stage = stage
    completed = False
    finalized = False
    abort_exc: BaseException | None = None
    effective_run_version = run_version
    effective_snapshot = frozen_config_snapshot

    try:
        # 单事务原子完成：校验 run_version + 前置数据校验 + 删除下游 + 重置时间戳 + 切换 progress
        (
            effective_run_version,
            effective_snapshot,
            file_content,
            tables,
            orig_name,
        ) = await _prepare_retry_transaction(
            session, file_id, stage, run_version, frozen_config_snapshot,
            parser=parser, force_reparse=force_reparse,
        )
        page_mapping = file_content.page_mapping if file_content else []

        # 提交后再异步清理 Milvus（仅在需要清理的阶段且类型启用向量化）
        await _cleanup_milvus_after_prepare(file_id, stage, session=session)

        current_stage = stage

        # ── 阶段: 文档解析（支持重试切换解析器） ──────────────────
        if current_stage == "parsing":
            from utils import vl_client as _vl_client_for_retry

            pdf_file = _vl_client_for_retry.pdf_path(file_id)
            pdf_source = pdf_file if pdf_file.exists() else None

            yield _sse_event("parsing_start", {
                "file_id": file_id,
                "stage": "parsing_start",
                "message": "开始文档解析",
            })

            content, middle_json_str, middle_json_obj, precomputed_page_mapping = "", "", None, None
            deferred_parse: DeferredRemoteParsing | None = None
            async with contextlib.aclosing(
                _parse_file_with_stream_progress(
                    orig_name, pdf_source, file_id, session, parser=parser,
                    run_version=effective_run_version,
                    force_reparse=force_reparse,
                    defer_remote_polling=(deferred_holder is not None),
                )
            ) as parse_stream:
                async for kind, payload in parse_stream:
                    if kind == "event":
                        yield payload
                    elif isinstance(payload, DeferredRemoteParsing):
                        deferred_parse = payload
                    else:
                        content, middle_json_str, middle_json_obj, precomputed_page_mapping = (
                            _unpack_parse_result(payload)
                        )
            if deferred_parse is not None:
                if deferred_holder is not None:
                    deferred_holder["deferred"] = deferred_parse
                finalized = True
                yield _sse_event("parsing_progress", {
                    "file_id": file_id,
                    "stage": "parsing",
                    "task_id": deferred_parse.task_id,
                    "task_status": "remote_polling",
                    "parsing_substage": "remote_polling",
                    "message": "MinerU 异步任务已提交，等待后台轮询完成",
                })
                return
            page_mapping = await _resolve_page_mapping_async(
                file_id,
                content,
                middle_json_str,
                middle_json_obj,
                precomputed_page_mapping,
            )
            middle_json_obj = None
            precomputed_page_mapping = None
            yield _sse_event("parsing", {
                "file_id": file_id,
                "stage": "parsing",
                "message": "文档解析完成",
                "content_length": len(content),
            })

            await save_file_content(
                file_id, content, session, middle_json=middle_json_str,
                page_mapping=page_mapping, **_version_kwarg(effective_run_version),
            )
            file_content = SimpleNamespace(file_content=content, page_mapping=page_mapping)
            yield _sse_event("content_saved", {
                "file_id": file_id,
                "stage": "content_saved",
                "message": "MD 内容已存储",
            })
            yield _sse_event("md_content", {
                "file_id": file_id,
                "stage": "md_content",
                "message": "MD 文档内容",
                "content": content,
            })
            current_stage = "tableing"

        # ── 阶段: AI 校验表格名称 ───────────────────────────────
        if current_stage == "tableing":
            if not file_content:
                raise ValueError("缺少文件内容，无法从 tableing 阶段开始")

            content = file_content.file_content

            yield _sse_event("tableing_start", {
                "file_id": file_id,
                "stage": "tableing_start",
                "message": "开始 AI 校验表格名称",
            })

            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="tableing", start_tableing_time=datetime.now(), error=None,
            )

            tables = await parse_tables(content, file_id, page_mapping=page_mapping)
            await save_tables(tables, session, **_version_kwarg(effective_run_version))

            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_tableing_time=datetime.now(),
            )

            yield _sse_event("tableing", {
                "file_id": file_id,
                "stage": "tableing",
                "message": "AI 校验表格名称完成",
                "table_count": len(tables),
            })

            current_stage = "chunking"

        # ── 阶段: 分块 ──────────────────────────────────────────
        if current_stage == "chunking":
            if not file_content:
                raise ValueError("缺少文件内容，无法从 chunking 阶段开始")

            content = file_content.file_content

            yield _sse_event("chunking_start", {
                "file_id": file_id,
                "stage": "chunking_start",
                "message": "开始分块",
            })

            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="chunking", start_chunking_time=datetime.now(), error=None,
            )

            chunks = await chunk_content(file_id, content, tables, session, page_mapping=page_mapping)
            yield _sse_event("chunking", {
                "file_id": file_id,
                "stage": "chunking",
                "message": "分块完成",
                "chunk_count": len(chunks),
            })

            yield _sse_event("chunks_saving", {
                "file_id": file_id,
                "stage": "chunks_saving",
                "message": "开始存储分块到数据库",
            })

            await save_chunks(chunks, session, **_version_kwarg(effective_run_version))
            yield _sse_event("chunks_saved", {
                "file_id": file_id,
                "stage": "chunks_saved",
                "message": "分块已存储到数据库",
            })

            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_chunking_time=datetime.now(),
            )

            current_stage = "embedding"

        # ── 阶段: 向量化 ────────────────────────────────────────
        if current_stage == "embedding":
            # 获取分块
            stmt = select(FileChunk).where(FileChunk.file_id == file_id).order_by(FileChunk.chunk_index)
            result = await session.execute(stmt)
            chunks_orm = result.scalars().all()
            chunks = [
                {
                    "file_id": c.file_id,
                    "chunk_id": c.chunk_id,
                    "chunk_index": c.chunk_index,
                    "total_chunks": c.total_chunks,
                    "chunk_content": c.chunk_content,
                }
                for c in chunks_orm
            ]

            if not chunks:
                raise ValueError("缺少分块数据，无法从 embedding 阶段开始")

            yield _sse_event("embedding_start", {
                "file_id": file_id,
                "stage": "embedding_start",
                "message": "开始向量化",
            })

            type_cfg = await get_file_type_runtime_config(file_id, session)
            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="embedding", start_embedding_time=datetime.now(), error=None,
            )

            if not type_cfg.enable_embedding:
                logger.info(
                    "{}: file_id={}, type_id={}",
                    EMBEDDING_DISABLED_MESSAGE,
                    file_id,
                    type_cfg.type_id,
                )
                await _update_file_for_run(
                    session, file_id, effective_run_version,
                    end_embedding_time=datetime.now(),
                )
                yield _sse_event("embedding_skipped", {
                    "file_id": file_id,
                    "stage": "embedding_skipped",
                    "message": EMBEDDING_DISABLED_MESSAGE,
                })
            else:
                sub_chunks, embeddings = await embed_chunks(chunks)
                yield _sse_event("embedding", {
                    "file_id": file_id,
                    "stage": "embedding",
                    "message": "向量化完成",
                    "embedding_count": len(embeddings),
                })

                yield _sse_event("milvus_submitting", {
                    "file_id": file_id,
                    "stage": "milvus_submitting",
                    "message": "开始提交向量到 Milvus",
                })

                await assert_run_active(session, file_id, effective_run_version)
                await submit_to_milvus(sub_chunks, embeddings)
                yield _sse_event("milvus_submitted", {
                    "file_id": file_id,
                    "stage": "milvus_submitted",
                    "message": "向量已提交到 Milvus",
                })

                await _update_file_for_run(
                    session, file_id, effective_run_version,
                    end_embedding_time=datetime.now(),
                )

            current_stage = "extracting"

        # ── 阶段: 字段提取 ──────────────────────────────────────
        if current_stage == "extracting":
            yield _sse_event("tasks_loading", {
                "file_id": file_id,
                "stage": "tasks_loading",
                "message": "开始获取关键词提取及逻辑分析任务",
            })

            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="extracting", start_extracting_time=datetime.now(), error=None,
            )

            yield _sse_event("tasks_loaded", {
                "file_id": file_id,
                "stage": "tasks_loaded",
                "message": "已获取关键词提取及逻辑分析任务",
            })

            yield _sse_event("extraction_start", {
                "file_id": file_id,
                "stage": "extraction_start",
                "message": "开始关键词提取",
            })

            async with contextlib.aclosing(
                run_extraction_stream(
                    file_id,
                    session,
                    emit_stage_done=False,
                    **_stage_run_kwargs(effective_snapshot, effective_run_version),
                )
            ) as extraction_stream:
                async for field_result in extraction_stream:
                    yield _sse_event("field_extracted", {
                        "file_id": file_id,
                        "stage": "field_extracted",
                        "message": f"字段提取完成: {field_result.get('field_name', '')}",
                        "field_id": field_result.get("field_id"),
                        "field_name": field_result.get("field_name"),
                        "extracted_value": field_result.get("extracted_value"),
                        "reason": field_result.get("reason"),
                        "success": field_result.get("success"),
                        "current": field_result.get("current"),
                        "total": field_result.get("total"),
                    })

            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_extracting_time=datetime.now(),
            )

            yield _sse_event("extraction", {
                "file_id": file_id,
                "stage": "extraction",
                "message": "关键词提取完成",
            })

            current_stage = "analyzing"

        # ── 阶段: 逻辑分析 ──────────────────────────────────────
        if current_stage == "analyzing":
            yield _sse_event("analysis_start", {
                "file_id": file_id,
                "stage": "analysis_start",
                "message": "开始逻辑分析",
            })

            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="analyzing", start_analyzing_time=datetime.now(), error=None,
            )

            async with contextlib.aclosing(
                run_analysis_stream(
                    file_id,
                    session,
                    emit_stage_done=False,
                    mark_complete=False,
                    **_stage_run_kwargs(effective_snapshot, effective_run_version),
                )
            ) as analysis_stream:
                async for rule_result in analysis_stream:
                    yield _sse_event("rule_analyzed", {
                        "file_id": file_id,
                        "stage": "rule_analyzed",
                        "message": f"规则分析完成: {rule_result.get('rule_name', '')}",
                        "rule_id": rule_result.get("rule_id"),
                        "rule_name": rule_result.get("rule_name"),
                        "rule_type": rule_result.get("rule_type"),
                        "result_value": rule_result.get("result_value"),
                        "input_values": rule_result.get("input_values"),
                        "reason": rule_result.get("reason"),
                        "success": rule_result.get("success"),
                        "current": rule_result.get("current"),
                        "total": rule_result.get("total"),
                    })

            await _commit_pipeline_complete(session, file_id, effective_run_version)
            completed = True

    except StaleRunError as e:
        finalized = True
        logger.warning(
            "执行版本已失效，静默退出流式重试管线: file_id={}, stage={}, error={}",
            file_id, current_stage, e,
        )
        return
    except (asyncio.CancelledError, GeneratorExit) as e:
        abort_exc = e
        raise
    except Exception as e:
        if completed:
            raise
        finalized = True
        logger.error("从 {} 阶段流式重新开始失败: {}, error={}", stage, file_id, _format_exception(e))
        await mark_file_failed_with_retry(
            None, file_id, f"{current_stage}_failed", e,
            run_version=effective_run_version,
            **_failure_update_kwargs(current_stage, e),
        )
        yield _sse_event("error", {
            "file_id": file_id,
            "stage": "error",
            "message": _format_exception(e),
        })
        return
    finally:
        # 绝不在 finally / GeneratorExit 中 yield；StaleRunError 与已完成态绝不标记失败
        if not completed and not finalized:
            await _finalize_aborted_stream(
                session,
                file_id,
                current_stage,
                abort_exc or asyncio.CancelledError("流式连接关闭，重试管线已中断"),
                effective_run_version,
            )

    # 终态已原子提交，独立于失败标记分支之外发送完成事件
    yield _sse_event("analysis", {
        "file_id": file_id,
        "stage": "analysis",
        "message": "逻辑分析完成",
    })
    yield _sse_event("complete", {
        "file_id": file_id,
        "stage": "complete",
        "message": "文件处理完成",
    })

    logger.info("从 {} 阶段流式重新开始完成: {}", stage, file_id)


@with_model_config
async def run_from_stage(
    file_id: str, stage: str, session: AsyncSession, callback_url: str | None = None,
    callback_mode: str | None = None,
    parser: str | None = None,
    run_version: int | None = None,
    frozen_config_snapshot: dict | None = None,
    force_reparse: bool = False,
    defer_remote_polling: bool = False,
) -> DeferredRemoteParsing | None:
    """从指定阶段重新开始处理。

    Args:
        file_id: 文件 ID。
        stage: 起始阶段 (parsing/tableing/chunking/embedding/extracting/analyzing)。
        session: 数据库会话。
        callback_url: 可选回调地址，每个阶段完成后 POST 状态通知。
        callback_mode: 回调粒度。`simple` 时抽取/分析阶段不发 field_done / rule_done。
        parser: 仅 stage=parsing 时可选传入，用于切换解析器。
    """
    logger.info("从 {} 阶段重新开始: {}", stage, file_id)

    if stage == "table_name_validating":
        stage = "tableing"

    if stage not in ("parsing", "tableing", "chunking", "embedding", "extracting", "analyzing"):
        raise ValueError(f"无效的阶段: {stage}")

    initial_stage = stage
    # 失败回调归因用的阶段跟踪,新增阶段时同步更新
    current_stage = stage
    completed = False
    analysis_summary: Dict[str, Any] | None = None
    effective_run_version = run_version
    effective_snapshot = frozen_config_snapshot
    try:
        # 单事务原子完成：校验 run_version + 前置数据校验 + 删除下游 + 重置时间戳 + 切换 progress
        (
            effective_run_version,
            effective_snapshot,
            file_content,
            tables,
            orig_name,
        ) = await _prepare_retry_transaction(
            session, file_id, stage, run_version, frozen_config_snapshot,
            parser=parser, force_reparse=force_reparse,
        )
        page_mapping = file_content.page_mapping if file_content else []

        # 提交后再异步清理 Milvus（仅在需要清理的阶段且类型启用向量化）
        await _cleanup_milvus_after_prepare(file_id, stage, session=session)

        # 从指定阶段开始执行
        if stage in ("parsing",):
            current_stage = "parsing"
            from utils import vl_client as _vl_client_for_retry

            pdf_file = _vl_client_for_retry.pdf_path(file_id)
            pdf_source = pdf_file if pdf_file.exists() else None

            await notify_callback(callback_url, file_id, "parsing")
            parse_extra_kwargs: Dict[str, Any] = {
                "mark_on_failure": False,
                "force_reparse": force_reparse,
                **_version_kwarg(effective_run_version),
            }
            if _supports_kwarg(parse_file, "return_parsed_middle"):
                parse_extra_kwargs["return_parsed_middle"] = True
            if _supports_kwarg(parse_file, "return_page_mapping"):
                parse_extra_kwargs["return_page_mapping"] = True
            if defer_remote_polling and _supports_kwarg(parse_file, "defer_remote_polling"):
                parse_extra_kwargs["defer_remote_polling"] = True
            parse_res = await parse_file(
                orig_name, pdf_source, file_id, session, parser=parser,
                **parse_extra_kwargs,
            )
            if isinstance(parse_res, DeferredRemoteParsing):
                return parse_res
            content, middle_json_str, middle_json_obj, precomputed_page_mapping = (
                _unpack_parse_result(parse_res)
            )
            page_mapping = await _resolve_page_mapping_async(
                file_id,
                content,
                middle_json_str,
                middle_json_obj,
                precomputed_page_mapping,
            )
            middle_json_obj = None
            precomputed_page_mapping = None
            await save_file_content(
                file_id, content, session, middle_json=middle_json_str,
                page_mapping=page_mapping, **_version_kwarg(effective_run_version),
            )
            file_content = SimpleNamespace(file_content=content, page_mapping=page_mapping)
            await notify_callback(
                callback_url,
                file_id,
                "parsing",
                event="stage_done",
                data={
                    "content": content,
                    "middle_json": middle_json_str,
                    "page_mapping": page_mapping,
                },
            )
            stage = "tableing"

        if stage in ("tableing",):
            current_stage = "tableing"
            if not file_content:
                raise ValueError("缺少文件内容，无法从 tableing 阶段开始")

            content = file_content.file_content

            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="tableing", start_tableing_time=datetime.now(), error=None,
            )

            await notify_callback(callback_url, file_id, "tableing")
            tables = await parse_tables(content, file_id, page_mapping=page_mapping)
            await save_tables(tables, session, **_version_kwarg(effective_run_version))

            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_tableing_time=datetime.now(),
            )

            await notify_callback(
                callback_url,
                file_id,
                "tableing",
                event="stage_done",
                data={"total": len(tables), "tables": tables},
            )

            stage = "chunking"

        if stage in ("chunking",):
            current_stage = "chunking"
            if not file_content:
                raise ValueError("缺少文件内容，无法从 chunking 阶段开始")

            content = file_content.file_content

            # 分块
            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="chunking", start_chunking_time=datetime.now(), error=None,
            )

            await notify_callback(callback_url, file_id, "chunking")
            chunks = await chunk_content(file_id, content, tables, session, page_mapping=page_mapping)
            await save_chunks(chunks, session, **_version_kwarg(effective_run_version))

            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_chunking_time=datetime.now(),
            )

            await notify_callback(
                callback_url,
                file_id,
                "chunking",
                event="stage_done",
                data={"total": len(chunks), "chunks": chunks},
            )

            stage = "embedding"

        if stage in ("embedding",):
            current_stage = "embedding"
            # 获取分块
            stmt = select(FileChunk).where(FileChunk.file_id == file_id).order_by(FileChunk.chunk_index)
            result = await session.execute(stmt)
            chunks_orm = result.scalars().all()
            chunks = [
                {
                    "file_id": c.file_id,
                    "chunk_id": c.chunk_id,
                    "chunk_index": c.chunk_index,
                    "total_chunks": c.total_chunks,
                    "chunk_content": c.chunk_content,
                }
                for c in chunks_orm
            ]

            if not chunks:
                raise ValueError("缺少分块数据，无法从 embedding 阶段开始")

            type_cfg = await get_file_type_runtime_config(file_id, session)
            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="embedding", start_embedding_time=datetime.now(), error=None,
            )

            await notify_callback(callback_url, file_id, "embedding")
            if not type_cfg.enable_embedding:
                logger.info(
                    "{}: file_id={}, type_id={}",
                    EMBEDDING_DISABLED_MESSAGE,
                    file_id,
                    type_cfg.type_id,
                )
                await _update_file_for_run(
                    session, file_id, effective_run_version,
                    end_embedding_time=datetime.now(),
                )
            else:
                sub_chunks, embeddings = await embed_chunks(chunks)
                await assert_run_active(session, file_id, effective_run_version)
                await submit_to_milvus(sub_chunks, embeddings)

                await _update_file_for_run(
                    session, file_id, effective_run_version,
                    end_embedding_time=datetime.now(),
                )

            # embedding stage_done 不携带数据，仅作完成信号
            await notify_callback(callback_url, file_id, "embedding", event="stage_done")

            stage = "extracting"

        if stage in ("extracting",):
            current_stage = "extracting"
            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="extracting", start_extracting_time=datetime.now(), error=None,
            )

            await notify_callback(callback_url, file_id, "extracting")
            extraction_summary = await run_extraction(
                file_id,
                session,
                callback_url=callback_url,
                callback_mode=callback_mode,
                emit_stage_done=False,
                **_stage_run_kwargs(effective_snapshot, effective_run_version),
            )

            await _update_file_for_run(
                session, file_id, effective_run_version,
                end_extracting_time=datetime.now(),
            )

            await _emit_extraction_stage_done_callback(
                callback_url, file_id, extraction_summary
            )

            stage = "analyzing"

        if stage in ("analyzing",):
            current_stage = "analyzing"
            await _update_file_for_run(
                session, file_id, effective_run_version,
                progress="analyzing", start_analyzing_time=datetime.now(), error=None,
            )

            await notify_callback(callback_url, file_id, "analyzing")
            analysis_summary = await run_analysis(
                file_id,
                session,
                callback_url=callback_url,
                callback_mode=callback_mode,
                emit_stage_done=False,
                mark_complete=False,
                **_stage_run_kwargs(effective_snapshot, effective_run_version),
            )

            await _commit_pipeline_complete(session, file_id, effective_run_version)
            completed = True

    except StaleRunError as e:
        logger.warning(
            "执行版本已失效，静默退出重试管线: file_id={}, stage={}, error={}",
            file_id, current_stage, e,
        )
        return
    except asyncio.CancelledError as e:
        if not completed:
            await mark_file_failed_shielded(
                file_id, f"{current_stage}_failed", e,
                run_version=effective_run_version,
                **({"parsing_substage": None} if current_stage == "parsing" else {}),
            )
            if current_stage == "parsing":
                notify_remote_slot_released()
        raise
    except Exception as e:
        if completed:
            raise
        logger.error(
            "从阶段重试失败: {}, stage={}, error={}",
            file_id, current_stage, _format_exception(e),
        )
        await mark_file_failed_with_retry(
            None, file_id, f"{current_stage}_failed", e,
            run_version=effective_run_version,
            **_failure_update_kwargs(current_stage, e),
        )
        if current_stage == "parsing":
            notify_remote_slot_released()
        await notify_callback(
            callback_url,
            file_id,
            f"{current_stage}_failed",
            event="stage_failed",
            data={"stage": current_stage, "error": _format_exception(e)},
        )
        raise

    await _emit_completion_callbacks(callback_url, file_id, analysis_summary)
    logger.info("从 {} 阶段重新开始完成: {}", initial_stage, file_id)
