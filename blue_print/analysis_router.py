"""逻辑分析配置路由：/analysis/*"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from utils.model_config import with_model_config
from utils.token_usage import token_usage_scope, with_token_usage_response
from utils.config import get_config, merge_extra_params
from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_db, get_session_factory, release_read_transaction
from model.schemas import (
    ConfigDefaultVersionRequest,
    ConfigVersionNameRequest,
    AnalysisRunModeEnum,
    AnalysisRunRequest,
    AnalysisRunResponse,
    AnalysisTaskQueryResponse,
    AnalysisRuleCreate,
    AnalysisRuleResponse,
    AnalysisTestRequest,
    AnalysisTestResponse,
    ResponseWrapper,
)
from model.tables import AnalysisRule, AnalysisRuleVersion, AnalysisTask, File
from service.config_version_service import (
    ConfigVersionConflictError,
    ConfigVersionNotFoundError,
    apply_config_to_row,
    config_from_request,
    config_from_row,
    delete_config_version,
    get_rule_config,
    rename_config_version,
    resolve_rule_configs_by_types,
    set_config_default_version,
)
from service.analysis_service import test_rule_analysis_stream
from service.analysis_run_service import run_analysis_batch
from service import analysis_task_store
from service.invocation_log_service import create_log, track_analysis_call, complete_analysis_log
from utils.callback import (
    build_analysis_task_payload,
    is_simple_callback,
    notify_analysis_task_callback,
)

router = APIRouter(prefix="/analysis", tags=["analysis"])


@router.get("/rules", response_model=ResponseWrapper)
async def list_rules(type_id: str = "", db: AsyncSession = Depends(get_db)):
    """获取逻辑分析配置列表。可选按 type_id 过滤。"""
    stmt = select(AnalysisRule).order_by(AnalysisRule.priority)
    if type_id:
        stmt = stmt.where(AnalysisRule.type_id == type_id)
    result = await db.execute(stmt)
    rules = result.scalars().all()
    rule_ids = [rule.rule_id for rule in rules]
    version_rows = (await db.execute(
        select(
            AnalysisRuleVersion.rule_id,
            AnalysisRuleVersion.version,
            AnalysisRuleVersion.name,
        )
        .where(AnalysisRuleVersion.rule_id.in_(rule_ids))
        .order_by(AnalysisRuleVersion.version)
    )).all() if rule_ids else []
    versions_by_rule: Dict[str, list[int]] = {}
    names_by_rule: Dict[str, Dict[str, str | None]] = {}
    for rule_id, version, name in version_rows:
        versions_by_rule.setdefault(rule_id, []).append(version)
        names_by_rule.setdefault(rule_id, {})[str(version)] = name

    return ResponseWrapper(
        data=[
            AnalysisRuleResponse(
                rule_id=r.rule_id,
                type_id=r.type_id or "default",
                rule_name=r.rule_name,
                rule_type=r.rule_type,
                expression=r.expression,
                system_prompt=r.system_prompt,
                depend_fields=r.depend_fields,
                web_search=r.web_search,
                is_formatted=r.is_formatted if r.is_formatted is not None else 0,
                output_schema=r.output_schema,
                enabled=r.enabled,
                priority=r.priority,
                created_at=r.created_at,
                updated_at=r.updated_at,
                version=max(1, int(r.latest_version or 1)),
                default_version=r.default_version,
                version_names=names_by_rule.get(r.rule_id, {}),
                available_versions=versions_by_rule.get(
                    r.rule_id, [max(1, int(r.latest_version or 1))]
                ),
            ).model_dump()
            for r in rules
        ]
    )


def _mysql_errno(exc: BaseException) -> int | None:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", None) or ()
    if args and isinstance(args[0], int):
        return args[0]
    return None


def _timestamps_equal(actual: datetime | None, expected: datetime) -> bool:
    if actual is None:
        return False
    a = actual.replace(tzinfo=None) if actual.tzinfo else actual
    e = expected.replace(tzinfo=None) if expected.tzinfo else expected
    return a == e


@router.post("/rules", response_model=ResponseWrapper)
async def upsert_rule(
    rule: AnalysisRuleCreate, db: AsyncSession = Depends(get_db)
):
    """新增/更新逻辑分析配置（根据 rule_id 判断 upsert）。

    rule_id 全局唯一；若已存在记录归属于其他 type_id，返回 409。
    支持 expected_updated_at 乐观锁与 MySQL 1213/1205 有限退避重试（最多 2 次）。
    """
    max_retries = 2
    for attempt in range(max_retries + 1):
        try:
            stmt = select(AnalysisRule).where(AnalysisRule.rule_id == rule.rule_id).with_for_update()
            result = await db.execute(stmt)
            existing = result.scalar_one_or_none()

            target_type_id = rule.type_id or "default"

            if rule.version is not None and existing is None:
                raise HTTPException(404, f"规则 {rule.rule_id} 不存在，无法修改版本 V{rule.version}")

            if (
                existing is not None
                and rule.expected_updated_at is not None
                and not _timestamps_equal(existing.updated_at, rule.expected_updated_at)
            ):
                await db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=f"规则 {rule.rule_id} 已被他人修改，请刷新后重试",
                )

            if existing and (existing.type_id or "default") != target_type_id:
                raise HTTPException(
                    409,
                    f"rule_id={rule.rule_id} 已被 type_id={existing.type_id} 占用，请换一个 rule_id 或先删除原记录",
                )

            config = config_from_request(rule)
            created = existing is None or rule.version is None
            if existing is None:
                version = 1
                existing = AnalysisRule(rule_id=rule.rule_id, type_id=target_type_id, latest_version=version)
                apply_config_to_row(existing, config, AnalysisRuleCreate)
                db.add(existing)
                db.add(AnalysisRuleVersion(
                    rule_id=rule.rule_id, version=version, name=rule.version_name,
                    type_id=target_type_id, config=config
                ))
            else:
                latest = max(1, int(existing.latest_version or 1))
                version = rule.version if rule.version is not None else latest + 1
                version_row = (await db.execute(
                    select(AnalysisRuleVersion).where(
                        AnalysisRuleVersion.rule_id == rule.rule_id,
                        AnalysisRuleVersion.version == version,
                    ).with_for_update()
                )).scalar_one_or_none()
                if rule.version is not None and version_row is None and version != latest:
                    raise HTTPException(404, f"规则 {rule.rule_id} 的版本 V{version} 不存在")
                if version_row is None and version > latest:
                    latest_row = (await db.execute(
                        select(AnalysisRuleVersion).where(
                            AnalysisRuleVersion.rule_id == rule.rule_id,
                            AnalysisRuleVersion.version == latest,
                        )
                    )).scalar_one_or_none()
                    if latest_row is None:
                        db.add(AnalysisRuleVersion(
                            rule_id=rule.rule_id,
                            version=latest,
                            name=None,
                            type_id=target_type_id,
                            config=config_from_row(existing, AnalysisRuleCreate, latest),
                        ))
                if version_row is None:
                    db.add(AnalysisRuleVersion(
                        rule_id=rule.rule_id, version=version, name=rule.version_name,
                        type_id=target_type_id, config=config
                    ))
                else:
                    version_row.type_id = target_type_id
                    version_row.config = config
                    if "version_name" in rule.model_fields_set:
                        version_row.name = rule.version_name
                if version == latest or rule.version is None:
                    apply_config_to_row(existing, config, AnalysisRuleCreate)
                    existing.latest_version = version
                # 启用状态是全局开关，保存历史版本时也同步更新主配置。
                existing.enabled = rule.enabled
                existing.updated_at = datetime.now()

            await db.commit()
            break
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(409, f"规则 {rule.rule_id} 版本冲突，请重新提交") from exc
        except OperationalError as exc:
            await db.rollback()
            if _mysql_errno(exc) in (1213, 1205) and attempt < max_retries:
                logger.warning(
                    "保存规则遇锁冲突，退避重试: rule_id={}, errno={}, attempt={}/{}",
                    rule.rule_id, _mysql_errno(exc), attempt + 1, max_retries,
                )
                await asyncio.sleep(0.05 * (attempt + 1))
                continue
            if _mysql_errno(exc) in (1213, 1205):
                raise HTTPException(409, f"规则 {rule.rule_id} 并发更新冲突，请重试") from exc
            raise

    action = "新增" if created else "修改"
    return ResponseWrapper(
        message=f"规则 {rule.rule_name}{action}版本 V{version} 成功",
        data={"rule_id": rule.rule_id, "version": version, "latest_version": existing.latest_version or version},
    )


@router.get("/rules/{rule_id}/versions", response_model=ResponseWrapper)
async def list_rule_versions(rule_id: str, db: AsyncSession = Depends(get_db)):
    parent = (await db.execute(
        select(AnalysisRule).where(AnalysisRule.rule_id == rule_id)
    )).scalar_one_or_none()
    if parent is None:
        raise HTTPException(404, "规则配置不存在")
    rows = (await db.execute(
        select(AnalysisRuleVersion)
        .where(AnalysisRuleVersion.rule_id == rule_id)
        .order_by(AnalysisRuleVersion.version.desc())
    )).scalars().all()
    versions = [
        {"version": row.version, "name": row.name, "config": row.config,
         "created_at": row.created_at, "updated_at": row.updated_at}
        for row in rows
    ]
    if not versions:
        current = max(1, int(parent.latest_version or 1))
        versions = [{"version": current, "name": None,
                     "config": config_from_row(parent, AnalysisRuleCreate, current),
                     "created_at": parent.created_at, "updated_at": parent.updated_at}]
    return ResponseWrapper(data={
        "rule_id": rule_id,
        "latest_version": max(1, int(parent.latest_version or 1)),
        "versions": versions,
    })


@router.get("/rules/{rule_id}/versions/{version}", response_model=ResponseWrapper)
async def get_rule_version(rule_id: str, version: int, db: AsyncSession = Depends(get_db)):
    row = (await db.execute(
        select(AnalysisRuleVersion).where(
            AnalysisRuleVersion.rule_id == rule_id,
            AnalysisRuleVersion.version == version,
        )
    )).scalar_one_or_none()
    if row is not None:
        return ResponseWrapper(data={
            "rule_id": rule_id,
            "version": version,
            "name": row.name,
            "config": row.config,
        })
    parent = (await db.execute(select(AnalysisRule).where(AnalysisRule.rule_id == rule_id))).scalar_one_or_none()
    if parent is None or version != max(1, int(parent.latest_version or 1)):
        raise HTTPException(404, f"规则 {rule_id} 的版本 V{version} 不存在")
    return ResponseWrapper(data={
        "rule_id": rule_id,
        "version": version,
        "name": None,
        "config": config_from_row(parent, AnalysisRuleCreate, version),
    })


@router.put("/rules/{rule_id}/default-version", response_model=ResponseWrapper)
async def set_rule_default_version(
    rule_id: str,
    payload: ConfigDefaultVersionRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        version = await set_config_default_version(
            db,
            identity=rule_id,
            version=payload.version,
            parent_model=AnalysisRule,
            version_model=AnalysisRuleVersion,
            identity_attr="rule_id",
            label="规则",
        )
    except ConfigVersionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return ResponseWrapper(data={"rule_id": rule_id, "default_version": version})


@router.patch("/rules/{rule_id}/versions/{version}/name", response_model=ResponseWrapper)
async def rename_rule_version(
    rule_id: str,
    version: int,
    payload: ConfigVersionNameRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        name = await rename_config_version(
            db,
            identity=rule_id,
            version=version,
            name=payload.name,
            parent_model=AnalysisRule,
            version_model=AnalysisRuleVersion,
            schema=AnalysisRuleCreate,
            identity_attr="rule_id",
            label="规则",
        )
    except ConfigVersionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return ResponseWrapper(data={"rule_id": rule_id, "version": version, "name": name})


@router.delete("/rules/{rule_id}/versions/{version}", response_model=ResponseWrapper)
async def delete_rule_version(
    rule_id: str, version: int, db: AsyncSession = Depends(get_db)
):
    try:
        await delete_config_version(
            db,
            identity=rule_id,
            version=version,
            parent_model=AnalysisRule,
            version_model=AnalysisRuleVersion,
            identity_attr="rule_id",
            label="规则",
        )
    except ConfigVersionConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ConfigVersionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return ResponseWrapper(message=f"规则 {rule_id} 版本 V{version} 已删除")


@router.delete("/rules/{rule_id}", response_model=ResponseWrapper)
async def delete_rule(rule_id: str, db: AsyncSession = Depends(get_db)):
    """删除逻辑分析配置。"""
    # 统一先父后子锁序：先 FOR UPDATE 锁父行，再删子表版本与父行
    stmt = (
        select(AnalysisRule)
        .where(AnalysisRule.rule_id == rule_id)
        .with_for_update()
    )
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    if not existing:
        raise HTTPException(status_code=404, detail="规则配置不存在")

    await db.execute(
        delete(AnalysisRuleVersion).where(AnalysisRuleVersion.rule_id == rule_id)
    )
    await db.delete(existing)
    await db.commit()
    return ResponseWrapper(message="规则配置已删除")


@router.get("/rules/{rule_id}/check", response_model=ResponseWrapper)
async def check_rule(rule_id: str, db: AsyncSession = Depends(get_db)):
    """检查 rule_id 是否已存在。"""
    stmt = select(AnalysisRule).where(AnalysisRule.rule_id == rule_id)
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    return ResponseWrapper(data={"exists": existing is not None})


async def _load_debug_rule(req: AnalysisTestRequest, db: AsyncSession):
    if req.rule_id:
        file_row = (await db.execute(
            select(File).where(File.file_id == req.file_id)
        )).scalar_one_or_none()
        if file_row is None:
            raise HTTPException(404, f"文件不存在: {req.file_id}")
        try:
            config = await get_rule_config(
                db,
                req.rule_id,
                req.version,
                type_id=file_row.type_id or "default",
            )
        except ValueError as exc:
            raise HTTPException(404, detail=str(exc)) from exc
        return SimpleNamespace(**config)
    if req.config:
        if req.version is not None:
            raise HTTPException(400, "临时 config 不能指定已保存的 version")
        config = dict(req.config)
        try:
            config["extra_params"] = merge_extra_params(config.get("extra_params")) or None
        except ValueError as exc:
            raise HTTPException(422, detail=str(exc)) from exc
        version = config.pop("version", 1)
        return SimpleNamespace(**config, version=version)
    raise HTTPException(status_code=400, detail="必须提供 rule_id 或 config")


@router.post("/test", response_model=ResponseWrapper)
@with_model_config
@with_token_usage_response("rule_debug")
async def test_analysis(
    req: AnalysisTestRequest, db: AsyncSession = Depends(get_db)
):
    """逻辑分析调试接口（支持两种模式）。

    模式 1: rule_id + file_id - 使用已保存的规则配置
    模式 2: config + file_id - 使用临时配置
    """
    file_id = req.file_id
    input_values: Dict[str, str] = {}
    expression_resolved = ""
    result_value = ""
    reason = ""

    rule = await _load_debug_rule(req, db)
    rule_type = rule.rule_type
    expression = rule.expression
    system_prompt = getattr(rule, "system_prompt", None) or ""
    depend_fields = getattr(rule, "depend_fields", None) or []
    web_search = getattr(rule, "web_search", None)
    is_formatted = getattr(rule, "is_formatted", 0)
    output_schema = getattr(rule, "output_schema", None)
    extra_params = getattr(rule, "extra_params", None)

    # 参数渲染先于 <field_result> 渲染（后者在 test_rule_analysis_stream 内部做）
    from blue_print.extraction_router import resolve_debug_params
    from service.type_params import render_rule_params

    _debug_params = await resolve_debug_params(file_id, req.params, db)
    _rendered = render_rule_params(
        SimpleNamespace(
            expression=expression,
            system_prompt=system_prompt,
            web_search=web_search,
        ),
        _debug_params,
    )
    expression = _rendered.expression
    system_prompt = _rendered.system_prompt
    web_search = _rendered.web_search
    await release_read_transaction(db)

    async for item in test_rule_analysis_stream(
        file_id,
        rule_type,
        expression,
        depend_fields,
        system_prompt,
        db,
        web_search=web_search,
        is_formatted=is_formatted,
        output_schema=output_schema,
        re_extract=req.re_extract,
        **({"extra_params": extra_params} if extra_params is not None else {}),
    ):
        event = item["event"]
        data = item["data"]
        if event == "input_values":
            input_values = data.get("input_values", {})
        elif event == "resolved_expression":
            expression_resolved = data.get("resolved_expression", "")
        elif event == "result":
            result_value = data.get("result_value", "")
            reason = data.get("reason", "")
        elif event == "error":
            raise HTTPException(
                status_code=422,
                detail=data.get("message", "分析测试失败"),
            )

    return ResponseWrapper(
        data=AnalysisTestResponse(
            version=int(getattr(rule, "version", 1) or 1),
            input_values=input_values,
            expression_resolved=expression_resolved,
            result_value=result_value,
            reason=reason,
        ).model_dump()
    )


def _sse_event(event: str, data: Dict[str, Any]) -> str:
    """格式化 SSE 事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _new_analysis_task_id() -> str:
    return uuid.uuid4().hex


