"""Bug 12 回归测试：文件批量删除独立短事务原子化、去重排序防死锁与输入上限校验。"""

from __future__ import annotations

import asyncio
import importlib
import secrets
from copy import deepcopy

import pytest
from fastapi import BackgroundTasks
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model.database import build_mysql_url
from model.schemas import BatchDeleteRequest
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

file_router = importlib.import_module("blue_print.file_router")

_SIX_TABLES = (
    AnalysisResult,
    ExtractionResult,
    FileChunk,
    FileTable,
    FileContent,
    FileModel,
)


@pytest.fixture
async def isolated_mysql_db(monkeypatch):
    """在本地 MySQL 创建隔离临时库，并在测试结束后彻底删除。"""
    temp_db = f"xijuan_test_b12_{secrets.token_hex(4)}"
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
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield temp_db, temp_engine, temp_factory
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()


async def _seed_files(session_factory, type_id: str, file_ids: list[str]) -> None:
    async with session_factory() as session:
        existing_type = (
            await session.execute(select(DocType.type_id).where(DocType.type_id == type_id))
        ).scalar_one_or_none()
        if not existing_type:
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


async def _count_six_tables(session_factory, file_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with session_factory() as session:
        for model in _SIX_TABLES:
            counts[model.__tablename__] = int(
                (
                    await session.execute(
                        select(func.count()).select_from(model).where(model.file_id == file_id)
                    )
                ).scalar_one()
            )
    return counts


async def _count_pending(session_factory, file_id: str) -> int:
    async with session_factory() as session:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(PendingCleanup)
                    .where(PendingCleanup.file_id == file_id)
                )
            ).scalar_one()
        )


def _wrap_factory_injecting_delete_failure(
    base_factory,
    *,
    target_file_id: str,
    fail_on_delete_call: int,
    error_message: str = "injected delete boom",
):
    """包装会话工厂：仅在 target_file_id 的第 N 条 DELETE 语句执行前抛异常。"""

    def _wrapped():
        session = base_factory()
        orig_execute = session.execute
        state = {"is_target": False, "delete_count": 0}

        async def _guarded_execute(stmt, *args, **kwargs):
            compiled = str(stmt)
            if "DELETE FROM" in compiled:
                if state["is_target"]:
                    state["delete_count"] += 1
                    if state["delete_count"] == fail_on_delete_call:
                        raise RuntimeError(error_message)
                return await orig_execute(stmt, *args, **kwargs)

            res = await orig_execute(stmt, *args, **kwargs)
            if "SELECT files.file_id" in compiled:
                params = stmt.compile().params
                if any(v == target_file_id for v in params.values()):
                    state["is_target"] = True
            return res

        session.execute = _guarded_execute
        return session

    return _wrapped


@pytest.mark.asyncio
async def test_batch_delete_e15_no_partial_delete(isolated_mysql_db, monkeypatch):
    """回归 E15：删除 partial 第 2 张子表前抛 RuntimeError，不得半删，ok 正常删除。"""
    _db, _engine, temp_factory = isolated_mysql_db
    await _seed_files(temp_factory, "b12_e15", ["ok", "partial"])

    wrapped = _wrap_factory_injecting_delete_failure(
        temp_factory,
        target_file_id="partial",
        fail_on_delete_call=2,
        error_message="e15 second table boom",
    )
    monkeypatch.setattr(file_router, "get_session_factory", lambda: wrapped)

    bg = BackgroundTasks()
    resp = await file_router.batch_delete_files(
        BatchDeleteRequest(file_ids=["partial", "ok"]),
        bg,
    )

    assert resp.data == {"deleted_count": 1, "failed_ids": ["partial"]}
    assert await _count_six_tables(temp_factory, "partial") == {
        m.__tablename__: 1 for m in _SIX_TABLES
    }
    assert await _count_pending(temp_factory, "partial") == 0
    assert await _count_six_tables(temp_factory, "ok") == {
        m.__tablename__: 0 for m in _SIX_TABLES
    }
    assert await _count_pending(temp_factory, "ok") == 2
    assert len(bg.tasks) == 1
    assert bg.tasks[0].func is cleanup_service.cleanup_deleted_files_batch
    assert bg.tasks[0].args == (["ok"],)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_step", [1, 2, 3, 4, 5, 6])
