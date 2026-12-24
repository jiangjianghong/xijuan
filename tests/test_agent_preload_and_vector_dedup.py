"""Bug 50：Agent 文件预加载批量化、跳过 middle_json/config_snapshot、sections 缓存与单次向量化测试。"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from model.tables import (
    AgentConversation,
    AgentConversationAttachment,
    AgentConversationEvent,
    File as FileModel,
    FileChunk,
    FileContent,
    FileTable,
)
from service import agent_conversation_service as conv_store
from service import extraction_snapshot as snapshot_module
from service.extraction_snapshot import ChunkRow, FileExtractionSnapshot
from utils.config import AgentConfig, MilvusConfig
from utils.milvus_client import OUTPUT_FIELDS
from xijuan_agent import agent as agent_module
from xijuan_agent import router as router_module
from xijuan_agent import tools as tools_module
from xijuan_agent.skills import LoadedSkill, SkillMetadata


def _make_runtime_config(*, score_ratio: float = 0.0, ann_nprobe: int = 64):
    return SimpleNamespace(
        agent=AgentConfig(
            base_url="http://agent.test/v1",
            model="test-model",
            max_rounds=4,
            context_max_tokens=24000,
            context_compress_threshold=20000,
        ),
        agent_helper=None,
        milvus=MilvusConfig(score_ratio=score_ratio, ann_nprobe=ann_nprobe),
    )


def _make_skill(name: str, allowed_tools: list[str]) -> LoadedSkill:
    return LoadedSkill(
        metadata=SkillMetadata(name, f"{name} 测试技能"),
        body="测试正文",
        allowed_tools=tuple(allowed_tools),
        content_hash="hash-" + name,
    )


@pytest.fixture
def async_sqlite_env():
    """创建隔离的内存 SQLite 测试库并记录全部 SQL（使用真实 SQLAlchemy Result 与事务语义）。"""
    sql_log: list[str] = []
    engine = create_engine("sqlite://")

    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE files (
                file_id VARCHAR(64) PRIMARY KEY,
                type_id VARCHAR(64) NOT NULL DEFAULT 'default',
                file_name VARCHAR(512) NOT NULL,
                file_size INTEGER DEFAULT 0,
                parser VARCHAR(32),
                mineru_task_id VARCHAR(128),
                mineru_task_fingerprint VARCHAR(64),
                input_params JSON,
                config_snapshot JSON,
                create_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                start_parsing_time DATETIME,
                end_parsing_time DATETIME,
                start_tableing_time DATETIME,
                end_tableing_time DATETIME,
                start_chunking_time DATETIME,
                end_chunking_time DATETIME,
                start_embedding_time DATETIME,
                end_embedding_time DATETIME,
                start_extracting_time DATETIME,
                end_extracting_time DATETIME,
                start_analyzing_time DATETIME,
                end_analyzing_time DATETIME,
                progress VARCHAR(32) DEFAULT 'parsing',
                retry_from_stage VARCHAR(32),
                last_stable_progress VARCHAR(32),
                lease_owner VARCHAR(128),
                lease_expires_at DATETIME,
                run_version INTEGER NOT NULL DEFAULT 0,
                parsing_substage VARCHAR(32),
                error TEXT,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """))
        conn.execute(text("""
            CREATE TABLE file_content (
                file_id VARCHAR(64) PRIMARY KEY,
                file_content TEXT NOT NULL,
                middle_json TEXT,
                page_mapping JSON
            )
        """))
        conn.execute(text("""
            CREATE TABLE file_table (
                file_id VARCHAR(64) NOT NULL,
                table_index INTEGER NOT NULL,
                total_table INTEGER DEFAULT 0,
                table_name VARCHAR(500) DEFAULT '',
                table_content TEXT NOT NULL,
                start_pos INTEGER DEFAULT 0,
                end_pos INTEGER DEFAULT 0,
                page_num VARCHAR(20) DEFAULT '',
                PRIMARY KEY (file_id, table_index)
            )
        """))
        conn.execute(text("""
            CREATE TABLE file_chunk (
                file_id VARCHAR(64) NOT NULL,
                chunk_id VARCHAR(64) NOT NULL,
                chunk_index INTEGER DEFAULT 0,
                total_chunks INTEGER DEFAULT 0,
                chunk_content TEXT NOT NULL,
                start_pos INTEGER DEFAULT 0,
                end_pos INTEGER DEFAULT 0,
                page_num VARCHAR(20) DEFAULT '',
                PRIMARY KEY (file_id, chunk_id)
            )
        """))
    AgentConversation.__table__.create(engine)
    AgentConversationEvent.__table__.create(engine)
    AgentConversationAttachment.__table__.create(engine)

    @event.listens_for(engine, "before_cursor_execute")
    def _record_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
        sql_log.append(statement)

    class SessionAdapter:
        def __init__(self):
            self._session = Session(engine)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            self._session.close()

        def add(self, row):
            self._session.add(row)

        def add_all(self, rows):
            self._session.add_all(rows)

        async def execute(self, statement):
            return self._session.execute(statement)

        async def scalar(self, statement):
            return self._session.scalar(statement)

        async def get(self, model, key):
            return self._session.get(model, key)

        async def commit(self):
            self._session.commit()

        async def rollback(self):
            self._session.rollback()

        def in_transaction(self):
            return self._session.in_transaction()

    try:
        yield SessionAdapter, sql_log
    finally:
        engine.dispose()


