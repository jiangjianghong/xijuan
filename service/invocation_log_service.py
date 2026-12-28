"""业务调用日志的持久化与结果快照。"""

from __future__ import annotations

import uuid
import asyncio
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, tuple_, update
from loguru import logger

from model.database import get_session_factory
from model.tables import (
    AnalysisResult,
    AnalysisRule,
    AnalysisRuleVersion,
    ExtractionField,
    ExtractionResult,
    File,
    InvocationLog,
)
from service.stage_status import shield_async
from utils.errors import _truncate, format_exception
from utils.model_config import redact_model_config
from utils.token_usage import TokenUsageScope, bind_token_usage_scope

_LOG_FINALIZE_TIMEOUT = 3.0
_STAGE_NAMES = ("parsing", "tableing", "chunking", "embedding", "extracting", "analyzing")

# 追踪当前协程内的独立分析 log_id 是否已在 complete_analysis_log 中合并写入 token_usage。
_active_analysis_state: ContextVar[tuple[str | None, dict[str, bool]] | None] = ContextVar(
    "active_analysis_log_state", default=None
)
# 追踪释放 pipeline_slot 后异步执行的文件日志收尾短任务，避免被 GC 提前回收。
_pending_finalize_tasks: set[asyncio.Task[Any]] = set()


def _normalize_error(error: str | BaseException | None) -> str | None:
    """统一截断 error 文案至 4000 字符，避免超长文本写库触发 DataError 1406。"""
    if error is None:
        return None
    if isinstance(error, BaseException):
        return format_exception(error)
    return _truncate(str(error))


def _holds_pipeline_slot(file_id: str) -> bool:
    """判断当前协程上下文是否正持有指定 file_id 的 global_pipeline 槽位。"""
    try:
        from utils.concurrency import _limiters

        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return False
    limiter = _limiters.get((loop_id, "global_pipeline"))
    if limiter is None:
        return False
    stack = limiter._token_stack.get()
    if not stack:
        return False
    return any(
        isinstance(limiter._holders.get(tok), dict)
        and limiter._holders[tok].get("file_id") == file_id
        for tok in stack
    )


async def wait_pending_file_log_finalizers(timeout: float | None = None) -> None:
    """等待已派发的后台文件日志收尾任务完成（供优雅停机或测试断言使用）。"""
    if not _pending_finalize_tasks:
        return
    tasks = list(_pending_finalize_tasks)
    if timeout is None:
        await asyncio.gather(*tasks, return_exceptions=True)
    else:
        await asyncio.wait(tasks, timeout=timeout)


def new_log_id() -> str:
    return uuid.uuid4().hex


async def create_log(**values: Any) -> str:
    values = redact_model_config(values)
    if "error" in values:
        values["error"] = _normalize_error(values["error"])
    log_id = values.pop("log_id", None) or new_log_id()
    try:
        async with get_session_factory()() as session:
            session.add(InvocationLog(log_id=log_id, **values))
            await session.commit()
    except Exception:
        # 日志表升级期间不阻断原有业务调用；服务初始化会自动建表。
        logger.exception("创建调用日志失败: log_id={}", log_id)
    return log_id


async def update_log(log_id: str, **values: Any) -> None:
    if "error" in values:
        values["error"] = _normalize_error(values["error"])
    values["updated_at"] = datetime.now()
    async with get_session_factory()() as session:
        await session.execute(update(InvocationLog).where(InvocationLog.log_id == log_id).values(**values))
        await session.commit()


async def safe_update_log(log_id: str | None, **values: Any) -> None:
    """记录更新失败不改变已经执行的业务结果。"""
    if not log_id:
        return
    try:
        await update_log(log_id, **values)
    except Exception:
        logger.exception("更新调用日志失败: log_id={}", log_id)


