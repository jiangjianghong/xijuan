"""字段提取配置路由：/extraction/*"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from utils.model_config import (
    metric_extra_params_context,
    model_config_stream,
    with_model_config,
)
from utils.token_usage import token_usage_scope, with_token_usage_response
from utils.config import merge_extra_params
from loguru import logger
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_db, release_read_transaction
from model.schemas import (
    ConfigDefaultVersionRequest,
    ConfigVersionNameRequest,
    ExtractionFieldCreate,
    ExtractionFieldResponse,
    ExtractionTestRequest,
    ExtractionTestResponse,
    ResponseWrapper,
)
from model.tables import (
    ExtractionField,
    ExtractionFieldVersion,
    ExtractionResult,
    File as FileModel,
    FileContent,
    FileTable,
)
from service.config_version_service import (
    ConfigVersionConflictError,
    ConfigVersionNotFoundError,
    apply_config_to_row,
    config_from_request,
    config_from_row,
    delete_config_version,
    get_field_config,
    rename_config_version,
    set_config_default_version,
)
from service.extraction_service import (
    JSON_OUTPUT_INSTRUCTION,
    collect_depend_fields,
    derive_source_pages,
    extract_hybrid_field,
    extract_table_field,
    extract_text_field,
    extract_vl_field,
    needs_vector_index,
    replace_search_result_placeholders,
    resolve_advanced_field_from_db,
    search_bm25,
    search_chunk_db,
    search_context,
    search_rule,
    search_section,
    search_vector_db,
    test_field_extraction_stream,
)
from service.extraction_snapshot import load_extraction_snapshot
from service.match_prompts import (
    DEFAULT_SECTION_MATCH_PROMPT,
    DEFAULT_TABLE_MATCH_PROMPT,
    MATCH_INDEX_OUTPUT_INSTRUCTION,
)
from service.vl_service._defaults import DEFAULT_BATCH_PROMPT, DEFAULT_LOCATE_PROMPT
from service.vl_service._common import append_reason_first_output_instruction

router = APIRouter(prefix="/extraction", tags=["extraction"])


def _render_debug_llm_input(field: ExtractionField, refs: Dict[str, Any] | None) -> str:
    """还原同步调试接口实际发送给模型的最终 prompt。"""
    if field.source_type == "vl":
        # refs 为空表示 PDF 缺失或方法失败，没有可展示的实际模型 prompt。
        if refs is None:
            return ""
        vl_refs = (refs or {}).get("_vl") or {}
        if "final_prompt" in vl_refs:
            return vl_refs["final_prompt"] or ""
        return append_reason_first_output_instruction(field.vl_extract_prompt or "")

    # 无检索命中时不会调用文本模型，也就不存在实际发送的 prompt。
    if refs is None:
        return ""

    prompt = (
        field.table_extract_prompt
        if field.source_type == "table"
        else field.text_extract_prompt
    ) or ""
    if getattr(field, "use_llm", 1) == 0:
        return prompt

    results_by_label = (refs or {}).get("_texts") or {}
    if results_by_label:
        prompt = replace_search_result_placeholders(prompt, results_by_label)
    return prompt + JSON_OUTPUT_INSTRUCTION


@router.get("/match-prompt-defaults", response_model=ResponseWrapper)
async def get_match_prompt_defaults():
    """下发各类提示词模板的系统默认值。

    前端据此渲染「高级配置」文本框并做「是否改过」比对，从而不必在
    ui/js 里保存副本 —— 副本一旦落后于后端，用户保存时会把旧模板固化进库。
    """
    return ResponseWrapper(
        data={
            "section": DEFAULT_SECTION_MATCH_PROMPT,
            "table": DEFAULT_TABLE_MATCH_PROMPT,
            "output_instruction": MATCH_INDEX_OUTPUT_INSTRUCTION,
            "vl_batch": DEFAULT_BATCH_PROMPT,
            "vl_locate": DEFAULT_LOCATE_PROMPT,
        }
    )


@router.get("/fields", response_model=ResponseWrapper)
async def list_fields(type_id: str = "", db: AsyncSession = Depends(get_db)):
    """获取字段提取配置列表。可选按 type_id 过滤。"""
    stmt = select(ExtractionField).order_by(ExtractionField.priority)
    if type_id:
        stmt = stmt.where(ExtractionField.type_id == type_id)
    result = await db.execute(stmt)
    fields = result.scalars().all()
    field_ids = [field.field_id for field in fields]
    version_rows = (await db.execute(
        select(
            ExtractionFieldVersion.field_id,
            ExtractionFieldVersion.version,
            ExtractionFieldVersion.name,
        )
        .where(ExtractionFieldVersion.field_id.in_(field_ids))
        .order_by(ExtractionFieldVersion.version)
    )).all() if field_ids else []
    versions_by_field: Dict[str, List[int]] = {}
    names_by_field: Dict[str, Dict[str, str | None]] = {}
    for field_id, version, name in version_rows:
        versions_by_field.setdefault(field_id, []).append(version)
        names_by_field.setdefault(field_id, {})[str(version)] = name

    return ResponseWrapper(
        data=[
            ExtractionFieldResponse(
                field_id=f.field_id,
                type_id=f.type_id or "default",
                field_name=f.field_name,
                source_type=f.source_type,
                enabled=f.enabled,
                priority=f.priority,
                use_llm=f.use_llm if f.use_llm is not None else 1,
                empty_retry_enabled=bool(getattr(f, "empty_retry_enabled", False)),
                empty_retry_count=getattr(f, "empty_retry_count", None) or 2,
                table_name_pattern=f.table_name_pattern,
                table_match_type=f.table_match_type,
                table_match_keywords=f.table_match_keywords,
                table_match_max_results=f.table_match_max_results,
                table_system_prompt=f.table_system_prompt,
                table_match_prompt=f.table_match_prompt,
                table_extract_prompt=f.table_extract_prompt,
                search_type=f.search_type,
                search_config=f.search_config,
                text_system_prompt=f.text_system_prompt,
                text_extract_prompt=f.text_extract_prompt,
                vl_method=f.vl_method,
                vl_config=f.vl_config,
                vl_system_prompt=f.vl_system_prompt,
                vl_extract_prompt=f.vl_extract_prompt,
                is_advanced=f.is_advanced if f.is_advanced is not None else 0,
                depend_fields=f.depend_fields,
                created_at=f.created_at,
                updated_at=f.updated_at,
                version=max(1, int(f.latest_version or 1)),
                default_version=f.default_version,
                version_names=names_by_field.get(f.field_id, {}),
                available_versions=versions_by_field.get(
                    f.field_id, [max(1, int(f.latest_version or 1))]
                ),
            ).model_dump()
            for f in fields
        ]
    )


async def _referencing_advanced_fields(
    db: AsyncSession, type_id: str, field_id: str
) -> List[ExtractionField]:
    """反查同类型下当前或历史配置中引用 field_id 的进阶字段。

    depend_fields 是 JSON 数组，跨库的 JSON 查询语法不统一，且单个类型下字段量很小，
    因此拉回来在 Python 里过滤。历史版本仍可被文件选用，不能因当前版本已解除引用
    就允许删除其依赖字段。
    """
    rows = (
        await db.execute(
            select(ExtractionField).where(ExtractionField.type_id == type_id)
        )
    ).scalars().all()
    referencing_ids = {
        f.field_id
        for f in rows
        if f.is_advanced and field_id in (f.depend_fields or [])
    }

    version_rows = (await db.execute(
        select(ExtractionFieldVersion.field_id, ExtractionFieldVersion.config).where(
            ExtractionFieldVersion.type_id == type_id
        )
    )).all()
    for advanced_id, config in version_rows:
        if not isinstance(config, dict):
            continue
        if config.get("is_advanced") and field_id in (config.get("depend_fields") or []):
            referencing_ids.add(advanced_id)

    return [f for f in rows if f.field_id in referencing_ids]


def _describe_fields(fields: List[ExtractionField]) -> str:
    return "、".join(f"{f.field_name}({f.field_id})" for f in fields)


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


@router.post("/fields", response_model=ResponseWrapper)
async def upsert_field(
    field: ExtractionFieldCreate, db: AsyncSession = Depends(get_db)
):
    """新增/更新字段提取配置（根据 field_id 判断 upsert）。

    field_id 全局唯一；若已存在记录归属于其他 type_id，返回 409。
    支持 expected_updated_at 乐观锁与 MySQL 1213/1205 有限退避重试（最多 2 次）。
    """
    max_retries = 2
    for attempt in range(max_retries + 1):
        try:
            stmt = select(ExtractionField).where(ExtractionField.field_id == field.field_id).with_for_update()
            result = await db.execute(stmt)
            existing = result.scalar_one_or_none()

            target_type_id = field.type_id or "default"
            if field.version is not None and existing is None:
                raise HTTPException(404, f"指标 {field.field_id} 不存在，无法修改版本 V{field.version}")

            if (
                existing is not None
                and field.expected_updated_at is not None
                and not _timestamps_equal(existing.updated_at, field.expected_updated_at)
            ):
                await db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=f"指标 {field.field_id} 已被他人修改，请刷新后重试",
                )

            # 进阶字段：扫描实际配置算出依赖，并校验引用必须是同类型的普通字段
            computed_depend: List[str] = []
            if field.is_advanced:
                computed_depend = collect_depend_fields(field)
                if computed_depend:
                    rows = (await db.execute(
                        select(ExtractionField.field_id, ExtractionField.is_advanced)
                        .where(
                            ExtractionField.type_id == target_type_id,
                            ExtractionField.field_id.in_(computed_depend),
                        )
                    )).all()
                    found = {fid: adv for fid, adv in rows}
                    for dep in computed_depend:
                        if dep not in found:
                            raise HTTPException(
                                status_code=400,
                                detail=f"引用的字段 {dep} 不存在于类型 {target_type_id}",
                            )
                        if found[dep]:
                            raise HTTPException(
                                status_code=400,
                                detail=f"进阶字段只能引用普通字段，{dep} 也是进阶字段",
                            )

            # 反向保护：已被进阶字段引用的普通字段，不能改成进阶字段
            # （否则「进阶只能引用普通」的不变量被绕过，且两者同阶段执行，引用方拿不到值）
            warn_msg = ""
            if existing and field.is_advanced and not (existing.is_advanced or 0):
                referrers = await _referencing_advanced_fields(db, target_type_id, field.field_id)
                if referrers:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"字段 {field.field_id} 正被进阶字段 {_describe_fields(referrers)} 引用，"
                            "不能改为进阶字段；请先解除引用"
                        ),
                    )
            # 禁用被引用的普通字段不拦截（可能是临时操作），但要让调用方知道后果
            if existing and not field.enabled and not field.is_advanced:
                referrers = await _referencing_advanced_fields(db, target_type_id, field.field_id)
                if referrers:
                    warn_msg = (
                        f"；注意：进阶字段 {_describe_fields(referrers)} 引用了该字段，"
                        "禁用后它们的引用会解析为空"
                    )
                    logger.warning(
                        "禁用了被引用的普通字段 {}，引用方: {}", field.field_id, _describe_fields(referrers)
                    )

            if existing and (existing.type_id or "default") != target_type_id:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"field_id={field.field_id} 已被 type_id={existing.type_id} 占用，"
                        "请换一个 field_id 或先删除原记录"
                    ),
                )

            config = config_from_request(field, depend_fields=computed_depend)
            created = existing is None or field.version is None
            if existing is None:
                version = 1
                existing = ExtractionField(
                    field_id=field.field_id, type_id=target_type_id, latest_version=version
                )
                apply_config_to_row(existing, config, ExtractionFieldCreate)
                db.add(existing)
                db.add(ExtractionFieldVersion(
                    field_id=field.field_id,
                    version=version,
                    name=field.version_name,
                    type_id=target_type_id,
                    config=config,
                ))
            else:
                latest = max(1, int(existing.latest_version or 1))
                version = field.version if field.version is not None else latest + 1
                version_row = (await db.execute(
                    select(ExtractionFieldVersion).where(
                        ExtractionFieldVersion.field_id == field.field_id,
                        ExtractionFieldVersion.version == version,
                    ).with_for_update()
                )).scalar_one_or_none()
                if field.version is not None and version_row is None and version != latest:
                    raise HTTPException(404, f"指标 {field.field_id} 的版本 V{version} 不存在")
                if version_row is None and version > latest:
                    latest_row = (await db.execute(
                        select(ExtractionFieldVersion).where(
                            ExtractionFieldVersion.field_id == field.field_id,
                            ExtractionFieldVersion.version == latest,
                        )
                    )).scalar_one_or_none()
                    if latest_row is None:
                        db.add(ExtractionFieldVersion(
                            field_id=field.field_id,
                            version=latest,
                            name=None,
                            type_id=target_type_id,
                            config=config_from_row(existing, ExtractionFieldCreate, latest),
                        ))
                if version_row is None:
                    version_row = ExtractionFieldVersion(
                        field_id=field.field_id,
                        version=version,
                        name=field.version_name,
                        type_id=target_type_id,
                        config=config,
                    )
                    db.add(version_row)
                else:
                    version_row.config = config
                    version_row.type_id = target_type_id
                    if "version_name" in field.model_fields_set:
                        version_row.name = field.version_name
                if version == latest or field.version is None:
                    apply_config_to_row(existing, config, ExtractionFieldCreate)
                    existing.latest_version = version
                # 启用状态是全局开关，保存历史版本时也同步更新主配置。
                existing.enabled = field.enabled
                existing.updated_at = datetime.now()

            await db.commit()
            break
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(409, f"指标 {field.field_id} 版本冲突，请重新提交") from exc
        except OperationalError as exc:
            await db.rollback()
            if _mysql_errno(exc) in (1213, 1205) and attempt < max_retries:
                logger.warning(
                    "保存指标遇锁冲突，退避重试: field_id={}, errno={}, attempt={}/{}",
                    field.field_id, _mysql_errno(exc), attempt + 1, max_retries,
                )
                await asyncio.sleep(0.05 * (attempt + 1))
                continue
            if _mysql_errno(exc) in (1213, 1205):
                raise HTTPException(409, f"指标 {field.field_id} 并发更新冲突，请重试") from exc
            raise

    action = "新增" if created else "修改"
    message = f"指标 {field.field_name}{action}版本 V{version} 成功{warn_msg}"
    return ResponseWrapper(
        message=message,
        data={
            "field_id": field.field_id,
            "version": version,
            "latest_version": existing.latest_version or version,
        },
    )


@router.get("/fields/{field_id}/versions", response_model=ResponseWrapper)
async def list_field_versions(field_id: str, db: AsyncSession = Depends(get_db)):
    parent = (await db.execute(
        select(ExtractionField).where(ExtractionField.field_id == field_id)
    )).scalar_one_or_none()
    if parent is None:
        raise HTTPException(404, "字段配置不存在")
    rows = (await db.execute(
        select(ExtractionFieldVersion)
        .where(ExtractionFieldVersion.field_id == field_id)
        .order_by(ExtractionFieldVersion.version.desc())
    )).scalars().all()
    versions = [
        {
            "version": row.version,
            "name": row.name,
            "config": row.config,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
        for row in rows
    ]
    if not versions:
        current = max(1, int(parent.latest_version or 1))
        versions = [{
            "version": current,
            "name": None,
            "config": config_from_row(parent, ExtractionFieldCreate, current),
            "created_at": parent.created_at,
            "updated_at": parent.updated_at,
        }]
    return ResponseWrapper(data={
        "field_id": field_id,
        "latest_version": max(1, int(parent.latest_version or 1)),
        "versions": versions,
    })


@router.get("/fields/{field_id}/versions/{version}", response_model=ResponseWrapper)
async def get_field_version(field_id: str, version: int, db: AsyncSession = Depends(get_db)):
    row = (await db.execute(
        select(ExtractionFieldVersion).where(
            ExtractionFieldVersion.field_id == field_id,
            ExtractionFieldVersion.version == version,
        )
    )).scalar_one_or_none()
    if row is not None:
        return ResponseWrapper(data={
            "field_id": field_id,
            "version": version,
            "name": row.name,
            "config": row.config,
        })
    parent = (await db.execute(
        select(ExtractionField).where(ExtractionField.field_id == field_id)
    )).scalar_one_or_none()
    if parent is None or version != max(1, int(parent.latest_version or 1)):
        raise HTTPException(404, f"指标 {field_id} 的版本 V{version} 不存在")
    return ResponseWrapper(data={
        "field_id": field_id,
        "version": version,
        "name": None,
        "config": config_from_row(parent, ExtractionFieldCreate, version),
    })


@router.put("/fields/{field_id}/default-version", response_model=ResponseWrapper)
async def set_field_default_version(
    field_id: str,
    payload: ConfigDefaultVersionRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        version = await set_config_default_version(
            db,
            identity=field_id,
            version=payload.version,
            parent_model=ExtractionField,
            version_model=ExtractionFieldVersion,
            identity_attr="field_id",
            label="指标",
        )
    except ConfigVersionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return ResponseWrapper(data={"field_id": field_id, "default_version": version})


@router.patch("/fields/{field_id}/versions/{version}/name", response_model=ResponseWrapper)
async def rename_field_version(
    field_id: str,
    version: int,
    payload: ConfigVersionNameRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        name = await rename_config_version(
            db,
            identity=field_id,
            version=version,
            name=payload.name,
            parent_model=ExtractionField,
            version_model=ExtractionFieldVersion,
            schema=ExtractionFieldCreate,
            identity_attr="field_id",
            label="指标",
        )
    except ConfigVersionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return ResponseWrapper(data={"field_id": field_id, "version": version, "name": name})


@router.delete("/fields/{field_id}/versions/{version}", response_model=ResponseWrapper)
async def delete_field_version(
    field_id: str, version: int, db: AsyncSession = Depends(get_db)
):
    try:
        await delete_config_version(
            db,
            identity=field_id,
            version=version,
            parent_model=ExtractionField,
            version_model=ExtractionFieldVersion,
            identity_attr="field_id",
            label="指标",
        )
    except ConfigVersionConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ConfigVersionNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return ResponseWrapper(message=f"指标 {field_id} 版本 V{version} 已删除")


@router.delete("/fields/{field_id}", response_model=ResponseWrapper)
async def delete_field(
    field_id: str, force: bool = False, db: AsyncSession = Depends(get_db)
):
    """删除字段提取配置。

    若该字段正被同类型的进阶字段引用，默认返回 **409**（避免留下悬空引用——
    运行时会静默解析为空串）；确实要删可加 `force=true`。
    """
    # 统一先父后子锁序：先 FOR UPDATE 锁父行，同锁内校验无引用（消除 TOCTOU），再删子表与父行
    stmt = (
        select(ExtractionField)
        .where(ExtractionField.field_id == field_id)
        .with_for_update()
    )
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    if not existing:
        raise HTTPException(status_code=404, detail="字段配置不存在")

    referrers = await _referencing_advanced_fields(
        db, existing.type_id or "default", field_id
    )
    if referrers and not force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"字段 {field_id} 正被进阶字段 {_describe_fields(referrers)} 引用，"
                "删除会造成悬空引用；请先解除引用，或加 force=true 强制删除"
            ),
        )
    if referrers:
        logger.warning(
            "强制删除被引用的字段 {}，引用方将解析为空: {}", field_id, _describe_fields(referrers)
        )

    await db.execute(
        delete(ExtractionFieldVersion).where(ExtractionFieldVersion.field_id == field_id)
    )
    await db.delete(existing)
    await db.commit()
    return ResponseWrapper(message="字段配置已删除")


@router.get("/fields/{field_id}/check", response_model=ResponseWrapper)
async def check_field(field_id: str, db: AsyncSession = Depends(get_db)):
    """检查 field_id 是否已存在。"""
    stmt = select(ExtractionField).where(ExtractionField.field_id == field_id)
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    return ResponseWrapper(data={"exists": existing is not None})


def _build_temp_field(config: Dict[str, Any]) -> ExtractionField:
    """由调试请求里的临时配置构造一个游离 ExtractionField（不入库）。

    `/test` 与 `/test/stream` 共用；`is_advanced` 必须透传，否则进阶字段在调试时
    不会解析 `<field_result>` 引用与页码联动，调出来的结果与正式抽取不一致。
    """
    from model.schemas import validate_vl_config_dict
    from utils.empty_retry import EmptyRetryConfig
    from pydantic import ValidationError

    try:
        retry_config = EmptyRetryConfig.model_validate(config)
        extra_params = merge_extra_params(config.get("extra_params")) or None
        raw_vl_config = config.get("vl_config")
        if raw_vl_config is not None:
            validate_vl_config_dict(raw_vl_config, config.get("vl_method"))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ExtractionField(
        field_id=config.get("field_id") or "__test__",
        field_name=config.get("field_name", "测试字段"),
        source_type=config.get("source_type", "text"),
        extra_params=extra_params,
        use_llm=config.get("use_llm", 1),
        empty_retry_enabled=retry_config.empty_retry_enabled,
        empty_retry_count=retry_config.empty_retry_count,
        is_advanced=config.get("is_advanced", 0) or 0,
        table_name_pattern=config.get("table_name_pattern"),
        table_match_type=config.get("table_match_type"),
        table_match_keywords=config.get("table_match_keywords"),
        table_match_max_results=config.get("table_match_max_results"),
        table_system_prompt=config.get("table_system_prompt"),
        table_match_prompt=config.get("table_match_prompt"),
        table_extract_prompt=config.get("table_extract_prompt"),
        search_type=config.get("search_type"),
        search_config=config.get("search_config"),
        text_system_prompt=config.get("text_system_prompt"),
        text_extract_prompt=config.get("text_extract_prompt"),
        vl_method=config.get("vl_method"),
        vl_config=config.get("vl_config"),
        vl_system_prompt=config.get("vl_system_prompt"),
        vl_extract_prompt=config.get("vl_extract_prompt"),
    )


async def _load_debug_field(req: ExtractionTestRequest, db: AsyncSession):
    if req.field_id:
        file_row = (await db.execute(
            select(FileModel).where(FileModel.file_id == req.file_id)
        )).scalar_one_or_none()
        if file_row is None:
            raise HTTPException(404, f"文件不存在: {req.file_id}")
        try:
            config = await get_field_config(
                db,
                req.field_id,
                req.version,
                type_id=file_row.type_id or "default",
            )
        except ValueError as exc:
            raise HTTPException(404, detail=str(exc)) from exc
        return SimpleNamespace(**config)
    if req.config:
        if req.version is not None:
            raise HTTPException(400, "临时 config 不能指定已保存的 version")
        return _build_temp_field(req.config)
    raise HTTPException(status_code=400, detail="必须提供 field_id 或 config")


async def resolve_debug_params(
    file_id: str, raw_params: Any, db: AsyncSession
) -> Dict[str, str]:
    """调试接口的入参解析：按该文件所属类型校验并合并默认值。

    与正式路径同样做 required 校验——「调试能过、正式跑不了」比「调试被拦」更糟；
    前端调试面板预填 default_value 可抵消大部分摩擦。
    """
    from service.type_param_store import (
        ParamValidationError,
        load_type_param_defs,
        normalize_raw_params,
        resolve_input_params,
    )

    file_row = (await db.execute(
        select(FileModel).where(FileModel.file_id == file_id)
    )).scalar_one_or_none()
    if not file_row:
        raise HTTPException(status_code=404, detail=f"文件不存在: {file_id}")

    try:
        defs = await load_type_param_defs(file_row.type_id or "default", db)
        return resolve_input_params(defs, normalize_raw_params(raw_params))
    except ParamValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/test", response_model=ResponseWrapper)
@with_model_config
@with_token_usage_response("field_debug")
async def test_extraction(
    req: ExtractionTestRequest, db: AsyncSession = Depends(get_db)
):
    """字段提取调试接口（支持两种模式）。

    模式 1: field_id + file_id - 使用已保存的字段配置
    模式 2: config + file_id - 使用临时配置
    """
    file_id = req.file_id
    search_results: List[Dict[str, Any]] = []
    llm_input = ""
    llm_output = ""
    extracted_value = ""
    reason = ""
    hybrid_debug_events = None

    field = await _load_debug_field(req, db)

    # 参数渲染先于字段引用渲染，与 _extract_field_result 的顺序一致
    from service.type_params import render_field_params

    debug_params = await resolve_debug_params(file_id, req.params, db)
    field, _ = render_field_params(field, debug_params)

    # 进阶字段：用该文件已落库的普通字段结果解析引用 / 页码联动后再调试
    resolved_refs_info: Dict[str, Any] = {}
    if getattr(field, "is_advanced", 0):
        try:
            field, resolved_refs_info = await resolve_advanced_field_from_db(file_id, field, db)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    try:
        # 调试接口每次只测一个字段，直接取一份快照复用给下面各分支
        if field.search_type == "hybrid":
            snapshot = await load_extraction_snapshot(file_id, db, need_vectors=needs_vector_index([field]))
            await release_read_transaction(db)
            events = []
            hybrid_debug_events = events
            extracted_value, reason, refs, model_pages = await extract_hybrid_field(
                file_id, field, snapshot, debug_events=events,
            )
            for event in events:
                if event["event"] == "search_results":
                    search_results = event["data"]["results"]
                elif event["event"] == "prompt":
                    llm_input = event["data"]["user_prompt"]
                elif event["event"] == "llm_response":
                    llm_output = event["data"]["raw_response"]
        elif field.source_type == "table":
            # 表格类提取：查询转纯数据后在等待模型前释放读事务
            snapshot = await load_extraction_snapshot(file_id, db)
            stmt = select(FileTable).where(FileTable.file_id == file_id)
            result = await db.execute(stmt)
            tables = result.scalars().all()

            search_results = [
                {"table_name": t.table_name, "table_content": t.table_content[:500] + "..." if len(t.table_content) > 500 else t.table_content}
                for t in tables
            ]
            await release_read_transaction(db)

            extracted_value, reason, refs, model_pages = await extract_table_field(file_id, field, snapshot)
            llm_input = _render_debug_llm_input(field, refs)
            llm_output = extracted_value

        elif field.source_type == "vl":
            # VL 类提取：释放读事务后再调用 VL 模型
            await release_read_transaction(db)
            extracted_value, reason, refs, model_pages = await extract_vl_field(
                file_id, field, capture_final_prompt=True
            )
            search_results = (
                [
                    {
                        "type": "vl_meta",
                        "method": refs["_vl"]["method"],
                        "key_pages": refs["_vl"].get("key_pages"),
                        "vl_total_tokens": refs["_vl"].get("vl_total_tokens", 0),
                        "batches_with_info": refs["_vl"].get("batches_with_info"),
                    }
                ]
                if refs
                else []
            )
            llm_input = _render_debug_llm_input(field, refs)
            llm_output = extracted_value

        else:
            # 文本类提取：查询转纯数据后在等待模型/外部检索前释放读事务
            snapshot = await load_extraction_snapshot(file_id, db)
            stmt = select(FileContent).where(FileContent.file_id == file_id)
            result = await db.execute(stmt)
            file_content = result.scalar_one_or_none()

            if not file_content:
                raise HTTPException(status_code=404, detail="文件内容不存在")

            content = file_content.file_content
            await release_read_transaction(db)
            search_type = field.search_type or "context"
            search_config = field.search_config or {}

            # 执行检索
            if search_type == "context":
                search_results = await search_context(content, search_config)
            elif search_type == "section":
                with metric_extra_params_context(
                    "extraction", getattr(field, "extra_params", None)
                ):
                    search_results = await search_section(content, search_config)
            elif search_type == "rule":
                search_results = await search_rule(content, search_config)
            elif search_type == "chunk_db":
                chunk_projections = (
                    await asyncio.to_thread(
                        snapshot.get_chunk_projections,
                        bool(search_config.get("ignore_whitespace", False)),
                    )
                    if (search_config.get("keywords") or search_config.get("keyword_filter"))
                    else None
                )
                search_results = await search_chunk_db(
                    file_id,
                    search_config,
                    snapshot.chunks,
                    chunk_projections=chunk_projections,
                )
            elif search_type == "bm25":
                bm25_index = await asyncio.to_thread(snapshot.get_bm25_index)
                search_results = await asyncio.to_thread(
                    search_bm25,
                    file_id,
                    search_config,
                    snapshot.chunks,
                    index=bm25_index,
                )
            elif search_type == "vector_db":
                search_results = await search_vector_db(file_id, search_config)

            # 执行提取
            extracted_value, reason, refs, model_pages = await extract_text_field(file_id, field, snapshot)
            llm_input = _render_debug_llm_input(field, refs)
            llm_output = extracted_value

    except Exception as e:
        logger.error("提取测试失败: {}", e)
        raise HTTPException(status_code=500, detail=str(e))

    return ResponseWrapper(
        data=ExtractionTestResponse(
            version=int(getattr(field, "version", 1) or 1),
            search_results=search_results,
            llm_input=llm_input,
            llm_output=llm_output,
            extracted_value=extracted_value,
            reason=reason,
            pages=model_pages,
            source_pages=derive_source_pages(model_pages, refs),
            resolved_refs=resolved_refs_info or None,
            hybrid=(refs or {}).get("_hybrid"),
            debug_events=hybrid_debug_events,
        ).model_dump()
    )


def _sse_event(event: str, data: Dict[str, Any]) -> str:
    """格式化 SSE 事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/test/stream")
async def test_extraction_stream(req: ExtractionTestRequest):
    """字段提取调试流式接口，分步返回检索结果、提示词、LLM 响应和提取结果。"""
    from model.database import get_session_factory
    from service.type_params import render_field_params

    file_id = req.file_id
    session_factory = get_session_factory()
    async with session_factory() as db:
        field = await _load_debug_field(req, db)
        # 参数渲染先于字段引用渲染（进阶字段的引用解析在 stream 生成器内部做）
        debug_params = await resolve_debug_params(file_id, req.params, db)
        field, _ = render_field_params(field, debug_params)
    version = int(getattr(field, "version", 1) or 1)

    async def event_generator():
        done_item = None
        async with token_usage_scope("field_debug") as usage:
            async with session_factory() as stream_db:
                async for item in model_config_stream(
                    test_field_extraction_stream(file_id, field, stream_db),
                    req.model_overrides,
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
