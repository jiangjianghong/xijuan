"""MinerU 解析 + 存 md 服务。"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_session_factory
from model.tables import File, FileContent
from service.lease_service import (
    POLLER_LEASE_PREFIX,
    build_lease_expiry_expr,
    build_poller_lease_owner,
    resolve_lease_ttl,
)
from service.mineru_client import (
    DeferredRemoteParsing,
    MineruAuthError,
    MineruTaskTerminalError,
    MineruUnknownStateError,
    compute_mineru_task_fingerprint,
    parse_pdf,
)
from service.fast_parse_service import (
    FastParseFallbackRequiredError,
    parse_pdf_fast_for_pipeline,
)
from service.pipeline_gate import (
    reacquire_current_pipeline_slot,
    release_current_pipeline_slot,
)
from service.stage_status import StaleRunError, assert_run_active, mark_file_failed
from service.type_config_service import get_file_type_runtime_config, resolve_effective_parser
from utils.config import get_config
from utils.concurrency import get_limiter
from utils.pdf_process_pool import resolve_pdf_path, run_pdf_task, worker_fast_parse

_ORIG_PARSE_PDF_FAST_FOR_PIPELINE = parse_pdf_fast_for_pipeline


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


def _unpack_fast_parse_result(
    result: tuple[Any, ...],
) -> tuple[str, str, dict[str, Any], Optional[List[dict[str, Any]]]]:
    """兼容旧三元组 (content, middle_json, gate) 与新四元组 (..., page_mapping)。"""
    if len(result) == 4:
        content, middle_json_str, gate, page_mapping = result
        clean_mapping = (
            page_mapping
            if isinstance(page_mapping, list) and len(page_mapping) > 0
            else None
        )
        return content, middle_json_str, gate, clean_mapping
    content, middle_json_str, gate = result
    return content, middle_json_str, gate, None


# 连接在大字段写入期间断开时，客户端无法判断服务端是否已经提交。
# 重试使用幂等的「按 file_id 更新/插入」操作，允许覆盖这种不确定状态。
_FILE_CONTENT_RETRY_DELAYS = (1, 2, 4)
_MINERU_TASK_ID_RETRY_DELAYS = (0.5, 1.0, 2.0)
_MINERU_TASK_ID_MAX_LEN = 128
_MYSQL_CONNECTION_ERROR_CODES = {2006, 2013, 2055}
_ACTIVE_REMOTE_SUBSTAGES = ("submitting", "remote_polling", "fetching")
_POLLER_LEASE_OWNER = POLLER_LEASE_PREFIX
_UNSET = object()
_submit_wait_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_submit_gate_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_remote_slot_events: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Event] = (
    weakref.WeakKeyDictionary()
)


def _get_loop_lock(
    store: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock],
) -> asyncio.Lock:
    """获取当前事件循环专属的 asyncio.Lock，避免跨事件循环复用。"""
    loop = asyncio.get_running_loop()
    lock = store.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        store[loop] = lock
    return lock


def _get_remote_slot_event() -> asyncio.Event:
    """获取当前事件循环专属的远端名额释放唤醒事件。"""
    loop = asyncio.get_running_loop()
    event = _remote_slot_events.get(loop)
    if event is None:
        event = asyncio.Event()
        _remote_slot_events[loop] = event
    return event


def notify_remote_slot_released() -> None:
    """唤醒本进程内正在等待远端 MinerU 名额的队首提交协程（无运行中循环时安全忽略）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    event = _remote_slot_events.get(loop)
    if event is not None:
        event.set()


def resolve_max_remote_inflight(mineru_cfg: Any = None) -> int:
    """解析有效远端 MinerU 活跃任务上限。

    硬约束：未显式配置 ``max_remote_inflight``（值为 None）时，严格继承现有
    ``mineru.queue_width``，绝不默认放大远端并发。
    """
    cfg = mineru_cfg if mineru_cfg is not None else get_config().mineru
    explicit = getattr(cfg, "max_remote_inflight", None)
    if explicit is not None:
        return max(1, int(explicit))
    return max(1, int(getattr(cfg, "queue_width", 1)))


async def _set_parsing_substage(
    file_id: str,
    run_version: int | None,
    substage: Optional[str],
    *,
    only_if_current: Optional[str] = None,
) -> bool:
    """用独立短会话更新 `files.parsing_substage`（保持 progress='parsing'）。"""
    conditions = [File.file_id == file_id, File.progress == "parsing"]
    if run_version is not None:
        conditions.append(File.run_version == int(run_version))
    if only_if_current is not None:
        conditions.append(File.parsing_substage == only_if_current)
    async with get_session_factory()() as s:
        res = await s.execute(
            update(File).where(*conditions).values(parsing_substage=substage)
        )
        await s.commit()
        return bool((getattr(res, "rowcount", 0) or 0) > 0)