@asynccontextmanager
async def track_analysis_call(log_id: str | None):
    await safe_update_log(log_id, status="running", started_at=datetime.now())
    usage = TokenUsageScope("independent_analysis", {})
    error: str | None = None
    state = {"completed": False}
    state_token = _active_analysis_state.set((log_id, state))
    try:
        with bind_token_usage_scope(usage):
            yield usage
    except (asyncio.CancelledError, GeneratorExit):
        error = "流式连接关闭，独立分析已中断"
        raise
    except BaseException as exc:
        error = format_exception(exc)
        raise
    finally:
        _active_analysis_state.reset(state_token)
        finalize_coro = None
        if error is not None:
            finalize_coro = safe_update_log(
                log_id,
                status="failed",
                error=error,
                finished_at=datetime.now(),
                **_usage_log_fields(usage.snapshot()),
            )
        elif not state["completed"]:
            # 若 complete_analysis_log 已经合并写入了 token_usage，跳过多余的第 2 次 UPDATE。
            finalize_coro = safe_update_log(log_id, **_usage_log_fields(usage.snapshot()))
        if finalize_coro is not None:
            await shield_async(
                finalize_coro,
                timeout=_LOG_FINALIZE_TIMEOUT,
                desc=f"finalize_analysis_log:{log_id}",
            )


async def complete_analysis_log(log_id: str | None, result: dict) -> None:
    """批次正常返回也可能含失败项/规则，列表标成部分失败；合并 token_usage 到同一次 UPDATE。"""
    from utils.token_usage import current_token_usage

    usage = current_token_usage()
    if usage and (usage.get("actual_calls") or usage.get("estimated_calls")):
        result["token_usage"] = usage
    failed = any(item.get("failed", 0) or item.get("error") for item in result.get("items", []))
    values: dict[str, Any] = {
        "status": "partial_failed" if failed else "complete",
        "result": {"analysis": result},
        "finished_at": datetime.now(),
    }
    if usage is not None:
        values.update(_usage_log_fields(usage))
    await safe_update_log(log_id, **values)
    active = _active_analysis_state.get()
    if active is not None and active[0] == log_id:
        active[1]["completed"] = True


def _build_finalize_coro(
    log_id: str,
    file_id: str,
    error: str | None,
    usage_snapshot: dict | None,
    *,
    run_version: int | None = None,
    summary: dict[str, Any] | None = None,
):
    async def _finalize_file() -> None:
        try:
            extra_kwargs: dict[str, Any] = {}
            if run_version is not None:
                extra_kwargs["run_version"] = run_version
            if summary is not None:
                extra_kwargs["summary"] = summary
            await finalize_file_log(
                log_id,
                file_id,
                error,
                token_usage=usage_snapshot,
                **extra_kwargs,
            )
        except Exception:
            logger.exception("保存文件调用日志快照失败: log_id={}", log_id)
            await safe_update_log(
                log_id,
                status="failed",
                error=_normalize_error(error) or "保存结果快照失败",
                finished_at=datetime.now(),
                **_usage_log_fields(usage_snapshot),
            )

    return _finalize_file


@asynccontextmanager
async def track_file_call(
    log_id: str | None,
    file_id: str,
    session,
    *,
    bind_scope: bool = True,
    run_version: int | None = None,
    summary: dict[str, Any] | None = None,
    preserve_started_at: bool = False,
):
    """仅正式上传和重试使用；调试接口不进入此上下文。

    流式路径传 ``bind_scope=False``，改由 ``bind_context_stream`` 逐 ``anext()``
    绑定 ``bind_token_usage_scope(usage)``，避免跨 ``yield`` 持有 ``ContextVar``。

    若当前正持有 ``global_pipeline`` 槽位，退出时将 ``finalize_file_log`` 异步派发
    到受跟踪的后台短任务，避免日志写库阻塞管线槽位归还；收尾日志一律使用独立短会话，
    不在 ``finally`` 中对外部共享 ``session`` 执行可能阻塞的回滚。
    """
    del session  # 保留参数签名兼容；收尾日志使用独立短会话
    if preserve_started_at:
        if log_id:
            now = datetime.now()
            try:
                async with get_session_factory()() as log_session:
                    await log_session.execute(
                        update(InvocationLog)
                        .where(InvocationLog.log_id == log_id)
                        .values(
                            status="running",
                            error=None,
                            finished_at=None,
                            started_at=func.coalesce(InvocationLog.started_at, now),
                            updated_at=now,
                        )
                    )
                    await log_session.commit()
            except Exception:
                logger.exception("续接更新调用日志失败: log_id={}", log_id)
    else:
        await safe_update_log(log_id, status="running", started_at=datetime.now())
    error: str | None = None
    usage = TokenUsageScope("file_processing", {})
    scope_cm = bind_token_usage_scope(usage) if bind_scope else nullcontext(usage)
    try:
        with scope_cm:
            yield usage
    except (asyncio.CancelledError, GeneratorExit):
        error = "流式连接关闭，文件处理已中断"
        raise
    except BaseException as exc:
        error = format_exception(exc)
        raise
    finally:
        # 异步 MinerU 轮询解耦时，提交阶段退出不收尾日志，交由后台轮询器续接后统一收尾。
        if log_id and not getattr(usage, "defer_finalize", False):
            effective_run_version = (
                run_version if run_version is not None else getattr(usage, "run_version", None)
            )
            effective_summary = (
                summary if summary is not None else getattr(usage, "file_log_summary", None)
            )
            finalize_fn = _build_finalize_coro(
                log_id,
                file_id,
                error,
                usage.snapshot(),
                run_version=effective_run_version,
                summary=effective_summary,
            )
            desc = f"finalize_file_log:{log_id}:{file_id}"
            if _holds_pipeline_slot(file_id):
                # 仅排入事件循环就绪队列，确保 track_file_call 立即退出并归还 global_pipeline 槽位。
                task = asyncio.create_task(
                    shield_async(finalize_fn(), timeout=_LOG_FINALIZE_TIMEOUT, desc=desc),
                    name=desc,
                )
                _pending_finalize_tasks.add(task)
                task.add_done_callback(_pending_finalize_tasks.discard)
            else:
                await shield_async(
                    finalize_fn(),
                    timeout=_LOG_FINALIZE_TIMEOUT,
                    desc=desc,
                )


