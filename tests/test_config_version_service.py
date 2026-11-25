"""配置版本的数据库与选版行为测试。"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, insert, select
from sqlalchemy.dialects.mysql import TINYINT
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from blue_print.analysis_router import router as analysis_router
from blue_print.analysis_router import (
    delete_rule_version,
    get_rule_version,
    list_rule_versions,
    list_rules,
    rename_rule_version,
    set_rule_default_version,
    upsert_rule,
)
from blue_print.extraction_router import (
    delete_field,
    delete_field_version,
    get_field_version,
    list_field_versions,
    list_fields,
    rename_field_version,
    set_field_default_version,
    upsert_field,
)
from blue_print.extraction_router import router as extraction_router
from model.database import get_db
from model.schemas import (
    AnalysisRuleCreate,
    ConfigDefaultVersionRequest,
    ConfigVersionNameRequest,
    ExtractionFieldCreate,
)
from model.tables import (
    AnalysisRule,
    AnalysisRuleVersion,
    ExtractionField,
    ExtractionFieldVersion,
)
from service.config_version_service import (
    ConfigVersionError,
    get_field_config,
    get_rule_config,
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


CONFIG_KINDS = [
    pytest.param(
        "versioned_metric", "field_name", _field_payload,
        upsert_field, set_field_default_version, resolve_field_configs,
        get_field_config, list_fields, list_field_versions, get_field_version,
        rename_field_version, delete_field_version, ExtractionField,
        id="field",
    ),
    pytest.param(
        "versioned_rule", "rule_name", _rule_payload,
        upsert_rule, set_rule_default_version, resolve_rule_configs,
        get_rule_config, list_rules, list_rule_versions, get_rule_version,
        rename_rule_version, delete_rule_version, AnalysisRule,
        id="rule",
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity,name_key,payload,upsert,set_default,resolve,get_config,list_configs,"
    "list_versions,get_version,rename_version,delete_version,parent_model",
    CONFIG_KINDS,
)
async def test_default_versions_follow_latest_until_pinned_and_explicit_maps_override(
    config_db, identity, name_key, payload, upsert, set_default, resolve,
    get_config, list_configs, list_versions, get_version, rename_version,
    delete_version, parent_model,
):
    await upsert(payload("配置 V1"), config_db)
    initial = await list_configs("version_test", config_db)
    assert initial.data[0]["default_version"] is None

    await upsert(payload("配置 V2"), config_db)
    dynamic = await resolve(config_db, "version_test")
    assert dynamic[0]["version"] == 2

    pinned = await set_default(identity, ConfigDefaultVersionRequest(version=1), config_db)
    assert pinned.data["default_version"] == 1
    await upsert(payload("配置 V3"), config_db)
    fixed = await resolve(config_db, "version_test")
    assert fixed[0]["version"] == 1
    assert fixed[0][name_key] == "配置 V1"
    assert (await get_config(config_db, identity))["version"] == 1
    assert (await get_config(config_db, identity, 3))["version"] == 3

    explicit = await resolve(config_db, "version_test", {identity: 2})
    assert explicit[0]["version"] == 2
    assert (await list_configs("version_test", config_db)).data[0]["default_version"] == 1

    await set_default(identity, ConfigDefaultVersionRequest(version=None), config_db)
    assert (await resolve(config_db, "version_test"))[0]["version"] == 3

    with pytest.raises(HTTPException) as exc_info:
        await set_default(identity, ConfigDefaultVersionRequest(version=99), config_db)
    assert exc_info.value.status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity,name_key,payload,upsert,set_default,resolve,get_config,list_configs,"
    "list_versions,get_version,rename_version,delete_version,parent_model",
    CONFIG_KINDS,
)
async def test_version_names_are_metadata_and_rename_updates_all_history_views(
    config_db, identity, name_key, payload, upsert, set_default, resolve,
    get_config, list_configs, list_versions, get_version, rename_version,
    delete_version, parent_model,
):
    first = payload("配置 V1")
    first = first.model_validate({**first.model_dump(), "version_name": "  初始发布  "})
    await upsert(first, config_db)
    assert (await get_version(identity, 1, config_db)).data["name"] == "初始发布"
    await upsert(payload("配置 V2"), config_db)
    await set_default(identity, ConfigDefaultVersionRequest(version=1), config_db)

    parent = config_db.session.get(parent_model, identity)
    parent.updated_at = datetime(2020, 1, 1)
    await config_db.commit()
    await rename_version(
        identity, 1, ConfigVersionNameRequest(name="  历史复核  "), config_db
    )
    assert parent.updated_at > datetime(2020, 1, 1)

    await upsert(payload("旧配置修订", version=1), config_db)
    history = await get_version(identity, 1, config_db)
    assert history.data["name"] == "历史复核"
    assert history.data["config"][name_key] == "旧配置修订"
    assert not {"name", "version_name", "default_version"} & history.data["config"].keys()
    rows = (await list_versions(identity, config_db)).data["versions"]
    assert [(row["version"], row["name"]) for row in rows] == [
        (2, None), (1, "历史复核")
    ]
    main = (await list_configs("version_test", config_db)).data[0]
    assert main["default_version"] == 1
    assert main["version_names"] == {"1": "历史复核", "2": None}

    with pytest.raises(HTTPException) as exc_info:
        await rename_version(identity, 99, ConfigVersionNameRequest(name="不存在"), config_db)
    assert exc_info.value.status_code == 404

    cleared = await rename_version(
        identity, 1, ConfigVersionNameRequest(name="   "), config_db
    )
    assert cleared.data["name"] == ""
    assert (await get_version(identity, 1, config_db)).data["name"] == ""

    latest = payload("配置 V2 覆盖", version=2)
    latest = latest.model_validate({**latest.model_dump(), "version_name": "  新标签  "})
    await upsert(latest, config_db)
    assert (await get_version(identity, 2, config_db)).data["name"] == "新标签"
    latest = latest.model_validate({**latest.model_dump(), "version_name": "  "})
    await upsert(latest, config_db)
    assert (await get_version(identity, 2, config_db)).data["name"] == ""


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity,name_key,payload,upsert,set_default,resolve,get_config,list_configs,"
    "list_versions,get_version,rename_version,delete_version,parent_model",
    CONFIG_KINDS,
)
async def test_delete_history_protects_latest_and_pinned_default_and_keeps_config(
    config_db, identity, name_key, payload, upsert, set_default, resolve,
    get_config, list_configs, list_versions, get_version, rename_version,
    delete_version, parent_model,
):
    for version in range(1, 4):
        await upsert(payload(f"配置 V{version}"), config_db)
    await set_default(identity, ConfigDefaultVersionRequest(version=1), config_db)

    for protected in (1, 3):
        with pytest.raises(HTTPException) as exc_info:
            await delete_version(identity, protected, config_db)
        assert exc_info.value.status_code == 409

    parent = config_db.session.get(parent_model, identity)
    parent.updated_at = datetime(2020, 1, 1)
    await config_db.commit()
    await delete_version(identity, 2, config_db)
    assert parent.updated_at > datetime(2020, 1, 1)
    assert [row["version"] for row in (await list_versions(identity, config_db)).data["versions"]] == [3, 1]
    assert parent.latest_version == 3
    assert (await resolve(config_db, "version_test"))[0]["version"] == 1

    with pytest.raises(HTTPException) as exc_info:
        await get_version(identity, 2, config_db)
    assert exc_info.value.status_code == 404
    with pytest.raises(HTTPException) as exc_info:
        await delete_version(identity, 2, config_db)
    assert exc_info.value.status_code == 404
    with pytest.raises(ConfigVersionError, match="V2 不存在"):
        await resolve(config_db, "version_test", {identity: 2})
    with pytest.raises(HTTPException) as exc_info:
        await set_default(identity, ConfigDefaultVersionRequest(version=2), config_db)
    assert exc_info.value.status_code == 404

    await set_default(identity, ConfigDefaultVersionRequest(version=None), config_db)
    await delete_version(identity, 1, config_db)
    assert [row["version"] for row in (await list_versions(identity, config_db)).data["versions"]] == [3]
    assert (await resolve(config_db, "version_test"))[0]["version"] == 3


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path,identity,payload",
    [
        ("/extraction/fields", "versioned_metric", _field_payload),
        ("/analysis/rules", "versioned_rule", _rule_payload),
    ],
)
async def test_version_management_http_contract_and_strict_default_version(
    config_db, path, identity, payload,
):
    app = FastAPI()
    app.include_router(extraction_router)
    app.include_router(analysis_router)

    async def override_db():
        yield config_db

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(path, json={
            **payload("初版配置").model_dump(mode="json"), "version_name": "  初版  ",
        })
        assert created.status_code == 200
        assert (await client.post(path, json=payload("新版配置").model_dump(mode="json"))).status_code == 200
        target = f"{path}/{identity}"

        invalid = await client.put(f"{target}/default-version", json={"version": True})
        assert invalid.status_code == 422
        pinned = await client.put(f"{target}/default-version", json={"version": 1})
        assert pinned.json()["data"]["default_version"] == 1
        main = (await client.get(path)).json()["data"][0]
        assert main["version_names"] == {"1": "初版", "2": None}

        renamed = await client.patch(f"{target}/versions/1/name", json={"name": "   "})
        assert renamed.status_code == 200
        assert renamed.json()["data"]["name"] == ""
        assert (await client.get(f"{target}/versions/1")).json()["data"]["name"] == ""

        assert (await client.delete(f"{target}/versions/1")).status_code == 409
        assert (await client.delete(f"{target}/versions/2")).status_code == 409
        assert (await client.delete(f"{target}/versions/99")).status_code == 404
        assert (await client.put(f"{target}/default-version", json={"version": None})).status_code == 200
        assert (await client.delete(f"{target}/versions/1")).status_code == 200
        assert (await client.get(f"{target}/versions/1")).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity,payload,upsert,set_default,resolve,get_config,get_version,snapshot_key",
    [
        ("versioned_metric", _field_payload, upsert_field, set_field_default_version,
         resolve_field_configs, get_field_config, get_field_version, "fields"),
        ("versioned_rule", _rule_payload, upsert_rule, set_rule_default_version,
         resolve_rule_configs, get_rule_config, get_rule_version, "rules"),
    ],
)
async def test_global_enabled_overrides_selected_history_and_keeps_existing_snapshots(
    config_db, identity, payload, upsert, set_default, resolve, get_config,
    get_version, snapshot_key,
):
    await upsert(payload("配置 V1"), config_db)
    await set_default(identity, ConfigDefaultVersionRequest(version=1), config_db)
    original = await resolve_file_config_snapshot(config_db, "version_test")

    disabled = payload("关闭后的 V2")
    disabled.enabled = 0
    await upsert(disabled, config_db)
    fixed = await resolve(config_db, "version_test")
    assert fixed[0]["version"] == 1
    assert fixed[0]["enabled"] == 0
    assert (await resolve(config_db, "version_test", {identity: 1}))[0]["enabled"] == 0
    assert (await get_config(config_db, identity))["enabled"] == 0
    assert (await get_config(config_db, identity, 1))["enabled"] == 0
    # 只读历史预览与已保存的文件快照仍展示当时状态，不受运行时覆盖影响。
    assert (await get_version(identity, 1, config_db)).data["config"]["enabled"] == 1
    assert original[snapshot_key][0]["enabled"] == 1
    disabled_snapshot = await resolve_file_config_snapshot(config_db, "version_test")

    await upsert(payload("重新开启的 V3"), config_db)
    for selected in (1, 2):
        explicit = await resolve(config_db, "version_test", {identity: selected})
        assert explicit[0]["version"] == selected
        assert explicit[0]["enabled"] == 1
        assert (await get_config(config_db, identity, selected))["enabled"] == 1
    assert (await resolve(config_db, "version_test"))[0]["enabled"] == 1
    assert (await get_config(config_db, identity))["enabled"] == 1
    assert (await get_version(identity, 2, config_db)).data["config"]["enabled"] == 0
    assert disabled_snapshot[snapshot_key][0]["enabled"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path,identity,payload,resolve,get_config",
    [
        ("/extraction/fields", "versioned_metric", _field_payload,
         resolve_field_configs, get_field_config),
        ("/analysis/rules", "versioned_rule", _rule_payload,
         resolve_rule_configs, get_rule_config),
    ],
)
async def test_http_overwriting_history_updates_global_enabled_without_changing_latest(
    config_db, path, identity, payload, resolve, get_config,
):
    app = FastAPI()
    app.include_router(extraction_router)
    app.include_router(analysis_router)

    async def override_db():
        yield config_db

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for version in (1, 2):
            assert (await client.post(path, json=payload(f"配置 V{version}").model_dump(mode="json"))).status_code == 200
        target = f"{path}/{identity}"
        assert (await client.put(f"{target}/default-version", json={"version": 1})).status_code == 200

        for enabled in (0, 1):
            changed = payload("修改历史配置", version=1)
            changed.enabled = enabled
            result = await client.post(path, json=changed.model_dump(mode="json"))
            assert result.status_code == 200
            assert result.json()["data"]["version"] == 1
            assert result.json()["data"]["latest_version"] == 2
            main = (await client.get(path)).json()["data"][0]
            assert main["version"] == 2
            assert main["enabled"] == enabled
            assert (await resolve(config_db, "version_test"))[0]["enabled"] == enabled
            assert (await resolve(config_db, "version_test", {identity: 2}))[0]["enabled"] == enabled
            assert (await get_config(config_db, identity, 2))["enabled"] == enabled
            assert (await client.get(f"{target}/versions/2")).json()["data"]["config"]["enabled"] == 1