async def test_batch_delete_each_delete_step_atomic(isolated_mysql_db, monkeypatch, fail_step: int):
    """逐个删除步骤注入异常：失败项 6 张表全部保留 1 行且无 pending_cleanup。"""
    _db, _engine, temp_factory = isolated_mysql_db
    await _seed_files(temp_factory, "b12_step", ["fail_item", "ok_item"])

    wrapped = _wrap_factory_injecting_delete_failure(
        temp_factory,
        target_file_id="fail_item",
        fail_on_delete_call=fail_step,
        error_message=f"step {fail_step} boom",
    )
    monkeypatch.setattr(file_router, "get_session_factory", lambda: wrapped)

    bg = BackgroundTasks()
    resp = await file_router.batch_delete_files(
        BatchDeleteRequest(file_ids=["fail_item", "ok_item"]),
        bg,
    )

    assert resp.data == {"deleted_count": 1, "failed_ids": ["fail_item"]}
    assert await _count_six_tables(temp_factory, "fail_item") == {
        m.__tablename__: 1 for m in _SIX_TABLES
    }
    assert await _count_pending(temp_factory, "fail_item") == 0
    assert await _count_six_tables(temp_factory, "ok_item") == {
        m.__tablename__: 0 for m in _SIX_TABLES
    }
    assert len(bg.tasks) == 1
    assert bg.tasks[0].args == (["ok_item"],)


@pytest.mark.asyncio
async def test_batch_delete_commit_failure_does_not_poison_previous_success(
    isolated_mysql_db, monkeypatch
):
    """独立短事务隔离：f_a 提交后，f_b commit 抛错不影响 f_a 的已提交结果与真实计数。"""
    _db, _engine, temp_factory = isolated_mysql_db
    await _seed_files(temp_factory, "b12_commit", ["f_a", "f_b"])

    def _wrapped():
        session = temp_factory()
        orig_execute = session.execute
        orig_commit = session.commit
        state = {"is_b": False}

        async def _guarded_execute(stmt, *args, **kwargs):
            res = await orig_execute(stmt, *args, **kwargs)
            if "SELECT files.file_id" in str(stmt):
                if any(v == "f_b" for v in stmt.compile().params.values()):
                    state["is_b"] = True
            return res

        async def _guarded_commit():
            if state["is_b"]:
                raise RuntimeError("f_b commit failed")
            return await orig_commit()

        session.execute = _guarded_execute
        session.commit = _guarded_commit
        return session

    monkeypatch.setattr(file_router, "get_session_factory", lambda: _wrapped)

    bg = BackgroundTasks()
    resp = await file_router.batch_delete_files(
        BatchDeleteRequest(file_ids=["f_b", "f_a"]),
        bg,
    )

    assert resp.data == {"deleted_count": 1, "failed_ids": ["f_b"]}
    assert await _count_six_tables(temp_factory, "f_a") == {
        m.__tablename__: 0 for m in _SIX_TABLES
    }
    assert await _count_six_tables(temp_factory, "f_b") == {
        m.__tablename__: 1 for m in _SIX_TABLES
    }
    assert await _count_pending(temp_factory, "f_b") == 0
    assert len(bg.tasks) == 1
    assert bg.tasks[0].args == (["f_a"],)


@pytest.mark.asyncio
async def test_batch_delete_reverse_order_concurrent_no_deadlock(isolated_mysql_db):
    """乱序并发批删 ['f1','f2','f3'] 与 ['f3','f2','f1'] 零 1213 死锁。"""
    _db, _engine, temp_factory = isolated_mysql_db
    await _seed_files(temp_factory, "b12_dl", ["f1", "f2", "f3"])

    async def _run(order: list[str]):
        bg = BackgroundTasks()
        resp = await file_router.batch_delete_files(
            BatchDeleteRequest(file_ids=order),
            bg,
        )
        return resp.data, bg.tasks

    (res1, tasks1), (res2, tasks2) = await asyncio.gather(
        _run(["f1", "f2", "f3"]),
        _run(["f3", "f2", "f1"]),
    )

    # 两路合计恰好删除 3 个文件，零死锁异常
    assert res1["deleted_count"] + res2["deleted_count"] == 3
    for fid in ["f1", "f2", "f3"]:
        assert await _count_six_tables(temp_factory, fid) == {
            m.__tablename__: 0 for m in _SIX_TABLES
        }
        assert await _count_pending(temp_factory, fid) == 2

    cleaned_ids = []
    for t in tasks1 + tasks2:
        assert t.func is cleanup_service.cleanup_deleted_files_batch
        cleaned_ids.extend(t.args[0])
    assert sorted(cleaned_ids) == ["f1", "f2", "f3"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"file_ids": []},
        {"file_ids": [f"f{i}" for i in range(201)]},
        {"file_ids": ["../etc/passwd"]},
        {"file_ids": ["a.b"]},
        {"file_ids": ["bad id"]},
        {"file_ids": ["abc\n"]},
        {"file_ids": ["a" * 65]},
    ],
)
async def test_batch_delete_request_validation_422(client: AsyncClient, payload: dict):
    """空列表、超 200 项及非法 file_id 均返回 HTTP 422。"""
    resp = await client.request("DELETE", "/file/batch", json=payload)
    assert resp.status_code == 422