def _dump_run_items(req: AnalysisRunRequest) -> list[dict[str, Any]]:
    return [item.model_dump() for item in req.items]


async def _run_analysis_with_session(
    items: list[dict[str, Any]],
    *,
    on_rule_done=None,
    source: str = "values",
    persist: bool = False,
    rule_versions: Dict[str, int] | None = None,
) -> Dict[str, Any]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        return await run_analysis_batch(
            items,
            session,
            on_rule_done=on_rule_done,
            source=source,
            persist=persist,
            rule_versions=rule_versions,
        )


def _is_packet_or_size_error(exc: BaseException) -> bool:
    """判定是否为 MySQL 包过大 / 字段超长类错误，触发精简摘要降级落盘。"""
    errno = _mysql_errno(exc)
    if errno in (1153, 1406, 2006):
        return True
    msg = str(exc).lower()
    return (
        "max_allowed_packet" in msg
        or "packet too large" in msg
        or "got a packet bigger" in msg
        or "data too long" in msg
    )


def _build_truncated_result_summary(result: Dict[str, Any], reason: str) -> Dict[str, Any]:
    items = result.get("items") or []
    return {
        "total_items": result.get("total_items", len(items)),
        "result_truncated": True,
        "truncated_reason": reason,
        "hint": "结果体积超限已降级为摘要，完整明细请从 analysis_result 或明细接口获取",
        "items_summary": [
            {
                "item_index": item.get("item_index"),
                "biz_id": item.get("biz_id"),
                "type_id": item.get("type_id"),
                "total": item.get("total", 0),
                "succeeded": item.get("succeeded", 0),
                "failed": item.get("failed", 0),
                "error": item.get("error"),
            }
            for item in items
        ],
    }