async def _seed_files(factory, count: int, *, include_incomplete_at: int | None = None) -> list[str]:
    file_ids = [f"file-{i:02d}" for i in range(count)]
    async with factory() as session:
        for i, fid in enumerate(file_ids):
            progress = "parsing" if include_incomplete_at == i else "complete"
            session.add(
                FileModel(
                    file_id=fid,
                    type_id="default",
                    file_name=f"合同_{i:02d}.pdf",
                    progress=progress,
                    input_params={"year": "2026"},
                    config_snapshot={"huge_config": "X" * 500},
                )
            )
            session.add(
                FileContent(
                    file_id=fid,
                    file_content=f"# 1 总则\n文件 {fid} 第一页正文。\n\n# 2 付款条款\n付款期限为 {20 + i} 日。",
                    middle_json='{"pdf_info": [{"huge_tree": "Y"}]}',
                    page_mapping=[
                        {"page_num": 1, "start_pos": 0},
                        {"page_num": 2, "start_pos": 20},
                    ],
                )
            )
            session.add(
                FileTable(
                    file_id=fid,
                    table_index=0,
                    total_table=1,
                    table_name=f"费用表_{i:02d}",
                    table_content="<table><tr><td>100</td></tr></table>",
                    start_pos=0,
                    end_pos=10,
                    page_num="1",
                )
            )
            session.add(
                FileChunk(
                    file_id=fid,
                    chunk_id=f"{fid}-c0",
                    chunk_index=0,
                    total_chunks=1,
                    chunk_content=f"文件 {fid} 分块内容，付款期限 {20 + i} 日。",
                    start_pos=0,
                    end_pos=20,
                    page_num="1",
                )
            )
        await session.commit()
    return file_ids


