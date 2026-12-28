"""文件相关路由：/file/*"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, aclosing
import json
import os
from pathlib import Path
import re
import shutil
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional

import anyio
from fastapi import APIRouter, BackgroundTasks, Body, Depends, Form, HTTPException, Query, Request, UploadFile, File
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from loguru import logger
from sqlalchemy import case, delete, func, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from logs import log_context
from model.database import get_db, get_session_factory
from model.schemas import (
    AnalysisResultItem,
    BatchDeleteRequest,
    BatchDeleteResponse,
    CallbackModeEnum,
    ConfigVersionMap,
    ExtractionResultItem,
    FileChunkItem,
    FileContextQueryRequest,
    FileContextQueryResponse,
    FileDetailResponse,
    FileListItem,
    FileListResponse,
    FileStatsResponse,
    FileStatusResponse,
    FileTableItem,
    ProcessingItem,
    ResponseWrapper,
    StatsCountItem,
    StatsOverview,
    StatsRangeEnum,
    StatsStageItem,
    StatsTrendItem,
)
from model.tables import (
    AnalysisResult,
    AnalysisRule,
    AnalysisRuleVersion,
    DocType,
    ExtractionField,
    ExtractionResult,
    File as FileModel,
    FileChunk,
    FileContent,
    FileTable,
    InvocationLog,
    Project,
)
from service.cleanup_service import (
    cleanup_deleted_files_batch,
    record_pending_cleanups,
)
from service.invocation_log_service import new_log_id, safe_update_log, track_file_call
from service.lease_service import (
    ACTIVE_LEASE_STAGES,
    INSTANCE_ID,
    build_lease_expiry_expr,
    heartbeat_loop,
    is_file_lease_active,
    release_file_lease,
    resolve_lease_ttl,
)
from service.retention_service import (
    register_active_pdf,
    register_active_upload_part,
    trigger_retention_check,
    unregister_active_pdf,
    unregister_active_upload_part,
)
from service.upload_budget import (
    add_reserved_bytes,
    release_budget,
    try_reserve_file_slot,
)
from service.file_context_service import query_file_context
from service.pipeline_service import run_from_stage, run_from_stage_stream, run_pipeline, run_pipeline_stream
from service.config_version_service import (
    ConfigVersionError,
    parse_version_map_json,
    resolve_file_config_snapshot,
    resolve_field_configs,
    resolve_rule_configs,
    version_map_from_snapshot,
)
from service.pipeline_gate import pipeline_slot
from service.stage_status import mark_file_failed_shielded, shield_async
from service.type_config_service import normalize_parser, resolve_effective_parser
from service.extraction_service import (
    derive_source_pages,
    parse_sections,
    read_model_pages,
    split_md_by_pages,
    strip_legacy_model_pages,
)
from utils.concurrency import limiter_context
from service.mineru_client import (
    DeferredRemoteParsing,
    cancel_remote_task,
    compute_mineru_task_fingerprint,
)
from service.mineru_poller import (
    discard_deferred_context,
    rebind_deferred_context,
    register_deferred_context,
)
from utils.config import get_config
from utils.file_utils import generate_file_id
from utils.milvus_client import get_milvus_client
from utils.page_mapping import build_page_mapping, lookup_section_page_range
from utils.model_config import (
    MODEL_CONFIG_DESCRIPTION, parse_model_config, redact_model_config, validate_model_config,
)
from utils.streaming import ClosingStreamingResponse, bind_context_stream
from utils.token_usage import bind_token_usage_scope

router = APIRouter(prefix="/file", tags=["file"])

PipelineMode = Literal["async", "sync", "stream"]

# 进程内活跃管线任务登记表（仅用于本机 force=true 删除时快速取消；跨实例一致性由 DB run_version 与 lease 保障）
active_pipeline_tasks: Dict[str, asyncio.Task[Any]] = {}


def _register_active_task(file_id: str) -> asyncio.Task[Any] | None:
    task = asyncio.current_task()
    if task is not None:
        active_pipeline_tasks[file_id] = task
    return task


def _unregister_active_task(file_id: str, task: asyncio.Task[Any] | None) -> None:
    if task is not None and active_pipeline_tasks.get(file_id) is task:
        active_pipeline_tasks.pop(file_id, None)


def _cancel_active_task(file_id: str) -> bool:
    task = active_pipeline_tasks.get(file_id)
    if task is not None and not task.done():
        task.cancel()
        return True
    return False


async def _release_lease_safely(file_id: str, run_version: int) -> None:
    """在执行器退出时安全释放本轮租约（仅匹配 owner 与 run_version）。"""
    try:
        async with get_session_factory()() as s:
            await release_file_lease(
                s, file_id, owner=INSTANCE_ID, run_version=run_version
            )
    except Exception as exc:
        logger.debug(
            "释放文件租约失败（可忽略，等待 TTL 回收）: file_id={}, run_version={}, error={}",
            file_id,
            run_version,
            exc,
        )


# ─────────────────────────────────────────────────────────────
# 静态路由（必须放在 {file_id} 动态路由之前）
# ─────────────────────────────────────────────────────────────

@router.get("/list", response_model=ResponseWrapper)
async def list_files(
    page: int = Query(1, ge=1, le=100000),
    page_size: int = Query(20, ge=1, le=100),
    status: str = "",
    type_id: str = "",
    db: AsyncSession = Depends(get_db),
):
    """分页查询文件列表。可选按 type_id 过滤。"""
    # 显式标量列投影，排除 config_snapshot / input_params 等大字段
    base_query = select(
        FileModel.file_id,
        FileModel.file_name,
        FileModel.file_size,
        FileModel.progress,
        FileModel.type_id,
        FileModel.parser,
        FileModel.create_time,
        FileModel.error,
    )
    count_query = select(func.count(FileModel.file_id))

    # 状态筛选
    if status:
        base_query = base_query.where(FileModel.progress == status)
        count_query = count_query.where(FileModel.progress == status)

    # 类型筛选
    if type_id:
        base_query = base_query.where(FileModel.type_id == type_id)
        count_query = count_query.where(FileModel.type_id == type_id)

    # 查询总数
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # 分页查询（追加 file_id 保证翻页顺序稳定）
    offset = (page - 1) * page_size
    stmt = (
        base_query.order_by(FileModel.create_time.desc(), FileModel.file_id.desc())
        .offset(offset)
        .limit(page_size)
    )
    result = await db.execute(stmt)
    files = result.all()

    total_pages = (total + page_size - 1) // page_size if total > 0 else 1

    return ResponseWrapper(
        data=FileListResponse(
            items=[
                FileListItem(
                    file_id=f.file_id,
                    file_name=f.file_name,
                    file_size=f.file_size,
                    progress=f.progress,
                    type_id=f.type_id or "default",
                    parser=f.parser,
                    error=f.error,
                    create_time=f.create_time,
                )
                for f in files
            ],
            total=total,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
        ).model_dump()
    )


# 处理中状态集合：必须与前端 Utils.isProcessing 一致（含遗留名 table_name_validating）
PROCESSING_STATES = (
    # queued 也算处理中：文件已受理、只是在等 global_pipeline 令牌
    "queued",
    "parsing", "table_name_validating", "tableing",
    "chunking", "embedding", "extracting", "analyzing",
)

# 管线六阶段（顺序即执行顺序），用于统计接口按阶段展开耗时列
PIPELINE_STAGES = ("parsing", "tableing", "chunking", "embedding", "extracting", "analyzing")

# 未分组项目的占位 key：与 /doctype/list 的 project_id 过滤值、前端默认项目保持一致
UNGROUPED_KEY = "__ungrouped__"


PROCESSING_LIMIT = 500


class ProcessingResponseWrapper(ResponseWrapper):
    """兼容原有 data=list 结构，同时附带 total 与 truncated 元信息。"""

    total: int = 0
    truncated: bool = False


@router.get("/processing", response_model=ProcessingResponseWrapper)
async def list_processing(
    type_id: str = "",
    db: AsyncSession = Depends(get_db),
):
    """查询所有"处理中"的文件（作为前端队列的唯一数据源）。

    - 不传 type_id：返回全部类型（供「查看全部」弹窗）
    - 传 type_id：只返回该类型（供默认队列块 restore / 轮询）
    LEFT JOIN doc_type 带出 type_name / project_id，供前端显示类型名与跳转。
    默认最多返回 500 条；超限时 truncated=true 并附带精确 total。
    """
    base_filter = [FileModel.progress.in_(PROCESSING_STATES)]
    if type_id:
        base_filter.append(FileModel.type_id == type_id)

    stmt = (
        select(
            FileModel.file_id,
            FileModel.file_name,
            FileModel.progress,
            FileModel.parsing_substage,
            FileModel.type_id,
            FileModel.parser,
            FileModel.create_time,
            DocType.type_name,
            DocType.project_id,
        )
        .select_from(FileModel)
        .join(DocType, FileModel.type_id == DocType.type_id, isouter=True)
        .where(*base_filter)
        .order_by(FileModel.create_time.desc(), FileModel.file_id.desc())
        .limit(PROCESSING_LIMIT + 1)
    )

    rows = (await db.execute(stmt)).all()
    truncated = len(rows) > PROCESSING_LIMIT
    if truncated:
        rows = rows[:PROCESSING_LIMIT]
        total = int(
            (
                await db.execute(
                    select(func.count(FileModel.file_id)).where(*base_filter)
                )
            ).scalar()
            or 0
        )
    else:
        total = len(rows)

    items = [
        ProcessingItem(
            file_id=r.file_id,
            file_name=r.file_name,
            progress=r.progress,
            parsing_substage=getattr(r, "parsing_substage", None),
            type_id=r.type_id or "default",
            parser=getattr(r, "parser", None),
            type_name=r.type_name,
            project_id=r.project_id,
            create_time=r.create_time,
        ).model_dump()
        for r in rows
    ]
    return ProcessingResponseWrapper(data=items, total=total, truncated=truncated)


# 失败状态集合：与 progress 状态机一一对应（每个阶段各有一个 *_failed）
FAILED_STATES = tuple(f"{s}_failed" for s in PIPELINE_STAGES)

# 自然日窗口的天数（含当天）。1h/24h 走滚动时钟，不在此表
_RANGE_DAYS = {"3d": 3, "7d": 7, "30d": 30, "90d": 90, "365d": 365}

# 趋势按小时分桶的窗口上限：超过 3 天用小时桶会过密（>72 点）且没有信息增量
_HOUR_BUCKET_MAX_DAYS = 3


def resolve_stats_range(
    range_key: str, now: datetime
) -> tuple[Optional[datetime], Optional[datetime], str]:
    """把时间窗口枚举解析成 `[start, end)` 与趋势分桶粒度。

    返回 `(start, end, granularity)`：
    - `start=None` 表示不设下界（`all`，统计全部历史）
    - `end=None` 表示不设上界（一直到此刻）。只有 `yesterday` 这种闭区间才给 end ——
      给开区间加 `create_time < now` 会在应用时钟略慢于 DB 时钟时漏掉刚落库的行。
    - `granularity` 为 `hour` 或 `day`，决定趋势的分桶格式
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if range_key == "all":
        return None, None, "day"
    if range_key == "1h":
        return now - timedelta(hours=1), None, "hour"
    if range_key == "24h":
        return now - timedelta(hours=24), None, "hour"
    if range_key == "today":
        return midnight, None, "hour"
    if range_key == "yesterday":
        return midnight - timedelta(days=1), midnight, "hour"
    days = _RANGE_DAYS[range_key]
    granularity = "hour" if days <= _HOUR_BUCKET_MAX_DAYS else "day"
    return midnight - timedelta(days=days - 1), None, granularity


