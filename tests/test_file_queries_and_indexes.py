"""Bug 10：核心表复合索引迁移、高频文件查询投影、分页边界与 /stats 缓存防击穿测试。"""

from __future__ import annotations

import asyncio
import secrets
import importlib
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

file_router = importlib.import_module("blue_print.file_router")
from model.database import build_mysql_url
from model.tables import (
    AnalysisResult,
    Base,
    ExtractionResult,
    File as FileModel,
    FileContent,
)
from service import init_service
from utils.config import get_config


def _compile_mysql(stmt) -> str:
    return str(
        stmt.compile(
            dialect=mysql_dialect.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def _compile_mysql_sql(stmt) -> str:
    return str(stmt.compile(dialect=mysql_dialect.dialect()))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "/file/list?page_size=0",
        "/file/list?page=0",
        "/file/list?page_size=1000",
        "/file/list?page=100001",
        "/file/f1/tables?page=0&page_size=10",
        "/file/f1/tables?page=1&page_size=0",
        "/file/f1/tables?page=1&page_size=1000",
        "/file/f1/chunks?page=0&page_size=10",
        "/file/f1/chunks?page=1&page_size=0",
        "/file/f1/chunks?page=1&page_size=1000",
    ],
)
async def test_pagination_invalid_params_return_422(client: AsyncClient, url: str):
    """分页参数越界均应返回 HTTP 422（杜绝 page_size=0 除零 500 与超大 page_size 拖库）。"""
    resp = await client.get(url)
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_file_list_and_status_sql_projection_excludes_large_columns():
    """/file/list 与 /file/{id}/status SQL 投影不得包含 config_snapshot / input_params。"""
    captured_sql: list[str] = []

    class _FakeListSession:
        async def execute(self, stmt):
            sql = _compile_mysql_sql(stmt)
            captured_sql.append(sql)
            if "count(" in sql.lower():
                return SimpleNamespace(scalar=lambda: 1)
            row = SimpleNamespace(
                file_id="f1",
                file_name="demo.pdf",
                file_size=123,
                progress="complete",
                type_id="default",
                parser="mineru",
                create_time=datetime(2026, 12, 1, 10, 0),
                error=None,
            )
            return SimpleNamespace(all=lambda: [row])

    resp = await file_router.list_files(
        page=1, page_size=20, status="complete", type_id="default", db=_FakeListSession()
    )
    assert resp.data["total"] == 1
    assert len(captured_sql) == 2
    list_sql = captured_sql[1]
    assert "config_snapshot" not in list_sql
    assert "input_params" not in list_sql
    assert "ORDER BY files.create_time DESC, files.file_id DESC" in list_sql

    captured_sql.clear()

    class _FakeStatusSession:
        async def execute(self, stmt):
            captured_sql.append(_compile_mysql_sql(stmt))
            row = SimpleNamespace(
                file_id="f1",
                file_name="demo.pdf",
                file_size=123,
                progress="parsing",
                type_id="default",
                error=None,
                create_time=datetime(2026, 12, 1, 10, 0),
                updated_at=datetime(2026, 12, 1, 10, 1),
            )
            return SimpleNamespace(one_or_none=lambda: row)

    status_resp = await file_router.get_file_status("f1", db=_FakeStatusSession())
    assert status_resp.data["file_id"] == "f1"
    assert len(captured_sql) == 1
    assert "config_snapshot" not in captured_sql[0]
    assert "input_params" not in captured_sql[0]


@pytest.mark.anyio
async def test_content_and_outline_sql_projection_excludes_middle_json():
    """/content 与 /outline SQL 投影不得包含 middle_json；/outline 支持跳过 tree_content。"""
    captured_sql: list[str] = []
    md = "# 一、父章\n\n引言\n\n# （一）子节\n\n子节内容\n"

    class _FakeContentSession:
        async def execute(self, stmt):
            captured_sql.append(_compile_mysql_sql(stmt))
            row = SimpleNamespace(file_content=md, page_mapping=[])
            return SimpleNamespace(one_or_none=lambda: row)

    await file_router.get_file_content_by_page("f1", db=_FakeContentSession())
    outline_default = await file_router.get_file_outline("f1", db=_FakeContentSession())
    outline_compact = await file_router.get_file_outline(
        "f1", include_tree_content=False, db=_FakeContentSession()
    )

    assert len(captured_sql) == 3
    for sql in captured_sql:
        assert "middle_json" not in sql
        assert "file_content.file_content" in sql
        assert "file_content.page_mapping" in sql

    assert "tree_content" in outline_default.data[0]
    assert "tree_content" not in outline_compact.data[0]


