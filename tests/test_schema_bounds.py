"""Bug 46 回归测试：全站 Pydantic 模型与路由参数边界校验。"""

from __future__ import annotations

import importlib
import math
from types import SimpleNamespace

import pymysql
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import TypeAdapter, ValidationError

from model.database import get_db

doctype_router = importlib.import_module("blue_print.doctype_router")
from model.schemas import (
    AnalysisRuleCreate,
    AnalysisRunItem,
    AnalysisRunRequest,
    AnalysisTestRequest,
    BatchAssignProjectRequest,
    BatchDeleteRequest,
    CompatFieldId,
    CompatTypeId,
    CopyConfigsRequest,
    DocTypeBatchDeleteRequest,
    DocTypeCreate,
    ExportFieldItem,
    ExportPayload,
    ExportRuleItem,
    ExtractionFieldCreate,
    ExtractionTestRequest,
    FileContextQueryRequest,
    FiniteFloat,
    ImportConfigsRequest,
    SafeId,
    SearchRequest,
    TypeParamItem,
    VLConfig,
    bounded_dict_validator,
)
from utils.config import get_config


# ── 1. 通用约束别名与 validator ───────────────────────────────


def test_reusable_aliases_and_bounded_dict():
    safe = TypeAdapter(SafeId)
    assert safe.validate_python("abc_123-XYZ") == "abc_123-XYZ"
    for bad in ("", "a" * 65, "中文id", "bad id", "a/b", "a'b"):
        with pytest.raises(ValidationError):
            safe.validate_python(bad)

    compat_field = TypeAdapter(CompatFieldId)
    assert compat_field.validate_python("历史中文字段_1") == "历史中文字段_1"
    for bad in ("", "a" * 101, "has space", "has\ttab", "has\x00ctrl"):
        with pytest.raises(ValidationError):
            compat_field.validate_python(bad)

    compat_type = TypeAdapter(CompatTypeId)
    assert compat_type.validate_python("合同类型_v1") == "合同类型_v1"
    for bad in ("", "a" * 65, "bad type", "bad\nline"):
        with pytest.raises(ValidationError):
            compat_type.validate_python(bad)

    ff = TypeAdapter(FiniteFloat)
    assert ff.validate_python(0.5) == 0.5
    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValidationError):
            ff.validate_python(bad)

    v = bounded_dict_validator(2, 5)
    assert v({"a": "12345", "b": ["ok"]}) == {"a": "12345", "b": ["ok"]}
    with pytest.raises(ValueError, match="键数量"):
        v({"a": "1", "b": "2", "c": "3"})
    with pytest.raises(ValueError, match="字符串长度"):
        v({"a": "123456"})
    with pytest.raises(ValueError, match="数组元素数量"):
        v({"a": ["1", "2", "3"]})


# ── 2. 文档类型 / 复制 / 导入导出 / 批删 ───────────────────────


def test_doctype_copy_export_import_bounds():
    assert DocTypeCreate(type_id="t_1", type_name="类型", enabled=0).enabled == 0
    assert DocTypeCreate(type_id="t_1", type_name="类型", enabled=1).enabled == 1
    for bad in (-1, 2):
        with pytest.raises(ValidationError):
            DocTypeCreate(type_id="t_1", type_name="类型", enabled=bad)

    CopyConfigsRequest(source_type_id="源类型_1", field_ids=["f1"] * 500, rule_ids=["r1"] * 500)
    with pytest.raises(ValidationError):
        CopyConfigsRequest(source_type_id="s", field_ids=["f"] * 501)
    with pytest.raises(ValidationError):
        CopyConfigsRequest(source_type_id="s", rule_ids=["r"] * 501)
    with pytest.raises(ValidationError):
        CopyConfigsRequest(source_type_id="s" * 65)

    field_item = ExportFieldItem(field_id="字段1", field_name="F", source_type="text")
    rule_item = ExportRuleItem(
        rule_id="规则1", rule_name="R", rule_type="judge", expression="<field_result>字段1</field_result>"
    )
    param_item = TypeParamItem(param_key="k", param_name="K")
    payload = ExportPayload(
        type_id="类型_1",
        type_name="T",
        params=[param_item] * 200,
        fields=[field_item] * 500,
        rules=[rule_item] * 500,
    )
    assert len(payload.fields) == 500
    with pytest.raises(ValidationError):
        ExportPayload(type_id="t1", type_name="T", params=[param_item] * 201)
    with pytest.raises(ValidationError):
        ExportPayload(type_id="t1", type_name="T", fields=[field_item] * 501)
    with pytest.raises(ValidationError):
        ExportPayload(type_id="t1", type_name="T", rules=[rule_item] * 501)
    with pytest.raises(ValidationError):
        ImportConfigsRequest(payload=ExportPayload(type_id="t1", type_name="T"), target_type_id="bad id")

    # DocTypeBatchDeleteRequest 保持 1..50，BatchAssignProjectRequest 1..100
    DocTypeBatchDeleteRequest(type_ids=["t_1"] * 50)
    with pytest.raises(ValidationError):
        DocTypeBatchDeleteRequest(type_ids=[])
    with pytest.raises(ValidationError):
        DocTypeBatchDeleteRequest(type_ids=["t_1"] * 51)
    with pytest.raises(ValidationError):
        DocTypeBatchDeleteRequest(type_ids=["a" * 65])

    BatchAssignProjectRequest(type_ids=["t_1"] * 100)
    with pytest.raises(ValidationError):
        BatchAssignProjectRequest(type_ids=[])
    with pytest.raises(ValidationError):
        BatchAssignProjectRequest(type_ids=["t_1"] * 101)

    BatchDeleteRequest(file_ids=["file_1"] * 200)
    with pytest.raises(ValidationError):
        BatchDeleteRequest(file_ids=["file_1"] * 201)
    with pytest.raises(ValidationError):
        BatchDeleteRequest(file_ids=["bad id"])