@pytest.mark.asyncio
async def test_router_and_agent_preload_20_files_batch_sql_skips_heavy_columns(
    monkeypatch, async_sqlite_env
):
    factory, sql_log = async_sqlite_env
    file_ids = await _seed_files(factory, 20)

    monkeypatch.setattr(router_module, "get_session_factory", lambda: factory)
    monkeypatch.setattr("model.database.get_session_factory", lambda: factory)
    monkeypatch.setattr(conv_store, "get_session_factory", lambda: factory)

    runtime_cfg = _make_runtime_config()
    monkeypatch.setattr(router_module, "get_config", lambda: runtime_cfg)
    monkeypatch.setattr(agent_module, "get_config", lambda: runtime_cfg)

    async def _no_title(_questions):
        return None

    async def _zero_active():
        return 0

    async def _fake_begin_turn(_cid, _q, *, new_conversation_id=None, turn_id=None, **_kwargs):
        return {
            "conversation_id": new_conversation_id or "conv-1",
            "turn_id": turn_id or "turn-1",
            "title": "新对话",
            "generate_title": False,
            "question_count": 1,
            "title_questions": [],
        }

    async def _fake_model_state(_cid):
        return {"messages": [], "enabled_skills": []}

    async def _noop(*_args, **_kwargs):
        return None

    async def _fake_heartbeat(*_args, **_kwargs):
        return None

    monkeypatch.setattr(conv_store, "_request_title", _no_title)
    monkeypatch.setattr(conv_store, "count_active_sessions", _zero_active)
    monkeypatch.setattr(conv_store, "begin_turn", _fake_begin_turn)
    monkeypatch.setattr(conv_store, "get_model_state", _fake_model_state)
    monkeypatch.setattr(conv_store, "append_event", _noop)
    monkeypatch.setattr(conv_store, "append_events_batch", _noop)
    monkeypatch.setattr(conv_store, "turn_lease_heartbeat", _fake_heartbeat)
    monkeypatch.setattr(conv_store, "release_turn_lease", _noop)
    monkeypatch.setattr(conv_store, "touch_conversation_updated_at", _noop)

    async def fake_turn(_messages, _cfg, *, round_number, tool_schemas):
        yield {
            "type": "turn_complete",
            "round": round_number,
            "message": {"role": "assistant", "content": "已完成核对。"},
        }

    monkeypatch.setattr(agent_module, "_stream_turn", fake_turn)

    sql_log.clear()
    response = await router_module.run_agent_stream(
        router_module.AgentRunRequest(file_ids=file_ids, question="请汇总 20 份合同")
    )
    events = [
        router_module._parse_sse_event(chunk)
        async for chunk in response.body_iterator
    ]
    events = [ev for ev in events if ev]
    assert any(ev["type"] == "context_ready" for ev in events)
    assert any(ev["type"] == "done" for ev in events)

    preload_sqls = [
        sql for sql in sql_log
        if any(
            marker in sql.lower()
            for marker in ("from files", "from file_content", "from file_table", "from file_chunk")
        )
    ]
    # 预期恰好 4 条：files(5列) + file_content(3列) + file_table + file_chunk
    assert len(preload_sqls) <= 6, preload_sqls
    assert sum(1 for sql in preload_sqls if "from files" in sql.lower()) == 1
    assert sum(1 for sql in preload_sqls if "from file_content" in sql.lower()) == 1
    assert sum(1 for sql in preload_sqls if "from file_table" in sql.lower()) == 1
    assert sum(1 for sql in preload_sqls if "from file_chunk" in sql.lower()) == 1
    for sql in preload_sqls:
        lower = sql.lower()
        assert "middle_json" not in lower, sql
        assert "config_snapshot" not in lower, sql


@pytest.mark.asyncio
async def test_load_agent_file_contexts_releases_transaction_and_handles_errors(
    async_sqlite_env,
):
    factory, sql_log = async_sqlite_env
    file_ids = await _seed_files(factory, 20, include_incomplete_at=5)
    complete_ids = [fid for i, fid in enumerate(file_ids) if i != 5]

    sql_log.clear()
    async with factory() as session:
        contexts, err = await agent_module.load_agent_file_contexts(complete_ids, session)
        assert err is None
        assert len(contexts) == 19
        # 读完立即归还连接（释放只读事务）
        assert not session.in_transaction()
        for ctx in contexts.values():
            assert ctx.snapshot.page_projection is None
            assert ctx.snapshot.vector_index is None
            assert ctx.snapshot.page_contents == {}
            assert not hasattr(ctx, "vector_index")
            assert len(ctx.snapshot.tables) == 1
            assert len(ctx.snapshot.chunks) == 1

    assert len([s for s in sql_log if s.lstrip().upper().startswith("SELECT")]) == 4
    for sql in sql_log:
        assert "middle_json" not in sql.lower()
        assert "config_snapshot" not in sql.lower()

    # 未完成文件与不存在文件早退时同样释放只读事务
    async with factory() as session:
        contexts, err = await agent_module.load_agent_file_contexts(file_ids, session)
        assert contexts == {}
        assert err == "文件尚未处理完成：合同_05.pdf"
        assert not session.in_transaction()

    async with factory() as session:
        contexts, err = await agent_module.load_agent_file_contexts(["missing-id"], session)
        assert contexts == {}
        assert err == "文件不存在：missing-id"
        assert not session.in_transaction()