@pytest.mark.anyio
async def test_extraction_and_analysis_project_only_config_snapshot_and_exact_versions():
    """/extraction 与 /analysis 仅查 files.config_snapshot，且 /analysis 精确查缺失版本。"""
    ext_sql: list[str] = []

    class _FakeExtractionSession:
        async def execute(self, stmt):
            ext_sql.append(_compile_mysql_sql(stmt))
            if len(ext_sql) == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: {"fields": []})
            row = ExtractionResult(
                file_id="f1",
                field_id="fld_1",
                field_version=1,
                extracted_value="v",
                reason="r",
                source_refs={},
            )
            return SimpleNamespace(all=lambda: [(row, "字段1")])

    await file_router.get_extraction_results("f1", db=_FakeExtractionSession())
    assert "files.config_snapshot" in ext_sql[0]
    assert "input_params" not in ext_sql[0]
    assert "file_name" not in ext_sql[0]

    # 场景 A：结果版本全部命中快照，不查 analysis_rule_version
    ana_sql_hit: list[str] = []

    class _FakeAnalysisHitSession:
        async def execute(self, stmt):
            ana_sql_hit.append(_compile_mysql_sql(stmt))
            if len(ana_sql_hit) == 1:
                return SimpleNamespace(
                    scalar_one_or_none=lambda: {
                        "rules": [
                            {
                                "rule_id": "r1",
                                "version": 2,
                                "rule_name": "规则V2",
                                "rule_type": "judge",
                            }
                        ]
                    }
                )
            r1 = AnalysisResult(file_id="f1", rule_id="r1", rule_version=2, result_value="ok")
            return SimpleNamespace(all=lambda: [(r1, "规则最新", "judge")])

    res_hit = await file_router.get_analysis_results("f1", db=_FakeAnalysisHitSession())
    assert res_hit.data[0]["rule_name"] == "规则V2"
    assert len(ana_sql_hit) == 2
    assert "files.config_snapshot" in ana_sql_hit[0]
    assert "input_params" not in ana_sql_hit[0]
    assert not any("analysis_rule_version" in s for s in ana_sql_hit)

    # 场景 B：存在快照未命中版本，按 (rule_id, version) 精确过滤
    ana_sql_miss: list[str] = []

    class _FakeAnalysisMissSession:
        async def execute(self, stmt):
            ana_sql_miss.append(_compile_mysql(stmt))
            if len(ana_sql_miss) == 1:
                return SimpleNamespace(
                    scalar_one_or_none=lambda: {
                        "rules": [
                            {
                                "rule_id": "r1",
                                "version": 3,
                                "rule_name": "规则V3",
                                "rule_type": "judge",
                            }
                        ]
                    }
                )
            if len(ana_sql_miss) == 2:
                r1 = AnalysisResult(file_id="f1", rule_id="r1", rule_version=1, result_value="ok")
                return SimpleNamespace(all=lambda: [(r1, "规则最新", "judge")])
            return SimpleNamespace(
                all=lambda: [("r1", 1, {"rule_name": "规则V1", "rule_type": "calc"})]
            )

    res_miss = await file_router.get_analysis_results("f1", db=_FakeAnalysisMissSession())
    assert res_miss.data[0]["rule_name"] == "规则V1"
    assert len(ana_sql_miss) == 3
    ver_sql = ana_sql_miss[2]
    assert "(analysis_rule_version.rule_id, analysis_rule_version.version) IN" in ver_sql
    assert "'r1', 1" in ver_sql


@pytest.mark.anyio
async def test_processing_reports_truncated_and_total():
    """/file/processing 最多返回 500 条，超限时 truncated=True 并附带精确 total。"""
    def _make_row(i: int):
        return SimpleNamespace(
            file_id=f"f{i}",
            file_name=f"{i}.pdf",
            progress="parsing",
            type_id="default",
            parser="mineru",
            type_name="默认类型",
            project_id=None,
            create_time=datetime(2026, 12, 1, 10, 0),
        )

    queries: list[str] = []

    class _FakeSmallSession:
        async def execute(self, stmt):
            queries.append(_compile_mysql_sql(stmt))
            return SimpleNamespace(all=lambda: [_make_row(1), _make_row(2)])

    small_resp = await file_router.list_processing(type_id="", db=_FakeSmallSession())
    assert small_resp.truncated is False
    assert small_resp.total == 2
    assert len(small_resp.data) == 2
    assert len(queries) == 1

    queries.clear()

    class _FakeLargeSession:
        async def execute(self, stmt):
            sql = _compile_mysql_sql(stmt)
            queries.append(sql)
            if "count(" in sql.lower():
                return SimpleNamespace(scalar=lambda: 777)
            return SimpleNamespace(all=lambda: [_make_row(i) for i in range(501)])

    large_resp = await file_router.list_processing(type_id="", db=_FakeLargeSession())
    assert large_resp.truncated is True
    assert large_resp.total == 777
    assert len(large_resp.data) == 500
    assert len(queries) == 2


