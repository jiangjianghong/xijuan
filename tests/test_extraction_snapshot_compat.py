"""配置快照在正式抽取和已保存字段调试路径中的兼容回归。"""

from __future__ import annotations

from copy import deepcopy
import importlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.mysql import LONGTEXT, TINYINT
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from model.schemas import ExtractionFieldCreate, ExtractionTestRequest
from model.tables import (
    ExtractionField,
    ExtractionFieldVersion,
    ExtractionResult,
    File,
    FileChunk,
    FileContent,
    FileTable,
    TypeParam,
)
import service.extraction_service as es
from utils.concurrency import clear_limiters


extraction_router = importlib.import_module("blue_print.extraction_router")
_FILE_ID = "snapshot_compat_file"
_TYPE_ID = "snapshot_compat_type"
_DATE = "2026-11-27"
_VERSION = 4


@compiles(TINYINT, "sqlite")
def _compile_tinyint_for_sqlite(_type, _compiler, **_kwargs):
    return "INTEGER"


@compiles(LONGTEXT, "sqlite")
def _compile_longtext_for_sqlite(_type, _compiler, **_kwargs):
    return "TEXT"


class _SessionAdapter:
    """真实 SQLite 会话只适配异步接口，不模拟 SQL 查询结果。"""

    def __init__(self, session):
        self.session = session

    async def execute(self, statement):
        return self.session.execute(statement)

    def add(self, value):
        self.session.add(value)

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()

    @property
    def is_active(self):
        return self.session.is_active


def _field_config(field_id, keyword, *, advanced=False, params=False, priority=0):
    config = ExtractionFieldCreate(
        field_id=field_id,
        type_id=_TYPE_ID,
        field_name=f"快照字段 {field_id}",
        source_type="text",
        search_type="context",
        search_config={"keywords": [keyword], "max_results": 1},
        text_extract_prompt=(
            f"字段={field_id}；从 <search_result>{keyword}</search_result> 提取"
        ),
        text_system_prompt="系统年度 <param>year</param>" if params else "系统提示词",
        is_advanced=int(advanced),
        depend_fields=["basic"] if advanced else [],
        priority=priority,
    ).model_dump(mode="json", exclude={"version"})
    config.update(
        version=_VERSION,
        snapshot_metadata={"description": "历史配置", "labels": ["保持原样"]},
    )
    return config


@pytest.fixture
def snapshot_db():
    engine = create_engine("sqlite://")
    for model in (
        File, FileContent, FileTable, FileChunk, ExtractionField,
        ExtractionFieldVersion, ExtractionResult, TypeParam,
    ):
        model.__table__.create(engine)

    configs = [
        _field_config("basic", "上游关键词"),
        _field_config("param_basic", "<param>date</param>", params=True, priority=1),
        _field_config(
            "advanced", "<field_result>basic</field_result>",
            advanced=True, priority=2,
        ),
        _field_config(
            "param_advanced",
            "<field_result>basic</field_result>@<param>date</param>",
            advanced=True, params=True, priority=3,
        ),
    ]
    original = {"fields": deepcopy(configs), "rules": []}
    session = Session(engine, expire_on_commit=False)
    session.add(File(
        file_id=_FILE_ID, type_id=_TYPE_ID, file_name="snapshot.pdf",
        progress="extracting", input_params={"date": _DATE, "year": "2026"},
        config_snapshot=deepcopy(original),
    ))
    session.add(FileContent(
        file_id=_FILE_ID, file_content="用于字段提取的文档正文",
        page_mapping=[{"start_pos": 0, "end_pos": 12, "page_num": 2}],
    ))
    for config in configs:
        # 当前配置刻意不同；调试请求必须执行指定历史版本。
        session.add(ExtractionField(
            field_id=config["field_id"], type_id=_TYPE_ID,
            field_name="当前最新字段", source_type="text",
            enabled=1, is_advanced=config["is_advanced"], latest_version=6,
            search_type="context", search_config={"keywords": ["错误的最新关键词"]},
        ))
        session.add(ExtractionFieldVersion(
            field_id=config["field_id"], type_id=_TYPE_ID, version=_VERSION,
            config=deepcopy(config),
        ))
    session.add_all([
        TypeParam(
            type_id=_TYPE_ID, param_key="date", param_name="日期", required=1,
        ),
        TypeParam(
            type_id=_TYPE_ID, param_key="year", param_name="年度",
            default_value="2025",
        ),
    ])
    session.commit()
    clear_limiters()
    try:
        yield SimpleNamespace(
            db=_SessionAdapter(session), session=session,
            original=original, configs={item["field_id"]: item for item in configs},
        )
    finally:
        clear_limiters()
        session.close()
        engine.dispose()


