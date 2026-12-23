"""文档类型路由：/doctype/*

文档类型用于隔离不同格式文件的抽取字段与逻辑规则配置。
- 每个文件归属唯一类型（files.type_id）
- 抽取字段、逻辑规则按 type_id 隔离
- 配置不共享：复制是显式动作，复制后两份独立
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import List, Optional, Sequence, Tuple

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from loguru import logger
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import get_db
from model.schemas import (
    BatchAssignProjectRequest,
    CopyConfigsRequest,
    CopyConfigsResponse,
    DocTypeBatchDeleteRequest,
    DocTypeCreate,
    DocTypeResponse,
    ExportFieldItem,
    ExportPayload,
    ExportRuleItem,
    ImportConfigsRequest,
    ImportConfigsResponse,
    ProjectCreate,
    ProjectResponse,
    ResponseWrapper,
    TypeParamItem,
    TypeParamUpsert,
)
from model.tables import (
    AnalysisResult,
    AnalysisRule,
    AnalysisRuleVersion,
    DocType,
    ExtractionField,
    ExtractionFieldVersion,
    ExtractionResult,
    File as FileModel,
    FileChunk,
    FileContent,
    FileTable,
    Project,
    TypeParam,
)
from service.cleanup_service import (
    DB_DELETE_BATCH_SIZE,
    cleanup_deleted_files_batch,
    record_pending_cleanups,
)
from service.extraction_service import collect_depend_fields
from service.type_config_service import resolve_effective_parser
from service.type_params import collect_field_param_refs, collect_rule_param_refs

router = APIRouter(prefix="/doctype", tags=["doctype"])


def _new_id(prefix: str = "") -> str:
    """生成 32 位 ID（用于复制时的新字段/规则 ID）。"""
    raw = uuid.uuid4().hex
    return (prefix + raw)[:32] if prefix else raw[:32]


def _mysql_errno(exc: BaseException) -> int | None:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", None) or ()
    if args and isinstance(args[0], int):
        return args[0]
    return None


def _is_retryable_db_conflict(exc: BaseException) -> bool:
    if isinstance(exc, IntegrityError):
        return True
    return _mysql_errno(exc) in (1213, 1205)


def _build_copy_id(base_id: str, suffix: str, max_len: int = 100) -> str:
    """拼接副本 ID 并截断基础 ID，确保总长度严格 <= max_len。"""
    if max_len <= 0:
        return ""
    safe_suffix = suffix[:max_len]
    return f"{base_id[: max_len - len(safe_suffix)]}{safe_suffix}"


def _copy_id_base(source_id: str, max_length: int = 100) -> str:
    base = source_id
    head, sep, suffix = source_id.rpartition("_")
    if sep and head and len(suffix) == 4 and suffix.isdigit():
        base = head
    return base[: max_length - 5]


def _copy_id(source_id: str, existing_ids: set[str], max_length: int = 100) -> str:
    """基于源 ID 生成副本 ID，例如 A -> A_0002 -> A_0003。"""
    base = _copy_id_base(source_id, max_length)

    index = 2
    while True:
        candidate = _build_copy_id(base, f"_{index:04d}", max_len=max_length)
        if candidate not in existing_ids:
            existing_ids.add(candidate)
            return candidate
        index += 1


async def _bulk_upsert_type_params(
    db: AsyncSession,
    target_type_id: str,
    params: Sequence,
) -> int:
    """批量 IN 预读 + 原子 upsert TypeParam，消除 N+1 与并发撞主键。"""
    if not params:
        return 0
    deduped = {p.param_key: p for p in params}
    keys = list(deduped.keys())
    await db.execute(
        select(TypeParam.param_key).where(
            TypeParam.type_id == target_type_id,
            TypeParam.param_key.in_(keys),
        )
    )
    rows = [
        {
            "type_id": target_type_id,
            "param_key": p.param_key,
            "param_name": p.param_name,
            "description": p.description,
            "default_value": p.default_value,
            "required": p.required or 0,
            "priority": p.priority or 0,
        }
        for p in deduped.values()
    ]
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    if dialect_name == "sqlite":
        stmt = sqlite_insert(TypeParam).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[TypeParam.type_id, TypeParam.param_key],
            set_={
                "param_name": stmt.excluded.param_name,
                "description": stmt.excluded.description,
                "default_value": stmt.excluded.default_value,
                "required": stmt.excluded.required,
                "priority": stmt.excluded.priority,
            },
        )
    else:
        stmt = mysql_insert(TypeParam).values(rows)
        stmt = stmt.on_duplicate_key_update(
            param_name=stmt.inserted.param_name,
            description=stmt.inserted.description,
            default_value=stmt.inserted.default_value,
            required=stmt.inserted.required,
            priority=stmt.inserted.priority,
        )
    await db.execute(stmt)
    return len(rows)


async def find_field_v1_depend_diffs(
    db: AsyncSession,
    type_id: Optional[str] = None,
) -> List[dict]:
    """只读排查存量进阶字段当前版与 V1 快照的依赖差异（绝不自动覆写历史）。"""
    stmt = select(ExtractionField).where(ExtractionField.is_advanced == 1)
    if type_id:
        stmt = stmt.where(ExtractionField.type_id == type_id)
    fields = (await db.execute(stmt)).scalars().all()
    if not fields:
        return []
    field_ids = [f.field_id for f in fields]
    v1_rows = (await db.execute(
        select(ExtractionFieldVersion.field_id, ExtractionFieldVersion.config).where(
            ExtractionFieldVersion.field_id.in_(field_ids),
            ExtractionFieldVersion.version == 1,
        )
    )).all()
    v1_map = {fid: cfg for fid, cfg in v1_rows if isinstance(cfg, dict)}

    diffs: List[dict] = []
    for field in fields:
        v1_cfg = v1_map.get(field.field_id)
        if v1_cfg is None:
            continue
        cur_deps = list(field.depend_fields or [])
        v1_deps = list(v1_cfg.get("depend_fields") or [])
        cur_page_src = (field.search_config or {}).get("page_source_field") if isinstance(field.search_config, dict) else None
        v1_sc = v1_cfg.get("search_config")
        v1_page_src = v1_sc.get("page_source_field") if isinstance(v1_sc, dict) else None
        if cur_deps != v1_deps or cur_page_src != v1_page_src:
            diffs.append({
                "type_id": field.type_id,
                "field_id": field.field_id,
                "field_name": field.field_name,
                "current_depend_fields": cur_deps,
                "v1_depend_fields": v1_deps,
                "current_page_source_field": cur_page_src,
                "v1_page_source_field": v1_page_src,
            })
    return diffs


def _has_copy_id(source_id: str, existing_ids: set[str], max_length: int = 100) -> bool:
    """判断集合里是否已有某个源 ID 的副本 ID。"""
    base = _copy_id_base(source_id, max_length)
    prefix = f"{base}_"
    for existing_id in existing_ids:
        if not existing_id.startswith(prefix):
            continue
        suffix = existing_id[len(prefix):]
        if len(suffix) == 4 and suffix.isdigit():
            return True
    return False


# ─────────────────────────────────────────────────────────────
# 类型 CRUD
# ─────────────────────────────────────────────────────────────


@router.get("/list", response_model=ResponseWrapper)
async def list_doctypes(
    q: Optional[str] = Query(None, max_length=200, description="模糊搜 type_id/type_name"),
    scope: str = Query("all", pattern=r"^(all|template|copy)$"),
    project_id: Optional[str] = Query(None, description="项目过滤；__ungrouped__ 表示未分组"),
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=500),
    sort: str = Query("created_at", pattern=r"^(created_at|type_name)$"),
    db: AsyncSession = Depends(get_db),
):
    """列出文档类型。

    - 传齐 page+page_size：返回 {items, total}（分页）
    - 否则：原样返回数组（向后兼容；不传任何参数即旧行为）
    - q/scope/project_id/sort 仅在传入时生效
    - 计数（file/field/rule）对结果集 type_id 用 3 条 GROUP BY 聚合，避免 N+1
    """
    base = select(DocType)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        base = base.where(
            or_(
                DocType.type_id.like(like, escape="\\"),
                DocType.type_name.like(like, escape="\\"),
            )
        )
    if scope == "template":
        base = base.where(or_(DocType.is_template == 1, DocType.is_default == 1))
    elif scope == "copy":
        base = base.where(DocType.is_template == 0, DocType.is_default == 0)
    if project_id == "__ungrouped__":
        base = base.where(DocType.project_id.is_(None))
    elif project_id:
        base = base.where(DocType.project_id == project_id)

    total = (
        await db.execute(select(func.count()).select_from(base.subquery()))
    ).scalar() or 0

    sort_col = DocType.type_name.asc() if sort == "type_name" else DocType.created_at.desc()
    stmt = base.order_by(DocType.is_default.desc(), sort_col)

    paginated = bool(page and page_size)
    if paginated:
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)

    types = (await db.execute(stmt)).scalars().all()
    type_ids = [t.type_id for t in types]

    # 计数：3 条 GROUP BY，仅覆盖当前结果集
    file_counts: dict = {}
    field_counts: dict = {}
    rule_counts: dict = {}
    if type_ids:
        for col, target in (
            (FileModel.type_id, file_counts),
            (ExtractionField.type_id, field_counts),
            (AnalysisRule.type_id, rule_counts),
        ):
            rows = (
                await db.execute(
                    select(col, func.count()).where(col.in_(type_ids)).group_by(col)
                )
            ).fetchall()
            target.update({r[0]: r[1] for r in rows})

    # 项目名映射：结果集里已分组 type 的 project_id -> project_name
    proj_ids = [t.project_id for t in types if t.project_id]
    proj_name_map: dict = {}
    if proj_ids:
        rows = (
            await db.execute(
                select(Project.project_id, Project.project_name).where(
                    Project.project_id.in_(proj_ids)
                )
            )
        ).fetchall()
        proj_name_map = {r[0]: r[1] for r in rows}

    items = []
    for t in types:
        items.append(
            {
                **DocTypeResponse(
                    type_id=t.type_id,
                    type_name=t.type_name,
                    description=t.description,
                    max_parse_pages=t.max_parse_pages,
                    default_parser=t.default_parser,
                    enable_embedding=t.enable_embedding if t.enable_embedding is not None else 1,
                    is_default=t.is_default,
                    enabled=t.enabled,
                    is_template=t.is_template,
                    parent_type_id=t.parent_type_id,
                    project_id=t.project_id,
                    project_name=proj_name_map.get(t.project_id),
                    created_at=t.created_at,
                    updated_at=t.updated_at,
                ).model_dump(),
                "effective_parser": resolve_effective_parser(None, t.default_parser),
                "file_count": file_counts.get(t.type_id, 0),
                "field_count": field_counts.get(t.type_id, 0),
                "rule_count": rule_counts.get(t.type_id, 0),
            }
        )

    if paginated:
        return ResponseWrapper(data={"items": items, "total": total})
    return ResponseWrapper(data=items)


@router.post("", response_model=ResponseWrapper)
async def upsert_doctype(payload: DocTypeCreate, db: AsyncSession = Depends(get_db)):
    """创建/更新类型（按 type_id upsert）。"""
    stmt = select(DocType).where(DocType.type_id == payload.type_id)
    existing = (await db.execute(stmt)).scalar_one_or_none()

    if existing:
        # default 类型禁止改 type_id（这里通过 upsert 保护）
        existing.type_name = payload.type_name
        existing.description = payload.description
        existing.max_parse_pages = payload.max_parse_pages
        existing.default_parser = payload.default_parser
        existing.enable_embedding = payload.enable_embedding
        existing.enabled = payload.enabled
        await db.commit()
        return ResponseWrapper(message="类型已更新", data={"type_id": payload.type_id})

    new_t = DocType(
        type_id=payload.type_id,
        type_name=payload.type_name,
        description=payload.description,
        max_parse_pages=payload.max_parse_pages,
        default_parser=payload.default_parser,
        enable_embedding=payload.enable_embedding,
        is_default=0,
        enabled=payload.enabled,
        project_id=payload.project_id,
    )
    db.add(new_t)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail=f"type_id={payload.type_id} 已存在或冲突"
        ) from exc
    return ResponseWrapper(message="类型已创建", data={"type_id": payload.type_id})


@router.put("/{type_id}", response_model=ResponseWrapper)
async def update_doctype(
    type_id: str, payload: DocTypeCreate, db: AsyncSession = Depends(get_db)
):
    """更新类型基础配置；当 payload.type_id 变化时级联重命名 type_id。"""
    old_type_id = (type_id or "").strip()
    new_type_id = (payload.type_id or "").strip()
    if not old_type_id:
        raise HTTPException(status_code=400, detail="原 type_id 不能为空")

    existing = (
        await db.execute(
            select(DocType).where(DocType.type_id == old_type_id).with_for_update()
        )
    ).scalar_one_or_none()
    if not existing:
        raise HTTPException(status_code=404, detail="类型不存在")

    renamed = new_type_id != old_type_id
    if renamed:
        if existing.is_default == 1:
            raise HTTPException(status_code=400, detail="默认类型不可修改 type_id")
        target = (
            await db.execute(select(DocType).where(DocType.type_id == new_type_id))
        ).scalar_one_or_none()
        if target:
            raise HTTPException(status_code=409, detail=f"type_id={new_type_id} 已存在")

    file_count = field_count = rule_count = param_count = child_count = 0
    try:
        if renamed:
            file_res = await db.execute(
                update(FileModel)
                .where(FileModel.type_id == old_type_id)
                .values(type_id=new_type_id)
            )
            field_res = await db.execute(
                update(ExtractionField)
                .where(ExtractionField.type_id == old_type_id)
                .values(type_id=new_type_id)
            )
            rule_res = await db.execute(
                update(AnalysisRule)
                .where(AnalysisRule.type_id == old_type_id)
                .values(type_id=new_type_id)
            )
            # 批更新 SQL 原地改写 type_id 列与 JSON $.type_id，避免拉取全部历史大 JSON 进内存
            dialect_name = db.bind.dialect.name if db.bind is not None else ""
            empty_json = "{}" if dialect_name == "sqlite" else func.json_object()
            await db.execute(
                update(ExtractionFieldVersion)
                .where(ExtractionFieldVersion.type_id == old_type_id)
                .values(
                    type_id=new_type_id,
                    config=func.json_set(
                        func.coalesce(ExtractionFieldVersion.config, empty_json),
                        "$.type_id",
                        new_type_id,
                    ),
                )
            )
            await db.execute(
                update(AnalysisRuleVersion)
                .where(AnalysisRuleVersion.type_id == old_type_id)
                .values(
                    type_id=new_type_id,
                    config=func.json_set(
                        func.coalesce(AnalysisRuleVersion.config, empty_json),
                        "$.type_id",
                        new_type_id,
                    ),
                )
            )
            # 同事务迁移类型入参，防止改名后原 TypeParam 沦为孤儿
            param_res = await db.execute(
                update(TypeParam)
                .where(TypeParam.type_id == old_type_id)
                .values(type_id=new_type_id)
            )
            child_res = await db.execute(
                update(DocType)
                .where(DocType.parent_type_id == old_type_id)
                .values(parent_type_id=new_type_id)
            )
            file_count = file_res.rowcount or 0
            field_count = field_res.rowcount or 0
            rule_count = rule_res.rowcount or 0
            param_count = param_res.rowcount or 0
            child_count = child_res.rowcount or 0

        await db.execute(
            update(DocType)
            .where(DocType.type_id == old_type_id)
            .values(
                type_id=new_type_id,
                type_name=payload.type_name,
                description=payload.description,
                max_parse_pages=payload.max_parse_pages,
                default_parser=payload.default_parser,
                enable_embedding=payload.enable_embedding,
                enabled=payload.enabled,
            )
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail=f"type_id={new_type_id} 已存在或冲突"
        ) from exc

    return ResponseWrapper(
        message="类型已更新",
        data={
            "old_type_id": old_type_id,
            "type_id": new_type_id,
            "renamed": renamed,
            "updated_files": file_count,
            "updated_fields": field_count,
            "updated_rules": rule_count,
            "updated_params": param_count,
            "updated_children": child_count,
        },
    )


async def _param_references(
    type_id: str, param_key: str, db: AsyncSession
) -> List[str]:
    """反查引用了该参数的字段名与规则名。

    现算而非落 depend_params 列：派生列要在保存 / 复制 / 导入三处同步维护，
    depend_fields 已经是这样一份负担，而参数没有「决定执行顺序」那种刚需。
    """
    referencing: List[str] = []

    fields = (await db.execute(
        select(ExtractionField).where(ExtractionField.type_id == type_id)
    )).scalars().all()
    for field in fields:
        if param_key in collect_field_param_refs(field):
            referencing.append(f"字段「{field.field_name}」")

    rules = (await db.execute(
        select(AnalysisRule).where(AnalysisRule.type_id == type_id)
    )).scalars().all()
    for rule in rules:
        if param_key in collect_rule_param_refs(rule):
            referencing.append(f"规则「{rule.rule_name}」")

    return referencing


@router.get("/{type_id}/params", response_model=ResponseWrapper)
async def list_type_params(type_id: str, db: AsyncSession = Depends(get_db)):
    """列出该类型的入参定义。"""
    rows = (await db.execute(
        select(TypeParam)
        .where(TypeParam.type_id == type_id)
        .order_by(TypeParam.priority, TypeParam.param_key)
    )).scalars().all()
    return ResponseWrapper(data=[
        TypeParamItem(
            param_key=r.param_key,
            param_name=r.param_name,
            description=r.description,
            default_value=r.default_value,
            required=r.required or 0,
            priority=r.priority or 0,
        ).model_dump()
        for r in rows
    ])


@router.post("/{type_id}/params", response_model=ResponseWrapper)
async def upsert_type_param(
    type_id: str, payload: TypeParamUpsert, db: AsyncSession = Depends(get_db)
):
    """按 param_key 新增或更新一条入参定义。"""
    exists = (await db.execute(
        select(DocType.type_id).where(DocType.type_id == type_id)
    )).scalar_one_or_none()
    if not exists:
        raise HTTPException(status_code=404, detail="类型不存在")

    existing = (await db.execute(
        select(TypeParam).where(
            TypeParam.type_id == type_id,
            TypeParam.param_key == payload.param_key,
        )
    )).scalar_one_or_none()

    if existing:
        existing.param_name = payload.param_name
        existing.description = payload.description
        existing.default_value = payload.default_value
        existing.required = payload.required
        existing.priority = payload.priority
    else:
        db.add(TypeParam(
            type_id=type_id,
            param_key=payload.param_key,
            param_name=payload.param_name,
            description=payload.description,
            default_value=payload.default_value,
            required=payload.required,
            priority=payload.priority,
        ))
    await db.commit()
    return ResponseWrapper(
        message="入参已保存",
        data={"type_id": type_id, "param_key": payload.param_key},
    )


@router.delete("/{type_id}/params/{param_key}", response_model=ResponseWrapper)
async def delete_type_param(
    type_id: str,
    param_key: str,
    force: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """删除一条入参定义；仍被字段或规则引用时 409（force=true 强删）。"""
    existing = (await db.execute(
        select(TypeParam).where(
            TypeParam.type_id == type_id,
            TypeParam.param_key == param_key,
        )
    )).scalar_one_or_none()
    if not existing:
        raise HTTPException(status_code=404, detail="入参不存在")

    if not force:
        referencing = await _param_references(type_id, param_key, db)
        if referencing:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"入参 {param_key} 仍被引用："
                    f"{'、'.join(referencing)}。传 force=true 强制删除"
                ),
            )

    await db.delete(existing)
    await db.commit()
    return ResponseWrapper(
        message="入参已删除",
        data={"type_id": type_id, "param_key": param_key},
    )


async def _delete_one_type(type_id: str, force: bool, db: AsyncSession) -> tuple[dict, list[str]]:
    """删除单个类型（不 commit、不触碰 Milvus/文件系统，由调用方提交后异步清理）。

    返回 ({type_id, ok, reason?, deleted_files, deleted_fields, deleted_rules}, deleted_file_ids)。
    不抛异常，便于批量场景逐条记录结果。
    """
    existing = (
        await db.execute(
            select(DocType).where(DocType.type_id == type_id).with_for_update()
        )
    ).scalar_one_or_none()
    if not existing:
        return {"type_id": type_id, "ok": False, "reason": "类型不存在"}, []
    if existing.is_default == 1:
        return {"type_id": type_id, "ok": False, "reason": "默认类型不可删除"}, []
    if existing.is_template == 1:
        return {
            "type_id": type_id,
            "ok": False,
            "reason": "禁止删除模板，请检查 type_id，如确认删除，请降低其定位为普通",
        }, []

    file_count = (
        await db.execute(
            select(func.count(FileModel.file_id)).where(FileModel.type_id == type_id)
        )
    ).scalar() or 0
    field_count = (
        await db.execute(
            select(func.count(ExtractionField.field_id)).where(
                ExtractionField.type_id == type_id
            )
        )
    ).scalar() or 0
    rule_count = (
        await db.execute(
            select(func.count(AnalysisRule.rule_id)).where(AnalysisRule.type_id == type_id)
        )
    ).scalar() or 0

    if (file_count or field_count or rule_count) and not force:
        return {
            "type_id": type_id,
            "ok": False,
            "reason": (
                f"类型下仍有数据：文件 {file_count}，字段 {field_count}，规则 {rule_count}。"
                " 传 force=true 级联删除"
            ),
        }, []

    deleted_file_ids: list[str] = []
    if force:
        raw_file_ids = [
            row[0]
            for row in (
                await db.execute(
                    select(FileModel.file_id).where(FileModel.type_id == type_id)
                )
            ).fetchall()
        ]
        deleted_file_ids = sorted({str(fid) for fid in raw_file_ids if fid})
        if deleted_file_ids:
            # 固定表顺序分批删除，避免长事务与 AB-BA 锁序冲突；事务内只登记清理清单
            for start in range(0, len(deleted_file_ids), DB_DELETE_BATCH_SIZE):
                batch = deleted_file_ids[start : start + DB_DELETE_BATCH_SIZE]
                await db.execute(delete(AnalysisResult).where(AnalysisResult.file_id.in_(batch)))
                await db.execute(delete(ExtractionResult).where(ExtractionResult.file_id.in_(batch)))
                await db.execute(delete(FileChunk).where(FileChunk.file_id.in_(batch)))
                await db.execute(delete(FileTable).where(FileTable.file_id.in_(batch)))
                await db.execute(delete(FileContent).where(FileContent.file_id.in_(batch)))
                await db.execute(delete(FileModel).where(FileModel.file_id.in_(batch)))

            await record_pending_cleanups(db, deleted_file_ids)

        await db.execute(delete(ExtractionFieldVersion).where(ExtractionFieldVersion.type_id == type_id))
        await db.execute(delete(AnalysisRuleVersion).where(AnalysisRuleVersion.type_id == type_id))
        await db.execute(delete(ExtractionField).where(ExtractionField.type_id == type_id))
        await db.execute(delete(AnalysisRule).where(AnalysisRule.type_id == type_id))

    # 入参不计入 force 判定（只有入参定义的类型应当可以直删），但一定跟着类型走
    await db.execute(delete(TypeParam).where(TypeParam.type_id == type_id))

    await db.delete(existing)
    return {
        "type_id": type_id,
        "ok": True,
        "deleted_files": len(deleted_file_ids) if force else 0,
        "deleted_fields": field_count if force else 0,
        "deleted_rules": rule_count if force else 0,
    }, deleted_file_ids


@router.delete("/{type_id}", response_model=ResponseWrapper)
async def delete_doctype(
    type_id: str,
    background_tasks: BackgroundTasks,
    force: bool = Query(False, description="是否级联删除该类型下所有文件与配置"),
    db: AsyncSession = Depends(get_db),
):
    """删除类型（单个）。默认类型不可删；有关联数据需 force=true。"""
    res, file_ids = await _delete_one_type(type_id, force, db)
    if not res["ok"]:
        reason = res["reason"]
        if reason == "类型不存在":
            raise HTTPException(status_code=404, detail=reason)
        if "默认类型" in reason:
            raise HTTPException(status_code=400, detail=reason)
        raise HTTPException(status_code=409, detail=reason)
    await db.commit()
    if file_ids:
        background_tasks.add_task(cleanup_deleted_files_batch, file_ids)
    return ResponseWrapper(
        message="类型已删除",
        data={
            "type_id": type_id,
            "deleted_files": res["deleted_files"],
            "deleted_fields": res["deleted_fields"],
            "deleted_rules": res["deleted_rules"],
        },
    )


@router.post("/batch_delete", response_model=ResponseWrapper)
async def batch_delete_types(
    req: DocTypeBatchDeleteRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """批量删除类型；去重排序后执行，提交成功后再调度单一批量外部清理任务。"""
    type_ids = sorted(set(req.type_ids))
    results: list[dict] = []
    all_file_ids: list[str] = []
    for tid in type_ids:
        res, file_ids = await _delete_one_type(tid, req.force, db)
        results.append(res)
        if file_ids:
            all_file_ids.extend(file_ids)
    await db.commit()
    if all_file_ids:
        background_tasks.add_task(
            cleanup_deleted_files_batch, sorted(set(all_file_ids))
        )
    deleted = sum(1 for r in results if r["ok"])
    return ResponseWrapper(
        message=f"批量删除完成：成功 {deleted}/{len(results)}",
        data={"results": results, "deleted": deleted},
    )


# ─────────────────────────────────────────────────────────────
# 复制配置：从源类型复制字段/规则到目标类型（独立副本）
# ─────────────────────────────────────────────────────────────


def _remap_field_placeholders(text: Optional[str], mapping: dict) -> Optional[str]:
    """把文本中 <field_result>旧field_id</field_result> 占位符重写为新 field_id。

    未在映射表中的 field_id 原样保留（与 depend_fields 缺失依赖的处理一致，
    通过 missing_dependencies 提示调用方）。
    """
    if not text:
        return text

    def replacer(m: re.Match) -> str:
        fid = m.group(1).strip()
        return f"<field_result>{mapping.get(fid, fid)}</field_result>"

    return re.sub(r"<field_result>(.+?)</field_result>", replacer, text)


def _remap_advanced_field_config(src_field, mapping: dict) -> Tuple[dict, List[str]]:
    """复制/导入进阶字段时，把其配置内所有 <field_result> 占位符与
    search_config.page_source_field 按「源 field_id -> 新 field_id」重映射。

    Returns:
        (可直接 setattr 到新字段对象上的属性字典, 未随之复制的源 field_id 列表)。
        未命中的引用原样保留（指向源类型的 id，运行时解析为空串），由调用方
        通过 missing_dependencies 上报，不静默吞掉。
    """
    import copy as _copy

    # 该进阶字段引用了哪些源字段（含 page_source_field），哪些没被一起复制
    missing = [fid for fid in collect_depend_fields(src_field) if fid not in mapping]

    def _remap(text):
        return _remap_field_placeholders(text, mapping)

    sc = (
        _copy.deepcopy(src_field.search_config)
        if isinstance(src_field.search_config, dict)
        else src_field.search_config
    )
    if isinstance(sc, dict):
        for k, v in list(sc.items()):
            if isinstance(v, str):
                sc[k] = _remap(v)
            elif isinstance(v, list):
                sc[k] = [_remap(x) if isinstance(x, str) else x for x in v]
        if isinstance(sc.get("page_source_field"), str):
            sc["page_source_field"] = mapping.get(sc["page_source_field"], sc["page_source_field"])

    tmk = src_field.table_match_keywords
    if isinstance(tmk, list):
        tmk = [_remap(x) if isinstance(x, str) else x for x in tmk]

    vc = (
        _copy.deepcopy(src_field.vl_config)
        if isinstance(src_field.vl_config, dict)
        else src_field.vl_config
    )
    if isinstance(vc, dict):
        for key in ("field_hints", "batch_prompt_template", "locate_prompt_template"):
            if isinstance(vc.get(key), str):
                vc[key] = _remap(vc[key])
        if isinstance(vc.get("page_source_field"), str):
            vc["page_source_field"] = mapping.get(
                vc["page_source_field"], vc["page_source_field"]
            )

    new_depend = [mapping.get(d, d) for d in (getattr(src_field, "depend_fields", None) or [])]
    return (
        dict(
            search_config=sc,
            table_match_keywords=tmk,
            vl_config=vc,
            # table_name_pattern 同时充当表格抽取的占位符 label，也要跟着重映射
            table_name_pattern=_remap(src_field.table_name_pattern),
            table_extract_prompt=_remap(src_field.table_extract_prompt),
            table_system_prompt=_remap(src_field.table_system_prompt),
            table_match_prompt=_remap(src_field.table_match_prompt),
            text_extract_prompt=_remap(src_field.text_extract_prompt),
            text_system_prompt=_remap(src_field.text_system_prompt),
            vl_extract_prompt=_remap(src_field.vl_extract_prompt),
            vl_system_prompt=_remap(src_field.vl_system_prompt),
            depend_fields=new_depend if new_depend else None,
        ),
        missing,
    )


@router.post("/{type_id}/copy_from", response_model=ResponseWrapper)
async def copy_configs(
    type_id: str,
    req: CopyConfigsRequest,
    db: AsyncSession = Depends(get_db),
):
    """从 source_type_id 复制字段/规则到当前 type_id（独立副本）。

    - field_ids/rule_ids 不传或为 null 表示复制全部；空数组表示不复制
    - on_conflict=skip：目标已有同源 field_id/rule_id 的副本时跳过
    - on_conflict=rename：自动生成下一个副本 ID（如 A_0002 / A_0003）
    - field_name/rule_name 保持不变；
    - 规则的 depend_fields 按源 field_id 精确重映射到本次复制生成的新 field_id；
      若依赖字段未一起复制，记入 missing_dependencies 返回。
    """
    if type_id == req.source_type_id:
        raise HTTPException(status_code=400, detail="源类型与目标类型不能相同")

    on_conflict = req.on_conflict or "rename"
    max_retries = 3
    resp: CopyConfigsResponse | None = None

    for attempt in range(max_retries):
        try:
            target = (await db.execute(select(DocType).where(DocType.type_id == type_id))).scalar_one_or_none()
            source = (await db.execute(select(DocType).where(DocType.type_id == req.source_type_id))).scalar_one_or_none()
            if not target:
                raise HTTPException(status_code=404, detail="目标类型不存在")
            if not source:
                raise HTTPException(status_code=404, detail="源类型不存在")

            resp = CopyConfigsResponse()

            # ── 1. 复制字段 ──
            field_stmt = select(ExtractionField).where(ExtractionField.type_id == req.source_type_id)
            if req.field_ids is not None:
                field_stmt = field_stmt.where(ExtractionField.field_id.in_(req.field_ids))
            src_fields = (await db.execute(field_stmt)).scalars().all()

            existing_field_ids = set(
                row[0]
                for row in (await db.execute(select(ExtractionField.field_id))).fetchall()
            )
            target_field_ids = set(
                row[0]
                for row in (
                    await db.execute(
                        select(ExtractionField.field_id).where(ExtractionField.type_id == type_id)
                    )
                ).fetchall()
            )

            source_to_new_field_id: dict = {}
            advanced_to_remap: list = []
            advanced_missing_deps: List[str] = []

            # 全程抑制 autoflush，确保进阶字段完成重映射后再触发 V1 快照
            with db.no_autoflush:
                for src in src_fields:
                    if on_conflict == "skip" and _has_copy_id(src.field_id, target_field_ids):
                        resp.skipped_fields += 1
                        continue

                    new_field_id = _copy_id(src.field_id, existing_field_ids)
                    new_field = ExtractionField(
                        field_id=new_field_id,
                        type_id=type_id,
                        field_name=src.field_name,
                        source_type=src.source_type,
                        enabled=src.enabled,
                        priority=src.priority,
                        use_llm=getattr(src, "use_llm", 1) if getattr(src, "use_llm", 1) is not None else 1,
                        empty_retry_enabled=bool(getattr(src, "empty_retry_enabled", False)),
                        empty_retry_count=getattr(src, "empty_retry_count", None) or 2,
                        table_name_pattern=src.table_name_pattern,
                        table_match_type=src.table_match_type,
                        table_match_keywords=src.table_match_keywords,
                        table_match_max_results=src.table_match_max_results,
                        table_system_prompt=src.table_system_prompt,
                        table_match_prompt=src.table_match_prompt,
                        table_extract_prompt=src.table_extract_prompt,
                        search_type=src.search_type,
                        search_config=src.search_config,
                        text_system_prompt=src.text_system_prompt,
                        text_extract_prompt=src.text_extract_prompt,
                        vl_method=src.vl_method,
                        vl_config=src.vl_config,
                        vl_system_prompt=src.vl_system_prompt,
                        vl_extract_prompt=src.vl_extract_prompt,
                        is_advanced=getattr(src, "is_advanced", 0) or 0,
                        depend_fields=getattr(src, "depend_fields", None),
                        extra_params=getattr(src, "extra_params", None),
                    )
                    db.add(new_field)
                    target_field_ids.add(new_field_id)
                    source_to_new_field_id[src.field_id] = new_field_id
                    if getattr(src, "is_advanced", 0):
                        advanced_to_remap.append((new_field, src))
                    resp.copied_fields += 1

                for new_obj, src in advanced_to_remap:
                    attrs, missing = _remap_advanced_field_config(src, source_to_new_field_id)
                    for k, v in attrs.items():
                        setattr(new_obj, k, v)
                    advanced_missing_deps.extend(f"{src.field_name}::{fid}" for fid in missing)

            await db.flush()

            # ── 2. 复制规则 ──
            rule_stmt = select(AnalysisRule).where(AnalysisRule.type_id == req.source_type_id)
            if req.rule_ids is not None:
                rule_stmt = rule_stmt.where(AnalysisRule.rule_id.in_(req.rule_ids))
            src_rules = (await db.execute(rule_stmt)).scalars().all()

            existing_rule_ids = set(
                row[0]
                for row in (await db.execute(select(AnalysisRule.rule_id))).fetchall()
            )
            target_rule_ids = set(
                row[0]
                for row in (
                    await db.execute(
                        select(AnalysisRule.rule_id).where(AnalysisRule.type_id == type_id)
                    )
                ).fetchall()
            )

            missing_deps: List[str] = list(advanced_missing_deps)

            for src in src_rules:
                if on_conflict == "skip" and _has_copy_id(src.rule_id, target_rule_ids):
                    resp.skipped_rules += 1
                    continue

                new_depend_fields: List[str] = []
                for src_fid in (src.depend_fields or []):
                    if src_fid in source_to_new_field_id:
                        new_depend_fields.append(source_to_new_field_id[src_fid])
                    else:
                        missing_deps.append(f"{src.rule_name}::{src_fid}")

                new_expression = _remap_field_placeholders(src.expression, source_to_new_field_id)
                new_web_search = src.web_search
                if new_web_search and new_web_search.get("query"):
                    new_web_search = dict(new_web_search)
                    new_web_search["query"] = _remap_field_placeholders(
                        new_web_search["query"], source_to_new_field_id
                    )

                new_rule = AnalysisRule(
                    rule_id=_copy_id(src.rule_id, existing_rule_ids),
                    type_id=type_id,
                    rule_name=src.rule_name,
                    rule_type=src.rule_type,
                    expression=new_expression,
                    system_prompt=src.system_prompt,
                    web_search=new_web_search,
                    extra_params=getattr(src, "extra_params", None),
                    is_formatted=getattr(src, "is_formatted", 0) or 0,
                    output_schema=getattr(src, "output_schema", None),
                    depend_fields=new_depend_fields if new_depend_fields else None,
                    enabled=src.enabled,
                    priority=src.priority,
                )
                db.add(new_rule)
                target_rule_ids.add(new_rule.rule_id)
                resp.copied_rules += 1

            # 入参批量 IN 预读 + 原子 upsert
            src_params = (await db.execute(
                select(TypeParam).where(TypeParam.type_id == req.source_type_id)
            )).scalars().all()
            resp.copied_params = await _bulk_upsert_type_params(db, type_id, src_params)

            resp.missing_dependencies = missing_deps

            if target.is_default != 1:
                target.parent_type_id = req.source_type_id
                if target.project_id is None and source.project_id is not None:
                    target.project_id = source.project_id

            await db.commit()
            break
        except (IntegrityError, OperationalError) as exc:
            await db.rollback()
            if not _is_retryable_db_conflict(exc):
                raise
            if attempt >= max_retries - 1:
                raise HTTPException(
                    status_code=409, detail="并发复制配置冲突，请重试"
                ) from exc
            logger.warning(
                "copy_from 并发冲突，准备重试: source={}, target={}, attempt={}/{}, errno={}",
                req.source_type_id, type_id, attempt + 1, max_retries, _mysql_errno(exc),
            )
            await asyncio.sleep(0.02 * (attempt + 1))

    return ResponseWrapper(message="配置复制完成", data=resp.model_dump())


# ─────────────────────────────────────────────────────────────
# 导出/导入：JSON 载荷可跨环境迁移配置
# ─────────────────────────────────────────────────────────────


@router.get("/{type_id}/export", response_model=ResponseWrapper)
async def export_configs(type_id: str, db: AsyncSession = Depends(get_db)):
    """导出指定类型的所有字段+规则为 JSON 载荷。

    返回的 JSON 可直接保存为文件，并通过 POST /doctype/import 导入到其他环境。
    规则的 depend_fields 在导出时按 field_name 序列化，导入时按 field_name 在目标
    类型中重映射，避免依赖原始 field_id。
    """
    target = (await db.execute(select(DocType).where(DocType.type_id == type_id))).scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="类型不存在")

    fields = (
        await db.execute(
            select(ExtractionField)
            .where(ExtractionField.type_id == type_id)
            .order_by(ExtractionField.priority)
        )
    ).scalars().all()
    rules = (
        await db.execute(
            select(AnalysisRule)
            .where(AnalysisRule.type_id == type_id)
            .order_by(AnalysisRule.priority)
        )
    ).scalars().all()

    field_id_to_name = {f.field_id: f.field_name for f in fields}

    payload = ExportPayload(
        type_id=target.type_id,
        type_name=target.type_name,
        description=target.description,
        max_parse_pages=target.max_parse_pages,
        default_parser=target.default_parser,
        enable_embedding=target.enable_embedding if target.enable_embedding is not None else 1,
        version=1,
        params=[
            TypeParamItem(
                param_key=p.param_key,
                param_name=p.param_name,
                description=p.description,
                default_value=p.default_value,
                required=p.required or 0,
                priority=p.priority or 0,
            )
            for p in (await db.execute(
                select(TypeParam)
                .where(TypeParam.type_id == type_id)
                .order_by(TypeParam.priority, TypeParam.param_key)
            )).scalars().all()
        ],
        fields=[
            ExportFieldItem(
                field_id=f.field_id,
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
                extra_params=getattr(f, "extra_params", None),
                is_advanced=f.is_advanced if f.is_advanced is not None else 0,
                depend_fields=f.depend_fields,
            )
            for f in fields
        ],
        rules=[
            ExportRuleItem(
                rule_id=r.rule_id,
                rule_name=r.rule_name,
                rule_type=r.rule_type,
                expression=r.expression,
                system_prompt=r.system_prompt,
                web_search=r.web_search,
                extra_params=getattr(r, "extra_params", None),
                is_formatted=r.is_formatted if r.is_formatted is not None else 0,
                output_schema=r.output_schema,
                depend_field_names=[
                    field_id_to_name[fid]
                    for fid in (r.depend_fields or [])
                    if fid in field_id_to_name
                ],
                enabled=r.enabled,
                priority=r.priority,
            )
            for r in rules
        ],
    )
    return ResponseWrapper(data=payload.model_dump())


@router.get("/{type_id}/config_version", response_model=ResponseWrapper)
async def get_config_version(type_id: str, db: AsyncSession = Depends(get_db)):
    """配置版本探针：供前端轮询判断本类型的提取字段 / 分析规则是否被他人改动。

    只查 COUNT + MAX(updated_at) 两个聚合值，比拉全量配置轻两个数量级，适合被轮询。

    count 与 latest 缺一不可：
    - 只看 latest 探测不到删除——删掉最新那条，MAX 反而变小或不变
    - 只看 count 探测不到原地修改
    两者组合覆盖增 / 删 / 改，连「同时删一条加一条」（count 不变但 latest 变）也能抓到。
    """
    field_row = (
        await db.execute(
            select(
                func.count(ExtractionField.field_id),
                func.max(ExtractionField.updated_at),
            ).where(ExtractionField.type_id == type_id)
        )
    ).one()
    rule_row = (
        await db.execute(
            select(
                func.count(AnalysisRule.rule_id),
                func.max(AnalysisRule.updated_at),
            ).where(AnalysisRule.type_id == type_id)
        )
    ).one()

    def _pack(count, latest) -> dict:
        return {"count": count or 0, "latest": latest.isoformat() if latest else None}

    return ResponseWrapper(
        data={
            "type_id": type_id,
            "fields": _pack(field_row[0], field_row[1]),
            "rules": _pack(rule_row[0], rule_row[1]),
        }
    )


@router.post("/import", response_model=ResponseWrapper)
async def import_configs(req: ImportConfigsRequest, db: AsyncSession = Depends(get_db)):
    """从 JSON 载荷导入字段+规则到目标类型。

    - 目标类型不存在且 create_type_if_missing=true 时自动创建
    - 字段以新生成的 field_id 写入（不复用源 field_id），避免跨类型冲突
    - 规则的 depend_field_names 按字段名重映射到目标类型的字段；
      若目标缺失某依赖，记入 missing_dependencies 返回（依赖该字段的位置由规则引用）
    """
    payload = req.payload
    target_type_id = (req.target_type_id or payload.type_id or "").strip()
    if not target_type_id:
        raise HTTPException(status_code=400, detail="target_type_id 不能为空")

    # 纯静态占位符校验提前到重试循环外
    for src in payload.fields:
        if src.source_type == "table":
            prompt = (src.table_extract_prompt or "").strip()
            if getattr(src, "use_llm", 1) != 0 and (
                not prompt or not re.search(r"<search_result>.+?</search_result>", prompt)
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"字段 {src.field_name} 的 table_extract_prompt 必须包含 <search_result>标签</search_result> 占位符",
                )
        elif src.source_type == "text":
            prompt = (src.text_extract_prompt or "").strip()
            if getattr(src, "use_llm", 1) != 0 and (
                not prompt or not re.search(r"<search_result>.+?</search_result>", prompt)
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"字段 {src.field_name} 的 text_extract_prompt 必须包含 <search_result>标签</search_result> 占位符",
                )

    on_conflict = req.on_conflict or "rename"
    max_retries = 3
    resp: ImportConfigsResponse | None = None

    for attempt in range(max_retries):
        resp = ImportConfigsResponse(target_type_id=target_type_id)
        try:
            # 1. 处理目标类型（并发建类型撞主键时回滚并重读复用）
            target = (
                await db.execute(select(DocType).where(DocType.type_id == target_type_id))
            ).scalar_one_or_none()
            if not target:
                if not req.create_type_if_missing:
                    raise HTTPException(status_code=404, detail=f"目标类型 {target_type_id} 不存在")
                new_t = DocType(
                    type_id=target_type_id,
                    type_name=payload.type_name or target_type_id,
                    description=payload.description,
                    max_parse_pages=payload.max_parse_pages,
                    default_parser=payload.default_parser,
                    enable_embedding=payload.enable_embedding,
                    is_default=0,
                    enabled=1,
                )
                db.add(new_t)
                try:
                    await db.flush()
                    resp.created_type = True
                except IntegrityError:
                    await db.rollback()
                    target = (
                        await db.execute(select(DocType).where(DocType.type_id == target_type_id))
                    ).scalar_one_or_none()
                    if not target:
                        raise
                    resp.created_type = False

            # 2. 字段构造、ID 分配、同名回退查询与进阶依赖/占位符重映射全程抑制 autoflush
            #    防止 before_flush 钩子把未重映射的旧依赖提前固化进 V1 快照
            name_to_target_field_id: dict = {}
            source_to_new_field_id: dict = {}
            advanced_missing_deps: List[str] = []
            with db.no_autoflush:
                target_field_names = set(
                    row[0]
                    for row in (
                        await db.execute(
                            select(ExtractionField.field_name).where(ExtractionField.type_id == target_type_id)
                        )
                    ).fetchall()
                )
                existing_field_ids = set(
                    row[0]
                    for row in (await db.execute(select(ExtractionField.field_id))).fetchall()
                )

                name_to_new_field_id: dict = {}
                advanced_to_remap: list = []

                for src in payload.fields:
                    new_name = src.field_name
                    if new_name in target_field_names:
                        if on_conflict == "skip":
                            resp.skipped_fields += 1
                            continue
                        new_name = f"{new_name} (副本)"
                        suffix = 2
                        while new_name in target_field_names:
                            new_name = f"{src.field_name} (副本{suffix})"
                            suffix += 1

                    # 默认保留源 field_id（截断至 100 字符），冲突时按 _build_copy_id 截断并加后缀
                    new_field_id = src.field_id[:100]
                    if new_field_id in existing_field_ids:
                        new_field_id = _build_copy_id(src.field_id, "_copy", max_len=100)
                        suffix = 2
                        while new_field_id in existing_field_ids:
                            new_field_id = _build_copy_id(src.field_id, f"_copy_{suffix}", max_len=100)
                            suffix += 1
                    existing_field_ids.add(new_field_id)

                    new_field = ExtractionField(
                        field_id=new_field_id,
                        type_id=target_type_id,
                        field_name=new_name,
                        source_type=src.source_type,
                        enabled=src.enabled,
                        priority=src.priority,
                        use_llm=getattr(src, "use_llm", 1) if getattr(src, "use_llm", 1) is not None else 1,
                        empty_retry_enabled=bool(getattr(src, "empty_retry_enabled", False)),
                        empty_retry_count=getattr(src, "empty_retry_count", None) or 2,
                        table_name_pattern=src.table_name_pattern,
                        table_match_type=src.table_match_type,
                        table_match_keywords=src.table_match_keywords,
                        table_match_max_results=src.table_match_max_results,
                        table_system_prompt=src.table_system_prompt,
                        table_match_prompt=src.table_match_prompt,
                        table_extract_prompt=src.table_extract_prompt,
                        search_type=src.search_type,
                        search_config=src.search_config,
                        text_system_prompt=src.text_system_prompt,
                        text_extract_prompt=src.text_extract_prompt,
                        vl_method=src.vl_method,
                        vl_config=src.vl_config,
                        vl_system_prompt=src.vl_system_prompt,
                        vl_extract_prompt=src.vl_extract_prompt,
                        is_advanced=getattr(src, "is_advanced", 0) or 0,
                        depend_fields=getattr(src, "depend_fields", None),
                        extra_params=src.extra_params,
                    )
                    db.add(new_field)
                    target_field_names.add(new_name)
                    name_to_new_field_id[src.field_name] = new_field_id
                    source_to_new_field_id[src.field_id] = new_field_id
                    if getattr(src, "is_advanced", 0):
                        advanced_to_remap.append((new_field, src))
                    resp.copied_fields += 1

                # 把目标类型已存在的同名字段也纳入映射（用于规则依赖回退）
                target_existing = (
                    await db.execute(
                        select(ExtractionField.field_id, ExtractionField.field_name)
                        .where(ExtractionField.type_id == target_type_id)
                    )
                ).fetchall()
                name_to_target_field_id = {r[1]: r[0] for r in target_existing}
                name_to_target_field_id.update(name_to_new_field_id)
                for src in payload.fields:
                    if src.field_id not in source_to_new_field_id and src.field_name in name_to_target_field_id:
                        source_to_new_field_id[src.field_id] = name_to_target_field_id[src.field_name]

                for new_obj, src in advanced_to_remap:
                    attrs, missing = _remap_advanced_field_config(src, source_to_new_field_id)
                    for k, v in attrs.items():
                        setattr(new_obj, k, v)
                    advanced_missing_deps.extend(f"{src.field_name}::{fid}" for fid in missing)

            # 所有字段映射完成后再统一 flush，触发干净的 V1 快照
            await db.flush()

            # 3. 复制规则
            target_rule_names = set(
                row[0]
                for row in (
                    await db.execute(
                        select(AnalysisRule.rule_name).where(AnalysisRule.type_id == target_type_id)
                    )
                ).fetchall()
            )

            missing_deps: List[str] = list(advanced_missing_deps)
            existing_rule_ids = set(
                row[0]
                for row in (await db.execute(select(AnalysisRule.rule_id))).fetchall()
            )

            for src in payload.rules:
                new_name = src.rule_name
                if new_name in target_rule_names:
                    if on_conflict == "skip":
                        resp.skipped_rules += 1
                        continue
                    new_name = f"{new_name} (副本)"
                    suffix = 2
                    while new_name in target_rule_names:
                        new_name = f"{src.rule_name} (副本{suffix})"
                        suffix += 1

                new_depend_fields: List[str] = []
                for fname in (src.depend_field_names or []):
                    if fname in name_to_target_field_id:
                        new_depend_fields.append(name_to_target_field_id[fname])
                    else:
                        missing_deps.append(f"{src.rule_name}::{fname}")

                new_expression = _remap_field_placeholders(src.expression, source_to_new_field_id)
                new_web_search = src.web_search
                if new_web_search and new_web_search.get("query"):
                    new_web_search = dict(new_web_search)
                    new_web_search["query"] = _remap_field_placeholders(
                        new_web_search["query"], source_to_new_field_id
                    )

                new_rule_id = src.rule_id[:100]
                if new_rule_id in existing_rule_ids:
                    new_rule_id = _build_copy_id(src.rule_id, "_copy", max_len=100)
                    suffix = 2
                    while new_rule_id in existing_rule_ids:
                        new_rule_id = _build_copy_id(src.rule_id, f"_copy_{suffix}", max_len=100)
                        suffix += 1
                existing_rule_ids.add(new_rule_id)

                new_rule = AnalysisRule(
                    rule_id=new_rule_id,
                    type_id=target_type_id,
                    rule_name=new_name,
                    rule_type=src.rule_type,
                    expression=new_expression,
                    system_prompt=src.system_prompt,
                    web_search=new_web_search,
                    extra_params=src.extra_params,
                    is_formatted=getattr(src, "is_formatted", 0) or 0,
                    output_schema=getattr(src, "output_schema", None),
                    depend_fields=new_depend_fields if new_depend_fields else None,
                    enabled=src.enabled,
                    priority=src.priority,
                )
                db.add(new_rule)
                target_rule_names.add(new_name)
                resp.copied_rules += 1

            # 入参批量 IN 预读 + 原子 upsert
            await _bulk_upsert_type_params(db, target_type_id, payload.params)

            resp.missing_dependencies = missing_deps
            await db.commit()
            break
        except (IntegrityError, OperationalError) as exc:
            await db.rollback()
            if not _is_retryable_db_conflict(exc):
                raise
            if attempt >= max_retries - 1:
                raise HTTPException(
                    status_code=409, detail="并发导入配置冲突，请重试"
                ) from exc
            logger.warning(
                "import 并发冲突，准备重试: target={}, attempt={}/{}, errno={}",
                target_type_id, attempt + 1, max_retries, _mysql_errno(exc),
            )
            await asyncio.sleep(0.02 * (attempt + 1))

    return ResponseWrapper(message="配置导入完成", data=resp.model_dump())


# ─────────────────────────────────────────────────────────────
# 项目：对「模板 + 其血缘下游」分类（一个 type 只属一个项目）
# ─────────────────────────────────────────────────────────────


async def _lineage_closure(root_ids: List[str], db: AsyncSession) -> set[str]:
    """root_ids + 其所有血缘后代（沿 parent_type_id 的传递闭包）。

    归类某模板时用它把整条血缘一并带入项目。`new - result` 去重同时兜底防环，
    闭包规模受类型总数上界约束。
    """
    result: set[str] = set(root_ids)
    frontier: set[str] = set(root_ids)
    while frontier:
        rows = (
            await db.execute(
                select(DocType.type_id).where(DocType.parent_type_id.in_(frontier))
            )
        ).scalars().all()
        new = set(rows) - result
        if not new:
            break
        result |= new
        frontier = new
    return result


@router.get("/projects", response_model=ResponseWrapper)
async def list_projects(db: AsyncSession = Depends(get_db)):
    """列出所有项目，附带每个项目下的 type 数。"""
    projects = (
        await db.execute(select(Project).order_by(Project.created_at))
    ).scalars().all()

    rows = (
        await db.execute(
            select(DocType.project_id, func.count(DocType.type_id))
            .where(DocType.project_id.isnot(None))
            .group_by(DocType.project_id)
        )
    ).fetchall()
    count_map = {r[0]: r[1] for r in rows}

    items = [
        ProjectResponse(
            project_id=p.project_id,
            project_name=p.project_name,
            description=p.description,
            type_count=count_map.get(p.project_id, 0),
            created_at=p.created_at,
            updated_at=p.updated_at,
        ).model_dump()
        for p in projects
    ]
    return ResponseWrapper(data=items)


@router.post("/projects", response_model=ResponseWrapper)
async def upsert_project(payload: ProjectCreate, db: AsyncSession = Depends(get_db)):
    """创建/改名项目（按 project_id upsert）。"""
    existing = (
        await db.execute(select(Project).where(Project.project_id == payload.project_id))
    ).scalar_one_or_none()
    if existing:
        existing.project_name = payload.project_name
        existing.description = payload.description
        await db.commit()
        return ResponseWrapper(message="项目已更新", data={"project_id": payload.project_id})

    db.add(
        Project(
            project_id=payload.project_id,
            project_name=payload.project_name,
            description=payload.description,
        )
    )
    await db.commit()
    return ResponseWrapper(message="项目已创建", data={"project_id": payload.project_id})


@router.delete("/projects/{project_id}", response_model=ResponseWrapper)
async def delete_project(project_id: str, db: AsyncSession = Depends(get_db)):
    """删除项目：成员 type 的 project_id 置空，再删项目本身（不删 type）。"""
    existing = (
        await db.execute(select(Project).where(Project.project_id == project_id))
    ).scalar_one_or_none()
    if not existing:
        raise HTTPException(status_code=404, detail="项目不存在")

    await db.execute(
        update(DocType).where(DocType.project_id == project_id).values(project_id=None)
    )
    await db.delete(existing)
    await db.commit()
    return ResponseWrapper(message="项目已删除", data={"project_id": project_id})


@router.post("/batch_assign_project", response_model=ResponseWrapper)
async def batch_assign_project(
    req: BatchAssignProjectRequest, db: AsyncSession = Depends(get_db)
):
    """批量把 type 归入项目（project_id=None 表示移出/未分组）。

    归类级联血缘：入参每个 type 的所有血缘后代一并写入同一项目；default 类型跳过、恒未分组。
    返回 affected = 实际写入条数（含级联带入的后代）。
    """
    if req.project_id is not None:
        exists = (
            await db.execute(select(Project).where(Project.project_id == req.project_id))
        ).scalar_one_or_none()
        if not exists:
            raise HTTPException(status_code=404, detail="项目不存在")

    if not req.type_ids:
        return ResponseWrapper(
            message="批量归类完成",
            data={"requested": 0, "affected": 0, "project_id": req.project_id},
        )

    # 级联：入参 type 的血缘后代一并归入
    targets = await _lineage_closure(req.type_ids, db)
    # 排除默认类型（保持全局未分组）
    default_ids = set(
        (
            await db.execute(
                select(DocType.type_id).where(
                    DocType.type_id.in_(targets), DocType.is_default == 1
                )
            )
        ).scalars().all()
    )
    targets -= default_ids

    if targets:
        await db.execute(
            update(DocType).where(DocType.type_id.in_(targets)).values(project_id=req.project_id)
        )
    await db.commit()
    return ResponseWrapper(
        message="批量归类完成",
        data={
            "requested": len(req.type_ids),
            "affected": len(targets),
            "project_id": req.project_id,
        },
    )


@router.post("/{type_id}/promote", response_model=ResponseWrapper)
async def promote_type(type_id: str, db: AsyncSession = Depends(get_db)):
    """把副本/普通类型标记为模板（保留 parent_type_id 作血缘）。"""
    t = (
        await db.execute(select(DocType).where(DocType.type_id == type_id))
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="类型不存在")
    if t.is_default == 1:
        raise HTTPException(status_code=400, detail="默认类型无需标记")
    t.is_template = 1
    await db.commit()
    return ResponseWrapper(message="已标记为模板", data={"type_id": type_id})


@router.post("/{type_id}/demote", response_model=ResponseWrapper)
async def demote_type(type_id: str, db: AsyncSession = Depends(get_db)):
    """取消模板标记。"""
    t = (
        await db.execute(select(DocType).where(DocType.type_id == type_id))
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="类型不存在")
    if t.is_default == 1:
        raise HTTPException(status_code=400, detail="默认类型不可操作")
    t.is_template = 0
    await db.commit()
    return ResponseWrapper(message="已取消模板标记", data={"type_id": type_id})