@pytest.mark.anyio
async def test_tables_and_chunks_optional_pagination_sql():
    """/tables 与 /chunks 不传分页参数保持全量；传齐 page+page_size 时下推 LIMIT/OFFSET。"""
    sqls: list[str] = []

    class _FakeSession:
        async def execute(self, stmt):
            sqls.append(_compile_mysql(stmt))
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    await file_router.get_file_tables("f1", page=None, page_size=None, db=_FakeSession())
    await file_router.get_file_tables("f1", page=2, page_size=10, db=_FakeSession())
    await file_router.get_file_chunks("f1", page=None, page_size=None, db=_FakeSession())
    await file_router.get_file_chunks("f1", page=3, page_size=5, db=_FakeSession())

    assert "LIMIT" not in sqls[0]
    assert "LIMIT 10, 10" in sqls[1]
    assert "LIMIT" not in sqls[2]
    assert "LIMIT 10, 5" in sqls[3]


@pytest.mark.anyio
async def test_recompute_page_mapping_runs_in_thread(monkeypatch):
    """recompute_page_mapping 应将 build_page_mapping 移入 asyncio.to_thread。"""
    calls: list[tuple[object, tuple, dict]] = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        calls.append((func, args, kwargs))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(file_router.asyncio, "to_thread", _spy_to_thread)

    fc = FileContent(file_id="f1", file_content="正文", middle_json="", page_mapping=None)

    class _FakeSession:
        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: fc)

        async def commit(self):
            return None

    resp = await file_router.recompute_page_mapping("f1", db=_FakeSession())
    assert resp.data["file_id"] == "f1"
    assert len(calls) == 1
    assert calls[0][0] is file_router.build_page_mapping


@pytest.mark.anyio
async def test_file_stats_singleflight_and_ttl_cache(monkeypatch):
    """10 路并发 GET /file/stats?range=7d 实际聚合仅执行 1 次。"""
    file_router.clear_file_stats_cache()
    db_compute_calls = 0

    async def _slow_compute(range_enum, _db):
        nonlocal db_compute_calls
        db_compute_calls += 1
        await asyncio.sleep(0.05)
        return {"range": range_enum.value, "call": db_compute_calls}

    monkeypatch.setattr(file_router, "_compute_file_stats", _slow_compute)
    try:
        from model.schemas import StatsRangeEnum

        results = await asyncio.gather(
            *[file_router.file_stats(range=StatsRangeEnum.D7, db=None) for _ in range(10)]
        )
        assert db_compute_calls == 1
        assert all(r.data == {"range": "7d", "call": 1} for r in results)

        # 清缓存后应重新计算一次
        file_router.clear_file_stats_cache()
        r2 = await file_router.file_stats(range=StatsRangeEnum.D7, db=None)
        assert db_compute_calls == 2
        assert r2.data == {"range": "7d", "call": 2}
    finally:
        file_router.clear_file_stats_cache()


