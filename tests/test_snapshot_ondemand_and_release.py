"""Bug 39 回归测试：快照按需加载、列投影、线程池解析与计算前释放只读事务。"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.mysql import LONGTEXT, TINYINT
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

import service.analysis_service as analysis_service
import service.extraction_service as extraction_service
import service.extraction_snapshot as extraction_snapshot
from model.tables import (
    AnalysisResult,
    AnalysisRule,
    AnalysisRuleVersion,
    ExtractionField,
    ExtractionFieldVersion,
    ExtractionResult,
    File,
    FileChunk,
    FileContent,
    FileTable,
)
from service.extraction_snapshot import (
    SnapshotRequirements,
    load_extraction_snapshot,
    resolve_snapshot_requirements,
)
from utils.concurrency import clear_limiters


@compiles(TINYINT, "sqlite")
def _compile_tinyint_for_sqlite(_type, _compiler, **_kwargs):
    return "INTEGER"


@compiles(LONGTEXT, "sqlite")
def _compile_longtext_for_sqlite(_type, _compiler, **_kwargs):
    return "TEXT"


class _PooledAsyncSessionAdapter:
    """包装真实 SQLAlchemy Session + QueuePool，保留真实事务与 rollback 过期语义。"""

    def __init__(self, session: Session):
        self._session = session

    async def execute(self, statement):
        return self._session.execute(statement)

    def add(self, value):
        self._session.add(value)

    async def commit(self):
        self._session.commit()

    async def rollback(self):
        self._session.rollback()

    def in_transaction(self) -> bool:
        return self._session.in_transaction()

    def expunge(self, instance):
        self._session.expunge(instance)

    def __contains__(self, instance) -> bool:
        return instance in self._session

    @property
    def is_active(self) -> bool:
        return self._session.is_active


@pytest.fixture
def pooled_db(tmp_path):
    """基于临时文件 SQLite + QueuePool 构建可观测连接借出与 SQL 语句的真实池。"""
    db_file = tmp_path / "bug39.sqlite"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=1,
        connect_args={"check_same_thread": False},
    )
    for model in (
        File,
        FileContent,
        FileTable,
        FileChunk,
        ExtractionField,
        ExtractionFieldVersion,
        ExtractionResult,
        AnalysisRule,
        AnalysisRuleVersion,
        AnalysisResult,
    ):
        model.__table__.create(engine)

    executed_sql: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sql.append(statement)

    middle_json = json.dumps(
        {
            "pdf_info": [
                {
                    "page_idx": 0,
                    "page_size": [600, 800],
                    "para_blocks": [
                        {
                            "type": "text",
                            "bbox": [1, 2, 3, 4],
                            "lines": [{"spans": [{"content": "合同金额为100万元"}]}],
                        }
                    ],
                }
            ]
        },
        ensure_ascii=False,
    )

    with Session(engine, expire_on_commit=False) as seed:
        seed.add(
            File(
                file_id="f_main",
                type_id="t_main",
                file_name="sample.pdf",
                progress="extracting",
                run_version=1,
                input_params={"year": "2026"},
            )
        )
        seed.add(
            FileContent(
                file_id="f_main",
                file_content="合同金额为100万元",
                page_mapping=[{"page_num": 1, "start_pos": 0, "end_pos": 10}],
                middle_json=middle_json,
            )
        )
        seed.add(
            FileTable(
                file_id="f_main",
                table_index=0,
                total_table=1,
                table_name="报价明细表",
                table_content="<table><tr><td>100</td></tr></table>",
                start_pos=0,
                end_pos=10,
                page_num=1,
            )
        )
        seed.add(
            FileChunk(
                file_id="f_main",
                chunk_id="c1",
                chunk_index=0,
                total_chunks=1,
                chunk_content="合同金额为100万元",
                start_pos=0,
                end_pos=10,
                page_num=1,
            )
        )
        seed.add(
            ExtractionField(
                field_id="f_text",
                type_id="t_main",
                field_name="金额",
                source_type="text",
                enabled=1,
                priority=1,
                search_type="context",
                search_config={"keywords": ["金额"], "max_results": 1},
                text_extract_prompt="提取 <search_result>金额</search_result>",
            )
        )
        seed.add(
            ExtractionField(
                field_id="f_table",
                type_id="t_main",
                field_name="报价",
                source_type="table",
                enabled=1,
                priority=2,
                table_name_pattern="报价",
                table_match_type="contains",
                table_match_keywords=["报价"],
                table_extract_prompt="提取 <search_result>报价</search_result>",
            )
        )
        seed.add(
            AnalysisRule(
                rule_id="r_judge",
                type_id="t_main",
                rule_name="金额合规",
                rule_type="judge",
                enabled=1,
                priority=1,
                depend_fields=["f_text"],
                expression="金额=<field_result>f_text</field_result>",
                system_prompt="判断金额是否合规",
            )
        )
        seed.add(
            ExtractionResult(
                file_id="f_main",
                field_id="f_text",
                field_version=1,
                extracted_value="100万元",
                reason="命中",
                source_refs={"金额": [{"text": "100万元", "page_num": 1}]},
            )
        )
        seed.commit()

    executed_sql.clear()
    clear_limiters()
    try:
        yield SimpleNamespace(engine=engine, pool=engine.pool, sql=executed_sql)
    finally:
        clear_limiters()
        engine.dispose()


# ── 1. resolve_snapshot_requirements 推导单测 ──────────────────


def test_resolve_requirements_empty_and_pure_vl():
    """空字段与纯 VL 字段（即使残留 search_type=vector_db）均不拉取任何快照表。"""
    assert resolve_snapshot_requirements([]) == SnapshotRequirements(
        need_content=False,
        need_page_mapping=False,
        need_page_projection=False,
        need_tables=False,
        need_chunks=False,
        need_vectors=False,
    )
    vl_fields = [
        SimpleNamespace(source_type="vl", search_type=None, search_config=None),
        SimpleNamespace(source_type="vl", search_type="vector_db", search_config={}),
    ]
    assert resolve_snapshot_requirements(vl_fields) == SnapshotRequirements(
        need_content=False,
        need_page_mapping=False,
        need_page_projection=False,
        need_tables=False,
        need_chunks=False,
        need_vectors=False,
    )


def test_resolve_requirements_by_source_and_search_type():
    """按 source_type / search_type / hybrid / include_middle_json 精确推导需求。"""
    table_only = [SimpleNamespace(source_type="table", search_type=None, search_config={})]
    assert resolve_snapshot_requirements(table_only) == SnapshotRequirements(
        need_content=False,
        need_page_mapping=True,
        need_page_projection=False,
        need_tables=True,
        need_chunks=False,
        need_vectors=False,
    )

    section_only = [SimpleNamespace(source_type="text", search_type="section", search_config={})]
    assert resolve_snapshot_requirements(section_only) == SnapshotRequirements(
        need_content=True,
        need_page_mapping=True,
        need_page_projection=False,
        need_tables=False,
        need_chunks=False,
        need_vectors=False,
    )

    keyword_and_table = [
        SimpleNamespace(source_type="text", search_type="context", search_config={}),
        SimpleNamespace(source_type="table", search_type=None, search_config={}),
    ]
    assert resolve_snapshot_requirements(keyword_and_table) == SnapshotRequirements(
        need_content=True,
        need_page_mapping=True,
        need_page_projection=False,
        need_tables=True,
        need_chunks=True,
        need_vectors=False,
    )

    page_only = [SimpleNamespace(source_type="text", search_type="page", search_config={})]
    assert resolve_snapshot_requirements(page_only).need_page_projection is True
    assert (
        resolve_snapshot_requirements(page_only, include_middle_json=False).need_page_projection
        is False
    )

    vec_only = [SimpleNamespace(source_type="text", search_type="vector_db", search_config={})]
    assert resolve_snapshot_requirements(vec_only) == SnapshotRequirements(
        need_content=True,
        need_page_mapping=True,
        need_page_projection=False,
        need_tables=False,
        need_chunks=True,
        need_vectors=True,
    )

    # hybrid 覆盖多通道，且与 advanced 字段组合时保留全部依赖数据
    hybrid_and_adv = [
        SimpleNamespace(
            source_type="text",
            search_type="hybrid",
            search_config={
                "items": [
                    {"source_type": "table", "method": "contains"},
                    {"source_type": "vl", "method": "vl_model"},
                    {"source_type": "text", "method": "page"},
                ]
            },
        ),
        SimpleNamespace(
            source_type="text",
            search_type="vector_db",
            is_advanced=1,
            depend_fields=["f1"],
            search_config={},
        ),
    ]
    assert resolve_snapshot_requirements(hybrid_and_adv) == SnapshotRequirements(
        need_content=True,
        need_page_mapping=True,
        need_page_projection=True,
        need_tables=True,
        need_chunks=True,
        need_vectors=True,
    )

    # 即使 hybrid 字段外层标了 vl，仍以 search_type == "hybrid" 优先（与执行器一致）
    hybrid_over_vl = [
        SimpleNamespace(
            source_type="vl",
            search_type="hybrid",
            search_config={"items": [{"source_type": "table"}]},
        )
    ]
    assert resolve_snapshot_requirements(hybrid_over_vl) == SnapshotRequirements(
        need_content=False,
        need_page_mapping=True,
        need_page_projection=False,
        need_tables=True,
        need_chunks=False,
        need_vectors=False,
    )


# ── 2. SQL 按需查询与列投影验证 ──────────────────────────────


@pytest.mark.asyncio
async def test_pure_vl_snapshot_executes_zero_content_table_chunk_queries(pooled_db):
    """纯 VL 配置加载快照时对 file_content/file_table/file_chunk 执行零次查询。"""
    reqs = resolve_snapshot_requirements([SimpleNamespace(source_type="vl", search_type=None)])
    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        snapshot = await load_extraction_snapshot(
            "f_main", session, "t_main", requirements=reqs, release_transaction=True
        )
    assert pooled_db.sql == []
    assert snapshot.content == ""
    assert snapshot.page_mapping == []
    assert snapshot.page_projection is None
    assert snapshot.tables == ()
    assert snapshot.chunks == ()
    assert pooled_db.pool.checkedout() == 0


@pytest.mark.asyncio
async def test_table_only_snapshot_loads_page_mapping_and_tables_only(pooled_db):
    """纯 table 类型仍保留 page_mapping 与 tables，但不查 file_chunk / middle_json / file_content。"""
    reqs = resolve_snapshot_requirements([SimpleNamespace(source_type="table", search_type=None)])
    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        snapshot = await load_extraction_snapshot(
            "f_main", session, "t_main", requirements=reqs, release_transaction=True
        )
    sql_lower = [s.lower() for s in pooled_db.sql]
    assert any("from file_content" in s for s in sql_lower)
    assert any("from file_table" in s for s in sql_lower)
    assert not any("from file_chunk" in s for s in sql_lower)
    assert all("middle_json" not in s for s in sql_lower)
    fc_sql = next(s for s in sql_lower if "from file_content" in s)
    assert "page_mapping" in fc_sql
    assert "file_content.file_content" not in fc_sql
    assert snapshot.page_mapping == [{"page_num": 1, "start_pos": 0, "end_pos": 10}]
    assert len(snapshot.tables) == 1
    assert snapshot.tables[0].table_name == "报价明细表"
    assert snapshot.chunks == ()
    assert snapshot.page_projection is None


@pytest.mark.asyncio
async def test_keyword_and_table_snapshot_skips_middle_json(pooled_db):
    """仅含 keyword(context) + table 时显式列投影，绝不拉取 middle_json。"""
    reqs = resolve_snapshot_requirements(
        [
            SimpleNamespace(source_type="text", search_type="context", search_config={}),
            SimpleNamespace(source_type="table", search_type=None, search_config={}),
        ]
    )
    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        snapshot = await load_extraction_snapshot(
            "f_main", session, "t_main", requirements=reqs, release_transaction=True
        )
    sql_lower = [s.lower() for s in pooled_db.sql]
    assert all("middle_json" not in s for s in sql_lower)
    fc_sql = next(s for s in sql_lower if "from file_content" in s)
    assert "file_content.file_content" in fc_sql
    assert "file_content.page_mapping" in fc_sql
    assert snapshot.content == "合同金额为100万元"
    assert snapshot.page_mapping == [{"page_num": 1, "start_pos": 0, "end_pos": 10}]
    assert snapshot.page_projection is None
    assert len(snapshot.tables) == 1
    assert len(snapshot.chunks) == 1


@pytest.mark.asyncio
async def test_page_projection_runs_in_worker_thread_and_vector_loads_after_release(
    pooled_db, monkeypatch
):
    """page_projection 卸载到线程池；Milvus 向量拉取前已归还数据库连接。"""
    main_tid = threading.get_ident()
    observed = {}

    orig_build = extraction_snapshot.build_page_projection

    def spy_build(raw_middle_json):
        observed["build_tid"] = threading.get_ident()
        return orig_build(raw_middle_json)

    async def spy_load_vectors(file_id, chunks):
        observed["checkedout_during_milvus"] = pooled_db.pool.checkedout()
        observed["chunk_count"] = len(chunks)
        return "FAKE_VEC_INDEX"

    monkeypatch.setattr(extraction_snapshot, "build_page_projection", spy_build)
    monkeypatch.setattr(extraction_snapshot, "load_file_vector_index", spy_load_vectors)

    reqs = resolve_snapshot_requirements(
        [
            SimpleNamespace(source_type="text", search_type="page", search_config={}),
            SimpleNamespace(source_type="text", search_type="vector_db", search_config={}),
        ]
    )
    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        snapshot = await load_extraction_snapshot(
            "f_main", session, "t_main", requirements=reqs, release_transaction=True
        )

    assert observed["build_tid"] != main_tid
    assert observed["checkedout_during_milvus"] == 0
    assert observed["chunk_count"] == 1
    assert snapshot.vector_index == "FAKE_VEC_INDEX"
    assert snapshot.page_projection is not None
    assert pooled_db.pool.checkedout() == 0


# ── 3. E04 回归：计算等待期间连接池 checkedout == 0 ──────────────


@pytest.mark.asyncio
async def test_run_analysis_releases_connection_before_compute(pooled_db, monkeypatch):
    """run_analysis 进入 LLM/WebSearch 等待期间 pool.checkedout() 必须为 0。"""
    observed = {}

    async def fake_chat(prompt, **kwargs):
        observed["checkedout_during_llm"] = pooled_db.pool.checkedout()
        await asyncio.sleep(0.05)
        return json.dumps({"result": "合规", "reason": "ok"}, ensure_ascii=False)

    async def fake_upsert_analysis(session, **values):
        from model.tables import AnalysisResult

        session.add(
            AnalysisResult(
                file_id=values["file_id"],
                rule_id=values["rule_id"],
                rule_version=values.get("rule_version"),
                result_value=values.get("result_value"),
                input_values=values.get("input_values"),
                reason=values.get("reason"),
                source_refs=values.get("source_refs"),
                token_usage=values.get("token_usage"),
                run_version=values.get("run_version", 0),
            )
        )

    monkeypatch.setattr(analysis_service, "chat_completion", fake_chat)
    monkeypatch.setattr(analysis_service, "upsert_analysis_result", fake_upsert_analysis)

    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        summary = await analysis_service.run_analysis(
            "f_main", session, run_version=1, emit_stage_done=False
        )

    assert observed["checkedout_during_llm"] == 0
    assert summary["succeeded"] == 1
    assert summary["failed"] == 0
    assert pooled_db.pool.checkedout() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["run_extraction", "run_extraction_stream"])
async def test_run_extraction_releases_connection_before_compute(stream, pooled_db, monkeypatch):
    """run_extraction / run_extraction_stream 进入 LLM 等待期间 pool.checkedout() 必须为 0。"""
    checkedout_samples: list[int] = []

    async def fake_chat(prompt, **kwargs):
        checkedout_samples.append(pooled_db.pool.checkedout())
        await asyncio.sleep(0.05)
        return json.dumps({"value": "100万元", "reason": "ok", "pages": [1]}, ensure_ascii=False)

    async def fake_upsert_extraction(session, **values):
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        from model.tables import ExtractionResult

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

    monkeypatch.setattr(extraction_service, "chat_completion", fake_chat)
    monkeypatch.setattr(extraction_service, "upsert_extraction_result", fake_upsert_extraction)

    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        if stream:
            items = [
                item
                async for item in extraction_service.run_extraction_stream(
                    "f_main", session, run_version=1
                )
            ]
            assert len(items) == 2
            assert all(item["success"] for item in items)
        else:
            summary = await extraction_service.run_extraction(
                "f_main", session, run_version=1, emit_stage_done=False
            )
            assert summary["succeeded"] == 2
            assert summary["failed"] == 0

    assert checkedout_samples
    assert all(count == 0 for count in checkedout_samples)
    assert pooled_db.pool.checkedout() == 0


@pytest.mark.asyncio
async def test_run_extraction_zero_enabled_fields_releases_before_callback(pooled_db, monkeypatch):
    """0 启用字段时也要在 stage_done 回调前归还数据库连接。"""
    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        raw.add(
            File(
                file_id="f_empty",
                type_id="t_empty",
                file_name="empty.pdf",
                progress="extracting",
                run_version=1,
            )
        )
        raw.commit()

    pooled_db.sql.clear()
    observed = {}

    async def spy_callback(*args, **kwargs):
        observed["checkedout_during_callback"] = pooled_db.pool.checkedout()

    monkeypatch.setattr(extraction_service, "notify_callback", spy_callback)

    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        summary = await extraction_service.run_extraction(
            "f_empty", session, callback_url="http://cb.invalid", run_version=1
        )

    assert summary["total"] == 0
    assert observed["checkedout_during_callback"] == 0
    assert pooled_db.pool.checkedout() == 0
    sql_lower = [s.lower() for s in pooled_db.sql]
    assert not any("from file_content" in s for s in sql_lower)
    assert not any("from file_table" in s for s in sql_lower)
    assert not any("from file_chunk" in s for s in sql_lower)


@pytest.mark.asyncio
async def test_debug_stream_releases_connection_and_detaches_orm_field(pooled_db, monkeypatch):
    """test_field_extraction_stream 对 ORM ExtractionField 先脱离会话再释放事务，计算期间 checkedout == 0。"""
    observed = {}

    async def fake_chat_stream(prompt, **kwargs):
        observed["checkedout_during_llm"] = pooled_db.pool.checkedout()
        await asyncio.sleep(0.05)
        yield {
            "type": "content",
            "content": json.dumps({"value": "100万元", "reason": "ok", "pages": [1]}, ensure_ascii=False),
        }

    monkeypatch.setattr(extraction_service, "chat_completion_stream_events", fake_chat_stream)

    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        orm_field = raw.execute(
            select(ExtractionField).where(ExtractionField.field_id == "f_text")
        ).scalar_one()
        pooled_db.sql.clear()
        events = [
            evt
            async for evt in extraction_service.test_field_extraction_stream(
                "f_main", orm_field, session
            )
        ]

    assert observed["checkedout_during_llm"] == 0
    assert events[-1]["event"] == "done"
    assert not [e for e in events if e["event"] == "error"]
    sql_lower = [s.lower() for s in pooled_db.sql]
    assert all("middle_json" not in s for s in sql_lower)
    assert pooled_db.pool.checkedout() == 0


@pytest.mark.asyncio
async def test_debug_stream_page_uses_thread_and_releases_before_parse(pooled_db, monkeypatch):
    """调试流 page 检索在 build_page_projection 之前释放连接并在工作线程执行解析。"""
    main_tid = threading.get_ident()
    observed = {}

    orig_build = extraction_service.build_page_projection

    def spy_build(raw_middle_json):
        observed["build_tid"] = threading.get_ident()
        observed["checkedout_during_build"] = pooled_db.pool.checkedout()
        return orig_build(raw_middle_json)

    async def fake_chat_stream(prompt, **kwargs):
        observed["checkedout_during_llm"] = pooled_db.pool.checkedout()
        yield {
            "type": "content",
            "content": json.dumps({"value": "100万元", "reason": "ok", "pages": [1]}, ensure_ascii=False),
        }

    monkeypatch.setattr(extraction_service, "build_page_projection", spy_build)
    monkeypatch.setattr(extraction_service, "chat_completion_stream_events", fake_chat_stream)

    field = SimpleNamespace(
        field_id="f_page",
        field_name="页提取",
        source_type="text",
        search_type="page",
        search_config={"page_range": "1"},
        text_system_prompt="",
        text_extract_prompt="提取 <search_result>page_content</search_result>",
        use_llm=1,
        is_advanced=0,
        version=1,
    )

    with Session(pooled_db.engine, expire_on_commit=False) as raw:
        session = _PooledAsyncSessionAdapter(raw)
        events = [
            evt
            async for evt in extraction_service.test_field_extraction_stream(
                "f_main", field, session
            )
        ]

    assert observed["build_tid"] != main_tid
    assert observed["checkedout_during_build"] == 0
    assert observed["checkedout_during_llm"] == 0
    assert events[-1]["event"] == "done"
    assert not [e for e in events if e["event"] == "error"]