# ── 3. 检索 / 上下文 / VL / BM25 ──────────────────────────────


def test_search_context_vl_and_bm25_bounds():
    SearchRequest(query="q", file_id="abc_123", top_k=100, score_threshold=0.5)
    for kwargs in (
        {"query": "", "top_k": 1},
        {"query": "q" * 4001, "top_k": 1},
        {"query": "q", "top_k": 0},
        {"query": "q", "top_k": 101},
        {"query": "q", "file_id": "bad'id"},
        {"query": "q", "score_threshold": math.nan},
        {"query": "q", "score_threshold": math.inf},
        {"query": "q", "score_threshold": True},
    ):
        with pytest.raises(ValidationError):
            SearchRequest(**kwargs)

    FileContextQueryRequest(
        file_id="f_1", query="金额", context_before=0, context_after=5000, max_matches=500
    )
    for kwargs in (
        {"file_id": "bad id", "query": "x"},
        {"file_id": "f_1", "query": "x" * 2001},
        {"file_id": "f_1", "query": "x", "context_before": -1},
        {"file_id": "f_1", "query": "x", "context_after": 5001},
        {"file_id": "f_1", "query": "x", "max_matches": 0},
        {"file_id": "f_1", "query": "x", "max_matches": 501},
    ):
        with pytest.raises(ValidationError):
            FileContextQueryRequest(**kwargs)

    assert VLConfig(max_concurrent=1, max_pages=100, thumb_scale=2.0).max_concurrent == 1
    for kwargs in (
        {"max_concurrent": 0},
        {"max_pixels": 50_000},
        {"thumb_scale": math.nan},
        {"thumb_scale": math.inf},
        {"batch_size": 11},
    ):
        with pytest.raises(ValidationError):
            VLConfig(**kwargs)

    # BM25 top_k: 1..200
    base_field = dict(
        field_id="bm25_f",
        field_name="BM25",
        source_type="text",
        search_type="bm25",
        text_extract_prompt="提取 <search_result>金额</search_result>",
    )
    ExtractionFieldCreate(**base_field, search_config={"top_k": 200, "query_text": "金额"})
    for bad_k in (0, 201, -1, True):
        with pytest.raises(ValidationError):
            ExtractionFieldCreate(**base_field, search_config={"top_k": bad_k, "query_text": "金额"})


# ── 4. 抽取字段 / 分析规则 / 独立分析 / 调试请求 ───────────────