def _resolve_task_terminal_state(
    result: Dict[str, Any],
    source: str,
    persist: bool,
) -> tuple[str, str, Optional[str]]:
    """区分 values 与 file/persist 契约，避免 file/persist 把失败或部分成功强行标 complete。"""
    if source != "file" and not persist:
        return "complete", "task_done", None

    items = result.get("items") or []
    has_item_error = any(bool(item.get("error")) for item in items)
    total_succeeded = sum(int(item.get("succeeded") or 0) for item in items)
    total_failed = sum(int(item.get("failed") or 0) for item in items)

    if not has_item_error and total_failed == 0:
        return "complete", "task_done", None

    if total_succeeded > 0:
        error_items = sum(1 for item in items if item.get("error"))
        detail = f"部分分析失败：成功 {total_succeeded} 条规则，失败 {total_failed} 条规则"
        if error_items:
            detail += f"，异常条目 {error_items} 个"
        return "partial_failed", "task_failed", detail

    first_error = next((str(item.get("error")) for item in items if item.get("error")), None)
    return "analysis_failed", "task_failed", first_error or "分析失败：无成功规则"


async def _persist_task_terminal_state(
    task_id: str,
    status: str,
    *,
    result: Dict[str, Any],
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """先落盘 analysis_task（最多重试 2 次；大包错降级写精简摘要），保证查询与回调同源。"""
    max_retries = 2
    last_exc: BaseException | None = None
    payload_to_store: Dict[str, Any] = result
    truncated = False

    for attempt in range(max_retries + 1):
        try:
            await analysis_task_store.set_task_state(
                task_id, status, result=payload_to_store, error=error
            )
            return payload_to_store
        except Exception as exc:
            last_exc = exc
            if not truncated and _is_packet_or_size_error(exc):
                logger.warning(
                    "analysis_task 结果体积超限，降级写入精简摘要: task_id={}, error={}",
                    task_id, exc,
                )
                payload_to_store = _build_truncated_result_summary(result, f"{type(exc).__name__}: {exc}")
                truncated = True
                continue
            if attempt < max_retries:
                logger.warning(
                    "analysis_task 终态写入失败，准备重试: task_id={}, attempt={}/{}, error={}",
                    task_id, attempt + 1, max_retries, exc,
                )
                await asyncio.sleep(0.05 * (attempt + 1))
                continue
            break

    assert last_exc is not None
    raise last_exc


@with_model_config
async def _run_analysis_task_background(
    task_id: str,
    items: list[dict[str, Any]],
    callback_url: str | None,
    source: str = "values",
    persist: bool = False,
    callback_mode: str = "full",
    log_id: str | None = None,
    model_config: dict | None = None,
    rule_versions: Dict[str, int] | None = None,
) -> None:
    """运行 async 模式任务并推送开始、逐规则和任务终态。

    终态顺序（消灭 E21）：先落盘 analysis_task（含大包降级） -> 再更新 invocation_log
    （失败仅告警不反写任务状态） -> 最后走异步保序队列发送终态回调。
    """

    log_id = log_id or task_id
    try:
        await analysis_task_store.set_task_state(task_id, "analyzing")
        if callback_url:
            await notify_analysis_task_callback(callback_url, task_id, "analyzing")
        on_rule_done = None
        if callback_url and not is_simple_callback(callback_mode):
            async def on_rule_done(data: Dict[str, Any]) -> None:
                await notify_analysis_task_callback(
                    callback_url,
                    task_id,
                    "analyzing",
                    event="rule_done",
                    data=data,
                )

        version_kwargs = {"rule_versions": rule_versions} if rule_versions else {}
        async with track_analysis_call(log_id):
            result = await _run_analysis_with_session(
                items, on_rule_done=on_rule_done, source=source, persist=persist,
                **version_kwargs,
            )
            final_status, final_event, final_error = _resolve_task_terminal_state(
                result, source, persist
            )
            persisted_result = await _persist_task_terminal_state(
                task_id, final_status, result=result, error=final_error
            )
            try:
                await complete_analysis_log(log_id, persisted_result)
            except Exception as log_exc:
                # analysis_task 已落盘确认，invocation_log 失败仅告警，绝不反写 analysis_task
                logger.warning(
                    "独立分析invocation_log更新失败（不影响任务终态）: task_id={}, log_id={}, error={}",
                    task_id, log_id, log_exc,
                )
        if callback_url:
            cb_data: Dict[str, Any] = persisted_result
            if final_status != "complete" and final_error:
                cb_data = {**persisted_result, "error": final_error}
            await notify_analysis_task_callback(
                callback_url,
                task_id,
                final_status,
                event=final_event,
                data=cb_data,
            )
    except Exception as exc:
        logger.exception(
            "独立逻辑分析后台任务失败: task_id={}, type={}, error={}",
            task_id,
            type(exc).__name__,
            exc,
        )
        error = f"{type(exc).__name__}: {exc}"
        try:
            await analysis_task_store.set_task_state(task_id, "analysis_failed", error=error)
        except Exception:
            logger.exception("独立分析失败状态写入失败: task_id={}", task_id)
        if callback_url:
            await notify_analysis_task_callback(
                callback_url,
                task_id,
                "analysis_failed",
                event="task_failed",
                data={"error": error},
            )


@with_model_config
async def _analysis_run_stream(
    task_id: str,
    items: list[dict[str, Any]],
    source: str = "values",
    persist: bool = False,
    log_id: str | None = None,
    model_config: dict | None = None,
    rule_versions: Dict[str, int] | None = None,
):
    """把批量执行的异步回调桥接为 SSE 事件（使用有界队列产生反压防慢客户端 OOM）。"""

    log_id = log_id or task_id
    queue_maxsize = max(16, int(get_config().analysis.stream_queue_maxsize))
    queue: asyncio.Queue = asyncio.Queue(maxsize=queue_maxsize)
    sentinel = object()

    async def worker() -> None:
        await queue.put((
            "analyzing",
            build_analysis_task_payload(task_id, "analyzing"),
        ))
        try:
            async def on_rule_done(data: Dict[str, Any]) -> None:
                await queue.put((
                    "rule_done",
                    build_analysis_task_payload(
                        task_id,
                        "analyzing",
                        event="rule_done",
                        data=data,
                    ),
                ))

            version_kwargs = {"rule_versions": rule_versions} if rule_versions else {}
            async with track_analysis_call(log_id):
                result = await _run_analysis_with_session(
                    items, on_rule_done=on_rule_done, source=source, persist=persist,
                    **version_kwargs,
                )
                await complete_analysis_log(log_id, result)
            await queue.put((
                "task_done",
                build_analysis_task_payload(
                    task_id,
                    "complete",
                    event="task_done",
                    data=result,
                ),
            ))
        except Exception as exc:
            logger.exception(
                "独立逻辑分析流任务失败: task_id={}, type={}, error={}",
                task_id,
                type(exc).__name__,
                exc,
            )
            await queue.put((
                "task_failed",
                build_analysis_task_payload(
                    task_id,
                    "analysis_failed",
                    event="task_failed",
                    data={"error": f"{type(exc).__name__}: {exc}"},
                ),
            ))
        finally:
            await queue.put((sentinel, None))

    worker_task = asyncio.create_task(worker())
    try:
        while True:
            event, payload = await queue.get()
            if event is sentinel:
                break
            yield _sse_event(event, payload)
    finally:
        if not worker_task.done():
            worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)