@pytest.fixture
def fake_retrieval_and_llm(monkeypatch):
    """仅替换外部模型/检索；克隆、渲染、快照加载及提取流程均真实执行。"""
    seen = SimpleNamespace(keywords=[], prompts=[], fields={})

    async def fake_search(content, config, chunks=(), *, candidate_only=False, chunk_projections=None):
        keywords = list(config.get("keywords") or [])
        seen.keywords.append(keywords)
        return [{
            "keyword": keyword, "context": f"文档命中：{keyword}",
            "start_pos": 0, "end_pos": 6, "position": 0,
        } for keyword in keywords]

    def model_response(prompt, messages):
        rendered = "\n".join(item["content"] for item in messages) if messages else prompt
        seen.prompts.append(rendered)
        value = "上游值" if "字段=basic；" in rendered else "抽取值"
        return json.dumps({"value": value, "reason": "模型理由", "pages": [2]}, ensure_ascii=False)

    async def fake_chat(prompt, messages=None):
        return model_response(prompt, messages)

    async def fake_chat_stream(prompt, messages=None):
        yield {"type": "content", "content": model_response(prompt, messages)}

    real_rerank = es._rerank_text_candidates

    async def observe_rendered_field(field, *args, **kwargs):
        seen.fields[field.field_id] = field
        return await real_rerank(field, *args, **kwargs)

    async def sqlite_upsert_extraction(session, **values):
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        row_values = {
            "file_id": values["file_id"],
            "field_id": values["field_id"],
            "field_version": values.get("field_version"),
            "extracted_value": values.get("extracted_value"),
            "reason": values.get("reason"),
            "source_refs": values.get("source_refs"),
            "model_pages": values.get("model_pages"),
            "token_usage": values.get("token_usage"),
            "run_version": values.get("run_version", 0),
        }
        stmt = sqlite_insert(ExtractionResult).values(**row_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["file_id", "field_id"],
            set_={k: stmt.excluded[k] for k in row_values if k not in {"file_id", "field_id"}},
        )
        await session.execute(stmt)

    monkeypatch.setattr(es, "search_context", fake_search)
    monkeypatch.setattr(extraction_router, "search_context", fake_search)
    monkeypatch.setattr(es, "chat_completion", fake_chat)
    monkeypatch.setattr(es, "chat_completion_stream_events", fake_chat_stream)
    monkeypatch.setattr(es, "_rerank_text_candidates", observe_rendered_field)
    monkeypatch.setattr(es, "upsert_extraction_result", sqlite_upsert_extraction)
    return seen


def _assert_original_configs_unchanged(state):
    # 强制从数据库重新载入，防止只检查未更新的本地字典。
    state.session.expire_all()
    assert state.session.get(File, _FILE_ID).config_snapshot == state.original
    for field_id, expected in state.configs.items():
        assert state.session.get(ExtractionFieldVersion, (field_id, _VERSION)).config == expected
        current = state.session.get(ExtractionField, field_id)
        assert current.search_config == {"keywords": ["错误的最新关键词"]}