def test_field_rule_analysis_run_and_debug_bounds():
    # table_match_max_results=0 保留“不限”语义；支持中文 field_id/type_id
    f_ok = ExtractionFieldCreate(
        field_id="金额_字段",
        type_id="合同_v1",
        field_name="金额",
        source_type="table",
        enabled=0,
        use_llm=0,
        is_advanced=1,
        table_match_max_results=0,
        table_match_keywords=["报价"] * 50,
    )
    assert f_ok.table_match_max_results == 0

    for kwargs in (
        {"enabled": 2},
        {"use_llm": -1},
        {"is_advanced": 2},
        {"table_match_max_results": -1},
        {"table_match_max_results": 201},
        {"table_match_keywords": ["k"] * 51},
        {"table_match_keywords": ["k" * 257]},
        {"table_extract_prompt": "<search_result>x</search_result>" + "a" * 100_000},
        {"field_id": "bad id"},
    ):
        data = dict(
            field_id="f1",
            field_name="F",
            source_type="table",
            use_llm=0,
        )
        data.update(kwargs)
        with pytest.raises(ValidationError):
            ExtractionFieldCreate(**data)

    AnalysisRuleCreate(
        rule_id="中文规则_1",
        type_id="合同_v1",
        rule_name="R",
        rule_type="judge",
        expression="<field_result>f1</field_result>",
        enabled=1,
    )
    with pytest.raises(ValidationError):
        AnalysisRuleCreate(
            rule_id="r1",
            rule_name="R",
            rule_type="judge",
            expression="<field_result>f1</field_result>",
            enabled=2,
        )
    with pytest.raises(ValidationError):
        AnalysisRuleCreate(
            rule_id="r 1",
            rule_name="R",
            rule_type="judge",
            expression="<field_result>f1</field_result>",
        )

    # AnalysisRunItem & AnalysisRunRequest（不对 items 设硬上限，留给 Bug 44 动态配置）
    AnalysisRunItem(
        type_id="t1",
        biz_id="b1",
        field_values={f"k{i}": "v" for i in range(500)},
        rule_ids=["r1"] * 200,
    )
    with pytest.raises(ValidationError):
        AnalysisRunItem(type_id="t1", biz_id="b1", field_values={f"k{i}": "v" for i in range(501)})
    with pytest.raises(ValidationError):
        AnalysisRunItem(type_id="t1", biz_id="b1", field_values={"k": "x" * 200_001})
    with pytest.raises(ValidationError):
        AnalysisRunItem(type_id="t1", biz_id="b1", rule_ids=["r1"] * 201)
    with pytest.raises(ValidationError):
        AnalysisRunRequest(
            mode="sync",
            rule_versions={f"r{i}": 1 for i in range(501)},
            items=[AnalysisRunItem(type_id="t1", biz_id="b1")],
        )
    # items 超过 200 在 schema 层不冲突拦截（运行时由 Bug 44 动态校验）
    req_many = AnalysisRunRequest(
        mode="sync",
        items=[AnalysisRunItem(type_id="t1", biz_id=f"b{i}") for i in range(205)],
    )
    assert len(req_many.items) == 205

    # 调试接口
    ExtractionTestRequest(file_id="f_1", config={"a": "b"}, params={"p": "1"})
    with pytest.raises(ValidationError):
        ExtractionTestRequest(file_id="bad id")
    with pytest.raises(ValidationError):
        ExtractionTestRequest(file_id="f_1", config={f"k{i}": 1 for i in range(201)})
    with pytest.raises(ValidationError):
        AnalysisTestRequest(file_id="f_1", params={f"p{i}": 1 for i in range(201)})
    with pytest.raises(ValidationError):
        AnalysisTestRequest(file_id="f_1", config={"prompt": "x" * 200_001})


# ── 5. doctype_router GET /list q 参数长度与 LIKE 转义 ─────────


@pytest.mark.asyncio
async def test_doctype_list_q_max_length_and_like_escape():
    captured_params: list[object] = []

    class _FakeDB:
        async def execute(self, stmt):
            compiled = stmt.compile()
            captured_params.append(compiled.params)

            class _Res:
                def scalar(self):
                    return 0

                def scalars(self):
                    return self

                def all(self):
                    return []

            return _Res()

    app = FastAPI()
    app.include_router(doctype_router.router)

    async def _override_db():
        yield _FakeDB()

    app.dependency_overrides[get_db] = _override_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp_bad = await client.get("/doctype/list", params={"q": "x" * 201})
        assert resp_bad.status_code == 422

        resp_ok = await client.get("/doctype/list", params={"q": r"100%_a\b"})
        assert resp_ok.status_code == 200

    assert any(
        r"%100\%\_a\\b%" in str(v)
        for params in captured_params
        for v in params.values()
    )


# ── 6. 存量本地库只读兼容性校验 ────────────────────────────────


def test_existing_local_db_records_pass_new_schemas():
    """只读扫描本地 MySQL 存量 doc_type / extraction_field / analysis_rule，确保零误伤。"""
    cfg = get_config().mysql
    conn = pymysql.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.username,
        password=cfg.password,
        database=cfg.database,
        connect_timeout=3,
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT type_id, type_name, description, max_parse_pages, default_parser, enable_embedding, enabled "
                "FROM doc_type"
            )
            for row in cur.fetchall():
                DocTypeCreate.model_validate(row)

            cur.execute(
                "SELECT field_id, type_id, field_name, source_type, enabled, priority, use_llm, "
                "empty_retry_enabled, empty_retry_count, table_name_pattern, table_match_type, "
                "table_match_keywords, table_match_max_results, table_system_prompt, table_match_prompt, "
                "table_extract_prompt, search_type, search_config, text_system_prompt, text_extract_prompt, "
                "vl_method, vl_config, vl_system_prompt, vl_extract_prompt, is_advanced, depend_fields, extra_params "
                "FROM extraction_field"
            )
            import json

            for row in cur.fetchall():
                for json_col in ("table_match_keywords", "search_config", "vl_config", "depend_fields", "extra_params"):
                    if isinstance(row.get(json_col), str):
                        row[json_col] = json.loads(row[json_col])
                row["empty_retry_enabled"] = bool(row.get("empty_retry_enabled"))
                ExtractionFieldCreate.model_validate(row)

            cur.execute(
                "SELECT rule_id, type_id, rule_name, rule_type, expression, system_prompt, "
                "depend_fields, extra_params, web_search, is_formatted, output_schema, enabled, priority "
                "FROM analysis_rule"
            )
            for row in cur.fetchall():
                for json_col in ("depend_fields", "extra_params", "web_search", "output_schema"):
                    if isinstance(row.get(json_col), str):
                        row[json_col] = json.loads(row[json_col])
                AnalysisRuleCreate.model_validate(row)
    finally:
        conn.close()