@pytest.mark.asyncio
async def test_load_extraction_snapshot_include_middle_json_false_skips_column_and_projection(
    monkeypatch, async_sqlite_env
):
    factory, sql_log = async_sqlite_env
    file_ids = await _seed_files(factory, 1)
    projection_calls = 0

    def fake_projection(_middle_json):
        nonlocal projection_calls
        projection_calls += 1
        return [{"page_num": 1, "text": "x"}]

    monkeypatch.setattr(snapshot_module, "build_page_projection", fake_projection)

    sql_log.clear()
    async with factory() as session:
        snap = await snapshot_module.load_extraction_snapshot(
            file_ids[0],
            session,
            include_middle_json=False,
            release_transaction=True,
        )
        assert not session.in_transaction()

    assert snap.page_projection is None
    assert projection_calls == 0
    assert all("middle_json" not in sql.lower() for sql in sql_log)


@pytest.mark.asyncio
async def test_parse_sections_once_and_split_md_by_pages_lazy_in_worker_thread(
    monkeypatch, async_sqlite_env
):
    factory, _sql_log = async_sqlite_env
    file_ids = await _seed_files(factory, 2)
    monkeypatch.setattr("model.database.get_session_factory", lambda: factory)
    monkeypatch.setattr(agent_module, "get_config", lambda: _make_runtime_config())

    skill = _make_skill("doc-skill", ["list_sections", "read_section", "search_page"])
    monkeypatch.setattr(agent_module, "discover_skills", lambda: [skill.metadata])

    orig_parse = agent_module.parse_sections
    orig_split = tools_module.split_md_by_pages
    parse_calls: list[tuple[str, int]] = []
    split_calls: list[tuple[str, int]] = []
    main_thread_id = threading.get_ident()

    def counted_parse(content: str):
        parse_calls.append((content[:12], threading.get_ident()))
        return orig_parse(content)

    def counted_split(md: str, page_mapping):
        split_calls.append((md[:12], threading.get_ident()))
        return orig_split(md, page_mapping)

    monkeypatch.setattr(agent_module, "parse_sections", counted_parse)
    monkeypatch.setattr(tools_module, "parse_sections", counted_parse)
    monkeypatch.setattr(tools_module, "split_md_by_pages", counted_split)

    async def fake_turn(_messages, _cfg, *, round_number, tool_schemas):
        if round_number == 1:
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-list",
                        "function": {
                            "name": "list_sections",
                            "arguments": json.dumps({"file_ids": file_ids}),
                        },
                    },
                    {
                        "id": "call-read",
                        "function": {
                            "name": "read_section",
                            "arguments": json.dumps({"file_id": file_ids[0], "section_index": 1}),
                        },
                    },
                ],
            }
        elif round_number == 2:
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-page-1",
                        "function": {
                            "name": "search_page",
                            "arguments": json.dumps({"file_ids": [file_ids[0]], "page_range": "1-2"}),
                        },
                    },
                    {
                        "id": "call-page-2",
                        "function": {
                            "name": "search_page",
                            "arguments": json.dumps({"file_ids": [file_ids[0]], "page_range": "2"}),
                        },
                    },
                ],
            }
        else:
            msg = {"role": "assistant", "content": "已完成。"}
        yield {"type": "turn_complete", "round": round_number, "message": msg}

    monkeypatch.setattr(agent_module, "_stream_turn", fake_turn)

    events = [
        ev
        async for ev in agent_module.iter_agent_events(
            file_ids, "读取章节与页码", [], [skill]
        )
    ]
    assert events[-1]["type"] == "done"
    # 提问 context_ready + list_sections + read_section -> 每文件仅 parse_sections 1 次
    assert len(parse_calls) == 2
    assert all(tid != main_thread_id for _, tid in parse_calls)

    # search_page 仅对 file_ids[0] 切分 1 次，第二次复用缓存，且在工作线程执行
    assert len(split_calls) == 1
    assert split_calls[0][1] != main_thread_id

    page_results = [
        json.loads(ev["content"])
        for ev in events
        if ev["type"] == "tool_result" and ev["name"] == "search_page"
    ]
    assert len(page_results) == 2
    assert page_results[0]["pages"]
    assert any("付款期限" in p["content"] for p in page_results[1]["pages"])