async def _acquire_remote_submit_slot(
    file_id: str,
    run_version: int | None,
    max_inflight: int | None = None,
    *,
    poll_sleep: float = 0.2,
    mark_parsing_start: bool = False,
) -> None:
    """在远端活跃上限内按 FIFO 原子预占一个提交名额，并置 `parsing_substage='submitting'`。

    - 外层 `_submit_wait_locks` 保证本进程内多个待提交协程按 FIFO 排队，同一时刻
      最多只有队首 1 个协程轮询 DB，消除多协程并发查询风暴；
    - `max_inflight=None` 时每轮现读最新配置，使运行时热扩容立即唤醒等待中的任务；
    - 配合 `notify_remote_slot_released()` 本地事件实现 0ms 即时唤醒与跨实例 0.2s 轮询兜底。
    """
    from sqlalchemy import func

    marked_queued = False
    async with _get_loop_lock(_submit_wait_locks):
        while True:
            limit = (
                max(1, int(max_inflight))
                if max_inflight is not None
                else resolve_max_remote_inflight(get_config().mineru)
            )
            slot_ev = _get_remote_slot_event()
            slot_ev.clear()
            async with _get_loop_lock(_submit_gate_locks):
                async with get_session_factory()() as s:
                    active_count = int(
                        (
                            await s.execute(
                                select(func.count(File.file_id)).where(
                                    File.progress == "parsing",
                                    File.parsing_substage.in_(_ACTIVE_REMOTE_SUBSTAGES),
                                    File.file_id != file_id,
                                )
                            )
                        ).scalar()
                        or 0
                    )
                    if active_count < limit:
                        conditions = [File.file_id == file_id]
                        if run_version is not None:
                            conditions.append(File.run_version == int(run_version))
                        values: dict[str, Any] = {
                            "progress": "parsing",
                            "parsing_substage": "submitting",
                        }
                        if mark_parsing_start:
                            values["parser"] = "mineru"
                            values["start_parsing_time"] = datetime.now()
                            values["error"] = None
                        res = await s.execute(
                            update(File).where(*conditions).values(**values)
                        )
                        if run_version is not None and (getattr(res, "rowcount", None) == 0):
                            await assert_run_active(s, file_id, run_version)
                        await s.commit()
                        return
                    if mark_parsing_start and not marked_queued:
                        q_conditions = [
                            File.file_id == file_id,
                            File.progress != "queued",
                        ]
                        if run_version is not None:
                            q_conditions.append(File.run_version == int(run_version))
                        await s.execute(
                            update(File)
                            .where(*q_conditions)
                            .values(
                                progress="queued",
                                retry_from_stage="parsing",
                                error=None,
                            )
                        )
                        await s.commit()
                        marked_queued = True
            try:
                await asyncio.wait_for(slot_ev.wait(), timeout=poll_sleep)
            except asyncio.TimeoutError:
                pass


_ORIG_ACQUIRE_REMOTE_SUBMIT_SLOT = _acquire_remote_submit_slot


async def _read_mineru_task_state(file_id: str) -> tuple[Optional[str], Optional[str]]:
    """使用独立短会话读取 files 表中当前的 (mineru_task_id, mineru_task_fingerprint)。"""
    async with get_session_factory()() as s:
        res = await s.execute(
            select(File.mineru_task_id, File.mineru_task_fingerprint).where(
                File.file_id == file_id
            )
        )
        row = res.first()
        if row is None:
            return None, None
        raw_task_id = row[0] if len(row) > 0 else None
        raw_fp = row[1] if len(row) > 1 else None
        task_id = (
            raw_task_id.strip()
            if isinstance(raw_task_id, str) and raw_task_id.strip()
            else None
        )
        fingerprint = (
            raw_fp.strip()
            if isinstance(raw_fp, str) and raw_fp.strip()
            else None
        )
        return task_id, fingerprint


async def _persist_mineru_task_state(
    file_id: str,
    run_version: int | None,
    task_id: Optional[str],
    fingerprint: Optional[str],
    *,
    desc: str,
    parsing_substage: Any = _UNSET,
    assign_poller_lease: bool = False,
) -> None:
    """使用独立短会话 + run_version 守卫 + 退避重试写入或清空 MinerU 任务 ID 与指纹。"""
    clean_task_id: Optional[str] = None
    clean_fp: Optional[str] = None
    if task_id is not None:
        clean_task_id = str(task_id).strip()
        if not (1 <= len(clean_task_id) <= _MINERU_TASK_ID_MAX_LEN):
            logger.warning(
                "忽略非法长度的 mineru_task_id: file_id={}, length={}, max_len={}",
                file_id,
                len(clean_task_id),
                _MINERU_TASK_ID_MAX_LEN,
            )
            return
        clean_fp = str(fingerprint).strip() if fingerprint else None

    task_conditions = [File.file_id == file_id]
    if run_version is not None:
        task_conditions.append(File.run_version == int(run_version))
    values: dict[str, Any] = {
        "mineru_task_id": clean_task_id,
        "mineru_task_fingerprint": clean_fp,
    }
    if parsing_substage is not _UNSET:
        values["parsing_substage"] = parsing_substage
    max_attempts = len(_MINERU_TASK_ID_RETRY_DELAYS) + 1

    for attempt in range(1, max_attempts + 1):
        try:
            async with get_session_factory()() as s:
                row_values = dict(values)
                if assign_poller_lease:
                    row_values["lease_owner"] = build_poller_lease_owner()
                    row_values["lease_expires_at"] = build_lease_expiry_expr(
                        s, resolve_lease_ttl()
                    )
                res = await s.execute(
                    update(File).where(*task_conditions).values(**row_values)
                )
                if run_version is not None and (getattr(res, "rowcount", None) == 0):
                    await assert_run_active(s, file_id, run_version)
                await s.commit()
            return
        except StaleRunError:
            raise
        except Exception as exc:
            if attempt >= max_attempts:
                logger.warning(
                    "{} mineru_task_id 重试耗尽（不影响主流程）: file_id={}, attempts={}, error={}",
                    desc,
                    file_id,
                    max_attempts,
                    exc,
                )
                return
            delay = _MINERU_TASK_ID_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "{} mineru_task_id 失败，{}s 后重试 ({}/{}): file_id={}, error={}",
                desc,
                delay,
                attempt,
                max_attempts,
                file_id,
                exc,
            )
            await asyncio.sleep(delay)


