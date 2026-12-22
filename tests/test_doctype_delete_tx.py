"""Bug 11 回归测试：文档类型强制删除事务解耦、可重试清理清单与冗余索引移除。"""

from __future__ import annotations

import asyncio
import importlib
import json
import secrets
from copy import deepcopy

import pytest
from fastapi import BackgroundTasks
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model.database import build_mysql_url
from model.schemas import BatchDeleteRequest, DocTypeBatchDeleteRequest
from model.tables import (
    AnalysisResult,
    Base,
    DocType,
    ExtractionResult,
    File as FileModel,
    FileChunk,
    FileContent,
    FileTable,
    PendingCleanup,
)
from service import cleanup_service, init_service
from utils.config import get_config

doctype_router = importlib.import_module("blue_print.doctype_router")
file_router = importlib.import_module("blue_print.file_router")


@pytest.fixture
async def isolated_mysql_db(monkeypatch):
    """在本地 MySQL 创建隔离临时库，并在测试结束后彻底删除。"""
    temp_db = f"xijuan_test_b11_{secrets.token_hex(4)}"
    cfg = deepcopy(get_config())
    cfg.mysql.database = temp_db
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)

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
            pool_size=6,
            max_overflow=4,
            echo=False,
            connect_args={"connect_timeout": 5},
        )
        temp_factory = async_sessionmaker(
            temp_engine, class_=AsyncSession, expire_on_commit=False
        )
        monkeypatch.setattr(init_service, "get_engine", lambda: temp_engine)
        monkeypatch.setattr(init_service, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(cleanup_service, "get_session_factory", lambda: temp_factory)
        monkeypatch.setattr(file_router, "get_session_factory", lambda: temp_factory)
        yield temp_db, temp_engine, temp_factory
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


async def _seed_type_with_files(
    session_factory,
    type_id: str,
    file_ids: list[str],
) -> None:
    async with session_factory() as session:
        session.add(
            DocType(
                type_id=type_id,
                type_name=f"测试类型-{type_id}",
                is_default=0,
                is_template=0,
                enabled=1,
            )
        )
        for fid in file_ids:
            session.add(
                FileModel(
                    file_id=fid,
                    type_id=type_id,
                    file_name=f"{fid}.pdf",
                    file_size=1024,
                    progress="complete",
                )
            )
            session.add(FileContent(file_id=fid, file_content="测试正文"))
            session.add(
                FileTable(
                    file_id=fid,
                    table_index=0,
                    total_table=1,
                    table_name="表1",
                    table_content="<table><tr><td>a</td></tr></table>",
                )
            )
            session.add(
                FileChunk(
                    file_id=fid,
                    chunk_id=f"{fid}_c0",
                    chunk_index=0,
                    total_chunks=1,
                    chunk_content="分块内容",
                )
            )
            session.add(
                ExtractionResult(
                    file_id=fid,
                    field_id="f1",
                    extracted_value="val",
                )
            )
            session.add(
                AnalysisResult(
                    file_id=fid,
                    rule_id="r1",
                    result_value="ok",
                )
            )
        await session.commit()


@pytest.mark.asyncio
async def test_delete_doctype_rollback_has_zero_external_side_effects(
    isolated_mysql_db, monkeypatch
):
    """强制删除文档类型在 commit() 失败回滚时：外部调用为 0 且 pending_cleanup 同步回滚。"""
    _db, temp_engine, temp_factory = isolated_mysql_db
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    type_id = "b11_rollback"
    file_ids = [f"b11_rb_f{i:02d}" for i in range(10)]
    await _seed_type_with_files(temp_factory, type_id, file_ids)

    milvus_calls: list[list[str]] = []
    unlink_calls: list[str] = []

    class FakeMilvus:
        def delete_by_file_ids(self, fids):
            milvus_calls.append(list(fids))

        def delete_by_file_id(self, fid):
            milvus_calls.append([fid])

    class FakePath:
        def __init__(self, fid: str):
            self.fid = fid

        def unlink(self, missing_ok: bool = False):
            unlink_calls.append(self.fid)

    from utils import vl_client

    monkeypatch.setattr(cleanup_service, "get_milvus_client", lambda: FakeMilvus())
    monkeypatch.setattr(vl_client, "pdf_path", lambda fid: FakePath(fid))

    bg = BackgroundTasks()
    async with temp_factory() as session:
        async def failing_commit():
            raise RuntimeError("injected commit failure")

        monkeypatch.setattr(session, "commit", failing_commit)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            await doctype_router.delete_doctype(
                type_id=type_id,
                background_tasks=bg,
                force=True,
                db=session,
            )
        await session.rollback()

    # 未注册后台清理任务，也未触碰 Milvus 或文件系统
    assert bg.tasks == []
    assert milvus_calls == []
    assert unlink_calls == []

    # 数据库所有记录与 pending_cleanup 均保持未删除/为空
    async with temp_factory() as verify:
        assert (await verify.get(DocType, type_id)) is not None
        file_cnt = (
            await verify.execute(
                select(func.count(FileModel.file_id)).where(FileModel.type_id == type_id)
            )
        ).scalar()
        pending_cnt = (
            await verify.execute(select(func.count(PendingCleanup.id)))
        ).scalar()
        assert file_cnt == 10
        assert pending_cnt == 0


@pytest.mark.asyncio
async def test_batch_delete_types_reverse_order_no_deadlock(
    isolated_mysql_db, monkeypatch
):
    """并发逆序 batch_delete_types(['t1','t2']) 与 ['t2','t1'] 无 1213 死锁。"""
    _db, temp_engine, temp_factory = isolated_mysql_db
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    await _seed_type_with_files(temp_factory, "t1", ["f_t1_a", "f_t1_b"])
    await _seed_type_with_files(temp_factory, "t2", ["f_t2_a", "f_t2_b"])

    bg1 = BackgroundTasks()
    bg2 = BackgroundTasks()

    async def call_batch(order: list[str], bg: BackgroundTasks):
        async with temp_factory() as session:
            return await doctype_router.batch_delete_types(
                DocTypeBatchDeleteRequest(type_ids=order, force=True),
                background_tasks=bg,
                db=session,
            )

    r1, r2 = await asyncio.gather(
        call_batch(["t1", "t2"], bg1),
        call_batch(["t2", "t1"], bg2),
    )
    assert r1.data["deleted"] + r2.data["deleted"] == 2
    assert len(bg1.tasks) + len(bg2.tasks) == 1

    # 确认文件、类型已删除，pending_cleanup 已写入 4*2=8 条待清理记录
    async with temp_factory() as verify:
        assert (await verify.get(DocType, "t1")) is None
        assert (await verify.get(DocType, "t2")) is None
        pending_cnt = (
            await verify.execute(select(func.count(PendingCleanup.id)))
        ).scalar()
        assert pending_cnt == 8


@pytest.mark.asyncio
async def test_pending_cleanup_failure_records_attempts_and_retries(
    isolated_mysql_db, monkeypatch
):
    """外部清理失败递增 attempts 并记录 last_error，随后 retry_pending_cleanups 可重试完成。"""
    _db, temp_engine, temp_factory = isolated_mysql_db
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    fids = ["fid_retry_1", "fid_retry_2"]
    async with temp_factory() as session:
        await cleanup_service.record_pending_cleanups(session, fids)
        await session.commit()

    # 第一次清理全部失败
    class FailingMilvus:
        def delete_by_file_ids(self, _ids):
            raise RuntimeError("milvus unavailable")

    class FailingPath:
        def unlink(self, missing_ok: bool = False):
            raise OSError("pdf busy")

    from utils import vl_client

    monkeypatch.setattr(cleanup_service, "get_milvus_client", lambda: FailingMilvus())
    monkeypatch.setattr(vl_client, "pdf_path", lambda _fid: FailingPath())

    stats1 = await cleanup_service.cleanup_deleted_files_batch(fids)
    assert stats1["milvus_failed"] == 2
    assert stats1["pdf_failed"] == 2

    async with temp_factory() as verify:
        rows = (
            await verify.execute(
                select(PendingCleanup).order_by(PendingCleanup.file_id, PendingCleanup.target)
            )
        ).scalars().all()
        assert len(rows) == 4
        for row in rows:
            assert row.status == "failed"
            assert row.attempts == 1
            assert row.last_error
            if row.target == "milvus":
                assert "milvus unavailable" in row.last_error
            else:
                assert "pdf busy" in row.last_error

    # 第二次恢复正常，通过 retry_pending_cleanups 完成
    deleted_milvus: list[list[str]] = []
    deleted_pdfs: list[str] = []

    class OkMilvus:
        def delete_by_file_ids(self, ids):
            deleted_milvus.append(list(ids))

    class OkPath:
        def __init__(self, fid: str):
            self.fid = fid

        def unlink(self, missing_ok: bool = False):
            deleted_pdfs.append(self.fid)

    monkeypatch.setattr(cleanup_service, "get_milvus_client", lambda: OkMilvus())
    monkeypatch.setattr(vl_client, "pdf_path", lambda fid: OkPath(fid))

    stats2 = await cleanup_service.retry_pending_cleanups(limit=200)
    assert stats2["picked"] == 4
    assert stats2["milvus_ok"] == 2
    assert stats2["pdf_ok"] == 2
    assert deleted_milvus == [sorted(fids)]
    assert sorted(deleted_pdfs) == sorted(fids)

    async with temp_factory() as verify:
        rows = (await verify.execute(select(PendingCleanup))).scalars().all()
        assert len(rows) == 4
        for row in rows:
            assert row.status == "done"
            assert row.attempts == 2
            assert row.last_error is None


def test_milvus_in_expr_escapes_special_chars():
    """验证 file_id in [...] 使用 json.dumps 转义引号与反斜杠。"""
    expr = cleanup_service._build_milvus_in_expr(['a"b', "c\\d", "normal_1"])
    assert expr == f'file_id in [{json.dumps("a\"b")}, {json.dumps("c\\d")}, {json.dumps("normal_1")}]'


@pytest.mark.asyncio
async def test_file_router_delete_and_batch_delete_use_pending_cleanup(
    isolated_mysql_db, monkeypatch
):
    """file_router 单删/批删均登记 pending_cleanup 并在 commit() 后调度统一批量清理。"""
    _db, temp_engine, temp_factory = isolated_mysql_db
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    await _seed_type_with_files(temp_factory, "t_file", ["f_del_1", "f_del_2", "f_del_3"])

    # 单删回滚零外部任务
    bg_rb = BackgroundTasks()
    async with temp_factory() as session:
        async def boom():
            raise RuntimeError("file commit boom")

        monkeypatch.setattr(session, "commit", boom)
        with pytest.raises(RuntimeError, match="file commit boom"):
            await file_router.delete_file("f_del_1", bg_rb, session)
        await session.rollback()
    assert bg_rb.tasks == []

    # 批删（含重复与不存在 ID）提交后仅调度单一后台任务
    bg_batch = BackgroundTasks()
    resp = await file_router.batch_delete_files(
        BatchDeleteRequest(file_ids=["f_del_3", "f_del_1", "f_del_3", "missing_id"]),
        bg_batch,
    )
    assert resp.data["deleted_count"] == 2
    assert resp.data["failed_ids"] == ["missing_id"]
    assert len(bg_batch.tasks) == 1
    assert bg_batch.tasks[0].func is cleanup_service.cleanup_deleted_files_batch
    assert bg_batch.tasks[0].args == (["f_del_1", "f_del_3"],)

    async with temp_factory() as verify:
        pending = (
            await verify.execute(
                select(PendingCleanup.file_id, PendingCleanup.target)
                .order_by(PendingCleanup.file_id, PendingCleanup.target)
            )
        ).fetchall()
        assert pending == [
            ("f_del_1", "milvus"),
            ("f_del_1", "pdf"),
            ("f_del_3", "milvus"),
            ("f_del_3", "pdf"),
        ]


@pytest.mark.asyncio
async def test_migration_drops_redundant_indexes_and_keeps_primary_plan(
    isolated_mysql_db,
):
    """隔离库验证版本 3 迁移移除 4 个冗余 ix_*_file_id 索引，且查询仍走 PRIMARY。"""
    temp_db, temp_engine, temp_factory = isolated_mysql_db

    redundant_indexes = [
        ("file_table", "ix_file_table_file_id"),
        ("file_chunk", "ix_file_chunk_file_id"),
        ("extraction_result", "ix_extraction_result_file_id"),
        ("analysis_result", "ix_analysis_result_file_id"),
    ]

    # 模拟旧版 schema：建表并手工补回 4 个冗余单列索引 + 旧 schema_version=2
    async with temp_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("DROP TABLE IF EXISTS `pending_cleanup`"))
        for table_name, index_name in redundant_indexes:
            await conn.execute(
                text(f"CREATE INDEX `{index_name}` ON `{table_name}` (`file_id`)")
            )
        await conn.execute(text(init_service._SCHEMA_META_DDL))
        await conn.execute(
            text(
                "INSERT INTO `schema_meta` (`meta_key`, `meta_value`) "
                "VALUES ('schema_version', '2:00000000')"
            )
        )

    assert init_service.CURRENT_SCHEMA_VERSION >= 3
    await init_service.init_database()

    async with temp_engine.begin() as conn:
        meta_ver = (
            await conn.execute(
                text("SELECT `meta_value` FROM `schema_meta` WHERE `meta_key` = 'schema_version'")
            )
        ).scalar()
        assert meta_ver == init_service.build_schema_version_tag()
        assert int(str(meta_ver).split(":", 1)[0]) >= 3

        # 断言 4 个冗余索引已全部移除
        for table_name, index_name in redundant_indexes:
            cnt = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = :db AND TABLE_NAME = :tbl AND INDEX_NAME = :idx"
                    ),
                    {"db": temp_db, "tbl": table_name, "idx": index_name},
                )
            ).scalar()
            assert cnt == 0, f"冗余索引 {table_name}.{index_name} 应已被移除"

        # 断言 pending_cleanup 表及两个索引已创建
        pc_indexes = {
            row[0]
            for row in (
                await conn.execute(
                    text(
                        "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = :db AND TABLE_NAME = 'pending_cleanup'"
                    ),
                    {"db": temp_db},
                )
            ).fetchall()
        }
        assert {"PRIMARY", "ix_pending_cleanup_status", "ix_pending_cleanup_file"} <= pc_indexes

    # 插入示例行并验证 4 张表按 file_id 查询走 PRIMARY
    await _seed_type_with_files(temp_factory, "t_plan", ["f_plan_1", "f_plan_2"])
    async with temp_engine.begin() as conn:
        for table_name, _ in redundant_indexes:
            row = (
                await conn.execute(
                    text(f"EXPLAIN SELECT * FROM `{table_name}` WHERE `file_id` = 'f_plan_1'")
                )
            ).mappings().first()
            assert row is not None
            assert row["key"] == "PRIMARY", f"{table_name} 应走 PRIMARY，实际={row['key']}"


@pytest.mark.anyio
async def test_batch_delete_request_validation_422(client: AsyncClient):
    """DocTypeBatchDeleteRequest 空列表或超过 50 项返回 422。"""
    r_empty = await client.post(
        "/doctype/batch_delete",
        json={"type_ids": [], "force": True},
    )
    assert r_empty.status_code == 422

    r_too_many = await client.post(
        "/doctype/batch_delete",
        json={"type_ids": [f"t_{i}" for i in range(51)], "force": True},
    )
    assert r_too_many.status_code == 422
