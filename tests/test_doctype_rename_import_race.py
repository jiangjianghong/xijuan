"""Bug 47 回归测试：文档类型改名保留 TypeParam、导入无脏 V1、ID 截断与竞态重试、删改锁序与乐观锁。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import aiomysql
import pytest
from fastapi import HTTPException
from sqlalchemy import URL, event, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from blue_print.analysis_router import delete_rule, upsert_rule
from blue_print.doctype_router import (
    _build_copy_id,
    _copy_id,
    copy_configs,
    find_field_v1_depend_diffs,
    import_configs,
    list_type_params,
    update_doctype,
    upsert_doctype,
)
from blue_print.extraction_router import delete_field, upsert_field
from model.schemas import (
    AnalysisRuleCreate,
    CopyConfigsRequest,
    DocTypeCreate,
    ExportFieldItem,
    ExportPayload,
    ExtractionFieldCreate,
    ImportConfigsRequest,
    RuleTypeEnum,
    SourceTypeEnum,
    TypeParamItem,
)
from model.tables import (
    AnalysisRule,
    AnalysisRuleVersion,
    Base,
    DocType,
    ExtractionField,
    ExtractionFieldVersion,
    TypeParam,
)
from utils.config import get_config


@pytest.fixture
async def isolated_mysql_session_factory():
    """在本地 MySQL 创建独立临时隔离库，结束时无条件 DROP DATABASE（绝不碰开发库）。"""
    cfg = get_config().mysql
    user = getattr(cfg, "username", None) or getattr(cfg, "user", None)
    db_name = f"test_bug47_{uuid.uuid4().hex[:12]}"

    try:
        admin_conn = await aiomysql.connect(
            host=cfg.host,
            port=cfg.port,
            user=user,
            password=cfg.password,
            connect_timeout=3,
        )
    except Exception as exc:
        pytest.skip(f"本地 MySQL 不可用，跳过隔离库集成测试: {exc}")

    try:
        async with admin_conn.cursor() as cur:
            await cur.execute(
                f"CREATE DATABASE `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        await admin_conn.commit()

        url = URL.create(
            "mysql+aiomysql",
            username=user,
            password=cfg.password,
            host=cfg.host,
            port=cfg.port,
            database=db_name,
            query={"charset": "utf8mb4"},
        )
        engine = create_async_engine(url, echo=False, pool_size=6, max_overflow=6)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            yield factory
        finally:
            await engine.dispose()
    finally:
        async with admin_conn.cursor() as cur:
            await cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
        await admin_conn.commit()
        admin_conn.close()


def test_build_copy_id_truncates_to_max_len():
    """超长基础 ID 拼接后缀后总长度必须严格 <= 100。"""
    src_98 = "a" * 98
    c1 = _build_copy_id(src_98, "_copy", max_len=100)
    c2 = _build_copy_id(src_98, "_copy_2", max_len=100)
    c3 = _copy_id(src_98, {src_98}, max_length=100)
    assert len(c1) == 100 and c1.endswith("_copy")
    assert len(c2) == 100 and c2.endswith("_copy_2")
    assert len(c3) == 100 and c3.endswith("_0002")

    src_100 = "b" * 100
    assert len(_build_copy_id(src_100, "_copy_12", max_len=100)) == 100
    assert len(_copy_id(src_100, {src_100}, max_length=100)) == 100


async def test_rename_doctype_migrates_type_params_and_versions_via_json_set(
    isolated_mysql_session_factory,
):
    """PUT /doctype/{old} 改名为 new 后，3 个 TypeParam 与历史版本表 JSON $.type_id 全部同步迁移。"""
    async with isolated_mysql_session_factory() as db:
        db.add(DocType(type_id="old_t", type_name="旧类型", is_default=0, enabled=1))
        for i in range(3):
            db.add(
                TypeParam(
                    type_id="old_t",
                    param_key=f"p{i}",
                    param_name=f"参数{i}",
                    default_value=f"v{i}",
                    required=0,
                    priority=i,
                )
            )
        db.add(
            ExtractionField(
                field_id="fld_rename_1",
                type_id="old_t",
                field_name="金额",
                source_type="text",
                text_extract_prompt="<search_result>a</search_result>",
                enabled=1,
                priority=0,
            )
        )
        db.add(
            AnalysisRule(
                rule_id="rul_rename_1",
                type_id="old_t",
                rule_name="校验",
                rule_type="judge",
                expression="<field_result>fld_rename_1</field_result>",
                enabled=1,
                priority=0,
            )
        )
        await db.commit()

    async with isolated_mysql_session_factory() as db:
        resp = await update_doctype(
            "old_t",
            DocTypeCreate(type_id="new_t", type_name="新类型"),
            db=db,
        )
        assert resp.data["renamed"] is True
        assert resp.data["updated_params"] == 3

    async with isolated_mysql_session_factory() as db:
        params_resp = await list_type_params("new_t", db=db)
        old_params_resp = await list_type_params("old_t", db=db)
        assert len(params_resp.data) == 3
        assert {p["param_key"] for p in params_resp.data} == {"p0", "p1", "p2"}
        assert old_params_resp.data == []

        f_ver = (
            await db.execute(
                select(ExtractionFieldVersion).where(
                    ExtractionFieldVersion.field_id == "fld_rename_1",
                    ExtractionFieldVersion.version == 1,
                )
            )
        ).scalar_one()
        r_ver = (
            await db.execute(
                select(AnalysisRuleVersion).where(
                    AnalysisRuleVersion.rule_id == "rul_rename_1",
                    AnalysisRuleVersion.version == 1,
                )
            )
        ).scalar_one()
        assert f_ver.type_id == "new_t"
        assert f_ver.config["type_id"] == "new_t"
        assert f_ver.config["field_name"] == "金额"
        assert r_ver.type_id == "new_t"
        assert r_ver.config["type_id"] == "new_t"
        assert r_ver.config["rule_name"] == "校验"


async def test_import_advanced_field_writes_clean_v1_snapshot_with_remapped_deps(
    isolated_mysql_session_factory,
):
    """导入触发 ID 重映射为 f_a_copy / f_b_copy 时，V1 快照必须记录重映射后的新依赖与占位符。"""
    async with isolated_mysql_session_factory() as db:
        db.add(DocType(type_id="target_imp", type_name="目标类型", is_default=0, enabled=1))
        # 在目标类型预置同名 ID 触发导入重映射
        db.add(
            ExtractionField(
                field_id="f_a",
                type_id="target_imp",
                field_name="已有字段A",
                source_type="text",
                text_extract_prompt="<search_result>x</search_result>",
            )
        )
        db.add(
            ExtractionField(
                field_id="f_b",
                type_id="target_imp",
                field_name="已有字段B",
                source_type="text",
                text_extract_prompt="<search_result>x</search_result>",
            )
        )
        await db.commit()

    payload = ExportPayload(
        type_id="src_imp",
        type_name="源类型",
        params=[TypeParamItem(param_key="year", param_name="年度", default_value="2026")],
        fields=[
            ExportFieldItem(
                field_id="f_a",
                field_name="新字段A",
                source_type=SourceTypeEnum.text,
                use_llm=1,
                text_extract_prompt="提取 <search_result>doc</search_result>",
            ),
            ExportFieldItem(
                field_id="f_b",
                field_name="新进阶字段B",
                source_type=SourceTypeEnum.text,
                use_llm=1,
                is_advanced=1,
                depend_fields=["f_a"],
                search_config={"page_source_field": "f_a"},
                text_extract_prompt="基于 <field_result>f_a</field_result> 与 <search_result>doc</search_result>",
            ),
        ],
        rules=[],
    )

    async with isolated_mysql_session_factory() as db:
        await import_configs(
            ImportConfigsRequest(target_type_id="target_imp", payload=payload),
            db=db,
        )

    async with isolated_mysql_session_factory() as db:
        adv_row = (
            await db.execute(select(ExtractionField).where(ExtractionField.field_id == "f_b_copy"))
        ).scalar_one()
        adv_v1 = (
            await db.execute(
                select(ExtractionFieldVersion).where(
                    ExtractionFieldVersion.field_id == "f_b_copy",
                    ExtractionFieldVersion.version == 1,
                )
            )
        ).scalar_one()

        assert adv_row.depend_fields == ["f_a_copy"]
        assert "<field_result>f_a_copy</field_result>" in (adv_row.text_extract_prompt or "")
        assert adv_row.search_config["page_source_field"] == "f_a_copy"

        assert adv_v1.config["depend_fields"] == ["f_a_copy"]
        assert "<field_result>f_a_copy</field_result>" in (adv_v1.config["text_extract_prompt"] or "")
        assert adv_v1.config["search_config"]["page_source_field"] == "f_a_copy"

        # 干净导入后只读差异排查必须为空
        assert await find_field_v1_depend_diffs(db, type_id="target_imp") == []

        # 人为制造一条存量脏 V1，验证只读排查 helper 可检出且绝不修改数据
        adv_v1.config = {**adv_v1.config, "depend_fields": ["f_a"]}
        await db.commit()
        diffs = await find_field_v1_depend_diffs(db, type_id="target_imp")
        assert len(diffs) == 1
        assert diffs[0]["field_id"] == "f_b_copy"
        assert diffs[0]["current_depend_fields"] == ["f_a_copy"]
        assert diffs[0]["v1_depend_fields"] == ["f_a"]


async def test_concurrent_copy_from_and_long_id_succeed_without_500(
    isolated_mysql_session_factory,
):
    """2 路并发对同一源类型 copy_from 且含 98 字符长 ID，均应成功无 500/1406。"""
    long_fid = "f" * 98
    long_rid = "r" * 98
    async with isolated_mysql_session_factory() as db:
        db.add(DocType(type_id="src_c", type_name="源", is_default=0, enabled=1))
        db.add(DocType(type_id="dst_c", type_name="目标", is_default=0, enabled=1))
        db.add(
            TypeParam(
                type_id="src_c",
                param_key="shared_p",
                param_name="共享参数",
                default_value="1",
            )
        )
        db.add(
            ExtractionField(
                field_id=long_fid,
                type_id="src_c",
                field_name="超长字段",
                source_type="text",
                text_extract_prompt="<search_result>x</search_result>",
            )
        )
        db.add(
            AnalysisRule(
                rule_id=long_rid,
                type_id="src_c",
                rule_name="超长规则",
                rule_type="judge",
                expression=f"<field_result>{long_fid}</field_result>",
                depend_fields=[long_fid],
            )
        )
        await db.commit()

    async def _do_copy():
        async with isolated_mysql_session_factory() as s:
            return await copy_configs(
                "dst_c",
                CopyConfigsRequest(source_type_id="src_c", on_conflict="rename"),
                db=s,
            )

    r1, r2 = await asyncio.gather(_do_copy(), _do_copy())
    assert r1.data["copied_fields"] == 1 and r1.data["copied_rules"] == 1
    assert r2.data["copied_fields"] == 1 and r2.data["copied_rules"] == 1

    async with isolated_mysql_session_factory() as db:
        dst_fields = (
            await db.execute(select(ExtractionField).where(ExtractionField.type_id == "dst_c"))
        ).scalars().all()
        dst_rules = (
            await db.execute(select(AnalysisRule).where(AnalysisRule.type_id == "dst_c"))
        ).scalars().all()
        assert len(dst_fields) == 2
        assert len(dst_rules) == 2
        assert all(len(f.field_id) <= 100 for f in dst_fields)
        assert all(len(r.rule_id) <= 100 for r in dst_rules)


async def test_concurrent_import_create_type_if_missing_reuses_type(
    isolated_mysql_session_factory,
):
    """2 路并发 import(create_type_if_missing=True) 到不存在的同一 type_id 均应成功。"""
    def _req(fid: str):
        return ImportConfigsRequest(
            target_type_id="race_new_type",
            create_type_if_missing=True,
            payload=ExportPayload(
                type_id="race_new_type",
                type_name="竞态新建类型",
                fields=[
                    ExportFieldItem(
                        field_id=fid,
                        field_name=f"字段_{fid}",
                        source_type=SourceTypeEnum.text,
                        text_extract_prompt="<search_result>doc</search_result>",
                    )
                ],
                rules=[],
            ),
        )

    async def _run(fid: str):
        async with isolated_mysql_session_factory() as s:
            return await import_configs(_req(fid), db=s)

    r1, r2 = await asyncio.gather(_run("race_f1"), _run("race_f2"))
    assert r1.data["copied_fields"] == 1
    assert r2.data["copied_fields"] == 1


async def test_delete_field_and_rule_lock_parent_for_update_first(
    isolated_mysql_session_factory,
):
    """delete_field/delete_rule 必须先 SELECT ... FOR UPDATE 锁父行，再删子表与父行。"""
    async with isolated_mysql_session_factory() as db:
        db.add(DocType(type_id="lock_t", type_name="锁序类型", is_default=0, enabled=1))
        db.add(
            ExtractionField(
                field_id="lock_f1",
                type_id="lock_t",
                field_name="锁序字段",
                source_type="text",
                text_extract_prompt="<search_result>x</search_result>",
            )
        )
        db.add(
            AnalysisRule(
                rule_id="lock_r1",
                type_id="lock_t",
                rule_name="锁序规则",
                rule_type="judge",
                expression="<field_result>lock_f1</field_result>",
            )
        )
        await db.commit()

    async with isolated_mysql_session_factory() as db:
        statements: list[str] = []

        def _capture(_conn, _cursor, statement, _params, _ctx, _many):
            statements.append(statement.upper())

        event.listen(db.bind.sync_engine, "before_cursor_execute", _capture)
        try:
            await delete_field("lock_f1", db=db)
            assert any("FROM EXTRACTION_FIELD" in s and "FOR UPDATE" in s for s in statements)
            first_lock = next(i for i, s in enumerate(statements) if "FROM EXTRACTION_FIELD" in s and "FOR UPDATE" in s)
            first_del_child = next(i for i, s in enumerate(statements) if s.startswith("DELETE FROM EXTRACTION_FIELD_VERSION"))
            first_del_parent = next(i for i, s in enumerate(statements) if s.startswith("DELETE FROM EXTRACTION_FIELD "))
            assert first_lock < first_del_child < first_del_parent

            statements.clear()
            await delete_rule("lock_r1", db=db)
            assert any("FROM ANALYSIS_RULE" in s and "FOR UPDATE" in s for s in statements)
            first_lock = next(i for i, s in enumerate(statements) if "FROM ANALYSIS_RULE" in s and "FOR UPDATE" in s)
            first_del_child = next(i for i, s in enumerate(statements) if s.startswith("DELETE FROM ANALYSIS_RULE_VERSION"))
            first_del_parent = next(i for i, s in enumerate(statements) if s.startswith("DELETE FROM ANALYSIS_RULE "))
            assert first_lock < first_del_child < first_del_parent
        finally:
            event.remove(db.bind.sync_engine, "before_cursor_execute", _capture)


async def test_concurrent_upsert_and_delete_field_no_uncaught_1213(
    isolated_mysql_session_factory,
):
    """并发执行 upsert_field 与 delete_field，不应抛未捕获的 1213 500 错误。"""
    async with isolated_mysql_session_factory() as db:
        db.add(DocType(type_id="conc_t", type_name="并发类型", is_default=0, enabled=1))
        db.add(
            ExtractionField(
                field_id="conc_f",
                type_id="conc_t",
                field_name="并发字段",
                source_type="text",
                text_extract_prompt="<search_result>x</search_result>",
            )
        )
        await db.commit()

    async def _upsert():
        async with isolated_mysql_session_factory() as s:
            try:
                await upsert_field(
                    ExtractionFieldCreate(
                        field_id="conc_f",
                        type_id="conc_t",
                        field_name="并发字段-更新",
                        source_type=SourceTypeEnum.text,
                        text_extract_prompt="<search_result>y</search_result>",
                    ),
                    db=s,
                )
            except HTTPException as exc:
                assert exc.status_code in (404, 409)

    async def _delete():
        async with isolated_mysql_session_factory() as s:
            try:
                await delete_field("conc_f", db=s)
            except HTTPException as exc:
                assert exc.status_code in (404, 409)

    await asyncio.gather(_upsert(), _delete())


async def test_upsert_field_and_rule_optimistic_lock_and_1213_retry():
    """expected_updated_at 不匹配返 409；1213 死锁自动退避重试最多 2 次后成功。"""
    now = datetime(2026, 1, 1, 12, 0, 0)
    stale = now - timedelta(seconds=5)

    # 1. 乐观锁不匹配 -> 409
    class _FakeResult:
        def __init__(self, row):
            self._row = row

        def scalar_one_or_none(self):
            return self._row

    class _FakeSession:
        def __init__(self, row, fail_commits=0):
            self.row = row
            self.fail_commits = fail_commits
            self.added = []
            self.commits = 0
            self.rollbacks = 0

        async def execute(self, _stmt):
            return _FakeResult(self.row)

        def add(self, obj):
            self.added.append(obj)

        async def commit(self):
            self.commits += 1
            if self.commits <= self.fail_commits:
                raise OperationalError("COMMIT", {}, Exception(1213, "Deadlock found"))

        async def rollback(self):
            self.rollbacks += 1

    f_row = SimpleNamespace(
        field_id="opt_f", type_id="default", latest_version=1, updated_at=now, is_advanced=0
    )
    f_sess = _FakeSession(f_row)
    with pytest.raises(HTTPException) as exc_info:
        await upsert_field(
            ExtractionFieldCreate(
                field_id="opt_f",
                type_id="default",
                field_name="测试",
                source_type=SourceTypeEnum.text,
                text_extract_prompt="<search_result>a</search_result>",
                expected_updated_at=stale,
            ),
            db=f_sess,
        )
    assert exc_info.value.status_code == 409
    assert f_sess.rollbacks == 1

    r_row = SimpleNamespace(
        rule_id="opt_r", type_id="default", latest_version=1, updated_at=now
    )
    r_sess = _FakeSession(r_row)
    with pytest.raises(HTTPException) as exc_info:
        await upsert_rule(
            AnalysisRuleCreate(
                rule_id="opt_r",
                type_id="default",
                rule_name="规则",
                rule_type=RuleTypeEnum.judge,
                expression="<field_result>opt_f</field_result>",
                expected_updated_at=stale,
            ),
            db=r_sess,
        )
    assert exc_info.value.status_code == 409
    assert r_sess.rollbacks == 1

    # 2. 1213 死锁前两次失败，第 3 次成功（退避重试 2 次）
    f_retry_sess = _FakeSession(None, fail_commits=2)
    res = await upsert_field(
        ExtractionFieldCreate(
            field_id="retry_f",
            type_id="default",
            field_name="重试字段",
            source_type=SourceTypeEnum.text,
            text_extract_prompt="<search_result>a</search_result>",
        ),
        db=f_retry_sess,
    )
    assert res.data["version"] == 1
    assert f_retry_sess.rollbacks == 2
    assert f_retry_sess.commits == 3

    r_retry_sess = _FakeSession(None, fail_commits=2)
    res = await upsert_rule(
        AnalysisRuleCreate(
            rule_id="retry_r",
            type_id="default",
            rule_name="重试规则",
            rule_type=RuleTypeEnum.judge,
            expression="<field_result>retry_f</field_result>",
        ),
        db=r_retry_sess,
    )
    assert res.data["version"] == 1
    assert r_retry_sess.rollbacks == 2
    assert r_retry_sess.commits == 3


async def test_upsert_doctype_integrity_error_returns_409():
    """POST /doctype 并发撞主键 IntegrityError 应回滚并返回 409。"""
    class _FakeResult:
        def scalar_one_or_none(self):
            return None

    class _FakeSession:
        def __init__(self):
            self.rollbacks = 0

        async def execute(self, _stmt):
            return _FakeResult()

        def add(self, _obj):
            pass

        async def commit(self):
            raise IntegrityError("INSERT", {}, Exception(1062, "Duplicate entry"))

        async def rollback(self):
            self.rollbacks += 1

    sess = _FakeSession()
    with pytest.raises(HTTPException) as exc_info:
        await upsert_doctype(DocTypeCreate(type_id="dup_t", type_name="重复"), db=sess)
    assert exc_info.value.status_code == 409
    assert sess.rollbacks == 1