_LARGE_MIDDLE_JSON_WARN_CHARS = 16 * 1024 * 1024


def _payload_chars(value: object) -> int:
    """返回字段的近似长度（字符数或条数），避免大字段主循环全量 UTF-8 编码与重复 JSON 序列化。"""
    if value is None:
        return 0
    if isinstance(value, (str, bytes, bytearray)):
        return len(value)
    if isinstance(value, (list, tuple, dict, set)):
        return len(value)
    return len(str(value))


def _payload_bytes(value: object) -> int:
    """返回发送到 MySQL 前的 UTF-8 字节数，仅用于按需调试诊断。"""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    try:
        return len(
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
    except (TypeError, ValueError):
        return len(str(value).encode("utf-8"))


def _is_mysql_connection_loss(exc: BaseException) -> bool:
    """识别 SQLAlchemy/aiomysql 包装后的连接断开错误。

    2013 既可能直接出现在 pymysql 异常的 ``args``，也可能被
    ``sqlalchemy.exc.DBAPIError`` 包装；``connection_invalidated`` 是 SQLAlchemy
    方言已判定连接失效时更可靠的信号。
    """
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "connection_invalidated", False):
            return True
        args = getattr(current, "args", ())
        if args:
            try:
                if int(args[0]) in _MYSQL_CONNECTION_ERROR_CODES:
                    return True
            except (TypeError, ValueError):
                pass
        pending.extend(
            candidate
            for candidate in (
                getattr(current, "orig", None),
                getattr(current, "__cause__", None),
                getattr(current, "__context__", None),
            )
            if isinstance(candidate, BaseException)
        )
    return False


async def _save_file_content_once(
    file_id: str,
    content: str,
    session: AsyncSession,
    middle_json: Optional[str],
    page_mapping: Optional[List],
    *,
    run_version: int | None = None,
) -> None:
    """在一个会话中完成 file_content 的幂等更新/插入（带可选执行版本栅栏）。"""
    await assert_run_active(session, file_id, run_version, for_update=True)
    result = await session.execute(
        select(FileContent).where(FileContent.file_id == file_id)
    )
    existing = result.scalar_one_or_none()

    if existing:
        existing.file_content = content
        existing.middle_json = middle_json
        existing.page_mapping = page_mapping
    else:
        session.add(
            FileContent(
                file_id=file_id,
                file_content=content,
                middle_json=middle_json,
                page_mapping=page_mapping,
            )
        )

    # 延后清空（Bug 23）：仅在 file_content 落库的同一事务内原子清空 task_id 与指纹。
    # 若 save_file_content 失败回滚，则 task_id 与指纹完整保留，供重试直接续接。
    clear_conditions = [File.file_id == file_id]
    if run_version is not None:
        clear_conditions.append(File.run_version == int(run_version))
    await session.execute(
        update(File)
        .where(*clear_conditions)
        .values(
            mineru_task_id=None,
            mineru_task_fingerprint=None,
            parsing_substage=None,
        )
    )

    await session.commit()
    notify_remote_slot_released()