@pytest.mark.anyio
async def test_mysql_composite_indexes_migration_and_explain(monkeypatch):
    """在本地隔离临时 MySQL 库验证 7 个复合索引迁移与 EXPLAIN 命中情况。"""
    temp_db = f"xijuan_test_idx_{secrets.token_hex(4)}"
    cfg = deepcopy(get_config())
    cfg.mysql.database = temp_db
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)

    expected_indexes = {
        ("files", "ix_files_progress_create"): ["progress", "create_time", "file_id"],
        ("files", "ix_files_type_progress_create"): ["type_id", "progress", "create_time", "file_id"],
        ("files", "ix_files_create"): ["create_time", "file_id"],
        ("invocation_log", "ix_inv_kind_created"): ["kind", "created_at", "log_id"],
        ("invocation_log", "ix_inv_status_created"): ["status", "created_at", "log_id"],
        ("invocation_log", "ix_inv_type_created"): ["type_id", "created_at", "log_id"],
        ("analysis_task", "ix_analysis_task_status_created"): ["status", "created_at"],
    }

    server_engine = create_async_engine(
        build_mysql_url(include_database=False),
        echo=False,
        connect_args={"connect_timeout": 5},
    )
    temp_engine = None
    try:
        async with server_engine.begin() as conn:
            await conn.execute(
                text(
                    f"CREATE DATABASE `{temp_db}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            )

        temp_engine = create_async_engine(
            build_mysql_url(database=temp_db),
            pool_size=4,
            max_overflow=2,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False
        )
        monkeypatch.setattr(init_service, "get_engine", lambda: temp_engine)
        monkeypatch.setattr(init_service, "get_session_factory", lambda: temp_factory)

        # 模拟旧版 schema（删掉 7 个新复合索引并把 schema_meta 设为 1:00000000）
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for table_name, index_name in expected_indexes:
                await conn.execute(text(f"DROP INDEX `{index_name}` ON `{table_name}`"))
            await conn.execute(
                text(
                    "INSERT INTO `schema_meta` (`meta_key`, `meta_value`) "
                    "VALUES ('schema_version', '1:00000000')"
                )
            )

        # 执行版本化迁移
        assert init_service.CURRENT_SCHEMA_VERSION >= 2
        await init_service.init_database()

        async with temp_engine.begin() as conn:
            meta_ver = (
                await conn.execute(
                    text("SELECT `meta_value` FROM `schema_meta` WHERE `meta_key` = 'schema_version'")
                )
            ).scalar()
            assert meta_ver == init_service.build_schema_version_tag()
            assert int(str(meta_ver).split(":", 1)[0]) >= 2

            # 验证 7 个复合索引全部存在且列顺序完全一致
            rows = (
                await conn.execute(
                    text(
                        "SELECT TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX, COLUMN_NAME "
                        "FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = :db "
                        "ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"
                    ),
                    {"db": temp_db},
                )
            ).fetchall()
            actual_indexes: dict[tuple[str, str], list[str]] = {}
            for tbl, idx, _seq, col in rows:
                actual_indexes.setdefault((tbl, idx), []).append(col)

            for key, cols in expected_indexes.items():
                assert actual_indexes.get(key) == cols, f"索引 {key} 列不匹配: {actual_indexes.get(key)}"

            # 写入 10,000 行合成数据供 EXPLAIN 验证
            base_time = datetime(2026, 1, 1, 0, 0, 0)
            batch_size = 1000
            for start in range(0, 10000, batch_size):
                params = [
                    {
                        "fid": f"f_{i:06d}",
                        "tid": f"type_{i % 5}",
                        "fname": f"doc_{i}.pdf",
                        "fsize": 100 + (i % 1000),
                        "prog": "complete" if i % 20 != 0 else "parsing",
                        "ctime": base_time + timedelta(seconds=i * 10),
                    }
                    for i in range(start, start + batch_size)
                ]
                await conn.execute(
                    text(
                        "INSERT INTO files (file_id, type_id, file_name, file_size, progress, create_time) "
                        "VALUES (:fid, :tid, :fname, :fsize, :prog, :ctime)"
                    ),
                    params,
                )
            await conn.execute(text("ANALYZE TABLE files"))

            # 1) /file/list 无过滤按时间+ID 倒序 → 命中 ix_files_create 且无 filesort
            exp_list = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT file_id, file_name, file_size, progress, type_id, parser, create_time, error "
                        "FROM files ORDER BY create_time DESC, file_id DESC LIMIT 20"
                    )
                )
            ).mappings().all()
            assert exp_list[0]["key"] == "ix_files_create", exp_list
            assert "filesort" not in (exp_list[0]["Extra"] or "").lower(), exp_list

            # 2) /file/list 按 progress 过滤+排序 → 命中 ix_files_progress_create 且无 filesort
            exp_prog = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT file_id, file_name, file_size, progress, type_id, parser, create_time, error "
                        "FROM files WHERE progress = 'parsing' ORDER BY create_time DESC, file_id DESC LIMIT 20"
                    )
                )
            ).mappings().all()
            assert exp_prog[0]["key"] == "ix_files_progress_create", exp_prog
            assert "filesort" not in (exp_prog[0]["Extra"] or "").lower(), exp_prog

            # 3) /file/list 按 type_id + progress 过滤+排序 → 命中 ix_files_type_progress_create 且无 filesort
            exp_type_prog = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT file_id, file_name, file_size, progress, type_id, parser, create_time, error "
                        "FROM files WHERE type_id = 'type_1' AND progress = 'complete' "
                        "ORDER BY create_time DESC, file_id DESC LIMIT 20"
                    )
                )
            ).mappings().all()
            assert exp_type_prog[0]["key"] == "ix_files_type_progress_create", exp_type_prog
            assert "filesort" not in (exp_type_prog[0]["Extra"] or "").lower(), exp_type_prog

            # 4) /file/processing 命中 ix_files_progress_create
            exp_proc = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT file_id, file_name, progress, type_id, parser, create_time "
                        "FROM files WHERE progress IN "
                        "('queued','parsing','table_name_validating','tableing','chunking','embedding','extracting','analyzing') "
                        "ORDER BY create_time DESC, file_id DESC LIMIT 501"
                    )
                )
            ).mappings().all()
            assert exp_proc[0]["key"] == "ix_files_progress_create", exp_proc
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()