async def _aggregate_token_usage(db: AsyncSession, start: Optional[datetime], end: Optional[datetime]) -> dict:
    usage_conditions = []
    if start is not None:
        usage_conditions.append(InvocationLog.created_at >= start)
    if end is not None:
        usage_conditions.append(InvocationLog.created_at < end)
    usage_row = (await db.execute(
        select(
            # 用可空的数值列判断是否已采集，避免 JSON null 被 COUNT 当成非 NULL。
            func.count(InvocationLog.actual_calls).label("tracked"),
            func.sum(InvocationLog.actual_total_tokens).label("actual_total"),
            func.sum(InvocationLog.estimated_total_tokens).label("estimated_total"),
            func.sum(InvocationLog.actual_calls).label("actual_calls"),
            func.sum(InvocationLog.estimated_calls).label("estimated_calls"),
        ).where(*usage_conditions)
    )).one()
    return {
        "tracked_invocations": int(usage_row.tracked or 0),
        "actual_total_tokens": int(usage_row.actual_total) if usage_row.actual_total is not None else None,
        "estimated_total_tokens": int(usage_row.estimated_total) if usage_row.estimated_total is not None else None,
        "actual_calls": int(usage_row.actual_calls or 0),
        "estimated_calls": int(usage_row.estimated_calls or 0),
    }


STATS_CACHE_TTL_SECONDS = 30.0
_stats_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_stats_inflight_locks: dict[tuple[str, str], asyncio.Lock] = {}


def clear_file_stats_cache() -> None:
    """清空 /file/stats 进程内缓存与 singleflight 锁（供测试或运维调用）。"""
    _stats_cache.clear()
    _stats_inflight_locks.clear()


async def _compute_file_stats(range: StatsRangeEnum, db: AsyncSession) -> dict[str, Any]:
    now = datetime.now()
    start, end, granularity = resolve_stats_range(range.value, now)

    def scoped(stmt):
        """给聚合查询套上时间窗口。所有指标共用，保证一页数据口径一致。"""
        if start is not None:
            stmt = stmt.where(FileModel.create_time >= start)
        if end is not None:
            stmt = stmt.where(FileModel.create_time < end)
        return stmt

    # ── 1. 状态分布（顺带算出概览的完成/失败/处理中/总量/总大小）──
    status_rows = (
        await db.execute(
            scoped(
                select(
                    FileModel.progress,
                    func.count(FileModel.file_id).label("cnt"),
                    func.coalesce(func.sum(FileModel.file_size), 0).label("size"),
                )
            ).group_by(FileModel.progress)
        )
    ).all()

    status_distribution = [
        StatsCountItem(
            key=r.progress or "unknown",
            label=r.progress or "unknown",  # 中文文案由前端 Utils.getStatusText 映射
            count=int(r.cnt or 0),
            size=int(r.size or 0),
        )
        for r in status_rows
    ]
    status_distribution.sort(key=lambda x: x.count, reverse=True)

    total_files = sum(i.count for i in status_distribution)
    total_size = sum(i.size for i in status_distribution)
    completed = sum(i.count for i in status_distribution if i.key == "complete")
    failed = sum(i.count for i in status_distribution if i.key in FAILED_STATES)
    processing = sum(i.count for i in status_distribution if i.key in PROCESSING_STATES)

    # ── 2. 类型 × 项目（一条查询同时喂 by_type 与 by_project）──
    group_rows = (
        await db.execute(
            scoped(
                select(
                    FileModel.type_id,
                    DocType.type_name,
                    DocType.project_id,
                    Project.project_name,
                    func.count(FileModel.file_id).label("cnt"),
                    func.coalesce(func.sum(FileModel.file_size), 0).label("size"),
                )
                .select_from(FileModel)
                .join(DocType, FileModel.type_id == DocType.type_id, isouter=True)
                .join(Project, DocType.project_id == Project.project_id, isouter=True)
            ).group_by(
                FileModel.type_id, DocType.type_name, DocType.project_id, Project.project_name
            )
        )
    ).all()

    by_type: list[StatsCountItem] = []
    project_acc: dict[str, StatsCountItem] = {}
    for r in group_rows:
        type_id = r.type_id or "default"
        cnt, size = int(r.cnt or 0), int(r.size or 0)
        by_type.append(
            StatsCountItem(key=type_id, label=r.type_name or type_id, count=cnt, size=size)
        )
        # doc_type 已删但文件还在时 project_id 为 NULL，与「未分组」合并计入
        pid = r.project_id or UNGROUPED_KEY
        item = project_acc.get(pid)
        if item is None:
            item = StatsCountItem(
                key=pid,
                label=r.project_name or ("未分组" if pid == UNGROUPED_KEY else pid),
                count=0,
                size=0,
            )
            project_acc[pid] = item
        item.count += cnt
        item.size += size

    by_type.sort(key=lambda x: x.count, reverse=True)
    by_project = sorted(project_acc.values(), key=lambda x: x.count, reverse=True)

    # ── 3. 处理趋势（按窗口长短选择 小时 / 天 分桶）──
    # 格式串作为 bind param 传入，避免 % 与 DBAPI paramstyle 打架
    bucket_fmt = "%Y-%m-%d %H:00" if granularity == "hour" else "%Y-%m-%d"
    bucket = func.date_format(FileModel.create_time, bucket_fmt)
    trend_rows = (
        await db.execute(
            scoped(
                select(
                    bucket.label("bucket"),
                    func.count(FileModel.file_id).label("cnt"),
                    func.sum(case((FileModel.progress == "complete", 1), else_=0)).label("done"),
                    func.sum(case((FileModel.progress.in_(FAILED_STATES), 1), else_=0)).label("bad"),
                )
            )
            .group_by(bucket)
            .order_by(bucket)
        )
    ).all()

    trend = [
        StatsTrendItem(
            date=str(r.bucket),
            count=int(r.cnt or 0),
            completed=int(r.done or 0),
            failed=int(r.bad or 0),
        )
        for r in trend_rows
        if r.bucket is not None
    ]

    # ── 4. 阶段耗时（一条查询取 6 阶段的 样本数/均值/极值/总和）──
    def _duration(stage: str):
        """TIMESTAMPDIFF(SECOND, start, end)：任一端为 NULL 时结果为 NULL，
        因而 count/avg 会自动跳过没跑到该阶段（或重试后被重置）的行。"""
        return func.timestampdiff(
            text("SECOND"),
            getattr(FileModel, f"start_{stage}_time"),
            getattr(FileModel, f"end_{stage}_time"),
        )

    stage_cols = []
    for stage in PIPELINE_STAGES:
        d = _duration(stage)
        stage_cols += [
            func.count(d).label(f"{stage}_n"),
            func.avg(d).label(f"{stage}_avg"),
            func.min(d).label(f"{stage}_min"),
            func.max(d).label(f"{stage}_max"),
            func.coalesce(func.sum(d), 0).label(f"{stage}_sum"),
        ]
    # 文件全流程耗时按六阶段实际执行时间求和；缺少任一端的阶段按 0 秒处理。
    # 表达式因此对每一行都非 NULL，AVG 会把窗口内所有文件纳入分母。
    total_dur = func.coalesce(_duration(PIPELINE_STAGES[0]), 0)
    for stage in PIPELINE_STAGES[1:]:
        total_dur = total_dur + func.coalesce(_duration(stage), 0)
    stage_cols.append(func.avg(total_dur).label("total_avg"))

    srow = (await db.execute(scoped(select(*stage_cols).select_from(FileModel)))).one()

    def _f(v) -> float:
        return round(float(v), 2) if v is not None else 0.0

    stage_durations = [
        StatsStageItem(
            stage=stage,
            samples=int(getattr(srow, f"{stage}_n") or 0),
            avg_seconds=_f(getattr(srow, f"{stage}_avg")),
            min_seconds=_f(getattr(srow, f"{stage}_min")),
            max_seconds=_f(getattr(srow, f"{stage}_max")),
            total_seconds=_f(getattr(srow, f"{stage}_sum")),
        )
        for stage in PIPELINE_STAGES
    ]

    token_usage = await _aggregate_token_usage(db, start, end)

    overview = StatsOverview(
        total_files=total_files,
        completed=completed,
        failed=failed,
        processing=processing,
        total_size=total_size,
        success_rate=round(completed / total_files * 100, 2) if total_files else 0.0,
        avg_total_seconds=_f(srow.total_avg) if srow.total_avg is not None else None,
        type_count=len(by_type),
        project_count=len(by_project),
    )

    return FileStatsResponse(
        overview=overview,
        status_distribution=status_distribution,
        by_project=by_project,
        by_type=by_type,
        trend=trend,
        stage_durations=stage_durations,
        token_usage=token_usage,
        range=range,
        granularity=granularity,
        start_time=start,
        end_time=end or now,
    ).model_dump()


@router.get("/stats", response_model=ResponseWrapper)
async def file_stats(
    range: StatsRangeEnum = StatsRangeEnum.D30,
    db: AsyncSession = Depends(get_db),
):
    """处理统计（概览 KPI / 状态分布 / 项目占比 / 类型排行 / 处理趋势 / 阶段耗时）。

    不受顶部项目、文档类型选择器影响（统计全部类型），但**受 `range` 时间窗口约束**：
    窗口按 `files.create_time` 过滤，且**统一作用于全部 6 组指标**，不只是趋势图。
    按 `(range, type_id)` 提供 30s 进程内 TTL 缓存 + asyncio.Lock singleflight 防击穿。
    """
    cache_key = (range.value, "")
    now_mono = time.monotonic()
    cached = _stats_cache.get(cache_key)
    if cached is not None and cached[0] > now_mono:
        return ResponseWrapper(data=cached[1])

    lock = _stats_inflight_locks.setdefault(cache_key, asyncio.Lock())
    async with lock:
        now_mono = time.monotonic()
        cached = _stats_cache.get(cache_key)
        if cached is not None and cached[0] > now_mono:
            return ResponseWrapper(data=cached[1])

        data = await _compute_file_stats(range, db)
        _stats_cache[cache_key] = (time.monotonic() + STATS_CACHE_TTL_SECONDS, data)
        return ResponseWrapper(data=data)


@router.post("/context_query", response_model=ResponseWrapper)
async def query_context(
    request: FileContextQueryRequest,
    db: AsyncSession = Depends(get_db),
):
    """按请求体 file_id + 文本片段查询上下文、页码和全部分块。"""
    data = await query_file_context(request, db)
    return ResponseWrapper(data=FileContextQueryResponse(**data).model_dump())