async def parse_file(
    file_path: str,
    file_content_bytes: bytes | Path | str | None,
    file_id: str,
    session: AsyncSession,
    parser: Optional[str] = None,
    on_progress: Optional[Callable[[str, str], Any]] = None,
    run_version: int | None = None,
    mark_on_failure: bool = True,
    pdf_path: Optional[Path] = None,
    force_reparse: bool = False,
    return_parsed_middle: bool = False,
    return_page_mapping: bool = False,
    defer_remote_polling: bool = False,
) -> (
    Tuple[str, str]
    | Tuple[str, str, Optional[dict]]
    | Tuple[str, str, Optional[dict], Optional[List[dict[str, Any]]]]
    | DeferredRemoteParsing
):
    """调用 MinerU 或 PyMuPDF 解析文件，返回 Markdown 内容和 middle_json。

    支持传入 `pdf_path`（或直接把 `Path` 作为第二个参数传入）进行流式读盘解析，
    同时兼容旧调用方直接传入 `bytes`。
    当 `return_parsed_middle=True` 时，返回 `(content, middle_json_str, middle_json_obj)`
    以消除下游构建页码映射时的二次 `json.loads`。
    当 `return_page_mapping=True` 时，返回四元组
    `(content, middle_json_str, middle_json_obj, precomputed_page_mapping)`，
    使快速解析产出的页码映射可直接被下游管线复用。
    """
    logger.info("开始解析文件: {}", file_id)

    actual_pdf_path: Optional[Path] = None
    actual_bytes: Optional[bytes] = None
    if pdf_path is not None:
        actual_pdf_path = Path(pdf_path)
    elif isinstance(file_content_bytes, (Path, str)):
        actual_pdf_path = Path(file_content_bytes)
    else:
        actual_bytes = file_content_bytes

    parse_pdf_source_kwargs: dict[str, Any] = {}
    if actual_pdf_path is not None:
        parse_pdf_source_kwargs["file_content"] = None
        parse_pdf_source_kwargs["pdf_path"] = actual_pdf_path
    else:
        parse_pdf_source_kwargs["file_content"] = actual_bytes

    try:
        cfg = get_config().mineru
        existing_file_parser = None
        file_exec = await session.execute(
            select(File.parser).where(File.file_id == file_id)
        )
        first_fn = getattr(file_exec, "first", None)
        if callable(first_fn):
            file_row = first_fn()
            if inspect.iscoroutine(file_row):
                file_row.close()
            elif file_row is not None:
                try:
                    val = file_row[0]
                    if isinstance(val, str):
                        existing_file_parser = val
                except (TypeError, KeyError, IndexError):
                    pass
        type_cfg = await get_file_type_runtime_config(file_id, session)
        # 读完配置即释放连接:get_file_type_runtime_config 是纯 SELECT,留下的只读事务
        # 会占着连接熬过下面解析的耗时操作。提前 rollback(无数据可丢)把连接还回池,
        # 避免并发解析时连接池被空转事务占满(QueuePool timeout)。
        await session.rollback()

        effective_parser = resolve_effective_parser(
            parser or existing_file_parser,
            getattr(type_cfg, "default_parser", None),
        )
        is_mineru_async = (
            effective_parser == "mineru"
            and (getattr(cfg, "request_mode", "sync") or "sync").strip().lower() == "async"
        )

        defer_direct_mineru_async = (
            effective_parser != "pymupdf"
            and is_mineru_async
            and defer_remote_polling
            and _acquire_remote_submit_slot is _ORIG_ACQUIRE_REMOTE_SUBMIT_SLOT
        )

        if not defer_direct_mineru_async:
            parsing_values = {
                "progress": "parsing",
                "parser": effective_parser,
                "start_parsing_time": datetime.now(),
                "error": None,
            }
            if not is_mineru_async:
                parsing_values["mineru_task_id"] = None
                parsing_values["mineru_task_fingerprint"] = None
                parsing_values["parsing_substage"] = None
            elif not defer_remote_polling:
                parsing_values["parsing_substage"] = None

            conditions = [File.file_id == file_id]
            if run_version is not None:
                conditions.append(File.run_version == int(run_version))
            stmt = (
                update(File)
                .where(*conditions)
                .values(**parsing_values)
            )
            res = await session.execute(stmt)
            if run_version is not None and (getattr(res, "rowcount", None) == 0):
                await assert_run_active(session, file_id, run_version)
            await session.commit()

        if type_cfg.max_parse_pages:
            logger.info(
                "文件 {} 使用类型 {} 的最大解析页数: {}",
                file_id,
                type_cfg.type_id,
                type_cfg.max_parse_pages,
            )

        middle_json_obj: Optional[dict] = None
        precomputed_page_mapping: Optional[List[dict[str, Any]]] = None
        fallback_reason: Optional[str] = None
        if effective_parser == "pymupdf":
            pymupdf_cfg = get_config().mineru
            fallback_action = (
                getattr(pymupdf_cfg, "fast_parse_fallback_action", "warn_keep")
                or "warn_keep"
            )
            limiter = get_limiter("pymupdf_parse", pymupdf_cfg.pymupdf_queue_width)
            fast_source: bytes | Path = (
                actual_pdf_path if actual_pdf_path is not None else (actual_bytes or b"")
            )
            try:
                async with limiter.context({"file_id": file_id, "stage": "parsing"}):
                    if parse_pdf_fast_for_pipeline is not _ORIG_PARSE_PDF_FAST_FOR_PIPELINE:
                        # 兼容单元测试直接 monkeypatch parse_service.parse_pdf_fast_for_pipeline
                        fast_kwargs: dict[str, Any] = {
                            "max_parse_pages": type_cfg.max_parse_pages,
                        }
                        if _supports_kwarg(parse_pdf_fast_for_pipeline, "fallback_action"):
                            fast_kwargs["fallback_action"] = fallback_action
                        if return_page_mapping and _supports_kwarg(
                            parse_pdf_fast_for_pipeline, "return_page_mapping"
                        ):
                            fast_kwargs["return_page_mapping"] = True
                        fast_res = await asyncio.to_thread(
                            parse_pdf_fast_for_pipeline,
                            fast_source,
                            **fast_kwargs,
                        )
                    else:
                        with resolve_pdf_path(fast_source) as fast_pdf_path:
                            fast_res = await run_pdf_task(
                                worker_fast_parse,
                                fast_pdf_path,
                                {
                                    "max_parse_pages": type_cfg.max_parse_pages,
                                    "fallback_action": fallback_action,
                                    "return_page_mapping": return_page_mapping,
                                },
                                timeout=pymupdf_cfg.pdf_task_timeout,
                            )
            except FastParseFallbackRequiredError as fb_exc:
                # 此时已退出 pymupdf_parse async with 上下文，槽位必然已释放，避免双持槽位。
                if fb_exc.action == "auto_mineru":
                    fallback_reason = fb_exc.reason
                else:
                    raise
            else:
                content, middle_json_str, gate, precomputed_page_mapping = (
                    _unpack_fast_parse_result(fast_res)
                )
                if gate.get("decision") == "warn_mixed_image_tables":
                    logger.warning(
                        "PyMuPDF 快速解析门控提示: file_id={}, decision={}, reason={}",
                        file_id,
                        gate.get("decision"),
                        gate.get("reason"),
                    )
                elif gate.get("decision") == "fallback_mineru":
                    # 兼容 monkeypatch 直接返回 fallback_mineru 的旧测试替身或 warn_keep 策略。
                    if fallback_action == "auto_mineru":
                        fallback_reason = str(gate.get("reason") or "门控判定回退 MinerU")
                    elif fallback_action == "fail":
                        raise FastParseFallbackRequiredError(
                            str(gate.get("reason") or "门控判定回退 MinerU"),
                            gate=gate,
                            action="fail",
                        )
                    else:
                        logger.warning(
                            "PyMuPDF 快速解析门控提示 (warn_keep): file_id={}, decision={}, reason={}",
                            file_id,
                            gate.get("decision"),
                            gate.get("reason"),
                        )

            if fallback_reason is not None:
                effective_parser = "mineru"
                is_mineru_async = (
                    (getattr(cfg, "request_mode", "sync") or "sync").strip().lower() == "async"
                )
                precomputed_page_mapping = None
                logger.warning(
                    "PyMuPDF 快速解析门控触发 auto_mineru，已释放 pymupdf_parse 槽位并切换统一 MinerU 入口: "
                    "file_id={}, reason={}",
                    file_id,
                    fallback_reason,
                )
                switch_conditions = [File.file_id == file_id]
                if run_version is not None:
                    switch_conditions.append(File.run_version == int(run_version))
                switch_values: dict[str, Any] = {"parser": "mineru"}
                if not is_mineru_async:
                    switch_values["mineru_task_id"] = None
                    switch_values["mineru_task_fingerprint"] = None
                    switch_values["parsing_substage"] = None
                elif not defer_remote_polling:
                    switch_values["parsing_substage"] = None
                sw_res = await session.execute(
                    update(File).where(*switch_conditions).values(**switch_values)
                )
                if run_version is not None and (getattr(sw_res, "rowcount", None) == 0):
                    await assert_run_active(session, file_id, run_version)
                await session.commit()

        if effective_parser != "pymupdf" and is_mineru_async and defer_remote_polling:
            # 阶段 1 双向解耦：等待远端名额与上传提交前提前释放 global_pipeline 槽位，
            # 避免提交端持管线锁等远端锁、取回端持远端锁等管线锁触发 AB-BA 死锁与队头阻塞。
            run_cfg = get_config().mineru
            max_inflight = resolve_max_remote_inflight(run_cfg)
            submit_width = max(1, int(getattr(run_cfg, "submit_concurrency", 1)))
            current_fingerprint = compute_mineru_task_fingerprint(
                run_cfg.base_url,
                run_cfg.backend,
                type_cfg.max_parse_pages,
            )
            released_pipeline_slot = release_current_pipeline_slot(file_id)
            if _acquire_remote_submit_slot is _ORIG_ACQUIRE_REMOTE_SUBMIT_SLOT:
                await _acquire_remote_submit_slot(
                    file_id,
                    run_version,
                    None,
                    mark_parsing_start=defer_direct_mineru_async,
                )
            else:
                await _acquire_remote_submit_slot(file_id, run_version, max_inflight)
            submitted_deferred = False
            try:
                limiter = get_limiter("mineru_submit", submit_width)
                async with limiter.context({"file_id": file_id, "stage": "parsing"}):
                    resume_task_id: Optional[str] = None
                    existing_task_id, existing_fp = await _read_mineru_task_state(file_id)
                    if existing_task_id:
                        if force_reparse:
                            logger.info(
                                "force_reparse=True，跳过旧 MinerU task_id 重新解析: "
                                "file_id={}, old_task_id={}",
                                file_id,
                                existing_task_id,
                            )
                        elif existing_fp == current_fingerprint:
                            resume_task_id = existing_task_id
                        else:
                            logger.warning(
                                "旧 MinerU task_id 指纹为空或不匹配，保守跳过续接并重新提交: "
                                "file_id={}, old_task_id={}, existing_fp={}, current_fp={}",
                                file_id,
                                existing_task_id,
                                existing_fp or "<empty>",
                                current_fingerprint,
                            )

                    async def _save_mineru_task_id_deferred(task_id: str) -> None:
                        await _persist_mineru_task_state(
                            file_id,
                            run_version,
                            task_id,
                            current_fingerprint,
                            desc="保存",
                            parsing_substage="remote_polling",
                            assign_poller_lease=True,
                        )

                    async def _clear_mineru_task_id_deferred() -> None:
                        await _persist_mineru_task_state(
                            file_id,
                            run_version,
                            None,
                            None,
                            desc="清理",
                        )

                    extra_pdf_kwargs: dict[str, Any] = {"defer_remote_polling": True}
                    if return_parsed_middle:
                        extra_pdf_kwargs["return_parsed_middle"] = True
                    result = await parse_pdf(
                        file_name=file_path,
                        **parse_pdf_source_kwargs,
                        file_id=file_id,
                        base_url=run_cfg.base_url,
                        backend=run_cfg.backend,
                        timeout=run_cfg.parse_timeout,
                        max_parse_pages=type_cfg.max_parse_pages,
                        request_mode="async",
                        submit_timeout=run_cfg.submit_timeout,
                        poll_interval=run_cfg.poll_interval,
                        poll_timeout=run_cfg.poll_timeout,
                        result_timeout=run_cfg.result_timeout,
                        poll_max_consecutive_errors=run_cfg.poll_max_consecutive_errors,
                        resume_task_id=resume_task_id,
                        on_task_submitted=_save_mineru_task_id_deferred,
                        on_task_cleared=_clear_mineru_task_id_deferred,
                        on_progress=on_progress,
                        **extra_pdf_kwargs,
                    )
                    if result.get("deferred"):
                        submitted_deferred = True
                        task_id = str(result["task_id"])
                        logger.info(
                            "MinerU 异步任务已提交并释放管线槽位: file_id={}, task_id={}",
                            file_id,
                            task_id,
                        )
                        return DeferredRemoteParsing(
                            file_id=file_id,
                            task_id=task_id,
                            fingerprint=current_fingerprint,
                            run_version=run_version,
                        )
                # 极少数情况：续接探测直接返回 completed 并已拉回结果，先清副状态释放远端名额，
                # 再按需重获 global_pipeline 槽位继续下游阶段。
                await _set_parsing_substage(
                    file_id, run_version, None, only_if_current="submitting"
                )
                notify_remote_slot_released()
                if released_pipeline_slot:
                    await reacquire_current_pipeline_slot(file_id)
                content = result["md_content"]
                middle_json_str = result["middle_json"]
                raw_obj = result.get("middle_json_obj")
                middle_json_obj = raw_obj if isinstance(raw_obj, dict) else None
            except BaseException:
                if not submitted_deferred:
                    try:
                        await _set_parsing_substage(
                            file_id, run_version, None, only_if_current="submitting"
                        )
                    except Exception:
                        pass
                    notify_remote_slot_released()
                raise
        elif effective_parser != "pymupdf" and is_mineru_async:
            # 解析请求独立限流；排队、提交与轮询期间均不占用数据库连接，取回结果后释放令牌。
            limiter = get_limiter("mineru_parse", get_config().mineru.queue_width)
            async with limiter.context({"file_id": file_id, "stage": "parsing"}):
                # 拿到令牌后一次性抓取完整配置快照，并重新从 DB 读取 task_id 与参数指纹。
                run_cfg = get_config().mineru
                current_fingerprint = compute_mineru_task_fingerprint(
                    run_cfg.base_url,
                    run_cfg.backend,
                    type_cfg.max_parse_pages,
                )
                resume_task_id: Optional[str] = None
                existing_task_id, existing_fp = await _read_mineru_task_state(file_id)
                if existing_task_id:
                    if force_reparse:
                        logger.info(
                            "force_reparse=True，跳过旧 MinerU task_id 重新解析: "
                            "file_id={}, old_task_id={}",
                            file_id,
                            existing_task_id,
                        )
                    elif existing_fp == current_fingerprint:
                        resume_task_id = existing_task_id
                    else:
                        logger.warning(
                            "旧 MinerU task_id 指纹为空或不匹配，保守跳过续接并重新提交: "
                            "file_id={}, old_task_id={}, existing_fp={}, current_fp={}",
                            file_id,
                            existing_task_id,
                            existing_fp or "<empty>",
                            current_fingerprint,
                        )

                async def _save_mineru_task_id(task_id: str) -> None:
                    await _persist_mineru_task_state(
                        file_id,
                        run_version,
                        task_id,
                        current_fingerprint,
                        desc="保存",
                    )

                async def _clear_mineru_task_id() -> None:
                    await _persist_mineru_task_state(
                        file_id,
                        run_version,
                        None,
                        None,
                        desc="清理",
                    )

                extra_pdf_kwargs: dict[str, Any] = {}
                if return_parsed_middle:
                    extra_pdf_kwargs["return_parsed_middle"] = True
                result = await parse_pdf(
                    file_name=file_path,
                    **parse_pdf_source_kwargs,
                    file_id=file_id,
                    base_url=run_cfg.base_url,
                    backend=run_cfg.backend,
                    timeout=run_cfg.parse_timeout,
                    max_parse_pages=type_cfg.max_parse_pages,
                    request_mode="async",
                    submit_timeout=run_cfg.submit_timeout,
                    poll_interval=run_cfg.poll_interval,
                    poll_timeout=run_cfg.poll_timeout,
                    result_timeout=run_cfg.result_timeout,
                    poll_max_consecutive_errors=run_cfg.poll_max_consecutive_errors,
                    resume_task_id=resume_task_id,
                    on_task_submitted=_save_mineru_task_id,
                    on_task_cleared=_clear_mineru_task_id,
                    on_progress=on_progress,
                    **extra_pdf_kwargs,
                )
            content = result["md_content"]
            middle_json_str = result["middle_json"]
            raw_obj = result.get("middle_json_obj")
            middle_json_obj = raw_obj if isinstance(raw_obj, dict) else None
        elif effective_parser != "pymupdf":
            # 解析请求独立限流；排队与请求期间不占用数据库连接，响应后即释放令牌。
            limiter = get_limiter("mineru_parse", get_config().mineru.queue_width)
            async with limiter.context({"file_id": file_id, "stage": "parsing"}):
                # 拿到令牌后一次性抓取完整配置快照，消除排队前后配置撕裂。
                run_cfg = get_config().mineru
                extra_pdf_kwargs = {}
                if return_parsed_middle:
                    extra_pdf_kwargs["return_parsed_middle"] = True
                result = await parse_pdf(
                    file_name=file_path,
                    **parse_pdf_source_kwargs,
                    file_id=file_id,
                    base_url=run_cfg.base_url,
                    backend=run_cfg.backend,
                    timeout=run_cfg.parse_timeout,
                    max_parse_pages=type_cfg.max_parse_pages,
                    request_mode="sync",
                    **extra_pdf_kwargs,
                )
            content = result["md_content"]
            middle_json_str = result["middle_json"]
            raw_obj = result.get("middle_json_obj")
            middle_json_obj = raw_obj if isinstance(raw_obj, dict) else None

        end_conditions = [File.file_id == file_id]
        if run_version is not None:
            end_conditions.append(File.run_version == int(run_version))
        # 延后清空（Bug 23）：此处仅记录解析返回时间，不提前清空 mineru_task_id 与指纹；
        # 真正清空动作合并进 save_file_content 的同一数据库事务中。
        stmt = (
            update(File)
            .where(*end_conditions)
            .values(end_parsing_time=datetime.now())
        )
        res = await session.execute(stmt)
        if run_version is not None and (getattr(res, "rowcount", None) == 0):
            await assert_run_active(session, file_id, run_version)
        await session.commit()

        logger.info(
            "文件解析完成（{} 已返回，尚未完成解析结果落库）: {}, 内容长度: {}",
            effective_parser,
            file_id,
            len(content),
        )
        if return_page_mapping:
            return (
                content,
                middle_json_str,
                middle_json_obj if return_parsed_middle else None,
                precomputed_page_mapping,
            )
        if return_parsed_middle:
            return content, middle_json_str, middle_json_obj
        return content, middle_json_str

    except StaleRunError:
        raise
    except Exception as e:
        extra_values: dict[str, Any] = {"parsing_substage": None}
        if isinstance(e, MineruTaskTerminalError):
            # 原子终态清理：随错误状态一并清空，不单独发易失败的 UPDATE；
            # MineruAuthError / MineruUnknownStateError 不继承此类，绝不清 ID。
            extra_values["mineru_task_id"] = None
            extra_values["mineru_task_fingerprint"] = None
        elif isinstance(e, (MineruAuthError, MineruUnknownStateError)):
            logger.warning(
                "保留 mineru_task_id 供核对/重试（{}）: file_id={}, error={}",
                type(e).__name__,
                file_id,
                e,
            )
        if mark_on_failure:
            await mark_file_failed(
                session,
                file_id,
                "parsing_failed",
                e,
                run_version=run_version,
                **extra_values,
            )
            notify_remote_slot_released()
        logger.error("文件解析失败: {}, 错误: {}", file_id, e)
        raise