@router.get("/tasks", response_model=ResponseWrapper)
async def list_independent_analysis_tasks(
    page: int = Query(1, ge=1, description="页码，从 1 开始"),
    page_size: int = Query(20, ge=1, le=100, description="每页条数（1-100）"),
    status: Optional[str] = Query(None, description="可选按任务状态过滤"),
):
    """分页查询独立分析任务摘要（排除巨型 result 列）。"""
    session_factory = analysis_task_store.get_session_factory()
    async with session_factory() as session:
        count_stmt = select(func.count(AnalysisTask.task_id))
        list_stmt = select(
            AnalysisTask.task_id,
            AnalysisTask.status,
            AnalysisTask.error,
            AnalysisTask.created_at,
            AnalysisTask.updated_at,
        )
        if status:
            count_stmt = count_stmt.where(AnalysisTask.status == status)
            list_stmt = list_stmt.where(AnalysisTask.status == status)
        total = (await session.execute(count_stmt)).scalar() or 0
        rows = (
            await session.execute(
                list_stmt.order_by(AnalysisTask.created_at.desc(), AnalysisTask.task_id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    return ResponseWrapper(
        data={
            "items": [
                {
                    "task_id": row.task_id,
                    "status": row.status,
                    "error": row.error,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                }
                for row in rows
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
        }
    )


@router.get("/tasks/{task_id}", response_model=AnalysisTaskQueryResponse)
async def get_independent_analysis_task(task_id: str):
    """查询 async 独立分析任务的状态与结果；不存在的任务返回 404。"""
    task = await analysis_task_store.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="独立分析任务不存在")
    return ResponseWrapper(data=task)


async def _validate_analysis_batch_limits(
    items: list[dict[str, Any]],
    source: str,
) -> None:
    """按热配置 analysis 组限额校验单批 items 数与总规则数，超限返回 422。"""
    analysis_cfg = get_config().analysis
    max_items = analysis_cfg.max_batch_items
    max_total_rules = analysis_cfg.max_batch_total_rules

    if len(items) > max_items:
        raise HTTPException(
            status_code=422,
            detail=f"单批 items 数量（{len(items)}）超过当前上限 {max_items}，请拆分请求或调整 analysis.max_batch_items",
        )

    total_rules = 0
    implicit_items: list[dict[str, Any]] = []
    for item in items:
        rule_ids = item.get("rule_ids")
        if rule_ids is not None:
            total_rules += len(dict.fromkeys(rule_ids))
        else:
            implicit_items.append(item)

    if total_rules > max_total_rules:
        raise HTTPException(
            status_code=422,
            detail=f"单批规则总数（{total_rules}）超过当前上限 {max_total_rules}，请拆分请求或调整 analysis.max_batch_total_rules",
        )

    if implicit_items:
        session_factory = get_session_factory()
        async with session_factory() as session:
            if hasattr(session, "execute"):
                file_type_map: dict[str, str] = {}
                if source == "file":
                    file_ids = sorted({str(it["file_id"]) for it in implicit_items if it.get("file_id")})
                    if file_ids:
                        rows = (
                            await session.execute(
                                select(File.file_id, File.type_id).where(File.file_id.in_(file_ids))
                            )
                        ).all()
                        file_type_map = {str(fid): (tid or "default") for fid, tid in rows}
                item_type_ids = [
                    file_type_map.get(str(it.get("file_id"))) if source == "file" else str(it.get("type_id") or "default")
                    for it in implicit_items
                ]
                query_type_ids = sorted({tid for tid in item_type_ids if tid})
                rule_counts: dict[str, int] = {}
                if query_type_ids:
                    rows = (
                        await session.execute(
                            select(AnalysisRule.type_id, func.count(AnalysisRule.rule_id))
                            .where(
                                AnalysisRule.type_id.in_(query_type_ids),
                                AnalysisRule.enabled == 1,
                            )
                            .group_by(AnalysisRule.type_id)
                        )
                    ).all()
                    rule_counts = {str(tid): int(cnt or 0) for tid, cnt in rows}
                for tid in item_type_ids:
                    if tid:
                        total_rules += rule_counts.get(tid, 0)

    if total_rules > max_total_rules:
        raise HTTPException(
            status_code=422,
            detail=f"单批规则总数（{total_rules}）超过当前上限 {max_total_rules}，请拆分请求或调整 analysis.max_batch_total_rules",
        )


def _build_analysis_log_parameters(
    req: AnalysisRunRequest, items: list[dict[str, Any]]
) -> Dict[str, Any]:
    """构建独立分析调用日志的轻量参数摘要，避免与 request_input 重复存储完整请求体。"""
    biz_ids = [item.get("biz_id") for item in items]
    rule_count = sum(
        len(dict.fromkeys(item.get("rule_ids") or []))
        for item in items
        if item.get("rule_ids") is not None
    )
    return {
        "mode": req.mode.value,
        "source": req.source.value,
        "item_count": len(items),
        "rule_count": rule_count,
        "biz_ids_preview": biz_ids[:20],
    }


def _parse_request_body_once(raw_body: str | None, req: AnalysisRunRequest) -> Any:
    """仅保留一份解析后的请求体，避免并存 body / raw_body / parameters 三份大 JSON。"""
    if raw_body:
        try:
            return json.loads(raw_body)
        except json.JSONDecodeError:
            pass
    return req.model_dump(mode="json")


@router.post("/run")
@with_model_config
async def run_independent_analysis(
    req: AnalysisRunRequest,
    background_tasks: BackgroundTasks,
    request: Request = None,
):
    """使用外部字段值批量执行逻辑规则，支持 sync/async/stream。"""

    items = _dump_run_items(req)
    source = req.source.value
    persist = req.persist
    await _validate_analysis_batch_limits(items, source)
    version_kwargs = {"rule_versions": req.rule_versions} if req.rule_versions else {}
    if req.rule_versions:
        try:
            if source == "file":
                file_ids = [item["file_id"] for item in items if item.get("file_id")]
                session_factory = get_session_factory()
                async with session_factory() as session:
                    type_ids = set((await session.execute(
                        select(File.type_id).where(File.file_id.in_(file_ids))
                    )).scalars().all()) if file_ids else set()
                    await resolve_rule_configs_by_types(session, type_ids, req.rule_versions)
            else:
                type_ids = {str(item["type_id"]) for item in items}
                session_factory = get_session_factory()
                async with session_factory() as session:
                    await resolve_rule_configs_by_types(session, type_ids, req.rule_versions)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    task_id = _new_analysis_task_id()
    raw_body = (await request.body()).decode("utf-8") if request else None
    parsed_body = _parse_request_body_once(raw_body, req)
    log_id = await create_log(
        log_id=task_id, kind="independent_analysis", status="queued", task_id=task_id,
        type_id=items[0].get("type_id") if len({item.get("type_id") for item in items}) == 1 else None,
        request_input={
            "body": parsed_body,
            "query": list(request.query_params.multi_items()) if request else [],
        },
        parameters=_build_analysis_log_parameters(req, items),
        created_at=datetime.now(),
    )
    if req.mode == AnalysisRunModeEnum.sync:
        try:
            async with track_analysis_call(log_id):
                data = await _run_analysis_with_session(
                    items, source=source, persist=persist, **version_kwargs
                )
                await complete_analysis_log(log_id, data)
        except Exception as exc:
            logger.exception(
                "独立逻辑分析失败: type={}, error={}",
                type(exc).__name__,
                exc,
            )
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return ResponseWrapper(
            message="逻辑分析完成",
            data=AnalysisRunResponse.model_validate(data).model_dump(),
        )

    if req.mode == AnalysisRunModeEnum.async_:
        await analysis_task_store.create_task(task_id)
        background_tasks.add_task(
            _run_analysis_task_background,
            task_id,
            items,
            str(req.callback_url) if req.callback_url else None,
            source,
            persist,
            req.callback_mode.value,
            **version_kwargs,
            **({"model_config": req.model_overrides} if req.model_overrides is not None else {}),
        )
        return ResponseWrapper(
            message="分析任务已提交（异步）",
            data={"task_id": task_id},
        )

    return StreamingResponse(
        _analysis_run_stream(
            task_id, items, source, persist, **version_kwargs,
            **({"model_config": req.model_overrides} if req.model_overrides is not None else {}),
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/test/stream")
async def test_analysis_stream(req: AnalysisTestRequest):
    """逻辑分析调试流式接口，分步返回依赖字段值、表达式解析、LLM 提示词/响应和分析结果。

    模式 1: rule_id + file_id - 使用已保存的规则配置
    模式 2: config + file_id - 使用临时配置
    """
    from model import database
    from blue_print.extraction_router import resolve_debug_params
    from service.type_params import render_rule_params

    file_id = req.file_id
    session_factory = database.get_session_factory()
    async with session_factory() as db:
        rule = await _load_debug_rule(req, db)
        rule_type = rule.rule_type
        expression = rule.expression
        system_prompt = getattr(rule, "system_prompt", None) or ""
        depend_fields = getattr(rule, "depend_fields", None) or []
        web_search = getattr(rule, "web_search", None)
        is_formatted = getattr(rule, "is_formatted", 0)
        output_schema = getattr(rule, "output_schema", None)
        extra_params = getattr(rule, "extra_params", None)
        version = int(getattr(rule, "version", 1) or 1)

        # 参数渲染先于 <field_result> 渲染（后者在 test_rule_analysis_stream 内部做）
        _debug_params = await resolve_debug_params(file_id, req.params, db)
        _rendered = render_rule_params(
            SimpleNamespace(
                expression=expression,
                system_prompt=system_prompt,
                web_search=web_search,
            ),
            _debug_params,
        )
        expression = _rendered.expression
        system_prompt = _rendered.system_prompt
        web_search = _rendered.web_search

    async def event_generator():
        done_item = None
        async with token_usage_scope("rule_debug") as usage:
            async with session_factory() as stream_db:
                async for item in test_rule_analysis_stream(
                    file_id, rule_type, expression, depend_fields, system_prompt, stream_db,
                    web_search=web_search, is_formatted=is_formatted, output_schema=output_schema,
                    re_extract=req.re_extract,
                    **({"extra_params": extra_params} if extra_params is not None else {}),
                    **({"model_config": req.model_overrides} if req.model_overrides is not None else {}),
                ):
                    if item["event"] == "done":
                        done_item = item
                    else:
                        yield _sse_event(item["event"], {**item["data"], "version": version})
        yield _sse_event("token_usage", {"token_usage": usage.snapshot(), "version": version})
        if done_item is not None:
            yield _sse_event(done_item["event"], {**done_item["data"], "version": version})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