async def _delete_file_rows(db: AsyncSession, file_id: str) -> None:
    """按固定表顺序删除单个文件的 6 张关联表，并登记待清理外部资源清单。"""
    await db.execute(delete(AnalysisResult).where(AnalysisResult.file_id == file_id))
    await db.execute(delete(ExtractionResult).where(ExtractionResult.file_id == file_id))
    await db.execute(delete(FileChunk).where(FileChunk.file_id == file_id))
    await db.execute(delete(FileTable).where(FileTable.file_id == file_id))
    await db.execute(delete(FileContent).where(FileContent.file_id == file_id))
    await db.execute(delete(FileModel).where(FileModel.file_id == file_id))
    await record_pending_cleanups(db, [file_id])


@router.delete("/batch", response_model=ResponseWrapper)
async def batch_delete_files(
    request: BatchDeleteRequest,
    background_tasks: BackgroundTasks,
):
    """批量删除文件及关联数据。

    去重排序后为每个 file_id 开启独立短事务：先以 FOR UPDATE 确认存在，
    再按固定表顺序删除 6 张表并登记 `pending_cleanup` 清单。
    仅在对应短事务 commit() 成功后才计入 deleted_ids，确保单文件原子性与响应计数真实一致；
    全部处理完毕后，若有成功删除项，仅调度 1 个 `cleanup_deleted_files_batch` 后台任务。
    """
    target_ids = sorted(set(request.file_ids))
    deleted_ids: list[str] = []
    failed_ids: list[str] = []
    session_factory = get_session_factory()

    for file_id in target_ids:
        committed = False
        try:
            async with session_factory() as s:
                try:
                    file_row = (
                        await s.execute(
                            select(FileModel)
                            .where(FileModel.file_id == file_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if not file_row:
                        await s.rollback()
                        failed_ids.append(file_id)
                        continue
                    if await is_file_lease_active(
                        s,
                        file_id,
                        progress=getattr(file_row, "progress", None),
                        lease_expires_at=getattr(file_row, "lease_expires_at", None),
                    ):
                        with log_context(file_id=file_id):
                            logger.warning(
                                "批量删除拒绝在途活跃文件: file_id={}, progress={}",
                                file_id,
                                getattr(file_row, "progress", None),
                            )
                        await s.rollback()
                        failed_ids.append(file_id)
                        continue
                    await _delete_file_rows(s, file_id)
                    await s.commit()
                    committed = True
                except BaseException:
                    if not committed:
                        try:
                            await s.rollback()
                        except Exception as rb_exc:
                            with log_context(file_id=file_id):
                                logger.warning("批量删除回滚失败 (file_id={}): {}", file_id, rb_exc)
                    raise
            deleted_ids.append(file_id)
        except Exception as e:
            with log_context(file_id=file_id):
                logger.error("删除文件失败 (file_id={}): {}", file_id, e)
            if committed:
                deleted_ids.append(file_id)
            else:
                failed_ids.append(file_id)

    if deleted_ids:
        background_tasks.add_task(cleanup_deleted_files_batch, deleted_ids)

    return ResponseWrapper(
        data=BatchDeleteResponse(
            deleted_count=len(deleted_ids),
            failed_ids=failed_ids,
        ).model_dump()
    )


# ─────────────────────────────────────────────────────────────
# 辅助函数
# ─────────────────────────────────────────────────────────────

async def _raw_file_request(request: Request) -> dict:
    """保留 query/form 的原始字段及重复项，不读取或保存上传文件内容。"""
    form = await request.form()
    return {
        "file": "xxx",
        "query": list(request.query_params.multi_items()),
        "form": [(key, value) for key, value in form.multi_items() if isinstance(value, str)],
    }


def _pipeline_ambient_context_factory(
    *,
    file_id: str,
    type_id: str,
    file_name: str | None = None,
    usage=None,
):
    """构造单次 anext() 期间临时绑定日志/并发/用量 ContextVar 的上下文工厂。"""
    ambient: Dict[str, Any] = {"file_id": file_id}
    if file_name:
        ambient["file_name"] = file_name

    def _factory() -> ExitStack:
        stack = ExitStack()
        stack.enter_context(log_context(file_id=file_id, type_id=type_id))
        stack.enter_context(limiter_context(**ambient))
        if usage is not None:
            stack.enter_context(bind_token_usage_scope(usage))
        return stack

    return _factory


async def _stop_heartbeat_safely(hb_task: asyncio.Task[Any] | None) -> None:
    """安全取消并等待心跳续租任务退出。"""
    if hb_task is None:
        return
    if not hb_task.done():
        hb_task.cancel()
    try:
        await hb_task
    except (asyncio.CancelledError, Exception):
        pass


async def _finalize_pre_start_failure(
    file_id: str,
    target_stage: str,
    log_id: str | None,
    exc: BaseException,
    *,
    run_version: int | None = None,
    is_retry: bool = False,
) -> None:
    """排队期间或进入管线前取消/抛错的统一状态与日志兜底。

    区分新上传（parsing_failed）与重试（{target_stage}_failed），绝不破坏上游已成功数据；
    通过独立短会话 + shield + 短超时杜绝永久 queued / running。
    """
    failed_stage = f"{target_stage}_failed"
    action_label = f"重试 {target_stage}" if is_retry else "文件解析"
    logger.warning(
        "{}进入管线前中断，执行兜底状态回写: file_id={}, failed_stage={}, run_version={}, error={}",
        action_label,
        file_id,
        failed_stage,
        run_version,
        repr(exc),
    )
    await mark_file_failed_shielded(
        file_id,
        failed_stage,
        exc,
        run_version=run_version,
    )
    if log_id:
        if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
            reason = "请求取消或流式连接关闭，任务排队期间已中断"
        else:
            reason = f"{type(exc).__name__}: {exc}"
        await shield_async(
            safe_update_log(
                log_id,
                status="failed",
                error=reason,
                finished_at=datetime.now(),
            ),
            desc=f"finalize_pre_start_log:{log_id}:{file_id}",
        )


def _format_sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _read_deferred_status_once(file_id: str):
    """使用独立短会话仅读取标量状态列，查完立即归还连接。"""
    from model.database import get_session_factory

    async with get_session_factory()() as s:
        return (
            await s.execute(
                select(
                    FileModel.progress,
                    FileModel.parsing_substage,
                    FileModel.error,
                    FileModel.run_version,
                ).where(FileModel.file_id == file_id)
            )
        ).first()


async def _wait_for_deferred_sync(
    file_id: str,
    run_version: int | None,
    *,
    poll_interval: float = 0.5,
) -> None:
    """sync 模式等待后台轮询推进至终态（全程不占 global_pipeline 与长 DB 连接）。"""
    while True:
        row = await _read_deferred_status_once(file_id)
        if row is None:
            raise RuntimeError(f"文件记录已删除或不存在: {file_id}")
        progress, _substage, error_msg, actual_ver = row
        if run_version is not None and actual_ver is not None and int(actual_ver) != int(run_version):
            raise RuntimeError(f"文件执行已被新版本取代: {file_id}")
        if progress == "complete":
            return
        if isinstance(progress, str) and progress.endswith("_failed"):
            raise RuntimeError(error_msg or f"文件处理失败: {progress}")
        await asyncio.sleep(poll_interval)


async def _stream_deferred_events(
    file_id: str,
    run_version: int | None,
    task_id: str,
    *,
    poll_interval: float = 0.5,
):
    """stream 模式等待后台轮询推进至终态，按状态变化推送 SSE（不占管线槽位）。"""
    last_state: tuple[str | None, str | None] = ("parsing", "remote_polling")
    while True:
        await asyncio.sleep(poll_interval)
        row = await _read_deferred_status_once(file_id)
        if row is None:
            yield _format_sse_event(
                "error",
                {"file_id": file_id, "stage": "error", "message": "文件记录已删除或不存在"},
            )
            return
        progress, substage, error_msg, actual_ver = row
        if run_version is not None and actual_ver is not None and int(actual_ver) != int(run_version):
            yield _format_sse_event(
                "error",
                {"file_id": file_id, "stage": "error", "message": "文件执行已被新版本取代"},
            )
            return
        if progress == "complete":
            yield _format_sse_event(
                "complete",
                {"file_id": file_id, "stage": "complete", "message": "文件处理完成"},
            )
            return
        if isinstance(progress, str) and progress.endswith("_failed"):
            yield _format_sse_event(
                "error",
                {"file_id": file_id, "stage": "error", "message": error_msg or f"文件处理失败: {progress}"},
            )
            return
        curr_state = (progress, substage)
        if curr_state != last_state:
            last_state = curr_state
            if progress == "parsing":
                yield _format_sse_event(
                    "parsing_progress",
                    {
                        "file_id": file_id,
                        "stage": "parsing",
                        "task_id": task_id,
                        "task_status": substage or "parsing",
                        "parsing_substage": substage,
                        "message": f"MinerU 解析状态: {substage or 'parsing'}",
                    },
                )
            else:
                yield _format_sse_event(
                    progress or "parsing_progress",
                    {
                        "file_id": file_id,
                        "stage": progress or "parsing",
                        "message": f"当前阶段: {progress}",
                    },
                )


async def _execute_pipeline_entry(
    file_id: str,
    file_name: str,
    target_stage: str,
    log_id: str | None,
    run_version: int | None,
    coro_factory: Callable[[AsyncSession], Awaitable[Any]],
    *,
    type_id: str = "default",
    is_retry: bool = False,
    enable_heartbeat: bool = True,
    reraise: bool = True,
    budget_ticket: str | None = None,
    deferred_callback_url: str | None = None,
    deferred_callback_mode: str | None = None,
    deferred_model_config: dict | None = None,
    wait_if_deferred: bool = False,
) -> Any:
    """非流式管线统一执行包装器（parse/retry × async/sync 共 4 入口复用）。

    统一负责：
    1. pipeline_started 标记与排队/进入管线前取消或抛错兜底；
    2. 登记/清理进程内 active_pipeline_tasks[file_id]（支持 force=true 取消）；
    3. 排队等待及执行全周期对持租约任务（run_version 非 None）启停 heartbeat_loop；
    4. 异步 MinerU 提交返回 DeferredRemoteParsing 时立即退出 pipeline_slot 释放槽位，
       交由后台 mineru_poller 接管（sync 模式在槽位外短轮询 DB 投影等待终态）；
    5. 退出时安全释放本轮租约与上传预算票据。
    """
    from model.database import get_session_factory

    current_task = _register_active_task(file_id)
    hb_task: asyncio.Task[Any] | None = None
    pipeline_started = False
    deferred_signal: DeferredRemoteParsing | None = None
    handed_off_to_poller = False
    try:
        ambient = {"file_id": file_id, **({"file_name": file_name} if file_name else {})}
        with log_context(file_id=file_id, type_id=type_id), limiter_context(**ambient):
            if enable_heartbeat and run_version is not None and current_task is not None:
                hb_task = asyncio.create_task(
                    heartbeat_loop(file_id, current_task, run_version=run_version),
                    name=f"lease-hb-{file_id}",
                )
            async with pipeline_slot(file_id, file_name=file_name):
                session_factory = get_session_factory()
                async with session_factory() as session:
                    async with track_file_call(log_id, file_id, session) as usage:
                        pipeline_started = True
                        # 前置预登记异步续接上下文，消除「先落库 remote_polling 后登记内存」竞态窗口
                        register_deferred_context(
                            file_id,
                            run_version,
                            callback_url=deferred_callback_url,
                            callback_mode=deferred_callback_mode,
                            log_id=log_id,
                            model_config=deferred_model_config,
                            type_id=type_id,
                            file_name=file_name,
                            is_retry=is_retry,
                        )
                        result = await coro_factory(session)
                        if isinstance(result, DeferredRemoteParsing):
                            deferred_signal = result
                            handed_off_to_poller = True
                            usage.defer_finalize = True
                            if result.run_version != run_version:
                                rebind_deferred_context(
                                    result.file_id,
                                    run_version,
                                    result.run_version,
                                )
                            return_value = result
                        else:
                            return_value = result
            # 若已转入后台轮询，此时已彻底退出 pipeline_slot（global_pipeline 槽位已归还）
            if deferred_signal is not None:
                with anyio.move_on_after(5.0, shield=True):
                    await _stop_heartbeat_safely(hb_task)
                    hb_task = None
                if wait_if_deferred:
                    await _wait_for_deferred_sync(
                        deferred_signal.file_id,
                        deferred_signal.run_version,
                    )
                    return None
                return return_value
            return return_value
    except asyncio.CancelledError as e:
        if not pipeline_started:
            await _finalize_pre_start_failure(
                file_id,
                target_stage,
                log_id,
                e,
                run_version=run_version,
                is_retry=is_retry,
            )
        raise
    except Exception as e:
        logger.exception(
            "{}执行失败: file_id={}, stage={}, type={}, repr={}",
            "重试" if is_retry else "Pipeline 后台",
            file_id,
            target_stage,
            type(e).__name__,
            repr(e),
        )
        if not pipeline_started:
            await _finalize_pre_start_failure(
                file_id,
                target_stage,
                log_id,
                e,
                run_version=run_version,
                is_retry=is_retry,
            )
        if reraise:
            raise
    finally:
        if not handed_off_to_poller:
            discard_deferred_context(file_id, run_version)
        with anyio.move_on_after(5.0, shield=True):
            await _stop_heartbeat_safely(hb_task)
        _unregister_active_task(file_id, current_task)
        if run_version is not None and not handed_off_to_poller:
            with anyio.move_on_after(5.0, shield=True):
                await _release_lease_safely(file_id, run_version)
        if budget_ticket is not None:
            release_budget(budget_ticket)


async def _stream_pipeline_entry(
    file_id: str,
    file_name: str,
    target_stage: str,
    log_id: str | None,
    run_version: int | None,
    stream_factory: Callable[[AsyncSession], Any],
    *,
    type_id: str = "default",
    is_retry: bool = False,
    enable_heartbeat: bool = True,
    budget_ticket: str | None = None,
    deferred_holder: dict[str, Any] | None = None,
    deferred_model_config: dict | None = None,
):
    """流式管线统一执行包装器（parse/retry × stream 共 2 入口复用）。

    与 ClosingStreamingResponse / bind_context_stream 配合，保证排队期间
    取消/断开/GeneratorExit 与进入管线前抛错均拥有一致的兜底与资源清理。
    若异步 MinerU 提交返回 DeferredRemoteParsing，则先退出 pipeline_slot 释放
    global_pipeline 槽位，再通过短 DB 投影轮询继续推送 SSE 至终态。
    """
    from model.database import get_session_factory

    current_task = _register_active_task(file_id)
    hb_task: asyncio.Task[Any] | None = None
    pipeline_started = False
    deferred_signal: DeferredRemoteParsing | None = None
    handed_off_to_poller = False
    try:
        if enable_heartbeat and run_version is not None and current_task is not None:
            hb_task = asyncio.create_task(
                heartbeat_loop(file_id, current_task, run_version=run_version),
                name=f"lease-hb-{file_id}",
            )
        async with pipeline_slot(file_id, file_name=file_name):
            session_factory = get_session_factory()
            async with session_factory() as session:
                async with track_file_call(
                    log_id, file_id, session, bind_scope=False
                ) as usage:
                    pipeline_started = True
                    # 前置预登记异步续接上下文，消除「先落库 remote_polling 后登记内存」竞态窗口
                    register_deferred_context(
                        file_id,
                        run_version,
                        log_id=log_id,
                        model_config=deferred_model_config,
                        type_id=type_id,
                        file_name=file_name,
                        is_retry=is_retry,
                    )
                    ctx_factory = _pipeline_ambient_context_factory(
                        file_id=file_id,
                        type_id=type_id,
                        file_name=file_name,
                        usage=usage,
                    )
                    async with aclosing(
                        bind_context_stream(
                            stream_factory(session),
                            ctx_factory,
                        )
                    ) as stream:
                        async for event in stream:
                            yield event
                    if deferred_holder is not None:
                        maybe_deferred = deferred_holder.get("deferred")
                        if isinstance(maybe_deferred, DeferredRemoteParsing):
                            deferred_signal = maybe_deferred
                            handed_off_to_poller = True
                            usage.defer_finalize = True
                            if maybe_deferred.run_version != run_version:
                                rebind_deferred_context(
                                    maybe_deferred.file_id,
                                    run_version,
                                    maybe_deferred.run_version,
                                )
        # 此时已退出 pipeline_slot，global_pipeline 槽位已归还
        if deferred_signal is not None:
            with anyio.move_on_after(5.0, shield=True):
                await _stop_heartbeat_safely(hb_task)
                hb_task = None
            async with aclosing(
                _stream_deferred_events(
                    deferred_signal.file_id,
                    deferred_signal.run_version,
                    deferred_signal.task_id,
                )
            ) as wait_stream:
                async for event in wait_stream:
                    yield event
    except (asyncio.CancelledError, GeneratorExit) as e:
        if not pipeline_started:
            await _finalize_pre_start_failure(
                file_id,
                target_stage,
                log_id,
                e,
                run_version=run_version,
                is_retry=is_retry,
            )
        raise
    except Exception as e:
        if not pipeline_started:
            await _finalize_pre_start_failure(
                file_id,
                target_stage,
                log_id,
                e,
                run_version=run_version,
                is_retry=is_retry,
            )
        raise
    finally:
        if not handed_off_to_poller:
            discard_deferred_context(file_id, run_version)
        with anyio.move_on_after(5.0, shield=True):
            await _stop_heartbeat_safely(hb_task)
        _unregister_active_task(file_id, current_task)
        if run_version is not None and not handed_off_to_poller:
            with anyio.move_on_after(5.0, shield=True):
                await _release_lease_safely(file_id, run_version)
        if budget_ticket is not None:
            release_budget(budget_ticket)


_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB 流式分块读写
_CONTENT_LENGTH_OVERHEAD_BYTES = 10 * 1024 * 1024  # multipart 表单冗余 10 MiB


class _UploadTooLargeError(Exception):
    """流式接收期间累计字节超过 max_file_size。"""


def _resolve_disk_probe_path(target_dir: Path) -> Path:
    """向上寻找已存在的目录用于 shutil.disk_usage 探测。"""
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("清理临时/未受理 PDF 失败 {}: {}", path, exc)


async def _stream_upload_to_part_file(
    upload: UploadFile,
    tmp_path: Path,
    max_file_size: int,
) -> int:
    """以 1 MiB 分块流式将上传文件写入临时 `.part` 文件，返回总字节数。

    期间在 Bug 19 中登记活跃临时文件防保留策略误删；任何异常（含超限与取消）
    都会在 finally 中关闭句柄、删除未落位的 `.part` 文件并解除登记。
    """
    await asyncio.to_thread(tmp_path.parent.mkdir, parents=True, exist_ok=True)
    register_active_upload_part(tmp_path)
    fh = await asyncio.to_thread(open, tmp_path, "wb")
    total_bytes = 0
    succeeded = False
    try:
        while True:
            chunk = await upload.read(_UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_file_size:
                raise _UploadTooLargeError(f"文件大小超过限制 ({max_file_size} 字节)")
            await asyncio.to_thread(fh.write, chunk)
        await asyncio.to_thread(fh.flush)
        succeeded = True
        return total_bytes
    finally:
        try:
            await asyncio.to_thread(fh.close)
        except Exception as close_exc:
            logger.warning("关闭临时上传文件句柄失败 {}: {}", tmp_path, close_exc)
        if not succeeded:
            await asyncio.to_thread(_unlink_quietly, tmp_path)
        unregister_active_upload_part(tmp_path)


async def _run_pipeline_background(
    file_id: str,
    file_name: str,
    pdf_path: Path | bytes,
    callback_url: str | None = None,
    type_id: str = "default",
    callback_mode: str | None = None,
    log_id: str | None = None,
    model_config: dict | None = None,
    parser: str | None = None,
    budget_ticket: str | None = None,
    run_version: int | None = None,
):
    """后台运行 pipeline（委托统一入口包装器）。"""
    await _execute_pipeline_entry(
        file_id,
        file_name,
        "parsing",
        log_id,
        run_version,
        lambda session: run_pipeline(
            file_id, file_name, pdf_path, session,
            callback_url=callback_url, callback_mode=callback_mode,
            parser=parser,
            defer_remote_polling=True,
            **({"run_version": run_version} if run_version is not None else {}),
            **({"model_config": model_config} if model_config is not None else {}),
        ),
        type_id=type_id,
        is_retry=False,
        enable_heartbeat=(run_version is not None),
        reraise=False,
        budget_ticket=budget_ticket,
        deferred_callback_url=callback_url,
        deferred_callback_mode=callback_mode,
        deferred_model_config=model_config,
    )


async def _stream_pipeline_generator(
    file_id: str,
    file_name: str,
    pdf_path: Path | bytes,
    type_id: str = "default",
    log_id: str | None = None,
    model_config: dict | None = None,
    parser: str | None = None,
    budget_ticket: str | None = None,
    run_version: int | None = None,
):
    """流式 pipeline 生成器（委托统一流式入口包装器）。"""
    deferred_holder: dict[str, Any] = {}
    async with aclosing(
        _stream_pipeline_entry(
            file_id,
            file_name,
            "parsing",
            log_id,
            run_version,
            lambda session: run_pipeline_stream(
                file_id, file_name, pdf_path, session,
                parser=parser,
                deferred_holder=deferred_holder,
                **({"run_version": run_version} if run_version is not None else {}),
                **({"model_config": model_config} if model_config is not None else {}),
            ),
            type_id=type_id,
            is_retry=False,
            enable_heartbeat=(run_version is not None),
            budget_ticket=budget_ticket,
            deferred_holder=deferred_holder,
            deferred_model_config=model_config,
        )
    ) as stream:
        async for event in stream:
            yield event


@router.post("/parse")
async def parse_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    mode: PipelineMode = Query("async"),
    type_id: str = "default",
    parser: Optional[str] = Query(
        None,
        description="解析器：mineru（精准）或 pymupdf（快速）；不传按 文档类型默认 > 系统默认 > mineru 生效。",
    ),
    callback_url: Optional[str] = None,
    callback_mode: CallbackModeEnum = CallbackModeEnum.full,
    model_config_json: Optional[str] = Form(
        None, alias="model_config", description=f"{MODEL_CONFIG_DESCRIPTION} 以 JSON 对象字符串传入。",
    ),
    params: Optional[str] = Form(
        None,
        description=(
            "文档类型入参的 JSON 对象字符串；值仅支持标量。未传项按类型定义补默认值，"
            "未知 key、缺少必填项或 JSON 非法时返回 HTTP 400。"
        ),
    ),
    field_versions_json: Optional[str] = Form(
        None, alias="field_versions",
        description="指标版本映射 JSON，如 {\"revenue\":2}；未指定的指标使用最新版本。",
    ),
    rule_versions_json: Optional[str] = Form(
        None, alias="rule_versions",
        description="分析规则版本映射 JSON，如 {\"validity_check\":1}；未指定的规则使用最新版本。",
    ),
    request: Request = None,
):
    """提交文件解析（支持 sync/async/stream）。

    - type_id：归属的文档类型（默认 'default'，通过 query 参数传入）
    - params：该类型的入参实参，JSON 对象字符串，通过 **multipart form** 传入
      （非 query：参数值可能是一段中文说明而不只是个日期，query 串有网关长度
      上限，中文值还要 URL 编码）。未知 key / 缺必填 / 非法 JSON / 值不是标量
      一律 400，且文件不建档。
    - 当 mode=async 时，可传入 callback_url 参数，管线每完成一个阶段会向该地址 POST：
      {"file_id": "...", "status": "parsing/tableing/chunking/embedding/extracting/analyzing/complete"}
    - callback_mode=simple 时，抽取/分析阶段不发 field_done / rule_done，只发一次 stage_done。
    """
    app_cfg = get_config()
    cfg = app_cfg.mineru
    storage_cfg = app_cfg.storage

    try:
        request_model_config = parse_model_config(model_config_json)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # O(1) 前置准入检查（未读取文件正文前执行）
    if request is not None:
        raw_content_length = request.headers.get("content-length")
        if raw_content_length:
            try:
                content_length = int(raw_content_length)
            except ValueError:
                content_length = -1
            if content_length > cfg.max_file_size + _CONTENT_LENGTH_OVERHEAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"文件大小超过限制 ({max(1, cfg.max_file_size // 1024 // 1024)}MB)",
                )

    from utils import vl_client as _vl_client_for_storage

    pdf_dir = _vl_client_for_storage._get_pdf_storage_dir()
    min_free_disk_bytes = getattr(storage_cfg, "min_free_disk_bytes", 0)
    if min_free_disk_bytes > 0:
        disk_free = (await asyncio.to_thread(shutil.disk_usage, _resolve_disk_probe_path(pdf_dir))).free
        if disk_free < min_free_disk_bytes:
            raise HTTPException(
                status_code=503,
                detail="服务器磁盘剩余空间不足，暂不接受新文件上传，请稍后重试",
            )

    max_queued_files = getattr(storage_cfg, "max_queued_files", 50)
    max_queued_bytes = getattr(storage_cfg, "max_queued_bytes", 0)
    budget_ticket = f"upload-{uuid.uuid4().hex}"
    if not try_reserve_file_slot(budget_ticket, max_queued_files):
        raise HTTPException(
            status_code=429,
            detail="当前上传与排队文件数已达上限，请稍后重试",
            headers={"Retry-After": "5"},
        )

    handed_off = False
    tmp_path: Path | None = None
    pdf_target: Path | None = None
    pdf_committed = False
    try:
        file_name = file.filename or "unknown.pdf"
        type_id = (type_id or "default").strip() or "default"

        # 校验文档类型存在。不校验的话，错的 type_id 会静默建档并跑完整条管线，
        # 最终 progress=complete 但字段/规则查不到任何配置、提取与分析结果全空——
        # 调用方只看到「处理完成」，排查不到是类型传错了。
        # 用 HTTPException 而非 ResponseWrapper(code=400)：前端三条上传路径都只认
        # HTTP 状态码（ui/js/api.js 的 request / xhr.status / response.ok），body 里的
        # code 无人消费；stream 模式下更会被当成 SSE 流读进去然后静默 resolve。
        # 只校验存在性，不看 enabled：禁用类型的上传维持原行为。
        # 'default' 由 init_service 启动时 INSERT IGNORE 保证存在，无需特例放行。
        from model.database import get_session_factory
        from service.type_param_store import (
            ParamValidationError,
            load_type_param_defs,
            normalize_raw_params,
            resolve_input_params,
        )

        session_factory = get_session_factory()
        async with session_factory() as db:
            doc_type_row = (
                await db.execute(
                    select(DocType.type_id, DocType.default_parser).where(DocType.type_id == type_id)
                )
            ).first()
            if not doc_type_row:
                raise HTTPException(status_code=400, detail=f"文档类型不存在: {type_id}")
            try:
                effective_parser = resolve_effective_parser(parser, doc_type_row[1])
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            # 入参校验必须早于建档：传参错误是调用方的 bug，放过去的代价是跑完 MinerU
            # 与几十次 LLM 调用之后，几个字段悄悄用空串抽出了错的结果。
            try:
                param_defs = await load_type_param_defs(type_id, db)
                input_params = resolve_input_params(param_defs, normalize_raw_params(params))
            except ParamValidationError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e

            try:
                field_versions = parse_version_map_json(field_versions_json, "field_versions")
                rule_versions = parse_version_map_json(rule_versions_json, "rule_versions")
                config_snapshot = await resolve_file_config_snapshot(
                    db, type_id, field_versions, rule_versions
                )
            except ConfigVersionError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        file_id = generate_file_id(type_id, file_name)
        pdf_target = _vl_client_for_storage.pdf_path(file_id)
        tmp_path = pdf_target.parent / ".tmp" / f"{file_id}.part"

        # 流式 1 MiB 分块落盘（不占 DB 连接），写满即删 .part 返 413
        with log_context(file_id=file_id, type_id=type_id):
            try:
                total_bytes = await _stream_upload_to_part_file(
                    file, tmp_path, cfg.max_file_size
                )
            except _UploadTooLargeError:
                raise HTTPException(
                    status_code=413,
                    detail=f"文件大小超过限制 ({max(1, cfg.max_file_size // 1024 // 1024)}MB)",
                )
            except HTTPException:
                raise
            except Exception as e:
                logger.error("流式写盘 PDF 失败: file_id={} error={}", file_id, e)
                raise HTTPException(status_code=500, detail="文件写入磁盘失败") from e

            if total_bytes <= 0:
                await asyncio.to_thread(_unlink_quietly, tmp_path)
                raise HTTPException(status_code=400, detail="上传文件为空")

            if not add_reserved_bytes(budget_ticket, total_bytes, max_queued_bytes):
                await asyncio.to_thread(_unlink_quietly, tmp_path)
                raise HTTPException(
                    status_code=429,
                    detail="当前排队文件总大小已达预算上限，请稍后重试",
                    headers={"Retry-After": "5"},
                )

            try:
                await asyncio.to_thread(os.replace, tmp_path, pdf_target)
                pdf_committed = True
            except Exception as e:
                await asyncio.to_thread(_unlink_quietly, tmp_path)
                logger.error("原子落位 PDF 失败: file_id={} error={}", file_id, e)
                raise HTTPException(status_code=500, detail="文件落盘失败") from e

        raw_input = await _raw_file_request(request) if request else {
            "file": "xxx", "mode": mode, "type_id": type_id, "callback_url": callback_url,
            "callback_mode": callback_mode.value, "params": params,
            "model_config": redact_model_config(model_config_json),
            "field_versions": field_versions_json,
            "rule_versions": rule_versions_json,
        }

        # 落盘成功后再开短事务受理；若 DB 写入失败，立即删除已落盘 PDF 并释放预算
        log_id = new_log_id()
        initial_run_version = 1
        try:
            async with session_factory() as db:
                # file_id 已带纳秒时间戳，每次上传都是全新记录，直接建档
                new_file = FileModel(
                    file_id=file_id,
                    type_id=type_id,
                    file_name=file_name,
                    file_size=total_bytes,
                    parser=effective_parser,
                    input_params=input_params,
                    config_snapshot=config_snapshot,
                    run_version=initial_run_version,
                    retry_from_stage="parsing",
                    lease_owner=INSTANCE_ID,
                    lease_expires_at=build_lease_expiry_expr(db, resolve_lease_ttl()),
                    # 初始即排队态：拿到 global_pipeline 令牌后由 parse_service 改写为 parsing，
                    # 排队时长因此不计入解析耗时
                    progress="queued",
                )
                db.add(new_file)
                await db.commit()
        except BaseException:
            if pdf_committed and pdf_target is not None:
                await asyncio.to_thread(_unlink_quietly, pdf_target)
                pdf_committed = False
            raise

        from service.invocation_log_service import create_log
        await create_log(
            log_id=log_id, kind="file_parse", status="queued", file_id=file_id,
            file_name=file_name, file_size=total_bytes, type_id=type_id,
            request_input=raw_input, parameters={"mode": mode, "type_id": type_id, "parser": effective_parser,
                "run_version": initial_run_version,
                "callback_url": callback_url, "callback_mode": callback_mode.value,
                "input_params": input_params,
                "config_versions": version_map_from_snapshot(config_snapshot),
                "model_config": redact_model_config(request_model_config)}, created_at=datetime.now(),
        )

        # 非阻塞合并唤醒后台 PDF 保留清理循环，避免在 BackgroundTasks 中串行阻断管线启动
        trigger_retention_check()

        if mode == "async":
            background_tasks.add_task(
                _run_pipeline_background,
                file_id,
                file_name,
                pdf_target,
                callback_url,
                type_id,
                callback_mode.value,
                log_id,
                request_model_config,
                effective_parser,
                budget_ticket=budget_ticket,
                run_version=initial_run_version,
            )
            handed_off = True
            return ResponseWrapper(
                message="文件已提交处理（异步）",
                data={
                    "file_id": file_id,
                    "parser": effective_parser,
                    "config_versions": version_map_from_snapshot(config_snapshot),
                },
            )
        elif mode == "stream":
            response = ClosingStreamingResponse(
                _stream_pipeline_generator(
                    file_id,
                    file_name,
                    pdf_target,
                    type_id,
                    log_id,
                    request_model_config,
                    effective_parser,
                    budget_ticket=budget_ticket,
                    run_version=initial_run_version,
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
            handed_off = True
            return response
        elif mode == "sync":
            handed_off = True
            await _execute_pipeline_entry(
                file_id,
                file_name,
                "parsing",
                log_id,
                initial_run_version,
                lambda session: run_pipeline(
                    file_id, file_name, pdf_target, session,
                    callback_url=callback_url, callback_mode=callback_mode.value,
                    parser=effective_parser,
                    run_version=initial_run_version,
                    defer_remote_polling=True,
                    **({"model_config": request_model_config} if request_model_config is not None else {}),
                ),
                type_id=type_id,
                is_retry=False,
                enable_heartbeat=True,
                reraise=True,
                budget_ticket=budget_ticket,
                deferred_callback_url=callback_url,
                deferred_callback_mode=callback_mode.value,
                deferred_model_config=request_model_config,
                wait_if_deferred=True,
            )
            return ResponseWrapper(
                message="文件处理完成",
                data={
                    "file_id": file_id,
                    "parser": effective_parser,
                    "config_versions": version_map_from_snapshot(config_snapshot),
                },
            )
        else:
            raise HTTPException(status_code=422, detail=f"无效的 mode 参数: {mode}")
    finally:
        if not handed_off:
            if tmp_path is not None and not pdf_committed:
                await asyncio.to_thread(_unlink_quietly, tmp_path)
            release_budget(budget_ticket)


@router.get("/{file_id}/status", response_model=ResponseWrapper)
async def get_file_status(file_id: str, db: AsyncSession = Depends(get_db)):
    """查询文件处理进度。仅投影标量列，避免拉取 config_snapshot / input_params。"""
    stmt = select(
        FileModel.file_id,
        FileModel.file_name,
        FileModel.file_size,
        FileModel.progress,
        FileModel.parsing_substage,
        FileModel.type_id,
        FileModel.error,
        FileModel.create_time,
        FileModel.updated_at,
    ).where(FileModel.file_id == file_id)
    result = await db.execute(stmt)
    file_record = result.one_or_none()

    if not file_record:
        raise HTTPException(status_code=404, detail="文件不存在")

    return ResponseWrapper(
        data=FileStatusResponse(
            file_id=file_record.file_id,
            file_name=file_record.file_name,
            file_size=file_record.file_size,
            progress=file_record.progress,
            parsing_substage=getattr(file_record, "parsing_substage", None),
            type_id=file_record.type_id or "default",
            error=file_record.error,
            create_time=file_record.create_time,
            updated_at=file_record.updated_at,
        ).model_dump()
    )


@router.get("/{file_id}/pdf")
async def get_file_pdf(file_id: str):
    """下发原始 PDF（uploads/{file_id}.pdf 原始字节），供前端定位预览。

    历史文件可能未持久化 PDF（vl 持久化机制上线前上传），此时 404。
    """
    from utils import vl_client

    # file_id 为 SHA256 hex；白名单校验防止路径穿越（Windows 下 ..%5C 可逃出存储目录）
    if not re.fullmatch(r"[\w-]+", file_id):
        raise HTTPException(status_code=404, detail="原始 PDF 不存在")

    pdf = vl_client.pdf_path(file_id)
    register_active_pdf(file_id)
    try:
        if not pdf.is_file():
            unregister_active_pdf(file_id)
            raise HTTPException(status_code=404, detail="原始 PDF 不存在")
        return FileResponse(
            pdf,
            media_type="application/pdf",
            filename=f"{file_id}.pdf",
            content_disposition_type="inline",
            background=BackgroundTask(unregister_active_pdf, file_id),
        )
    except HTTPException:
        raise
    except Exception:
        unregister_active_pdf(file_id)
        raise


def _cleanup_file_artifacts(file_id: str, type_id: str = "default") -> None:
    """删除接口的后台清理:Milvus 向量 + 持久化 PDF。

    设计为同步函数,通过 BackgroundTasks 调度时 Starlette 会用
    anyio.run_in_threadpool 执行,所以不会阻塞 asyncio 事件循环。
    任何异常都吞掉只记日志——清理失败不影响用户已收到的删除成功响应。
    """
    with log_context(file_id=file_id, type_id=type_id):
        try:
            get_milvus_client().delete_by_file_id(file_id)
        except Exception as e:
            logger.warning("Milvus 删除失败 file_id={}: {}", file_id, e)

        try:
            from utils import vl_client as _vl_client_for_storage
            _vl_client_for_storage.pdf_path(file_id).unlink(missing_ok=True)
        except Exception as e:
            logger.warning("清理 PDF 失败 file_id={}: {}", file_id, e)


@router.delete("/{file_id}", response_model=ResponseWrapper)
async def delete_file(
    file_id: str,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    force: bool = Query(
        False,
        description="为 true 时强制递增/作废 run_version、取消本进程活跃任务并删除文件",
    ),
):
    """删除文件及所有关联数据。

    若文件处于未过期活跃租约中：默认返回 HTTP 409 Conflict；
    传入 `force=true` 时递增/作废 `run_version`、删除 DB 数据并取消本进程活跃任务。
    MySQL 关联表立刻删完并提交；Milvus 向量与持久化 PDF 走后台清理。
    """
    stmt = (
        select(FileModel)
        .where(FileModel.file_id == file_id)
        .with_for_update()
    )
    result = await db.execute(stmt)
    file_row = result.scalar_one_or_none()

    if not file_row:
        raise HTTPException(status_code=404, detail="文件不存在")

    current_progress = getattr(file_row, "progress", None)
    current_run_version = int(getattr(file_row, "run_version", 0) or 0)
    raw_mineru_task_id = getattr(file_row, "mineru_task_id", None)
    clean_mineru_task_id = (
        raw_mineru_task_id.strip()
        if isinstance(raw_mineru_task_id, str) and raw_mineru_task_id.strip()
        else None
    )
    is_active = await is_file_lease_active(
        db,
        file_id,
        progress=current_progress,
        lease_expires_at=getattr(file_row, "lease_expires_at", None),
    )
    if is_active and not force:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                f"文件当前正在执行 {current_progress or ''} 阶段，"
                "默认拒绝删除；如需强制删除请传入 force=true"
            ),
        )

    if is_active and force:
        new_ver = current_run_version + 1
        await db.execute(
            update(FileModel)
            .where(FileModel.file_id == file_id)
            .values(run_version=new_ver)
        )

    await _delete_file_rows(db, file_id)
    await db.commit()

    if force:
        _cancel_active_task(file_id)

    if clean_mineru_task_id:
        background_tasks.add_task(
            cancel_remote_task,
            get_config().mineru.base_url,
            clean_mineru_task_id,
        )

    background_tasks.add_task(cleanup_deleted_files_batch, [file_id])

    return ResponseWrapper(message="文件已删除")


@router.post("/{file_id}/retry/{stage}")
async def retry_file(
    file_id: str,
    stage: str,
    background_tasks: BackgroundTasks,
    mode: PipelineMode = Query("async"),
    parser: Optional[str] = Query(
        None,
        description="仅 stage=parsing 时有效：切换解析器（mineru / pymupdf）；不传沿用文件原解析器。",
    ),
    force_reparse: bool = Query(
        False,
        description="仅 stage=parsing 时有效：为 true 时强制忽略已有 MinerU task_id 重新解析。",
    ),
    callback_url: Optional[str] = None,
    callback_mode: CallbackModeEnum = CallbackModeEnum.full,
    model_config_body: Optional[Dict[str, Any]] = Body(
        None, embed=True, alias="model_config", description=MODEL_CONFIG_DESCRIPTION,
    ),
    request: Request = None,
    field_versions_body: Optional[ConfigVersionMap] = Body(
        None, embed=True, alias="field_versions",
        description="指标版本映射；未指定的指标使用最新版本。",
    ),
    rule_versions_body: Optional[ConfigVersionMap] = Body(
        None, embed=True, alias="rule_versions",
        description="分析规则版本映射；未指定的规则使用最新版本。",
    ),
):
    """从指定阶段重试（支持 async/stream/sync）。

    callback_url 可省略；异步提交后使用原 file_id 查询 /status 及对应结果接口。
    当 mode=async 时，可传入 callback_url 参数，管线每完成一个阶段会向该地址 POST：
    {"file_id": "...", "status": "parsing/tableing/chunking/embedding/extracting/analyzing/complete"}
    callback_mode=simple 时，抽取/分析阶段不发 field_done / rule_done，只发一次 stage_done。
    """
    # 兼容 Python 直调 retry_file() 时默认值为 FastAPI Query(False) 对象（非 bool 且不可 JSON 序列化）
    force_reparse = force_reparse if isinstance(force_reparse, bool) else False
    try:
        request_model_config = validate_model_config(model_config_body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 短事务内 FOR UPDATE 抢占执行权：冲突 409 → 先验前置条件 → 递增 run_version / 写入租约与快照
    from model.database import get_session_factory

    session_factory = get_session_factory()
    async with session_factory() as db:
        # 锁定文件行并检查是否存在
        stmt = (
            select(FileModel)
            .where(FileModel.file_id == file_id)
            .with_for_update()
        )
        result = await db.execute(stmt)
        file_record = result.scalar_one_or_none()

        if not file_record:
            raise HTTPException(status_code=404, detail="文件不存在")

        old_progress = getattr(file_record, "progress", None)
        current_run_version = int(getattr(file_record, "run_version", 0) or 0)
        if await is_file_lease_active(
            db,
            file_id,
            progress=old_progress,
            lease_expires_at=getattr(file_record, "lease_expires_at", None),
        ):
            await db.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    f"文件当前正在执行 {old_progress} 阶段"
                    f"（run_version={current_run_version}），请等待完成或稍后重试"
                ),
            )

        type_id = file_record.type_id or "default"
        # 提前取成普通字符串：后台任务里请求会话已关闭，再读 ORM 属性会 detached
        file_name = file_record.file_name or ""
        file_size = getattr(file_record, "file_size", 0)
        input_params = getattr(file_record, "input_params", {}) or {}

        stage_aliases = {
            "table_name_validating": "tableing",
        }
        stage = stage_aliases.get(stage, stage)

        valid_stages = ("parsing", "tableing", "chunking", "embedding", "extracting", "analyzing")
        if stage not in valid_stages:
            await db.rollback()
            raise HTTPException(
                status_code=400,
                detail=f"无效的阶段: {stage}，有效值: {valid_stages}",
            )

        try:
            requested_parser = normalize_parser(parser)
        except ValueError as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if stage != "parsing" and requested_parser is not None:
            await db.rollback()
            raise HTTPException(
                status_code=400,
                detail="仅重试 parsing 阶段时支持指定或切换 parser",
            )

        # 前置校验必须在任何状态变更/数据修改之前完成
        effective_parser = None
        if stage == "parsing":
            from utils import vl_client as _vl_client_for_retry

            type_row = (
                await db.execute(
                    select(DocType.default_parser, DocType.max_parse_pages).where(
                        DocType.type_id == type_id
                    )
                )
            ).first()
            type_default_parser = type_row[0] if type_row is not None else None
            type_max_parse_pages = type_row[1] if type_row is not None else None
            effective_parser = resolve_effective_parser(
                requested_parser or getattr(file_record, "parser", None),
                type_default_parser,
            )

            pdf_exists = _vl_client_for_retry.pdf_path(file_id).exists()
            if not pdf_exists:
                raw_task_id = getattr(file_record, "mineru_task_id", None)
                raw_fp = getattr(file_record, "mineru_task_fingerprint", None)
                has_mineru_task = isinstance(raw_task_id, str) and bool(raw_task_id.strip())
                has_mineru_fp = isinstance(raw_fp, str) and bool(raw_fp.strip())
                mineru_cfg = get_config().mineru
                is_async_mineru = (
                    effective_parser == "mineru"
                    and (getattr(mineru_cfg, "request_mode", "sync") or "sync").strip().lower()
                    == "async"
                )
                fp_matches = False
                if has_mineru_task and has_mineru_fp and not force_reparse and is_async_mineru:
                    current_fp = compute_mineru_task_fingerprint(
                        mineru_cfg.base_url,
                        mineru_cfg.backend,
                        type_max_parse_pages,
                    )
                    fp_matches = raw_fp.strip() == current_fp
                if not fp_matches:
                    await db.rollback()
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "原始 PDF 文件不存在或已过期清理，且无参数指纹匹配的 MinerU 任务可续接，"
                            "无法重新解析，请重新上传"
                        ),
                    )
        elif stage in ("tableing", "chunking"):
            has_content = (
                await db.execute(
                    select(FileContent.file_id).where(FileContent.file_id == file_id).limit(1)
                )
            ).scalar_one_or_none()
            if not has_content:
                await db.rollback()
                raise HTTPException(
                    status_code=400,
                    detail=f"缺少文件内容，无法从 {stage} 阶段开始重试",
                )
        elif stage == "embedding":
            has_chunk = (
                await db.execute(
                    select(FileChunk.chunk_id).where(FileChunk.file_id == file_id).limit(1)
                )
            ).scalar_one_or_none()
            if not has_chunk:
                await db.rollback()
                raise HTTPException(
                    status_code=400,
                    detail="缺少分块数据，无法从 embedding 阶段开始重试",
                )

        try:
            if stage == "analyzing":
                if field_versions_body:
                    raise ConfigVersionError("重试 analyzing 阶段不能指定 field_versions；字段抽取结果不会重跑")
                fields = (getattr(file_record, "config_snapshot", None) or {}).get("fields")
                if fields is None:
                    fields = await resolve_field_configs(db, type_id)
                rules = await resolve_rule_configs(db, type_id, rule_versions_body)
                config_snapshot = {"fields": fields, "rules": rules}
            else:
                config_snapshot = await resolve_file_config_snapshot(
                    db, type_id, field_versions_body, rule_versions_body
                )
        except ConfigVersionError as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # 全部校验通过后，同一事务递增 run_version、记录 retry_from_stage、保护 last_stable_progress 并认领租约
        new_run_version = current_run_version + 1
        file_record.run_version = new_run_version
        file_record.retry_from_stage = stage
        if old_progress and old_progress not in ACTIVE_LEASE_STAGES:
            file_record.last_stable_progress = old_progress
        file_record.progress = "queued"
        file_record.error = None
        file_record.lease_owner = INSTANCE_ID
        file_record.lease_expires_at = build_lease_expiry_expr(db, resolve_lease_ttl())
        if stage == "parsing" and effective_parser is not None:
            file_record.parser = effective_parser
        # 保留 files.config_snapshot 兼容详情查询接口；执行器直接使用本轮冻结快照 config_snapshot
        file_record.config_snapshot = config_snapshot
        await db.commit()

    log_id = new_log_id()
    from service.invocation_log_service import create_log
    await create_log(
        log_id=log_id, kind="file_retry", status="queued", file_id=file_id,
        file_name=file_name, file_size=file_size, type_id=type_id,
        request_input={"path": {"file_id": file_id, "stage": stage},
            "query": list(request.query_params.multi_items()) if request else []},
        parameters={"mode": mode, "type_id": type_id, "stage": stage, "parser": effective_parser,
            "run_version": new_run_version,
            "force_reparse": force_reparse,
            "callback_url": callback_url, "callback_mode": callback_mode.value,
            "input_params": input_params,
            "config_versions": version_map_from_snapshot(config_snapshot),
            "model_config": redact_model_config(model_config_body)}, created_at=datetime.now(),
    )

    if mode == "stream":
        deferred_holder: dict[str, Any] = {}
        return ClosingStreamingResponse(
            _stream_pipeline_entry(
                file_id,
                file_name,
                stage,
                log_id,
                new_run_version,
                lambda session: run_from_stage_stream(
                    file_id, stage, session, parser=effective_parser,
                    run_version=new_run_version,
                    frozen_config_snapshot=config_snapshot,
                    force_reparse=force_reparse,
                    deferred_holder=deferred_holder,
                    **({"model_config": request_model_config} if request_model_config is not None else {}),
                ),
                type_id=type_id,
                is_retry=True,
                enable_heartbeat=True,
                deferred_holder=deferred_holder,
                deferred_model_config=request_model_config,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    elif mode == "sync":
        await _execute_pipeline_entry(
            file_id,
            file_name,
            stage,
            log_id,
            new_run_version,
            lambda session: run_from_stage(
                file_id, stage, session, callback_url=callback_url,
                callback_mode=callback_mode.value,
                parser=effective_parser,
                run_version=new_run_version,
                frozen_config_snapshot=config_snapshot,
                force_reparse=force_reparse,
                defer_remote_polling=True,
                **({"model_config": request_model_config} if request_model_config is not None else {}),
            ),
            type_id=type_id,
            is_retry=True,
            enable_heartbeat=True,
            reraise=True,
            deferred_callback_url=callback_url,
            deferred_callback_mode=callback_mode.value,
            deferred_model_config=request_model_config,
            wait_if_deferred=True,
        )
        retry_resp_data = {
            "config_versions": version_map_from_snapshot(config_snapshot),
            "run_version": new_run_version,
        }
        if effective_parser is not None:
            retry_resp_data["parser"] = effective_parser
        return ResponseWrapper(
            message=f"已从 {stage} 阶段重试完成",
            data=retry_resp_data,
        )
    elif mode == "async":
        background_tasks.add_task(
            _execute_pipeline_entry,
            file_id,
            file_name,
            stage,
            log_id,
            new_run_version,
            lambda session: run_from_stage(
                file_id, stage, session, callback_url=callback_url,
                callback_mode=callback_mode.value,
                parser=effective_parser,
                run_version=new_run_version,
                frozen_config_snapshot=config_snapshot,
                force_reparse=force_reparse,
                defer_remote_polling=True,
                **({"model_config": request_model_config} if request_model_config is not None else {}),
            ),
            type_id=type_id,
            is_retry=True,
            enable_heartbeat=True,
            reraise=False,
            deferred_callback_url=callback_url,
            deferred_callback_mode=callback_mode.value,
            deferred_model_config=request_model_config,
        )
        retry_resp_data = {
            "config_versions": version_map_from_snapshot(config_snapshot),
            "run_version": new_run_version,
        }
        if effective_parser is not None:
            retry_resp_data["parser"] = effective_parser
        return ResponseWrapper(
            message=f"已从 {stage} 阶段开始重试",
            data=retry_resp_data,
        )
    else:
        raise HTTPException(status_code=422, detail=f"无效的 mode 参数: {mode}")


@router.post("/{file_id}/retry/extracting")
async def retry_extracting(
    file_id: str,
    background_tasks: BackgroundTasks,
    mode: PipelineMode = Query("async"),
    callback_url: Optional[str] = None,
    callback_mode: CallbackModeEnum = CallbackModeEnum.full,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
    model_config_body: Optional[Dict[str, Any]] = Body(
        None, embed=True, alias="model_config", description=MODEL_CONFIG_DESCRIPTION,
    ),
    field_versions_body: Optional[ConfigVersionMap] = Body(None, embed=True, alias="field_versions"),
    rule_versions_body: Optional[ConfigVersionMap] = Body(None, embed=True, alias="rule_versions"),
):
    """重试字段提取（支持 async/stream/sync）。"""
    return await retry_file(
        file_id=file_id,
        stage="extracting",
        background_tasks=background_tasks,
        mode=mode,
        parser=None,
        callback_url=callback_url,
        callback_mode=callback_mode,
        model_config_body=model_config_body,
        request=request,
        field_versions_body=field_versions_body,
        rule_versions_body=rule_versions_body,
    )


@router.post("/{file_id}/retry/analyzing")
async def retry_analyzing(
    file_id: str,
    background_tasks: BackgroundTasks,
    mode: PipelineMode = Query("async"),
    callback_url: Optional[str] = None,
    callback_mode: CallbackModeEnum = CallbackModeEnum.full,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
    model_config_body: Optional[Dict[str, Any]] = Body(
        None, embed=True, alias="model_config", description=MODEL_CONFIG_DESCRIPTION,
    ),
    field_versions_body: Optional[ConfigVersionMap] = Body(None, embed=True, alias="field_versions"),
    rule_versions_body: Optional[ConfigVersionMap] = Body(None, embed=True, alias="rule_versions"),
):
    """重试逻辑分析（支持 async/stream/sync）。"""
    return await retry_file(
        file_id=file_id,
        stage="analyzing",
        background_tasks=background_tasks,
        mode=mode,
        parser=None,
        callback_url=callback_url,
        callback_mode=callback_mode,
        model_config_body=model_config_body,
        request=request,
        field_versions_body=field_versions_body,
        rule_versions_body=rule_versions_body,
    )


@router.get("/{file_id}/tables", response_model=ResponseWrapper)
async def get_file_tables(
    file_id: str,
    page: Optional[int] = Query(None, ge=1, le=100000),
    page_size: Optional[int] = Query(None, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    """获取文件表格列表；可选传齐 page + page_size 分页，不传保持全量返回。"""
    stmt = select(FileTable).where(FileTable.file_id == file_id).order_by(FileTable.table_index)
    if page is not None and page_size is not None:
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    tables = result.scalars().all()

    return ResponseWrapper(
        data=[
            FileTableItem(
                file_id=t.file_id,
                table_index=t.table_index,
                total_table=t.total_table,
                table_name=t.table_name,
                table_content=t.table_content,
                page_num=t.page_num or "",
            ).model_dump()
            for t in tables
        ]
    )


@router.get("/{file_id}/chunks", response_model=ResponseWrapper)
async def get_file_chunks(
    file_id: str,
    page: Optional[int] = Query(None, ge=1, le=100000),
    page_size: Optional[int] = Query(None, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    """获取文件分块列表；可选传齐 page + page_size 分页，不传保持全量返回。"""
    stmt = select(FileChunk).where(FileChunk.file_id == file_id).order_by(FileChunk.chunk_index)
    if page is not None and page_size is not None:
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    chunks = result.scalars().all()

    return ResponseWrapper(
        data=[
            FileChunkItem(
                file_id=c.file_id,
                chunk_id=c.chunk_id,
                chunk_index=c.chunk_index,
                total_chunks=c.total_chunks,
                chunk_content=c.chunk_content,
                page_num=c.page_num or "",
            ).model_dump()
            for c in chunks
        ]
    )


@router.post("/{file_id}/recompute_page_mapping", response_model=ResponseWrapper)
async def recompute_page_mapping(file_id: str, db: AsyncSession = Depends(get_db)):
    """用落库的 md + middle_json 重算 page_mapping 并写回。

    供存量文件在不重新上传/重新解析的前提下,套用最新唯一锚定位算法刷新页码映射。
    文件不存在或无内容 → 404;middle_json 缺失 → 产出空映射(不报错)。
    """
    stmt = select(FileContent).where(FileContent.file_id == file_id)
    result = await db.execute(stmt)
    file_content = result.scalar_one_or_none()
    if not file_content or not file_content.file_content:
        raise HTTPException(status_code=404, detail="文件内容不存在")

    mapping = await asyncio.to_thread(
        build_page_mapping, file_content.file_content, file_content.middle_json or ""
    )
    file_content.page_mapping = mapping
    await db.commit()

    pages = [m["page_num"] for m in mapping]
    return ResponseWrapper(data={
        "file_id": file_id,
        "anchor_count": len(mapping),
        "page_min": min(pages) if pages else None,
        "page_max": max(pages) if pages else None,
    })


@router.get("/{file_id}/outline", response_model=ResponseWrapper)
async def get_file_outline(
    file_id: str,
    db: AsyncSession = Depends(get_db),
    include_tree_content: bool = Query(
        True, description="是否返回含子树的 tree_content；传 false 可显著减少大文档响应体积。"
    ),
):
    """获取文件大纲(基于 parse_sections 正则解析的章节列表,含切片后的正文)。

    与抽取阶段 search_section 使用的章节口径完全一致 —
    前端看到什么 = 抽取时能匹配到什么。文件不存在或内容为空 → 返回空列表(非 404),
    与 /tables、/chunks 行为一致。
    """
    if not isinstance(include_tree_content, bool):
        include_tree_content = bool(getattr(include_tree_content, "default", True))

    stmt = select(FileContent.file_content, FileContent.page_mapping).where(
        FileContent.file_id == file_id
    )
    result = await db.execute(stmt)
    file_content = result.one_or_none()

    if not file_content or not file_content.file_content:
        return ResponseWrapper(data=[])

    content = file_content.file_content
    page_mapping = file_content.page_mapping or []
    sections = parse_sections(content)

    items = []
    for s in sections:
        start_page, end_page = lookup_section_page_range(
            content, page_mapping, s.start_pos, s.tree_end_pos
        )
        if s.end_pos == s.tree_end_pos:
            content_start_page, content_end_page = start_page, end_page
        else:
            content_start_page, content_end_page = lookup_section_page_range(
                content, page_mapping, s.start_pos, s.end_pos
            )
            if (
                start_page is not None
                and end_page is not None
                and content_start_page is not None
                and content_end_page is not None
            ):
                content_start_page = max(start_page, min(content_start_page, end_page))
                content_end_page = max(content_start_page, min(content_end_page, end_page))

        item = {
            "index": s.index,
            "number": s.number,
            "title": s.title,
            "level": s.level,
            "numbered": s.numbered,
            "content": content[s.start_pos:s.end_pos],          # 自身正文（平铺）
            "start_pos": s.start_pos,
            "end_pos": s.end_pos,
            "tree_end_pos": s.tree_end_pos,
            "start_page": start_page,
            "end_page": end_page,
            "content_start_page": content_start_page,
            "content_end_page": content_end_page,
        }
        if include_tree_content:
            item["tree_content"] = content[s.start_pos:s.tree_end_pos]  # 含子树
        items.append(item)

    return ResponseWrapper(data=items)


@router.get("/{file_id}/content", response_model=ResponseWrapper)
async def get_file_content_by_page(file_id: str, db: AsyncSession = Depends(get_db)):
    """按页返回文件 markdown 内容：[{"page_num": 1, "content": "..."}, ...]。

    基于 parsing 阶段落库的 page_mapping 逐页切分整篇 markdown，页码升序。
    文件不存在/内容为空/无 page_mapping（存量老文件重解析前无 bbox 亦无逐页锚点）
    → 返回空列表（非 404），与 /tables、/chunks、/outline 行为一致。
    """
    stmt = select(FileContent.file_content, FileContent.page_mapping).where(
        FileContent.file_id == file_id
    )
    result = await db.execute(stmt)
    file_content = result.one_or_none()

    if not file_content or not file_content.file_content:
        return ResponseWrapper(data=[])

    pages = split_md_by_pages(file_content.file_content, file_content.page_mapping or [])

    return ResponseWrapper(data=pages)


@router.get("/{file_id}/extraction", response_model=ResponseWrapper)
async def get_extraction_results(file_id: str, db: AsyncSession = Depends(get_db)):
    """获取文件字段提取结果（含字段名称）。"""
    config_snapshot = (await db.execute(
        select(FileModel.config_snapshot).where(FileModel.file_id == file_id)
    )).scalar_one_or_none()
    selected_configs = {
        item.get("field_id"): item
        for item in ((config_snapshot or {}).get("fields", []))
    }
    stmt = (
        select(ExtractionResult, ExtractionField.field_name)
        .outerjoin(
            ExtractionField,
            ExtractionResult.field_id == ExtractionField.field_id,
        )
        .where(ExtractionResult.file_id == file_id)
        .order_by(ExtractionField.priority)
    )
    result = await db.execute(stmt)
    rows = result.all()
    rows.sort(key=lambda pair: (
        selected_configs.get(pair[0].field_id, {}).get("priority", 0) or 0,
        pair[0].field_id,
    ))

    items = []
    for r, field_name in rows:
        model_pages = read_model_pages(r)
        selected_config = selected_configs.get(r.field_id, {})
        items.append(
            ExtractionResultItem(
                file_id=r.file_id,
                field_id=r.field_id,
                version=int(r.field_version or selected_config.get("version") or 1),
                field_name=selected_config.get("field_name") or field_name,
                extracted_value=r.extracted_value,
                reason=r.reason,
                pages=model_pages,
                source_pages=derive_source_pages(model_pages, r.source_refs),
                source_refs=strip_legacy_model_pages(r.source_refs),
                token_usage=r.token_usage,
            ).model_dump()
        )
    return ResponseWrapper(data=items)


@router.get("/{file_id}/analysis", response_model=ResponseWrapper)
async def get_analysis_results(file_id: str, db: AsyncSession = Depends(get_db)):
    """获取文件逻辑分析结果（含规则名称与类型）。"""
    config_snapshot = (await db.execute(
        select(FileModel.config_snapshot).where(FileModel.file_id == file_id)
    )).scalar_one_or_none()
    selected_configs = {
        item.get("rule_id"): item
        for item in ((config_snapshot or {}).get("rules", []))
    }
    stmt = (
        select(AnalysisResult, AnalysisRule.rule_name, AnalysisRule.rule_type)
        .outerjoin(
            AnalysisRule,
            AnalysisResult.rule_id == AnalysisRule.rule_id,
        )
        .where(AnalysisResult.file_id == file_id)
    )
    result = await db.execute(stmt)
    rows = result.all()

    # 仅回查快照未命中的精确 (rule_id, version)，避免拉取全历史版本
    missing_version_keys: set[tuple[str, int]] = set()
    for r, _name, _type in rows:
        selected_config = selected_configs.get(r.rule_id) or {}
        version = int(r.rule_version or selected_config.get("version") or 1)
        if not (selected_config and int(selected_config.get("version") or 1) == version):
            missing_version_keys.add((r.rule_id, version))
    history_rows = (await db.execute(
        select(
            AnalysisRuleVersion.rule_id,
            AnalysisRuleVersion.version,
            AnalysisRuleVersion.config,
        ).where(
            tuple_(AnalysisRuleVersion.rule_id, AnalysisRuleVersion.version).in_(
                sorted(missing_version_keys)
            )
        )
    )).all() if missing_version_keys else []
    history_configs = {
        (rule_id, version): config
        for rule_id, version, config in history_rows
    }

    items = []
    for r, rule_name, rule_type in rows:
        selected_config = selected_configs.get(r.rule_id)
        display_config = _analysis_result_display_config(
            r, selected_config, history_configs
        )
        items.append(AnalysisResultItem(
            file_id=r.file_id,
            rule_id=r.rule_id,
            version=int(r.rule_version or (selected_config or {}).get("version") or 1),
            rule_name=display_config.get("rule_name") or rule_name,
            rule_type=display_config.get("rule_type") or rule_type,
            result_value=r.result_value,
            input_values=r.input_values,
            reason=r.reason,
            source_refs=r.source_refs,
            token_usage=r.token_usage,
        ).model_dump())
    return ResponseWrapper(data=items)


def _analysis_result_display_config(
    result: AnalysisResult,
    selected_config: Dict[str, Any] | None,
    history_configs: Dict[tuple[str, int], Dict[str, Any]],
) -> Dict[str, Any]:
    """优先使用与结果版本一致的文件快照，否则查对应版本配置。"""
    selected_config = selected_config or {}
    version = int(result.rule_version or selected_config.get("version") or 1)
    if selected_config and int(selected_config.get("version") or 1) == version:
        return selected_config
    return history_configs.get((result.rule_id, version)) or selected_config


@router.get("/{file_id}/detail", response_model=ResponseWrapper)
async def get_file_detail(file_id: str, db: AsyncSession = Depends(get_db)):
    """获取文件完整详情（含所有时间字段）。"""
    stmt = select(FileModel).where(FileModel.file_id == file_id)
    result = await db.execute(stmt)
    file_record = result.scalar_one_or_none()

    if not file_record:
        raise HTTPException(status_code=404, detail="文件不存在")

    return ResponseWrapper(
        data=FileDetailResponse(
            file_id=file_record.file_id,
            file_name=file_record.file_name,
            file_size=file_record.file_size,
            progress=file_record.progress,
            parsing_substage=getattr(file_record, "parsing_substage", None),
            type_id=file_record.type_id or "default",
            parser=getattr(file_record, "parser", None),
            input_params=file_record.input_params or None,
            config_versions=version_map_from_snapshot(file_record.config_snapshot),
            error=file_record.error,
            create_time=file_record.create_time,
            updated_at=file_record.updated_at,
            start_parsing_time=file_record.start_parsing_time,
            end_parsing_time=file_record.end_parsing_time,
            start_tableing_time=file_record.start_tableing_time,
            end_tableing_time=file_record.end_tableing_time,
            start_chunking_time=file_record.start_chunking_time,
            end_chunking_time=file_record.end_chunking_time,
            start_embedding_time=file_record.start_embedding_time,
            end_embedding_time=file_record.end_embedding_time,
            start_extracting_time=file_record.start_extracting_time,
            end_extracting_time=file_record.end_extracting_time,
            start_analyzing_time=file_record.start_analyzing_time,
            end_analyzing_time=file_record.end_analyzing_time,
        ).model_dump()
    )