async def save_file_content(
    file_id: str,
    content: str,
    session: AsyncSession,
    middle_json: Optional[str] = None,
    page_mapping: Optional[List] = None,
    *,
    run_version: int | None = None,
) -> None:
    """将解析结果存入 ``file_content`` 表。

    解析阶段通常在 MinerU 轮询后才开始落库。虽然会话启用了
    ``pool_pre_ping``，它只能发现「执行前」已失效的连接，无法防止大字段
    INSERT/UPDATE 或 COMMIT 期间连接被服务端/网络重置。对 MySQL 连接断开
    （2006/2013/2055）使用新会话重试，写入按主键查询后更新/插入，因此即使
    第一次 COMMIT 的结果不确定也不会重复产生行。其它数据错误不重试，避免
    把不可恢复的约束/字段错误误认为网络问题。
    """
    content_chars = _payload_chars(content)
    middle_json_chars = _payload_chars(middle_json)
    page_mapping_items = _payload_chars(page_mapping)
    approx_total_chars = content_chars + middle_json_chars
    started_at = time.perf_counter()
    if middle_json_chars >= _LARGE_MIDDLE_JSON_WARN_CHARS:
        logger.warning(
            "middle_json 体积较大，写入 MySQL 前请确保 max_allowed_packet 足够（不会截断数据）: "
            "file_id={}, middle_json_chars={}",
            file_id,
            middle_json_chars,
        )
    logger.info(
        "开始保存文件解析结果: file_id={}, content_chars={}, middle_json_chars={}, "
        "page_mapping_items={}, approx_total_chars={}",
        file_id,
        content_chars,
        middle_json_chars,
        page_mapping_items,
        approx_total_chars,
    )

    try:
        await _save_file_content_once(
            file_id, content, session, middle_json, page_mapping,
            run_version=run_version,
        )
    except Exception as first_exc:
        if not _is_mysql_connection_loss(first_exc):
            raise

        # SQLAlchemy 会把执行/提交失败的会话置为 DEACTIVE；回滚既清掉事务，
        # 也让连接池知道应丢弃已失效的底层连接。回滚失败不覆盖原始 2013。
        try:
            await session.rollback()
        except Exception as rollback_exc:
            logger.warning(
                "file_content 连接断开后原会话回滚失败，将改用独立会话重试: "
                "file_id={}, error={}",
                file_id,
                rollback_exc,
            )
            # rollback 本身可能也要向已断开的连接发送 ROLLBACK。若失败，
            # invalidate 令 SQLAlchemy 丢弃底层连接并清理事务状态，避免本次
            # file_content 重试成功后，管线下一条 UPDATE 又撞上 PendingRollbackError。
            invalidate = getattr(session, "invalidate", None)
            if invalidate is not None:
                try:
                    result = invalidate()
                    if hasattr(result, "__await__"):
                        await result
                except Exception as invalidate_exc:
                    logger.warning(
                        "file_content 连接断开后会话 invalidate 失败: file_id={}, "
                        "error={}",
                        file_id,
                        invalidate_exc,
                    )

        for retry_index, delay in enumerate(_FILE_CONTENT_RETRY_DELAYS, start=1):
            await asyncio.sleep(delay)
            try:
                async with get_session_factory()() as retry_session:
                    await _save_file_content_once(
                        file_id,
                        content,
                        retry_session,
                        middle_json,
                        page_mapping,
                        run_version=run_version,
                    )
                logger.warning(
                    "file_content 写入因 MySQL 连接断开后重试成功: file_id={}, "
                    "attempt={}, delay={}s, approx_total_chars={}, elapsed_ms={}",
                    file_id,
                    retry_index + 1,
                    delay,
                    approx_total_chars,
                    int((time.perf_counter() - started_at) * 1000),
                )
                return
            except Exception as retry_exc:
                if not _is_mysql_connection_loss(retry_exc):
                    logger.error(
                        "file_content 重试遇到不可重试错误: file_id={}, attempt={}, "
                        "error={}",
                        file_id,
                        retry_index + 1,
                        retry_exc,
                    )
                    raise retry_exc from first_exc
                logger.warning(
                    "file_content 写入连接断开，{} 秒后重试: file_id={}, "
                    "attempt={}/{}, approx_total_chars={}, error={}",
                    delay,
                    file_id,
                    retry_index + 1,
                    len(_FILE_CONTENT_RETRY_DELAYS) + 1,
                    approx_total_chars,
                    retry_exc,
                )

        logger.error(
            "file_content 写入因 MySQL 连接断开重试耗尽: file_id={}, attempts={}, "
            "approx_total_chars={}, elapsed_ms={}, original_error={}",
            file_id,
            len(_FILE_CONTENT_RETRY_DELAYS) + 1,
            approx_total_chars,
            int((time.perf_counter() - started_at) * 1000),
            first_exc,
        )
        raise

    logger.info(
        "文件内容已保存: file_id={}, approx_total_chars={}, elapsed_ms={}",
        file_id,
        approx_total_chars,
        int((time.perf_counter() - started_at) * 1000),
    )