def _usage_log_fields(usage: dict | None) -> dict:
    if not usage:
        return {"token_usage": None, "actual_total_tokens": None,
                "estimated_total_tokens": None, "actual_calls": None, "estimated_calls": None}
    actual = usage.get("actual") or {}
    estimated = usage.get("estimated") or {}
    return {
        "token_usage": usage,
        "actual_total_tokens": (
            actual.get("total_tokens") if usage.get("actual_total_known_calls")
            else 0 if not usage.get("actual_calls") else None
        ),
        "estimated_total_tokens": (
            estimated.get("total_tokens") if usage.get("estimated_total_known_calls")
            else 0 if not usage.get("estimated_calls") else None
        ),
        "actual_calls": usage.get("actual_calls", 0),
        "estimated_calls": usage.get("estimated_calls", 0),
    }


async def _load_extraction_snapshot(
    session, file_id: str, config_snapshot: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """复用单次读取的 config_snapshot 组装字段抽取结果快照，避免重复查 File。"""
    from model.schemas import ExtractionResultItem
    from service.extraction_service import (
        derive_source_pages,
        read_model_pages,
        strip_legacy_model_pages,
    )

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
    rows = (await session.execute(stmt)).all()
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
    return items


async def _load_analysis_snapshot(
    session, file_id: str, config_snapshot: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """复用单次读取的 config_snapshot 组装逻辑分析结果快照，仅回查缺失的精确版本。"""
    from blue_print.file_router import _analysis_result_display_config
    from model.schemas import AnalysisResultItem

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
    rows = (await session.execute(stmt)).all()

    missing_version_keys: set[tuple[str, int]] = set()
    for r, _name, _type in rows:
        selected_config = selected_configs.get(r.rule_id) or {}
        version = int(r.rule_version or selected_config.get("version") or 1)
        if not (selected_config and int(selected_config.get("version") or 1) == version):
            missing_version_keys.add((r.rule_id, version))
    history_rows = (await session.execute(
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
    return items


async def finalize_file_log(
    log_id: str,
    file_id: str,
    error: str | None = None,
    *,
    token_usage: dict | None = None,
    run_version: int | None = None,
    summary: dict[str, Any] | None = None,
) -> None:
    """从内存汇总或单次轻量 File 查询生成稳定快照，避免重复查库与跨版本串数据。"""
    normalized_error = _normalize_error(error)
    now = datetime.now()
    if summary is not None:
        status = (
            "complete"
            if summary.get("progress") == "complete" and not normalized_error
            else "failed"
        )
        values: dict[str, Any] = {
            "status": status,
            "error": normalized_error or _normalize_error(summary.get("error")),
            "finished_at": now,
            "updated_at": now,
            **_usage_log_fields(token_usage),
        }
        for key in ("type_id", "file_name", "file_size", "stage_times", "result"):
            if key in summary:
                values[key] = summary[key]
        async with get_session_factory()() as session:
            await session.execute(
                update(InvocationLog).where(InvocationLog.log_id == log_id).values(**values)
            )
            await session.commit()
        return

    async with get_session_factory()() as session:
        file_stmt = select(
            File.type_id,
            File.file_name,
            File.file_size,
            File.progress,
            File.error,
            File.run_version,
            File.config_snapshot,
            *(getattr(File, f"start_{stage}_time") for stage in _STAGE_NAMES),
            *(getattr(File, f"end_{stage}_time") for stage in _STAGE_NAMES),
        ).where(File.file_id == file_id)
        file_row = (await session.execute(file_stmt)).first()
        if file_row is None:
            await session.execute(update(InvocationLog).where(InvocationLog.log_id == log_id).values(
                status="failed",
                error=normalized_error or "文件记录不存在",
                finished_at=now,
                updated_at=now,
                **_usage_log_fields(token_usage),
            ))
            await session.commit()
            return

        # 传入本次 run_version 时校验归属，防止异步收尾读到新一轮重试的结果或状态。
        if (
            run_version is not None
            and file_row.run_version is not None
            and int(file_row.run_version) != int(run_version)
        ):
            await session.execute(update(InvocationLog).where(InvocationLog.log_id == log_id).values(
                status="failed",
                type_id=file_row.type_id,
                file_name=file_row.file_name,
                file_size=file_row.file_size,
                error=normalized_error or "文件已进入新一轮执行，跳过跨版本结果快照",
                finished_at=now,
                updated_at=now,
                **_usage_log_fields(token_usage),
            ))
            await session.commit()
            return

        extraction_items = await _load_extraction_snapshot(
            session, file_id, file_row.config_snapshot
        )
        analysis_items = await _load_analysis_snapshot(
            session, file_id, file_row.config_snapshot
        )
        stage_times = {}
        for stage in _STAGE_NAMES:
            start = getattr(file_row, f"start_{stage}_time", None)
            end = getattr(file_row, f"end_{stage}_time", None)
            stage_times[stage] = {
                "start": start.isoformat() if start else None,
                "end": end.isoformat() if end else None,
                "duration_ms": int((end - start).total_seconds() * 1000) if start and end else None,
            }
        result = {"extraction": extraction_items, "analysis": analysis_items}
        status = "complete" if file_row.progress == "complete" and not normalized_error else "failed"
        await session.execute(update(InvocationLog).where(InvocationLog.log_id == log_id).values(
            status=status, type_id=file_row.type_id, file_name=file_row.file_name, file_size=file_row.file_size,
            stage_times=stage_times, result=result,
            error=normalized_error or _normalize_error(file_row.error),
            finished_at=now, updated_at=now,
            **_usage_log_fields(token_usage),
        ))
        await session.commit()


async def recover_interrupted_logs(session) -> None:
    """单 worker 重启后，在途调用不能继续运行；保留活跃 remote_polling 任务日志交由轮询器收尾。"""
    active_remote_file_ids: list[str] = []
    try:
        rows = (
            await session.execute(
                select(File.file_id).where(
                    File.progress == "parsing",
                    File.parsing_substage == "remote_polling",
                    File.mineru_task_id.is_not(None),
                )
            )
        ).all()
        active_remote_file_ids = [row[0] for row in rows if row and row[0]]
    except Exception:
        # 兼容仅建了 invocation_log 表的 SQLite 单元测试环境
        try:
            await session.rollback()
        except Exception:
            pass
        active_remote_file_ids = []

    conditions = [InvocationLog.status.in_(["queued", "running"])]
    if active_remote_file_ids:
        from sqlalchemy import not_, and_

        conditions.append(
            not_(
                and_(
                    InvocationLog.kind.in_(["file_parse", "file_retry"]),
                    InvocationLog.file_id.in_(active_remote_file_ids),
                )
            )
        )
    await session.execute(
        update(InvocationLog)
        .where(*conditions)
        .values(
            status="failed",
            error="服务重启，调用中断，请重新提交",
            finished_at=datetime.now(),
        )
    )
    await session.commit()
