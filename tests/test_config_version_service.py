"""配置版本的数据库与选版行为测试。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, insert, select
from sqlalchemy.dialects.mysql import TINYINT
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from fastapi import HTTPException

from blue_print.analysis_router import get_rule_version, list_rule_versions, upsert_rule
from blue_print.extraction_router import (
    delete_field,
    get_field_version,
    list_field_versions,
    upsert_field,
)
from model.schemas import AnalysisRuleCreate, ExtractionFieldCreate
from model.tables import (
    AnalysisRule,
    AnalysisRuleVersion,
    ExtractionField,
    ExtractionFieldVersion,
)
from service.config_version_service import (
    ConfigVersionError,
    resolve_field_configs,
    resolve_file_config_snapshot,
    resolve_rule_configs,
)


@compiles(TINYINT, "sqlite")
def _compile_tinyint_for_sqlite(_type, _compiler, **_kwargs):
    return "INTEGER"


class AsyncSessionAdapter:
    """将同步 SQLite Session 包成路由/服务使用的最小异步接口。"""

    def __init__(self, session: Session):
        self.session = session

    async def execute(self, statement):
        return self.session.execute(statement)

    def add(self, value):
        self.session.add(value)

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()

    async def delete(self, value):
        self.session.delete(value)


@pytest.fixture
def config_db():
    engine = create_engine("sqlite://")
    for model in (ExtractionField, AnalysisRule, ExtractionFieldVersion, AnalysisRuleVersion):
        model.__table__.create(engine)
    session = Session(engine, expire_on_commit=False)
    try:
        yield AsyncSessionAdapter(session)
    finally:
        session.close()
        engine.dispose()


def _field_payload(name: str, version: int | None = None) -> ExtractionFieldCreate:
    return ExtractionFieldCreate(
        field_id="versioned_metric",
        type_id="version_test",
        version=version,
        field_name=name,
        source_type="text",
        use_llm=0,
        search_type="context",
        search_config={"keywords": ["amount"]},
    )


def _rule_payload(name: str, version: int | None = None) -> AnalysisRuleCreate:
    return AnalysisRuleCreate(
        rule_id="versioned_rule",
        type_id="version_test",
        version=version,
        rule_name=name,
        rule_type="calc",
        expression="<field_result>amount</field_result>",
        depend_fields=["amount"],
    )


@pytest.mark.anyio
async def test_field_create_append_and_overwrite_historical_version(config_db):
    created = await upsert_field(_field_payload("指标 V1"), config_db)
    assert created.data["version"] == 1
    assert "新增版本 V1" in created.message

    appended = await upsert_field(_field_payload("指标 V2"), config_db)
    assert appended.data["version"] == 2
    assert appended.data["latest_version"] == 2
    assert "新增版本 V2" in appended.message

    overwritten = await upsert_field(_field_payload("修订后的 V1", version=1), config_db)
    assert overwritten.data["version"] == 1
    assert overwritten.data["latest_version"] == 2
    assert "修改版本 V1" in overwritten.message

    latest = await resolve_field_configs(config_db, "version_test")
    historical = await resolve_field_configs(
        config_db, "version_test", {"versioned_metric": 1}
    )
    assert latest[0]["field_name"] == "指标 V2"
    assert latest[0]["version"] == 2
    assert historical[0]["field_name"] == "修订后的 V1"
    assert historical[0]["version"] == 1

    with pytest.raises(ConfigVersionError, match="V3 不存在"):
        await resolve_field_configs(config_db, "version_test", {"versioned_metric": 3})


@pytest.mark.anyio
async def test_rule_versions_and_file_snapshot_keep_independent_selections(config_db):
    await upsert_field(_field_payload("指标 V1"), config_db)
    await upsert_rule(_rule_payload("规则 V1"), config_db)
    await upsert_rule(_rule_payload("规则 V2"), config_db)
    overwritten = await upsert_rule(_rule_payload("修订后的规则 V1", version=1), config_db)
    assert overwritten.data["version"] == 1
    assert overwritten.data["latest_version"] == 2
    assert "修改版本 V1" in overwritten.message

    rules = await resolve_rule_configs(
        config_db, "version_test", {"versioned_rule": 1}
    )
    snapshot = await resolve_file_config_snapshot(
        config_db,
        "version_test",
        {"versioned_metric": 1},
        {"versioned_rule": 1},
    )
    assert rules[0]["version"] == 1
    assert rules[0]["rule_name"] == "修订后的规则 V1"
    assert snapshot["fields"][0]["version"] == 1
    assert snapshot["rules"][0]["version"] == 1


@pytest.mark.anyio
async def test_field_and_rule_history_endpoints_return_saved_versions(config_db):
    await upsert_field(_field_payload("指标 V1"), config_db)
    await upsert_field(_field_payload("指标 V2"), config_db)
    await upsert_rule(_rule_payload("规则 V1"), config_db)
    await upsert_rule(_rule_payload("规则 V2"), config_db)

    field_list = await list_field_versions("versioned_metric", config_db)
    field_v1 = await get_field_version("versioned_metric", 1, config_db)
    rule_list = await list_rule_versions("versioned_rule", config_db)
    rule_v2 = await get_rule_version("versioned_rule", 2, config_db)

    assert [item["version"] for item in field_list.data["versions"]] == [2, 1]
    assert field_v1.data["config"]["field_name"] == "指标 V1"
    assert [item["version"] for item in rule_list.data["versions"]] == [2, 1]
    assert rule_v2.data["config"]["rule_name"] == "规则 V2"


@pytest.mark.anyio
async def test_advanced_field_version_dependencies_use_selected_field_versions(config_db):
    db = config_db.session
    db.add_all([
        ExtractionField(
            field_id="base_metric", type_id="advanced_test", latest_version=2,
            field_name="基础指标", source_type="text", enabled=1, priority=0,
            is_advanced=0,
        ),
        ExtractionField(
            field_id="advanced_metric", type_id="advanced_test", latest_version=1,
            field_name="进阶指标", source_type="text", enabled=1, priority=1,
            is_advanced=1, depend_fields=["base_metric"],
        ),
        ExtractionFieldVersion(
            field_id="base_metric", version=1, type_id="advanced_test",
            config={"field_id": "base_metric", "type_id": "advanced_test", "version": 1,
                     "field_name": "基础 V1", "enabled": 1, "is_advanced": 0,
                     "depend_fields": []},
        ),
        ExtractionFieldVersion(
            field_id="base_metric", version=2, type_id="advanced_test",
            config={"field_id": "base_metric", "type_id": "advanced_test", "version": 2,
                     "field_name": "基础 V2", "enabled": 1, "is_advanced": 1,
                     "depend_fields": []},
        ),
        ExtractionFieldVersion(
            field_id="advanced_metric", version=1, type_id="advanced_test",
            config={"field_id": "advanced_metric", "type_id": "advanced_test", "version": 1,
                     "field_name": "进阶 V1", "enabled": 1, "is_advanced": 1,
                     "depend_fields": ["base_metric"]},
        ),
    ])
    await config_db.commit()

    configs = await resolve_field_configs(
        config_db,
        "advanced_test",
        {"advanced_metric": 1, "base_metric": 1},
    )
    selected = {item["field_id"]: item for item in configs}
    assert selected["advanced_metric"]["version"] == 1
    assert selected["base_metric"]["version"] == 1

    with pytest.raises(ConfigVersionError, match="不能引用进阶指标"):
        await resolve_field_configs(
            config_db,
            "advanced_test",
            {"advanced_metric": 1, "base_metric": 2},
        )


@pytest.mark.anyio
async def test_new_config_rows_get_an_initial_v1_snapshot(config_db):
    config_db.add(ExtractionField(
        field_id="copied_metric", type_id="copy_test", field_name="复制指标",
        source_type="text", enabled=1, priority=0,
    ))
    await config_db.commit()

    version = config_db.session.execute(
        select(ExtractionFieldVersion).where(
            ExtractionFieldVersion.field_id == "copied_metric"
        )
    ).scalar_one()
    assert version.version == 1
    assert version.config["field_name"] == "复制指标"
    assert version.config["enabled"] == 1
    assert version.config["priority"] == 0
    assert version.config["use_llm"] == 1
    assert version.config["type_id"] == "copy_test"


@pytest.mark.anyio
async def test_delete_field_checks_historical_advanced_dependencies(config_db):
    config_db.add(ExtractionField(
        field_id="history_base", type_id="history_test", field_name="基础指标",
        source_type="text", enabled=1, priority=0, is_advanced=0,
    ))
    config_db.add(ExtractionField(
        field_id="history_advanced", type_id="history_test", latest_version=2,
        field_name="当前已解除依赖的进阶指标", source_type="text", enabled=1,
        priority=1, is_advanced=0, depend_fields=[],
    ))
    config_db.add(ExtractionFieldVersion(
        field_id="history_advanced", version=1, type_id="history_test",
        config={
            "field_id": "history_advanced",
            "is_advanced": 1,
            "depend_fields": ["history_base"],
        },
    ))
    await config_db.commit()

    with pytest.raises(HTTPException) as exc_info:
        await delete_field("history_base", False, config_db)

    assert exc_info.value.status_code == 409
    assert "history_advanced" in exc_info.value.detail


@pytest.mark.anyio
async def test_backfill_materializes_legacy_configs_idempotently(config_db):
    from service.config_version_service import backfill_config_versions

    await config_db.execute(insert(ExtractionField).values(
        field_id="legacy_metric", type_id="legacy_test", field_name="旧指标",
        source_type="text", latest_version=1,
    ))
    await config_db.execute(insert(AnalysisRule).values(
        rule_id="legacy_rule", type_id="legacy_test", rule_name="旧规则",
        rule_type="calc", expression="<field_result>legacy_metric</field_result>",
        latest_version=1,
    ))

    await backfill_config_versions(config_db)
    await backfill_config_versions(config_db)

    field_versions = config_db.session.execute(
        select(ExtractionFieldVersion).where(
            ExtractionFieldVersion.field_id == "legacy_metric"
        )
    ).scalars().all()
    rule_versions = config_db.session.execute(
        select(AnalysisRuleVersion).where(AnalysisRuleVersion.rule_id == "legacy_rule")
    ).scalars().all()
    assert len(field_versions) == 1
    assert field_versions[0].version == 1
    assert field_versions[0].config["field_name"] == "旧指标"
    assert len(rule_versions) == 1
    assert rule_versions[0].version == 1
    assert rule_versions[0].config["rule_name"] == "旧规则"