@pytest.mark.asyncio
async def test_search_vector_db_embeds_once_and_matches_per_file_ranking(monkeypatch):
    monkeypatch.setattr(tools_module, "get_config", lambda: _make_runtime_config(score_ratio=0.9))
    files: dict[str, tools_module.AgentFileContext] = {}
    for i in range(20):
        fid = f"file-{i:02d}"
        chunks = (
            ChunkRow(f"{fid}-p0", 0, f"{fid} 父块0", 0, 10, "1"),
            ChunkRow(f"{fid}-p1", 1, f"{fid} 父块1", 11, 20, "2"),
        )
        snap = FileExtractionSnapshot(
            file_id=fid,
            type_id="default",
            content="正文",
            page_mapping=[],
            page_contents={},
            tables=(),
            chunks=chunks,
        )
        files[fid] = tools_module.AgentFileContext(fid, f"文档_{i:02d}.pdf", snap)

    embed_calls: list[list[str]] = []

    async def fake_embeddings(texts: list[str]):
        embed_calls.append(list(texts))
        return [[0.1, 0.2, 0.3] for _ in texts]

    all_hits = []
    for i in range(20):
        fid = f"file-{i:02d}"
        # 同一父块存在高低两条子块 + 一条孤儿向量
        all_hits.append(SimpleNamespace(distance=0.50 + i * 0.02, entity={
            "chunk_id": f"{fid}-s0", "file_id": fid, "parent_chunk_id": f"{fid}-p0",
            "chunk_index": 0, "total_chunks": 2, "chunk_content": "s0",
            "start_pos": 0, "end_pos": 5, "page_num": "1",
        }))
        all_hits.append(SimpleNamespace(distance=0.40 + i * 0.02, entity={
            "chunk_id": f"{fid}-s1", "file_id": fid, "parent_chunk_id": f"{fid}-p0",
            "chunk_index": 1, "total_chunks": 2, "chunk_content": "s1",
            "start_pos": 0, "end_pos": 5, "page_num": "1",
        }))
        all_hits.append(SimpleNamespace(distance=0.45 + i * 0.02, entity={
            "chunk_id": f"{fid}-s2", "file_id": fid, "parent_chunk_id": f"{fid}-p1",
            "chunk_index": 2, "total_chunks": 2, "chunk_content": "s2",
            "start_pos": 11, "end_pos": 15, "page_num": "2",
        }))
        all_hits.append(SimpleNamespace(distance=0.99, entity={
            "chunk_id": f"{fid}-orphan", "file_id": fid, "parent_chunk_id": "missing-parent",
            "chunk_index": 3, "total_chunks": 2, "chunk_content": "orphan",
            "start_pos": 0, "end_pos": 1, "page_num": "1",
        }))

    batch_search_calls: list[dict] = []

    class FakeCollection:
        def search(self, **kwargs):
            batch_search_calls.append(kwargs)
            sorted_hits = sorted(all_hits, key=lambda h: h.distance, reverse=True)
            return [sorted_hits[: kwargs["limit"]]]

    class FakeMilvusClient:
        def _live_config(self):
            return SimpleNamespace(metric_type="COSINE", rpc_timeout=5, consistency_level="Bounded")

        def _run_with_collection(self, operation):
            return operation(FakeCollection())

    async def fake_run_executor(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(tools_module, "get_embeddings", fake_embeddings)
    monkeypatch.setattr(tools_module, "get_milvus_client", lambda: FakeMilvusClient())
    monkeypatch.setattr(tools_module, "run_in_milvus_executor", fake_run_executor)

    context = tools_module.AgentToolContext(files=files)
    top_k = 5
    output = await tools_module.execute_tool(
        "search_vector_db",
        {"file_ids": list(files.keys()), "query_text": "  付款期限  ", "top_k": top_k},
        context,
    )
    payload = json.loads(output.content)

    # 严格只调用 1 次 embedding、1 次批量 Milvus search
    assert embed_calls == [["付款期限"]]
    assert len(batch_search_calls) == 1
    call = batch_search_calls[0]
    assert call["output_fields"] == OUTPUT_FIELDS
    assert call["limit"] == max(top_k * 8 * 20, 64)
    for fid in files:
        assert f'"{fid}"' in call["expr"]
    assert payload["errors"] == []

    # 与逐文件检索 + _rank_ann_parent_hits + _merge_ranked 结果完全等价
    expected_rows = []
    for item in files.values():
        file_hits = [
            {field: h.entity.get(field) for field in OUTPUT_FIELDS} | {"score": h.distance}
            for h in all_hits
            if h.entity["file_id"] == item.file_id
        ]
        parents = {c.chunk_id: c for c in item.snapshot.chunks}
        ranked = tools_module._rank_ann_parent_hits(
            file_hits, parents, score_threshold=None, score_ratio=0.9, limit=top_k
        )
        for pid, score in ranked:
            expected_rows.append(
                tools_module._tag_source(
                    item, tools_module._parent_hit_row(parents[pid], "付款期限", score)
                )
            )
    expected = tools_module._merge_ranked(expected_rows, top_k)
    assert payload["results"] == expected


@pytest.mark.asyncio
async def test_search_vector_db_batch_truncation_fallback_still_embeds_once(monkeypatch):
    monkeypatch.setattr(tools_module, "get_config", lambda: _make_runtime_config())
    files = {
        "f1": tools_module.AgentFileContext(
            "f1",
            "大文件.pdf",
            FileExtractionSnapshot(
                file_id="f1",
                type_id="default",
                content="",
                page_mapping=[],
                page_contents={},
                tables=(),
                chunks=(ChunkRow("f1-p0", 0, "f1父块", 0, 10, "1"),),
            ),
        ),
        "f2": tools_module.AgentFileContext(
            "f2",
            "小文件.pdf",
            FileExtractionSnapshot(
                file_id="f2",
                type_id="default",
                content="",
                page_mapping=[],
                page_contents={},
                tables=(),
                chunks=(ChunkRow("f2-p0", 0, "f2父块", 0, 10, "1"),),
            ),
        ),
    }

    embed_calls = 0

    async def fake_embeddings(texts: list[str]):
        nonlocal embed_calls
        embed_calls += 1
        return [[0.5, 0.5] for _ in texts]

    # f1 的 128 个重复子块占满 batch_limit=128，把 f2 挤出批量窗口
    f1_hits = [
        SimpleNamespace(
            distance=0.95 - idx * 0.0001,
            entity={
                "chunk_id": f"f1-s{idx}",
                "file_id": "f1",
                "parent_chunk_id": "f1-p0",
                "chunk_index": idx,
                "total_chunks": 128,
                "chunk_content": "dup",
                "start_pos": 0,
                "end_pos": 1,
                "page_num": "1",
            },
        )
        for idx in range(128)
    ]
    f2_hit = {
        "chunk_id": "f2-s0",
        "file_id": "f2",
        "parent_chunk_id": "f2-p0",
        "chunk_index": 0,
        "total_chunks": 1,
        "chunk_content": "f2 hit",
        "start_pos": 0,
        "end_pos": 1,
        "page_num": "1",
        "score": 0.70,
    }
    asearch_files: list[str] = []

    class FakeCollection:
        def search(self, **kwargs):
            return [f1_hits[: kwargs["limit"]]]

    class FakeMilvusClient:
        def _live_config(self):
            return SimpleNamespace(metric_type="COSINE", rpc_timeout=5, consistency_level="Bounded")

        def _run_with_collection(self, operation):
            return operation(FakeCollection())

        async def asearch(self, **kwargs):
            asearch_files.append(kwargs["file_id"])
            if kwargs["file_id"] == "f2":
                return [f2_hit]
            return []

    async def fake_run_executor(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(tools_module, "get_embeddings", fake_embeddings)
    monkeypatch.setattr(tools_module, "get_milvus_client", lambda: FakeMilvusClient())
    monkeypatch.setattr(tools_module, "run_in_milvus_executor", fake_run_executor)

    context = tools_module.AgentToolContext(files=files)
    output = await tools_module.execute_tool(
        "search_vector_db",
        {"file_ids": ["f1", "f2"], "query_text": "保证金", "top_k": 8},
        context,
    )
    payload = json.loads(output.content)

    assert embed_calls == 1
    assert set(asearch_files) == {"f1", "f2"}
    assert payload["errors"] == []
    assert {r["file_id"] for r in payload["results"]} == {"f1", "f2"}


@pytest.mark.asyncio
async def test_search_vector_db_stub_client_reuses_single_embedding_and_isolates_errors(monkeypatch):
    monkeypatch.setattr(tools_module, "get_config", lambda: _make_runtime_config())
    files = {
        "ok-1": tools_module.AgentFileContext(
            "ok-1",
            "ok1.pdf",
            FileExtractionSnapshot(
                file_id="ok-1", type_id="default", content="", page_mapping=[],
                page_contents={}, tables=(), chunks=(ChunkRow("ok-1-p0", 0, "有效内容", 0, 4, "1"),),
            ),
        ),
        "bad-2": tools_module.AgentFileContext(
            "bad-2",
            "bad2.pdf",
            FileExtractionSnapshot(
                file_id="bad-2", type_id="default", content="", page_mapping=[],
                page_contents={}, tables=(), chunks=(ChunkRow("bad-2-p0", 0, "失败文件", 0, 4, "1"),),
            ),
        ),
    }
    embed_calls = 0
    seen_vectors: list[list[float]] = []

    async def fake_embeddings(texts: list[str]):
        nonlocal embed_calls
        embed_calls += 1
        return [[0.25, 0.75] for _ in texts]

    class StubMilvusClient:
        async def asearch(self, *, query_vector, top_k, file_id, score_threshold):
            seen_vectors.append(query_vector)
            if file_id == "bad-2":
                raise RuntimeError("Milvus 分片异常")
            return [{"parent_chunk_id": "ok-1-p0", "score": 0.88}]

    async def fake_run_executor(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(tools_module, "get_embeddings", fake_embeddings)
    monkeypatch.setattr(tools_module, "get_milvus_client", lambda: StubMilvusClient())
    monkeypatch.setattr(tools_module, "run_in_milvus_executor", fake_run_executor)

    context = tools_module.AgentToolContext(files=files)
    output = await tools_module.execute_tool(
        "search_vector_db",
        {"file_ids": ["ok-1", "bad-2"], "query_text": "违约金", "top_k": 5},
        context,
    )
    payload = json.loads(output.content)

    assert embed_calls == 1
    assert seen_vectors == [[0.25, 0.75], [0.25, 0.75]]
    assert len(payload["results"]) == 1 and payload["results"][0]["file_id"] == "ok-1"
    assert len(payload["errors"]) == 1 and payload["errors"][0]["file_id"] == "bad-2"
