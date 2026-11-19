"""抽取指标与分析规则的配置版本读取、校验和文件快照。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from pydantic_core import to_jsonable_python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from model.schemas import AnalysisRuleCreate, ExtractionFieldCreate
from model.tables import (
    AnalysisRule,
    AnalysisRuleVersion,
    ExtractionField,
    ExtractionFieldVersion,
)


class ConfigVersionError(ValueError):
    """配置版本不存在、格式错误或不属于当前文档类型。"""


def normalize_version_map(value: Any, label: str) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigVersionError(f"{label} 必须是 ID 到正整数版本号的对象")
    normalized: dict[str, int] = {}
    for identity, version in value.items():
        if not isinstance(identity, str) or not identity.strip():
            raise ConfigVersionError(f"{label} 中的配置 ID 必须是非空字符串")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ConfigVersionError(f"{label}.{identity} 必须是大于等于 1 的整数")
        normalized[identity] = version
    return normalized


def parse_version_map_json(raw: str | None, label: str) -> dict[str, int]:
    if raw is None or not raw.strip():
        return {}
    import json

    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigVersionError(f"{label} 不是有效 JSON：{exc.msg}") from exc
    return normalize_version_map(value, label)


def config_from_row(row: Any, schema: type, version: int) -> dict[str, Any]:
    """快照 ORM 当前值，不用新版请求校验器拒绝历史存量配置。"""
    values = {}
    for name, field in schema.model_fields.items():
        if name == "version":
            continue
        if hasattr(row, name):
            values[name] = getattr(row, name)
        elif field.default_factory is not None:
            values[name] = field.default_factory()
        elif not field.is_required():
            values[name] = deepcopy(field.default)
        else:
            values[name] = None
    values["version"] = version
    return to_jsonable_python(values)


def config_from_request(request_model: Any, *, depend_fields: list[str] | None = None) -> dict[str, Any]:
    config = request_model.model_dump(mode="json", exclude={"version"})
    if isinstance(request_model, ExtractionFieldCreate) and request_model.is_advanced:
        config["depend_fields"] = list(depend_fields or [])
    return config


def apply_config_to_row(row: Any, config: Mapping[str, Any], schema: type) -> None:
    for name in schema.model_fields:
        if name != "version" and name in config and hasattr(row, name):
            setattr(row, name, config[name])


async def _resolve_configs(
    session: AsyncSession,
    *,
    type_ids: set[str],
    requested_versions: Any,
    label: str,
    parent_model: type,
    version_model: type,
    schema: type,
    identity_attr: str,
) -> dict[str, list[dict[str, Any]]]:
    versions = normalize_version_map(requested_versions, label)
    parents = (await session.execute(
        select(parent_model)
        .where(parent_model.type_id.in_(sorted(type_ids)))
        .order_by(parent_model.priority, getattr(parent_model, identity_attr))
    )).scalars().all() if type_ids else []
    parent_by_id = {getattr(row, identity_attr): row for row in parents}
    unknown_ids = set(versions) - set(parent_by_id)
    if unknown_ids:
        unknown = ", ".join(sorted(unknown_ids))
        raise ConfigVersionError(f"{label} 指定了当前类型不存在的配置：{unknown}")

    ids = sorted(versions)
    version_rows = (await session.execute(
        select(version_model).where(getattr(version_model, identity_attr).in_(ids))
    )).scalars().all() if ids else []
    version_by_key = {
        (getattr(row, identity_attr), row.version): row
        for row in version_rows
        if getattr(row, "version", None) is not None
    }

    grouped: dict[str, list[dict[str, Any]]] = {type_id: [] for type_id in type_ids}
    for row in parents:
        identity = getattr(row, identity_attr)
        latest = max(1, int(getattr(row, "latest_version", 1) or 1))
        selected = versions.get(identity, latest)
        version_row = version_by_key.get((identity, selected))
        if version_row is None:
            # 兼容绕过版本服务写入的旧集成/测试记录；正式部署会在启动迁移中补齐当前版本。
            if selected != latest:
                raise ConfigVersionError(
                    f"{label}.{identity} 的版本 V{selected} 不存在"
                )
            config = config_from_row(row, schema, selected)
        else:
            config = deepcopy(version_row.config)
            config["version"] = selected
            config[identity_attr] = identity
            config["type_id"] = row.type_id or "default"
        grouped.setdefault(row.type_id or "default", []).append(config)

    return grouped


async def resolve_field_configs(
    session: AsyncSession,
    type_id: str,
    versions: Any = None,
) -> list[dict[str, Any]]:
    grouped = await _resolve_configs(
        session,
        type_ids={type_id},
        requested_versions=versions,
        label="field_versions",
        parent_model=ExtractionField,
        version_model=ExtractionFieldVersion,
        schema=ExtractionFieldCreate,
        identity_attr="field_id",
    )
    configs = grouped.get(type_id, [])
    fields_by_id = {item["field_id"]: item for item in configs}
    for item in configs:
        if not item.get("enabled") or not item.get("is_advanced"):
            continue
        for dependency in item.get("depend_fields") or []:
            target = fields_by_id.get(dependency)
            if target is None:
                raise ConfigVersionError(
                    f"进阶指标 {item['field_id']} 的所选配置引用了不存在的指标 {dependency}"
                )
            if target.get("is_advanced"):
                raise ConfigVersionError(
                    f"进阶指标 {item['field_id']} 不能引用进阶指标 {dependency}"
                )
    return configs


async def resolve_rule_configs(
    session: AsyncSession,
    type_id: str,
    versions: Any = None,
) -> list[dict[str, Any]]:
    grouped = await _resolve_configs(
        session,
        type_ids={type_id},
        requested_versions=versions,
        label="rule_versions",
        parent_model=AnalysisRule,
        version_model=AnalysisRuleVersion,
        schema=AnalysisRuleCreate,
        identity_attr="rule_id",
    )
    return grouped.get(type_id, [])


async def resolve_rule_configs_by_types(
    session: AsyncSession,
    type_ids: set[str],
    versions: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    return await _resolve_configs(
        session,
        type_ids=type_ids,
        requested_versions=versions,
        label="rule_versions",
        parent_model=AnalysisRule,
        version_model=AnalysisRuleVersion,
        schema=AnalysisRuleCreate,
        identity_attr="rule_id",
    )


async def get_field_config(
    session: AsyncSession,
    field_id: str,
    version: int | None = None,
    *,
    type_id: str | None = None,
) -> dict[str, Any]:
    row = (await session.execute(
        select(ExtractionField).where(ExtractionField.field_id == field_id)
    )).scalar_one_or_none()
    if row is None or (type_id is not None and (row.type_id or "default") != type_id):
        raise ConfigVersionError(f"指标 {field_id} 不存在于当前类型")
    selected = max(1, int(row.latest_version or 1)) if version is None else version
    version_row = (await session.execute(
        select(ExtractionFieldVersion).where(
            ExtractionFieldVersion.field_id == field_id,
            ExtractionFieldVersion.version == selected,
        )
    )).scalar_one_or_none()
    if version_row is not None:
        config = deepcopy(version_row.config)
    elif selected == max(1, int(row.latest_version or 1)):
        config = config_from_row(row, ExtractionFieldCreate, selected)
    else:
        raise ConfigVersionError(f"指标 {field_id} 的版本 V{selected} 不存在")
    config["version"] = selected
    return config


async def get_rule_config(
    session: AsyncSession,
    rule_id: str,
    version: int | None = None,
    *,
    type_id: str | None = None,
) -> dict[str, Any]:
    row = (await session.execute(
        select(AnalysisRule).where(AnalysisRule.rule_id == rule_id)
    )).scalar_one_or_none()
    if row is None or (type_id is not None and (row.type_id or "default") != type_id):
        raise ConfigVersionError(f"规则 {rule_id} 不存在于当前类型")
    selected = max(1, int(row.latest_version or 1)) if version is None else version
    version_row = (await session.execute(
        select(AnalysisRuleVersion).where(
            AnalysisRuleVersion.rule_id == rule_id,
            AnalysisRuleVersion.version == selected,
        )
    )).scalar_one_or_none()
    if version_row is not None:
        config = deepcopy(version_row.config)
    elif selected == max(1, int(row.latest_version or 1)):
        config = config_from_row(row, AnalysisRuleCreate, selected)
    else:
        raise ConfigVersionError(f"规则 {rule_id} 的版本 V{selected} 不存在")
    config["version"] = selected
    return config


async def resolve_file_config_snapshot(
    session: AsyncSession,
    type_id: str,
    field_versions: Any = None,
    rule_versions: Any = None,
) -> dict[str, Any]:
    fields = await resolve_field_configs(session, type_id, field_versions)
    rules = await resolve_rule_configs(session, type_id, rule_versions)
    return {"fields": fields, "rules": rules}


async def backfill_config_versions(session: AsyncSession) -> None:
    """将没有版本快照的旧配置初始化为当前版本。"""
    fields = (await session.execute(select(ExtractionField))).scalars().all()
    field_versions = (await session.execute(
        select(ExtractionFieldVersion.field_id, ExtractionFieldVersion.version)
    )).all()
    field_keys = set(field_versions)
    for row in fields:
        version = max(1, int(row.latest_version or 1))
        if (row.field_id, version) not in field_keys:
            session.add(ExtractionFieldVersion(
                field_id=row.field_id,
                version=version,
                type_id=row.type_id or "default",
                config=config_from_row(row, ExtractionFieldCreate, version),
            ))

    rules = (await session.execute(select(AnalysisRule))).scalars().all()
    rule_versions = (await session.execute(
        select(AnalysisRuleVersion.rule_id, AnalysisRuleVersion.version)
    )).all()
    rule_keys = set(rule_versions)
    for row in rules:
        version = max(1, int(row.latest_version or 1))
        if (row.rule_id, version) not in rule_keys:
            session.add(AnalysisRuleVersion(
                rule_id=row.rule_id,
                version=version,
                type_id=row.type_id or "default",
                config=config_from_row(row, AnalysisRuleCreate, version),
            ))
    await session.commit()


def version_map_from_snapshot(snapshot: Mapping[str, Any] | None) -> dict[str, dict[str, int]]:
    snapshot = snapshot or {}
    return {
        "field_versions": {
            item["field_id"]: int(item.get("version") or 1)
            for item in snapshot.get("fields", [])
        },
        "rule_versions": {
            item["rule_id"]: int(item.get("version") or 1)
            for item in snapshot.get("rules", [])
        },
    }