def _assert_rendered_metadata(field, original):
    assert field.version == _VERSION
    assert field.snapshot_metadata == original["snapshot_metadata"]
    assert field.snapshot_metadata is not original["snapshot_metadata"]
    assert field.field_name == original["field_name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["run_extraction", "run_extraction_stream"])
async def test_file_config_snapshot_executes_reference_and_param_fields(
    stream, snapshot_db, fake_retrieval_and_llm, monkeypatch,
):
    """File.config_snapshot 的普通参数、进阶引用和双重渲染均执行成功。"""
    callbacks = []

    async def record_callback(_url, _file_id, _status, *, event=None, data=None, **_kwargs):
        callbacks.append((event, data))

    monkeypatch.setattr(es, "notify_callback", record_callback)
    if stream:
        items = [item async for item in es.run_extraction_stream(_FILE_ID, snapshot_db.db)]
    else:
        await es.run_extraction(_FILE_ID, snapshot_db.db, callback_url="http://callback.invalid")
        stage = next(data for event, data in callbacks if event == "stage_done")
        assert (stage["total"], stage["succeeded"], stage["failed"]) == (4, 4, 0)
        items = stage["results"]

    by_id = {item["field_id"]: item for item in items}
    assert set(by_id) == set(snapshot_db.configs)
    assert all(item["success"] and item["version"] == _VERSION for item in items)
    assert by_id["param_basic"]["source_refs"]["_params"] == {"date": _DATE, "year": "2026"}
    assert by_id["advanced"]["source_refs"]["_resolved_refs"] == {"basic": "上游值"}
    both = by_id["param_advanced"]["source_refs"]
    assert both["_params"] == {"date": _DATE, "year": "2026"}
    assert both["_resolved_refs"] == {"basic": "上游值"}
    assert sorted(fake_retrieval_and_llm.keywords) == sorted([
        ["上游关键词"], [_DATE], ["上游值"], [f"上游值@{_DATE}"],
    ])
    for field_id, field in fake_retrieval_and_llm.fields.items():
        _assert_rendered_metadata(field, snapshot_db.configs[field_id])
        assert "<field_result>" not in field.text_extract_prompt
        assert "<param>" not in field.text_extract_prompt
    stored = snapshot_db.session.scalars(select(ExtractionResult)).all()
    assert len(stored) == 4
    assert all(row.field_version == _VERSION and row.extracted_value for row in stored)
    _assert_original_configs_unchanged(snapshot_db)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["test", "test_stream"])
@pytest.mark.parametrize("field_id", ["advanced", "param_basic", "param_advanced"])
async def test_saved_field_debug_loads_historical_snapshot_and_renders(
    stream, field_id, snapshot_db, fake_retrieval_and_llm, monkeypatch,
):
    """已保存字段调试保留真实选版、入参默认值校验和落库上游引用读取。"""
    snapshot_db.session.add(ExtractionResult(
        file_id=_FILE_ID, field_id="basic", field_version=_VERSION,
        extracted_value="上游值", reason="已有结果", model_pages=[2],
    ))
    snapshot_db.session.commit()
    debug_date = "2026-12-01"
    request = ExtractionTestRequest(
        file_id=_FILE_ID, field_id=field_id, version=_VERSION,
        params={"date": debug_date},
    )
    if stream:
        from contextlib import asynccontextmanager
        from model import database

        @asynccontextmanager
        async def fake_session():
            yield snapshot_db.db

        monkeypatch.setattr(database, "get_session_factory", lambda: fake_session)
        response = await extraction_router.test_extraction_stream(request)
        chunks = [
            chunk.decode() if isinstance(chunk, bytes) else chunk
            async for chunk in response.body_iterator
        ]
        events = []
        for block in "".join(chunks).strip().split("\n\n"):
            lines = block.splitlines()
            events.append((
                next(line.removeprefix("event: ") for line in lines if line.startswith("event: ")),
                json.loads(next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))),
            ))
        assert not [data for event, data in events if event == "error"]
        assert events[-1][0] == "done"
        assert all(data["version"] == _VERSION for _, data in events)
        result = next(data for event, data in events if event == "result")
        resolved = next((data for event, data in events if event == "resolved_refs"), None)
    else:
        response = await extraction_router.test_extraction(request, snapshot_db.db)
        result = response.data
        assert result["version"] == _VERSION
        resolved = result["resolved_refs"]

    assert result["extracted_value"] == "抽取值"
    assert result["pages"] == [2]
    expected_keyword = {
        "advanced": "上游值",
        "param_basic": debug_date,
        "param_advanced": f"上游值@{debug_date}",
    }[field_id]
    assert all(keywords == [expected_keyword] for keywords in fake_retrieval_and_llm.keywords)
    assert fake_retrieval_and_llm.keywords
    field = fake_retrieval_and_llm.fields[field_id]
    _assert_rendered_metadata(field, snapshot_db.configs[field_id])
    assert field.search_config["keywords"] == [expected_keyword]
    assert "<field_result>" not in field.text_extract_prompt
    assert "<param>" not in field.text_extract_prompt
    if field_id != "param_basic":
        assert resolved["_resolved_refs"] == {"basic": "上游值"}
    if field_id != "advanced":
        # 调试未传 year，必须应用类型默认值，而非 files.input_params。
        assert field.text_system_prompt == "系统年度 2025"
        assert any("系统年度 2025" in prompt for prompt in fake_retrieval_and_llm.prompts)
    assert snapshot_db.session.scalar(select(ExtractionResult).where(
        ExtractionResult.field_id == field_id,
    )) is None
    _assert_original_configs_unchanged(snapshot_db)
