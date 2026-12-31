"""MinerU 异步任务后台轻量轮询器（Bug 25 阶段 1）。

设计要点：
- 零依赖 `job_run` 表：仅扫描 `files` 表 `progress='parsing' AND parsing_substage='remote_polling'`；
- 零任务时每轮仅执行 1 条极轻量索引查询；
- 使用共享 `model_client` 与有界并发（`Semaphore(8)`）轻量查询远端状态；
- 远端完成时以原子 CAS 抢占 `parsing_substage='fetching'`，仅 `rowcount == 1` 者拉起下游推进，
  防止双 poller 重复拉取结果；
- 401/403（`auth_error`）与连续未知状态（满 3 次）均保留 `mineru_task_id` 与指纹供核对。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import time
from typing import Any, Awaitable, Callable, Optional
from uuid import uuid4
import weakref

import anyio
from loguru import logger
from sqlalchemy import or_, select, update

from logs import log_context
from model.database import get_session_factory
from model.tables import File, FileContent, InvocationLog
from service.invocation_log_service import (
    finalize_file_log,
    safe_update_log,
    track_file_call,
)
from service.lease_service import (
    INSTANCE_ID,
    POLLER_LEASE_PREFIX,
    build_lease_expiry_expr,
    build_now_expr,
    build_poller_lease_owner,
    heartbeat_loop,
    release_file_lease,
    resolve_lease_ttl,
)
from service.mineru_client import (
    MineruAuthError,
    MineruTaskTerminalError,
    MineruUnknownStateError,
    fetch_async_result_once,
    poll_task_status_once,
)
from service.parse_service import notify_remote_slot_released
from service.pipeline_gate import pipeline_slot
from service.pipeline_service import (
    _build_page_mapping_with_metrics,
    persist_remote_parsing_result,
    resume_pipeline_from_tableing,
)
from service.stage_status import (
    StaleRunError,
    assert_run_active,
    mark_file_failed_shielded,
    mark_file_failed_with_retry,
    shield_async,
)
from utils.callback import notify_callback
from utils.concurrency import get_limiter, limiter_context
from utils.config import get_config
from utils.errors import format_exception

_POLL_CONCURRENCY = 8
_FETCH_CONCURRENCY = 4
_POLL_BATCH_LIMIT = 50
_MAX_UNKNOWN_STATES = 3
_AUTH_BACKOFF_SECONDS = 30.0
_RESUME_SHUTDOWN_TIMEOUT = 8.0

_unknown_state_counts: dict[tuple[str, str], int] = {}
_auth_backoff_until: dict[tuple[str, str], float] = {}
_deferred_contexts: dict[tuple[str, Optional[int]], dict[str, Any]] = {}
_active_resume_tasks: set[asyncio.Task[Any]] = set()
_fetch_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_fetch_semaphore() -> asyncio.Semaphore:
    """按事件循环隔离结果拉取与 page_mapping 构建并发度，防并发完成时的内存峰值。"""
    loop = asyncio.get_running_loop()
    sem = _fetch_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_FETCH_CONCURRENCY)
        _fetch_semaphores[loop] = sem
    return sem


def _normalize_context_key(file_id: str, run_version: Optional[int]) -> tuple[str, Optional[int]]:
    return (file_id, int(run_version) if run_version is not None else None)


def register_deferred_context(
    file_id: str,
    run_version: Optional[int],
    *,
    callback_url: Optional[str] = None,
    callback_mode: Optional[str] = None,
    log_id: Optional[str] = None,
    model_config: Optional[dict[str, Any]] = None,
    type_id: str = "default",
    file_name: str = "",
    is_retry: bool = False,
) -> None:
    """登记异步提交后待后台轮询器续接的上下文（回调/日志/模型配置覆盖）。"""
    key = _normalize_context_key(file_id, run_version)
    _deferred_contexts[key] = {
        "_registered": True,
        "callback_url": callback_url,
        "callback_mode": callback_mode,
        "log_id": log_id,
        "model_config": model_config,
        "type_id": type_id,
        "file_name": file_name,
        "is_retry": is_retry,
    }


def discard_deferred_context(file_id: str, run_version: Optional[int]) -> None:
    """清理未移交后台轮询器的预登记上下文，防止非异步路径内存残留。"""
    _deferred_contexts.pop(_normalize_context_key(file_id, run_version), None)


def rebind_deferred_context(
    file_id: str,
    old_run_version: Optional[int],
    new_run_version: Optional[int],
) -> None:
    """若实际 run_version 与预登记键不同，将仍在内存中的上下文迁移到新键。"""
    old_key = _normalize_context_key(file_id, old_run_version)
    new_key = _normalize_context_key(file_id, new_run_version)
    if old_key == new_key:
        return
    ctx = _deferred_contexts.pop(old_key, None)
    if ctx is not None:
        _deferred_contexts[new_key] = ctx


def pop_deferred_context(
    file_id: str, run_version: Optional[int]
) -> dict[str, Any]:
    """取出并清理异步续接上下文（不存在时返回空字典）。"""
    key = _normalize_context_key(file_id, run_version)
    ctx = _deferred_contexts.pop(key, None)
    if ctx is not None:
        return ctx
    return _deferred_contexts.pop((file_id, None), None) or {}


def _strip_redacted_secrets(raw_model_config: Any) -> Optional[dict[str, Any]]:
    """从调用日志恢复 model_config 时剔除脱敏占位符，防止将 '***' 当作密钥发送。"""
    if not isinstance(raw_model_config, dict):
        return None
    cleaned: dict[str, Any] = {}
    for group, fields in raw_model_config.items():
        if not isinstance(fields, dict):
            continue
        group_clean = {
            k: v
            for k, v in fields.items()
            if not (k in ("api_key", "llm_api_key") and v == "***")
        }
        if group_clean:
            cleaned[group] = group_clean
    return cleaned or None


async def resolve_deferred_context(
    session_factory: Any,
    file_id: str,
    run_version: Optional[int],
) -> dict[str, Any]:
    """优先取内存预登记上下文；未命中时从 invocation_log 持久化表恢复回调与日志 ID。"""
    ctx = pop_deferred_context(file_id, run_version)
    if ctx.get("_registered"):
        return ctx

    if session_factory is None:
        return ctx

    try:
        async with session_factory() as s:
            rows = (
                await s.execute(
                    select(
                        InvocationLog.log_id,
                        InvocationLog.kind,
                        InvocationLog.status,
                        InvocationLog.type_id,
                        InvocationLog.file_name,
                        InvocationLog.parameters,
                    )
                    .where(
                        InvocationLog.file_id == file_id,
                        InvocationLog.kind.in_(("file_parse", "file_retry")),
                    )
                    .order_by(
                        InvocationLog.created_at.desc(),
                        InvocationLog.log_id.desc(),
                    )
                    .limit(5)
                )
            ).all()
    except Exception as exc:
        logger.warning(
            "从调用日志表查询异步续接上下文失败: file_id={}, run_version={}, error={}",
            file_id,
            run_version,
            format_exception(exc),
        )
        return ctx

    matched = None
    target_ver = int(run_version) if run_version is not None else None
    if target_ver is not None:
        for row in rows:
            params = row.parameters if isinstance(row.parameters, dict) else {}
            raw_ver = params.get("run_version")
            if raw_ver is not None:
                try:
                    if int(raw_ver) == target_ver:
                        matched = row
                        break
                except (TypeError, ValueError):
                    continue
    if matched is None:
        for row in rows:
            params = row.parameters if isinstance(row.parameters, dict) else {}
            if row.status in ("running", "queued") and params.get("run_version") is None:
                matched = row
                break
    if matched is None:
        return ctx

    params = matched.parameters if isinstance(matched.parameters, dict) else {}
    restored = {
        "_registered": True,
        "_restored_from_db": True,
        "callback_url": params.get("callback_url"),
        "callback_mode": params.get("callback_mode"),
        "log_id": matched.log_id,
        "model_config": _strip_redacted_secrets(params.get("model_config")),
        "type_id": params.get("type_id") or matched.type_id or "default",
        "file_name": matched.file_name or "",
        "is_retry": matched.kind == "file_retry",
    }
    logger.info(
        "从调用日志表恢复 MinerU 异步续接上下文: file_id={}, run_version={}, log_id={}, has_callback={}",
        file_id,
        run_version,
        matched.log_id,
        bool(restored["callback_url"]),
    )
    return restored


async def _finalize_poller_failure_log(
    log_id: Optional[str],
    file_id: str,
    err: BaseException,
    *,
    run_version: Optional[int] = None,
) -> None:
    """后台轮询器在远端任务失败出口统一收尾 invocation_log，避免日志卡在 running。"""
    if not log_id:
        return
    err_text = format_exception(err)
    try:
        await shield_async(
            finalize_file_log(log_id, file_id, err_text, run_version=run_version),
            desc=f"finalize_poller_failure_log:{log_id}:{file_id}",
        )
    except Exception:
        await shield_async(
            safe_update_log(
                log_id,
                status="failed",
                error=err_text,
                finished_at=datetime.now(),
            ),
            desc=f"fallback_poller_failure_log:{log_id}:{file_id}",
        )


def clear_poller_state() -> None:
    """重置进程内计数、退避与上下文（供测试隔离使用）。"""
    _unknown_state_counts.clear()
    _auth_backoff_until.clear()
    _deferred_contexts.clear()


def _cleanup_task_tracking(file_id: str, task_id: str) -> None:
    key = (file_id, task_id)
    _unknown_state_counts.pop(key, None)
    _auth_backoff_until.pop(key, None)


def _on_resume_task_done(task: asyncio.Task[Any]) -> None:
    _active_resume_tasks.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.warning(
            "MinerU 异步续接任务异常退出: task={}, error={}",
            task.get_name(),
            format_exception(exc),
        )


def _build_poller_affinity_condition(session: Any, effective_instance: str) -> Any:
    """仅允许扫描/接管：本实例亲和任务、无绑定公共任务或原实例租约已过期任务。"""
    my_poller_owner = build_poller_lease_owner(effective_instance)
    now_expr = build_now_expr(session)
    return or_(
        File.lease_owner.is_(None),
        File.lease_owner == POLLER_LEASE_PREFIX,
        File.lease_owner == my_poller_owner,
        File.lease_owner == effective_instance,
        File.lease_expires_at.is_(None),
        File.lease_expires_at < now_expr,
    )


async def _refresh_remote_polling_lease(
    session_factory: Any,
    file_id: str,
    run_version: Optional[int],
    *,
    effective_instance: Optional[str] = None,
) -> bool:
    inst = (effective_instance or INSTANCE_ID).strip()
    my_poller_owner = build_poller_lease_owner(inst)
    async with session_factory() as s:
        conditions = [
            File.file_id == file_id,
            File.progress == "parsing",
            File.parsing_substage == "remote_polling",
            _build_poller_affinity_condition(s, inst),
        ]
        if run_version is not None:
            conditions.append(File.run_version == int(run_version))
        res = await s.execute(
            update(File)
            .where(*conditions)
            .values(
                lease_owner=my_poller_owner,
                lease_expires_at=build_lease_expiry_expr(s, resolve_lease_ttl()),
            )
        )
        await s.commit()
        return bool((getattr(res, "rowcount", 0) or 0) > 0)


async def _safe_refresh_polling_lease(
    session_factory: Any,
    file_id: str,
    run_version: Optional[int],
    effective_instance: str,
) -> None:
    try:
        await _refresh_remote_polling_lease(
            session_factory,
            file_id,
            run_version,
            effective_instance=effective_instance,
        )
    except Exception as exc:
        logger.warning(
            "刷新 remote_polling 租约心跳失败: file_id={}, error={}",
            file_id,
            exc,
        )


async def _release_owned_remote_polling_leases(
    session_factory: Any = None,
    *,
    effective_instance: Optional[str] = None,
) -> int:
    """优雅停机时将本实例亲和租约降级回公共标识，便于新进程首轮无缝接管。"""
    sf = session_factory if session_factory is not None else get_session_factory()
    my_poller_owner = build_poller_lease_owner(effective_instance or INSTANCE_ID)
    async with sf() as s:
        res = await s.execute(
            update(File)
            .where(
                File.progress == "parsing",
                File.parsing_substage == "remote_polling",
                File.lease_owner == my_poller_owner,
            )
            .values(lease_owner=POLLER_LEASE_PREFIX)
        )
        await s.commit()
        count = int(getattr(res, "rowcount", 0) or 0)
    if count > 0:
        logger.info(
            "优雅停机已移交 remote_polling 轮询亲和租约: owner={}, count={}",
            my_poller_owner,
            count,
        )
    return count


async def _claim_fetching_cas(
    session_factory: Any,
    file_id: str,
    run_version: Optional[int],
    claim_owner: str,
    *,
    effective_instance: Optional[str] = None,
) -> bool:
    """原子 CAS：`remote_polling` → `fetching`，防多 poller 重复拉取结果。"""
    inst = (effective_instance or INSTANCE_ID).strip()
    async with session_factory() as s:
        conditions = [
            File.file_id == file_id,
            File.progress == "parsing",
            File.parsing_substage == "remote_polling",
            _build_poller_affinity_condition(s, inst),
        ]
        if run_version is not None:
            conditions.append(File.run_version == int(run_version))
        res = await s.execute(
            update(File)
            .where(*conditions)
            .values(
                parsing_substage="fetching",
                lease_owner=claim_owner,
                lease_expires_at=build_lease_expiry_expr(s, resolve_lease_ttl()),
            )
        )
        await s.commit()
        return bool((getattr(res, "rowcount", 0) or 0) == 1)


async def _resume_after_remote_completion(
    *,
    file_id: str,
    file_name: str,
    type_id: str,
    task_id: str,
    run_version: Optional[int],
    frozen_config_snapshot: Optional[dict[str, Any]],
    claim_owner: str,
    session_factory: Any,
    poll_client: Any = None,
) -> None:
    """抢到 `fetching` 租约后双向解耦：

    1. 在有界并发（上限 4）下先拉取结果并落库清空 `parsing_substage`（立刻释放远端名额
       并丢弃大体积 `middle_json`），不等待 `global_pipeline`；
    2. 满载需排队时卸载 `content`/`page_mapping` 内存；
    3. 申请 `pipeline_slot` 推进下游 `tableing -> complete`。
    """
    ctx = await resolve_deferred_context(session_factory, file_id, run_version)
    callback_url = ctx.get("callback_url")
    callback_mode = ctx.get("callback_mode")
    log_id = ctx.get("log_id")
    model_config = ctx.get("model_config")
    effective_name = ctx.get("file_name") or file_name or ""
    effective_type = ctx.get("type_id") or type_id or "default"
    current_task = asyncio.current_task()
    hb_task: Optional[asyncio.Task[Any]] = None
    ambient = {"file_id": file_id, **({"file_name": effective_name} if effective_name else {})}
    resume_stage = "parsing"
    delegated_to_downstream = False

    async def _keep_fetching_state(_fid: str) -> None:
        return None

    try:
        with log_context(file_id=file_id, type_id=effective_type), limiter_context(**ambient):
            if current_task is not None:
                hb_task = asyncio.create_task(
                    heartbeat_loop(
                        file_id,
                        current_task,
                        owner=claim_owner,
                        run_version=run_version,
                    ),
                    name=f"lease-hb-fetch-{file_id}",
                )
            async with track_file_call(
                log_id,
                file_id,
                None,
                run_version=run_version,
                preserve_started_at=True,
            ):
                try:
                    # ── 阶段 1：在 pipeline_slot 外有界拉取结果并落库释放远端名额 ──
                    content: Optional[str] = None
                    page_mapping: Optional[list] = None
                    async with _get_fetch_semaphore():
                        cfg = get_config().mineru
                        try:
                            result = await fetch_async_result_once(
                                cfg.base_url,
                                task_id,
                                result_timeout=cfg.result_timeout,
                                return_parsed_middle=True,
                                client=poll_client,
                            )
                        except MineruTaskTerminalError as exc:
                            logger.error(
                                "MinerU 异步结果终态失败: file_id={}, task_id={}, error={}",
                                file_id,
                                task_id,
                                format_exception(exc),
                            )
                            await mark_file_failed_shielded(
                                file_id,
                                "parsing_failed",
                                exc,
                                run_version=run_version,
                                mineru_task_id=None,
                                mineru_task_fingerprint=None,
                                parsing_substage=None,
                            )
                            notify_remote_slot_released()
                            await notify_callback(
                                callback_url,
                                file_id,
                                "parsing_failed",
                                event="stage_failed",
                                data={"stage": "parsing", "error": format_exception(exc)},
                            )
                            return
                        except (MineruAuthError, MineruUnknownStateError) as exc:
                            logger.warning(
                                "MinerU 拉取结果异常，保留 mineru_task_id 供人工核对/重试: "
                                "file_id={}, task_id={}, error={}",
                                file_id,
                                task_id,
                                format_exception(exc),
                            )
                            await mark_file_failed_shielded(
                                file_id,
                                "parsing_failed",
                                exc,
                                run_version=run_version,
                                parsing_substage=None,
                            )
                            notify_remote_slot_released()
                            await notify_callback(
                                callback_url,
                                file_id,
                                "parsing_failed",
                                event="stage_failed",
                                data={"stage": "parsing", "error": format_exception(exc)},
                            )
                            return
                        except Exception as exc:
                            logger.error(
                                "MinerU 拉取结果失败: file_id={}, task_id={}, error={}",
                                file_id,
                                task_id,
                                format_exception(exc),
                            )
                            await mark_file_failed_shielded(
                                file_id,
                                "parsing_failed",
                                exc,
                                run_version=run_version,
                                parsing_substage=None,
                            )
                            notify_remote_slot_released()
                            await notify_callback(
                                callback_url,
                                file_id,
                                "parsing_failed",
                                event="stage_failed",
                                data={"stage": "parsing", "error": format_exception(exc)},
                            )
                            return

                        content = result.get("md_content") or ""
                        middle_json_str = result.get("middle_json") or ""
                        raw_obj = result.get("middle_json_obj")
                        middle_for_mapping = (
                            raw_obj if isinstance(raw_obj, dict) else middle_json_str
                        )
                        page_mapping = await asyncio.to_thread(
                            _build_page_mapping_with_metrics,
                            file_id,
                            content,
                            middle_for_mapping,
                        )
                        del result, raw_obj, middle_for_mapping

                        try:
                            async with session_factory() as parse_session:
                                await persist_remote_parsing_result(
                                    file_id,
                                    content,
                                    middle_json_str,
                                    page_mapping,
                                    parse_session,
                                    callback_url=callback_url,
                                    run_version=run_version,
                                    frozen_config_snapshot=frozen_config_snapshot,
                                )
                        except StaleRunError as exc:
                            logger.warning(
                                "执行版本已失效，静默退出异步解析结果落库: "
                                "file_id={}, task_id={}, error={}",
                                file_id,
                                task_id,
                                exc,
                            )
                            return
                        except Exception as exc:
                            logger.error(
                                "MinerU 异步解析结果落库失败: file_id={}, task_id={}, error={}",
                                file_id,
                                task_id,
                                format_exception(exc),
                            )
                            await mark_file_failed_with_retry(
                                None,
                                file_id,
                                "parsing_failed",
                                exc,
                                run_version=run_version,
                                parsing_substage=None,
                            )
                            notify_remote_slot_released()
                            await notify_callback(
                                callback_url,
                                file_id,
                                "parsing_failed",
                                event="stage_failed",
                                data={"stage": "parsing", "error": format_exception(exc)},
                            )
                            return
                        finally:
                            middle_json_str = ""

                        resume_stage = "tableing"

                    # ── 阶段 2：申请 pipeline_slot 推进下游（满载排队时卸载内存） ──
                    pipeline_limit = get_config().concurrency.global_pipeline
                    if get_limiter("global_pipeline", pipeline_limit).available() <= 0:
                        content = None
                        page_mapping = None

                    async with pipeline_slot(
                        file_id,
                        file_name=effective_name,
                        mark_queued=_keep_fetching_state,
                    ):
                        async with session_factory() as session:
                            if content is None:
                                try:
                                    await assert_run_active(session, file_id, run_version)
                                except StaleRunError as exc:
                                    logger.warning(
                                        "执行版本已失效，静默退出异步下游续接: "
                                        "file_id={}, task_id={}, error={}",
                                        file_id,
                                        task_id,
                                        exc,
                                    )
                                    return
                                fc_row = (
                                    await session.execute(
                                        select(
                                            FileContent.file_content,
                                            FileContent.page_mapping,
                                        ).where(FileContent.file_id == file_id)
                                    )
                                ).first()
                                if fc_row is None:
                                    missing_err = RuntimeError(
                                        f"解析内容缺失，无法续接下游阶段: file_id={file_id}"
                                    )
                                    await mark_file_failed_with_retry(
                                        None,
                                        file_id,
                                        "tableing_failed",
                                        missing_err,
                                        run_version=run_version,
                                    )
                                    await notify_callback(
                                        callback_url,
                                        file_id,
                                        "tableing_failed",
                                        event="stage_failed",
                                        data={
                                            "stage": "tableing",
                                            "error": format_exception(missing_err),
                                        },
                                    )
                                    raise missing_err
                                content = fc_row[0] or ""
                                page_mapping = (
                                    fc_row[1] if isinstance(fc_row[1], list) else []
                                )

                            resume_kwargs: dict[str, Any] = {
                                "callback_url": callback_url,
                                "callback_mode": callback_mode,
                                "run_version": run_version,
                                "frozen_config_snapshot": frozen_config_snapshot,
                                "parsing_already_saved": True,
                            }
                            if model_config is not None:
                                resume_kwargs["model_config"] = model_config
                            delegated_to_downstream = True
                            await resume_pipeline_from_tableing(
                                file_id,
                                content,
                                "",
                                page_mapping,
                                session,
                                **resume_kwargs,
                            )
                except asyncio.CancelledError as exc:
                    if not delegated_to_downstream:
                        extra_cancel = (
                            {"parsing_substage": None}
                            if resume_stage == "parsing"
                            else {}
                        )
                        await mark_file_failed_shielded(
                            file_id,
                            f"{resume_stage}_failed",
                            exc,
                            run_version=run_version,
                            **extra_cancel,
                        )
                        if resume_stage == "parsing":
                            notify_remote_slot_released()
                    raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception(
            "MinerU 异步续接下游推进失败: file_id={}, task_id={}, error={}",
            file_id,
            task_id,
            format_exception(exc),
        )
    finally:
        if hb_task is not None and not hb_task.done():
            hb_task.cancel()
            with anyio.move_on_after(3.0, shield=True):
                await asyncio.gather(hb_task, return_exceptions=True)
        with anyio.move_on_after(3.0, shield=True):
            try:
                async with session_factory() as s:
                    await release_file_lease(
                        s, file_id, owner=claim_owner, run_version=run_version
                    )
            except Exception as rel_exc:
                logger.warning(
                    "释放 MinerU fetching 租约失败: file_id={}, owner={}, error={}",
                    file_id,
                    claim_owner,
                    rel_exc,
                )


async def poll_remote_parsing_once(
    session_factory: Any = None,
    *,
    poll_client: Any = None,
    resume_handler: Optional[Callable[[dict[str, Any]], Awaitable[Any]]] = None,
    owner_prefix: Optional[str] = None,
    spawn_resume: bool = True,
) -> dict[str, int]:
    """执行单轮轻量扫描与远端状态检查（便于单测直接调用与并发抢单测试）。"""
    sf = session_factory if session_factory is not None else get_session_factory()
    stats = {
        "scanned": 0,
        "active": 0,
        "completed_claimed": 0,
        "completed_missed": 0,
        "failed": 0,
        "auth_error": 0,
        "unknown": 0,
        "transient_error": 0,
    }

    effective_instance = (owner_prefix or INSTANCE_ID).strip()

    async with sf() as s:
        rows = (
            await s.execute(
                select(
                    File.file_id,
                    File.file_name,
                    File.type_id,
                    File.mineru_task_id,
                    File.mineru_task_fingerprint,
                    File.run_version,
                    File.config_snapshot,
                )
                .where(
                    File.progress == "parsing",
                    File.parsing_substage == "remote_polling",
                    _build_poller_affinity_condition(s, effective_instance),
                )
                .order_by(File.updated_at.asc(), File.file_id.asc())
                .limit(_POLL_BATCH_LIMIT)
            )
        ).all()

    if not rows:
        return stats

    stats["scanned"] = len(rows)
    cfg = get_config().mineru
    sem = asyncio.Semaphore(_POLL_CONCURRENCY)

    async def _handle_row(row: Any) -> None:
        file_id = row.file_id
        file_name = row.file_name or ""
        type_id = row.type_id or "default"
        raw_task_id = row.mineru_task_id
        run_version = int(row.run_version) if row.run_version is not None else None
        config_snapshot = row.config_snapshot if isinstance(row.config_snapshot, dict) else None

        task_id = raw_task_id.strip() if isinstance(raw_task_id, str) else ""
        if not task_id:
            err = MineruTaskTerminalError("remote_polling 状态缺少 mineru_task_id")
            await mark_file_failed_shielded(
                file_id,
                "parsing_failed",
                err,
                run_version=run_version,
                mineru_task_id=None,
                mineru_task_fingerprint=None,
                parsing_substage=None,
            )
            notify_remote_slot_released()
            ctx = await resolve_deferred_context(sf, file_id, run_version)
            await _finalize_poller_failure_log(
                ctx.get("log_id"), file_id, err, run_version=run_version
            )
            await notify_callback(
                ctx.get("callback_url"),
                file_id,
                "parsing_failed",
                event="stage_failed",
                data={"stage": "parsing", "error": format_exception(err)},
            )
            stats["failed"] += 1
            return

        track_key = (file_id, task_id)
        if time.monotonic() < _auth_backoff_until.get(track_key, 0.0):
            await _safe_refresh_polling_lease(sf, file_id, run_version, effective_instance)
            stats["auth_error"] += 1
            return

        async with sem:
            state, payload = await poll_task_status_once(
                cfg.base_url,
                task_id,
                poll_timeout=float(cfg.poll_timeout),
                client=poll_client,
            )

        if state == "active":
            _cleanup_task_tracking(file_id, task_id)
            await _safe_refresh_polling_lease(sf, file_id, run_version, effective_instance)
            stats["active"] += 1
            return

        if state == "transient_error":
            await _safe_refresh_polling_lease(sf, file_id, run_version, effective_instance)
            logger.warning(
                "后台轮询 MinerU 状态瞬断（保留任务等待下轮）: file_id={}, task_id={}, detail={}",
                file_id,
                task_id,
                payload.get("error"),
            )
            stats["transient_error"] += 1
            return

        if state == "auth_error":
            await _safe_refresh_polling_lease(sf, file_id, run_version, effective_instance)
            _auth_backoff_until[track_key] = time.monotonic() + _AUTH_BACKOFF_SECONDS
            logger.warning(
                "后台轮询 MinerU 鉴权失败，保留 mineru_task_id 并退避 {}s: "
                "file_id={}, task_id={}, detail={}",
                _AUTH_BACKOFF_SECONDS,
                file_id,
                task_id,
                payload.get("error"),
            )
            stats["auth_error"] += 1
            return

        if state == "unknown":
            count = _unknown_state_counts.get(track_key, 0) + 1
            _unknown_state_counts[track_key] = count
            raw_status = payload.get("status")
            logger.warning(
                "后台轮询 MinerU 返回未知状态 ({}/{}): file_id={}, task_id={}, status={!r}",
                count,
                _MAX_UNKNOWN_STATES,
                file_id,
                task_id,
                raw_status,
            )
            stats["unknown"] += 1
            if count < _MAX_UNKNOWN_STATES:
                await _safe_refresh_polling_lease(sf, file_id, run_version, effective_instance)
            if count >= _MAX_UNKNOWN_STATES:
                _cleanup_task_tracking(file_id, task_id)
                err = MineruUnknownStateError(
                    f"MinerU 任务连续返回未知状态 {count} 次 "
                    f"(task_id={task_id}, status={raw_status!r})"
                )
                # 未知状态满 3 次标失败并清副状态，但保留 mineru_task_id 与指纹供人工核对
                await mark_file_failed_shielded(
                    file_id,
                    "parsing_failed",
                    err,
                    run_version=run_version,
                    parsing_substage=None,
                )
                notify_remote_slot_released()
                ctx = await resolve_deferred_context(sf, file_id, run_version)
                await _finalize_poller_failure_log(
                    ctx.get("log_id"), file_id, err, run_version=run_version
                )
                await notify_callback(
                    ctx.get("callback_url"),
                    file_id,
                    "parsing_failed",
                    event="stage_failed",
                    data={"stage": "parsing", "error": format_exception(err)},
                )
                stats["failed"] += 1
            return

        if state in ("failed", "not_found"):
            _cleanup_task_tracking(file_id, task_id)
            detail = payload.get("error") or payload.get("status") or state
            err = MineruTaskTerminalError(
                f"MinerU 异步任务失败 (task_id={task_id}, state={state}): {detail}",
                status_code=payload.get("status_code"),
            )
            await mark_file_failed_shielded(
                file_id,
                "parsing_failed",
                err,
                run_version=run_version,
                mineru_task_id=None,
                mineru_task_fingerprint=None,
                parsing_substage=None,
            )
            notify_remote_slot_released()
            ctx = await resolve_deferred_context(sf, file_id, run_version)
            await _finalize_poller_failure_log(
                ctx.get("log_id"), file_id, err, run_version=run_version
            )
            await notify_callback(
                ctx.get("callback_url"),
                file_id,
                "parsing_failed",
                event="stage_failed",
                data={"stage": "parsing", "error": format_exception(err)},
            )
            stats["failed"] += 1
            return

        if state == "completed":
            _cleanup_task_tracking(file_id, task_id)
            claim_owner = f"{effective_instance}:fetch:{uuid4().hex[:8]}"
            claimed = await _claim_fetching_cas(
                sf,
                file_id,
                run_version,
                claim_owner,
                effective_instance=effective_instance,
            )
            if not claimed:
                stats["completed_missed"] += 1
                return
            stats["completed_claimed"] += 1
            job_info = {
                "file_id": file_id,
                "file_name": file_name,
                "type_id": type_id,
                "task_id": task_id,
                "run_version": run_version,
                "config_snapshot": config_snapshot,
                "claim_owner": claim_owner,
            }
            if resume_handler is not None:
                await resume_handler(job_info)
                return
            coro = _resume_after_remote_completion(
                file_id=file_id,
                file_name=file_name,
                type_id=type_id,
                task_id=task_id,
                run_version=run_version,
                frozen_config_snapshot=config_snapshot,
                claim_owner=claim_owner,
                session_factory=sf,
                poll_client=poll_client,
            )
            if spawn_resume:
                resume_task = asyncio.create_task(coro, name=f"mineru-fetch-{file_id}")
                _active_resume_tasks.add(resume_task)
                resume_task.add_done_callback(_on_resume_task_done)
            else:
                await coro

    await asyncio.gather(*(_handle_row(r) for r in rows))
    return stats


async def mineru_poller_loop() -> None:
    """后台常驻 MinerU 异步轮询循环：单轮失败仅记日志不退出，停机时回收活跃推进任务。"""
    try:
        while True:
            interval = float(getattr(get_config().mineru, "coordinator_poll_seconds", 3.0))
            interval = max(1.0, min(30.0, interval))
            try:
                await poll_remote_parsing_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("MinerU 后台轮询循环单轮异常: {}", format_exception(exc))
            await asyncio.sleep(interval)
    finally:
        pending = list(_active_resume_tasks)
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            with anyio.move_on_after(_RESUME_SHUTDOWN_TIMEOUT, shield=True):
                await asyncio.gather(*pending, return_exceptions=True)
        with anyio.move_on_after(3.0, shield=True):
            try:
                await _release_owned_remote_polling_leases()
            except Exception as exc:
                logger.warning("优雅停机移交 remote_polling 租约失败: {}", format_exception(exc))
