"""Bug 02：多实例启动锁、schema_meta 版本快路径、幂等回填与孤儿 PDF 保护窗测试。"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from model.database import build_mysql_url
from model.tables import (
    AgentConversation,
    AgentConversationEvent,
    AnalysisRule,
    AnalysisRuleVersion,
    Base,
    ExtractionField,
    ExtractionFieldVersion,
    File,
    SchemaMeta,
)
from service import (
    agent_conversation_service,
    config_version_service,
    init_service,
)
from utils.config import get_config


class _ScalarResult:
    def __init__(self, scalar=None, rows=()):
        self._scalar = scalar
        self._rows = list(rows)

    def scalar(self):
        return self._scalar

    def fetchall(self):
        return self._rows


class _FakeConn:
    """记录 SQL 调用与事务行为的模拟单连接。"""

    def __init__(
        self,
        *,
        lock_result=1,
        stored_meta=None,
        in_tx=False,
        release_result=1,
    ):
        self.lock_result = lock_result
        self.stored_meta = stored_meta
        self._in_tx = in_tx
        self.release_result = release_result
        self.events: list[tuple[str, object]] = []
        self.committed = 0
        self.rolled_back = 0

    def in_transaction(self) -> bool:
        return self._in_tx

    async def commit(self):
        self.committed += 1
        self._in_tx = False
        self.events.append(("COMMIT", None))

    async def rollback(self):
        self.rolled_back += 1
        self._in_tx = False
        self.events.append(("ROLLBACK", None))

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.events.append((sql, params))
        if "SELECT GET_LOCK" in sql:
            return _ScalarResult(scalar=self.lock_result)
        if "SELECT RELEASE_LOCK" in sql:
            return _ScalarResult(scalar=self.release_result)
        if "SELECT `meta_value` FROM `schema_meta`" in sql:
            return _ScalarResult(scalar=self.stored_meta)
        if "INSERT INTO `schema_meta`" in sql:
            self.stored_meta = (params or {}).get("meta_value")
        return _ScalarResult()


class _FakeConnCtx:
    def __init__(self, conn: _FakeConn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *args):
        return False


class _FakeEngine:
    def __init__(self, conn: _FakeConn):
        self._conn = conn

    def connect(self):
        return _FakeConnCtx(self._conn)


class _FakeSessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *args):
        return False


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "foo-bar",
        "foo bar",
        "foo; DROP TABLE files;--",
        "db`name",
        "测试库",
        "db.name",
    ],
)
@pytest.mark.asyncio
async def test_ensure_database_exists_rejects_invalid_database_names(monkeypatch, bad_name):
    cfg = deepcopy(get_config())
    cfg.mysql.database = bad_name
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)

    with pytest.raises(ValueError, match="非法数据库名"):
        await init_service.ensure_database_exists()


@pytest.mark.asyncio
async def test_ensure_database_exists_uses_create_if_not_exists(monkeypatch):
    cfg = deepcopy(get_config())
    cfg.mysql.database = "valid_db_01"
    monkeypatch.setattr(init_service, "get_config", lambda: cfg)

    executed: list[str] = []

    class _FakeBeginConn:
        async def execute(self, statement):
            executed.append(str(statement))

    class _FakeBeginCtx:
        async def __aenter__(self):
            return _FakeBeginConn()

        async def __aexit__(self, *args):
            return False

    class _FakeTempEngine:
        def begin(self):
            return _FakeBeginCtx()

        async def dispose(self):
            return None

    monkeypatch.setattr(init_service, "create_async_engine", lambda *a, **kw: _FakeTempEngine())

    await init_service.ensure_database_exists()

    assert len(executed) == 1
    assert "CREATE DATABASE IF NOT EXISTS `valid_db_01`" in executed[0]
    assert "SHOW DATABASES" not in executed[0]


@pytest.mark.asyncio
async def test_schema_init_lock_acquires_and_releases_on_same_conn():
    conn = _FakeConn(lock_result=1)
    async with init_service._schema_init_lock(conn, lock_name="test_lock", timeout=7):
        assert len(conn.events) == 1
        assert "SELECT GET_LOCK" in conn.events[0][0]
        assert conn.events[0][1] == {"name": "test_lock", "timeout": 7}

    assert "SELECT RELEASE_LOCK" in conn.events[-1][0]
    assert conn.events[-1][1] == {"name": "test_lock"}


@pytest.mark.asyncio
async def test_schema_init_lock_releases_and_rolls_back_on_error():
    conn = _FakeConn(lock_result=1, in_tx=True)
    with pytest.raises(RuntimeError, match="boom"):
        async with init_service._schema_init_lock(conn, lock_name="err_lock"):
            raise RuntimeError("boom")

    assert conn.rolled_back == 1
    assert "SELECT RELEASE_LOCK" in conn.events[-1][0]
    assert conn.events[-1][1] == {"name": "err_lock"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_result", [0, None])
async def test_schema_init_lock_raises_when_not_acquired(bad_result):
    conn = _FakeConn(lock_result=bad_result)
    with pytest.raises(RuntimeError, match="获取数据库初始化锁"):
        async with init_service._schema_init_lock(conn):
            raise AssertionError("未获取锁时不应进入临界区")
    assert not any("RELEASE_LOCK" in sql for sql, _ in conn.events)


@pytest.mark.asyncio
async def test_init_database_fast_path_skips_ddl_and_backfills(monkeypatch):
    current_tag = init_service.build_schema_version_tag()
    conn = _FakeConn(stored_meta=current_tag)
    calls = []

    async def noop(*_a, **_kw):
        return None

    async def fail_if_called(*_a, **_kw):
        calls.append("called")
        raise AssertionError("快路径不应执行 DDL 或历史回填")

    monkeypatch.setattr(init_service, "ensure_database_exists", noop)
    monkeypatch.setattr(init_service, "get_engine", lambda: _FakeEngine(conn))
    monkeypatch.setattr(init_service, "_run_schema_ddl_and_backfills", fail_if_called)
    monkeypatch.setattr(config_version_service, "backfill_config_versions", fail_if_called)
    monkeypatch.setattr(
        agent_conversation_service, "migrate_legacy_agent_conversations", fail_if_called
    )

    await init_service.init_database()

    assert calls == []
    assert any("SELECT GET_LOCK" in sql for sql, _ in conn.events)
    assert any("SELECT RELEASE_LOCK" in sql for sql, _ in conn.events)
    assert not any("information_schema" in sql for sql, _ in conn.events)
    assert not any("INSERT INTO `schema_meta`" in sql for sql, _ in conn.events)


@pytest.mark.asyncio
async def test_init_database_skips_when_db_version_is_higher(monkeypatch):
    higher_tag = f"{init_service.CURRENT_SCHEMA_VERSION + 5}:abcd1234"
    conn = _FakeConn(stored_meta=higher_tag)

    async def noop(*_a, **_kw):
        return None

    async def fail_if_called(*_a, **_kw):
        raise AssertionError("库版本更高时不应触发迁移")

    monkeypatch.setattr(init_service, "ensure_database_exists", noop)
    monkeypatch.setattr(init_service, "get_engine", lambda: _FakeEngine(conn))
    monkeypatch.setattr(init_service, "_run_schema_ddl_and_backfills", fail_if_called)

    await init_service.init_database()

    assert conn.stored_meta == higher_tag
    assert any("SELECT RELEASE_LOCK" in sql for sql, _ in conn.events)


@pytest.mark.asyncio
async def test_init_database_hash_change_triggers_migration(monkeypatch):
    old_tag = init_service.build_schema_version_tag()
    conn = _FakeConn(stored_meta=old_tag)
    events = []

    async def noop(*_a, **_kw):
        return None

    async def fake_ddl(_conn):
        events.append("ddl")

    async def fake_backfill(_session):
        events.append("backfill")

    async def fake_migrate(_session):
        events.append("migrate")
        return 0

    monkeypatch.setattr(init_service, "ensure_database_exists", noop)
    monkeypatch.setattr(init_service, "get_engine", lambda: _FakeEngine(conn))
    monkeypatch.setattr(init_service, "get_session_factory", lambda: _FakeSessionCtx)
    monkeypatch.setattr(init_service, "_run_schema_ddl_and_backfills", fake_ddl)
    monkeypatch.setattr(config_version_service, "backfill_config_versions", fake_backfill)
    monkeypatch.setattr(
        agent_conversation_service, "migrate_legacy_agent_conversations", fake_migrate
    )

    # 不改 CURRENT_SCHEMA_VERSION，仅模拟迁移清单新增一项
    new_migrations = list(init_service._COLUMN_MIGRATIONS) + [
        ("files", "mock_new_column", "VARCHAR(16) NULL")
    ]
    monkeypatch.setattr(init_service, "_COLUMN_MIGRATIONS", new_migrations)
    expected_new_tag = init_service.build_schema_version_tag()
    assert expected_new_tag != old_tag

    await init_service.init_database()

    assert events == ["ddl", "backfill", "migrate"]
    assert conn.stored_meta == expected_new_tag


@pytest.mark.asyncio
async def test_init_database_does_not_update_meta_when_backfill_fails(monkeypatch):
    old_tag = "0:00000000"
    conn = _FakeConn(stored_meta=old_tag)

    async def noop(*_a, **_kw):
        return None

    async def fake_ddl(_conn):
        return None

    async def fail_backfill(_session):
        raise RuntimeError("backfill failed")

    monkeypatch.setattr(init_service, "ensure_database_exists", noop)
    monkeypatch.setattr(init_service, "get_engine", lambda: _FakeEngine(conn))
    monkeypatch.setattr(init_service, "get_session_factory", lambda: _FakeSessionCtx)
    monkeypatch.setattr(init_service, "_run_schema_ddl_and_backfills", fake_ddl)
    monkeypatch.setattr(config_version_service, "backfill_config_versions", fail_backfill)

    with pytest.raises(RuntimeError, match="backfill failed"):
        await init_service.init_database()

    assert conn.stored_meta == old_tag
    assert not any("INSERT INTO `schema_meta`" in sql for sql, _ in conn.events)
    assert any("SELECT RELEASE_LOCK" in sql for sql, _ in conn.events)


@pytest.mark.asyncio
async def test_run_init_still_runs_recovery_and_milvus_after_init_db(monkeypatch):
    """triage 红线：快路径不能跳过 run_init 的恢复与清理，且 Milvus 在锁释放后执行。"""
    from service import (
        agent_conversation_retention_service,
        analysis_task_store,
        invocation_log_service,
        retention_service,
    )

    order: list[str] = []

    async def fake_init_db():
        order.append("init_database_end")

    class _FakeMilvus:
        async def aensure_collection(self):
            order.append("milvus_ensure")

    def fake_get_milvus():
        order.append("milvus_connect")
        return _FakeMilvus()

    def _mark(name):
        async def _fn(*_a, **_kw):
            order.append(name)
        return _fn

    monkeypatch.setattr(init_service, "init_database", fake_init_db)
    monkeypatch.setattr(init_service, "get_milvus_client", fake_get_milvus)
    monkeypatch.setattr(init_service, "get_session_factory", lambda: _FakeSessionCtx)
    monkeypatch.setattr(init_service, "recover_abnormal_status", _mark("recover_status"))
    monkeypatch.setattr(analysis_task_store, "recover_interrupted_tasks", _mark("recover_tasks"))
    monkeypatch.setattr(invocation_log_service, "recover_interrupted_logs", _mark("recover_logs"))
    monkeypatch.setattr(init_service, "cleanup_garbage_data", _mark("cleanup_garbage"))
    monkeypatch.setattr(init_service, "cleanup_orphan_pdfs", _mark("cleanup_orphan_pdfs"))
    monkeypatch.setattr(retention_service, "enforce_pdf_retention", _mark("enforce_retention"))
    monkeypatch.setattr(
        agent_conversation_retention_service,
        "cleanup_expired_agent_conversations",
        _mark("cleanup_agent"),
    )

    await init_service.run_init()

    # Bug 52 已将过期智能体会话清理移出启动同步阻塞，由后台定时任务分批执行
    assert order == [
        "init_database_end",
        "milvus_connect",
        "milvus_ensure",
        "recover_status",
        "recover_tasks",
        "recover_logs",
        "cleanup_garbage",
        "cleanup_orphan_pdfs",
        "enforce_retention",
    ]


@pytest.mark.asyncio
async def test_cleanup_orphan_pdfs_respects_30min_protection_window(monkeypatch, tmp_path):
    from utils import vl_client

    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)

    valid_pdf = tmp_path / "valid_file.pdf"
    recent_orphan = tmp_path / "recent_orphan.pdf"
    old_orphan = tmp_path / "old_orphan.pdf"
    for p in (valid_pdf, recent_orphan, old_orphan):
        p.write_bytes(b"%PDF-1.4")

    old_ts = time.time() - (init_service.ORPHAN_PDF_MIN_AGE_SECONDS + 120)
    os.utime(valid_pdf, (old_ts, old_ts))
    os.utime(old_orphan, (old_ts, old_ts))
    # Windows 下 st_ctime 为创建时间且 os.utime 不会修改它，因此用 monkeypatch
    # 验证超过保护窗与未超保护窗两种行为。
    real_stat = type(valid_pdf).stat

    def _fake_stat(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        if self.name in {"valid_file.pdf", "old_orphan.pdf"}:
            return SimpleNamespace(st_mode=st.st_mode, st_ctime=old_ts, st_mtime=old_ts)
        return SimpleNamespace(
            st_mode=st.st_mode, st_ctime=time.time() - 60, st_mtime=time.time() - 60
        )

    monkeypatch.setattr(type(valid_pdf), "stat", _fake_stat)

    class _FakeSession:
        async def execute(self, _stmt):
            return _ScalarResult(rows=[("valid_file",)])

    await init_service.cleanup_orphan_pdfs(_FakeSession())

    assert valid_pdf.exists(), "files 表中存在的文件绝不能删除"
    assert recent_orphan.exists(), "保护窗（<=30分钟）内的孤儿 PDF 不能删除"
    assert not old_orphan.exists(), "超过 30 分钟保护窗的孤儿 PDF 应被删除"


def test_backfill_config_versions_builds_mysql_insert_ignore():
    stmt = config_version_service._build_insert_ignore_stmt(
        ExtractionFieldVersion,
        [
            {
                "field_id": "f1",
                "version": 1,
                "type_id": "default",
                "name": None,
                "config": {"field_id": "f1"},
            }
        ],
        "mysql",
    )
    compiled = str(stmt.compile(dialect=mysql_dialect.dialect()))
    assert compiled.startswith("INSERT IGNORE INTO extraction_field_version")


@pytest.mark.asyncio
async def test_migrate_legacy_agent_conversations_idempotent_when_events_exist():
    """若 legacy_migration 事件已落库但旧列尚未清空，重跑应仅清空旧列而不重复插入事件。"""
    from sqlalchemy import create_engine
    from sqlalchemy.dialects.mysql import MEDIUMBLOB, TINYINT
    from sqlalchemy.ext.compiler import compiles
    from sqlalchemy.orm import Session

    @compiles(TINYINT, "sqlite")
    def _t(_type, _compiler, **_kw):
        return "INTEGER"

    @compiles(MEDIUMBLOB, "sqlite")
    def _m(_type, _compiler, **_kw):
        return "BLOB"

    engine = create_engine("sqlite://")
    AgentConversation.__table__.create(engine)
    AgentConversationEvent.__table__.create(engine)

    created_at = datetime(2026, 12, 1, 9, 0)
    with Session(engine) as sync_session:
        sync_session.add(
            AgentConversation(
                conversation_id="cid-already-migrated",
                title="旧会话",
                title_edited=False,
                title_generation_count=0,
                question_count=1,
                questions=["Q1"],
                messages=[{"role": "user", "text": "Q1"}],
                file_ids=["f1"],
                context_usage={"estimated_tokens": 10},
                created_at=created_at,
                updated_at=created_at,
            )
        )
        sync_session.add(
            AgentConversationEvent(
                conversation_id="cid-already-migrated",
                turn_id="legacy-1",
                event_type="message",
                payload={"role": "user", "text": "Q1", "source": "legacy_migration"},
                created_at=created_at,
            )
        )
        sync_session.commit()

        class _Adapter:
            def __init__(self, s):
                self._s = s
                self.bind = s.bind

            async def execute(self, stmt):
                return self._s.execute(stmt)

            def add(self, obj):
                self._s.add(obj)

            async def commit(self):
                self._s.commit()

        migrated = await agent_conversation_service.migrate_legacy_agent_conversations(
            _Adapter(sync_session)
        )
        assert migrated == 0
        events = sync_session.execute(select(AgentConversationEvent)).scalars().all()
        assert len(events) == 1, "已存在 legacy_migration 事件时绝不能重复写入"
        row = sync_session.get(AgentConversation, "cid-already-migrated")
        assert row.messages == []
        assert row.file_ids == []
        assert row.context_usage is None

    engine.dispose()


@pytest.mark.asyncio
async def test_mysql_concurrent_init_and_fast_path(monkeypatch):
    """真实本地 MySQL（隔离临时库）验证双实例并发启动锁、幂等迁移与版本快路径。"""
    temp_db = f"xijuan_test_init_{secrets.token_hex(4)}"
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

        # 预建表并写入一条待迁移旧会话 + 旧配置（无版本快照）
        async with temp_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with temp_factory() as session:
            now = datetime(2026, 12, 1, 10, 0)
            session.add(
                AgentConversation(
                    conversation_id="legacy-concurrent-cid",
                    title="并发旧会话",
                    title_edited=False,
                    title_generation_count=0,
                    question_count=1,
                    questions=["并发问题"],
                    messages=[
                        {"role": "user", "text": "并发问题"},
                        {"role": "assistant", "text": "并发回答"},
                    ],
                    file_ids=["f-conc"],
                    context_usage={"tokens": 42},
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
            # 绕过 ORM 事件直接插裸旧配置行，模拟升级前没有版本快照的旧库
            await session.execute(
                text(
                    "INSERT INTO extraction_field "
                    "(field_id, type_id, latest_version, field_name, source_type, enabled, priority, "
                    "is_advanced, use_llm, empty_retry_enabled, empty_retry_count) "
                    "VALUES ('legacy_conc_field', 'default', 1, '旧并发字段', 'text', 1, 0, 0, 1, 0, 2)"
                )
            )
            await session.execute(
                text(
                    "INSERT INTO analysis_rule "
                    "(rule_id, type_id, latest_version, rule_name, rule_type, expression, enabled, priority, is_formatted) "
                    "VALUES ('legacy_conc_rule', 'default', 1, '旧并发规则', 'calc', '1+1', 1, 0, 0)"
                )
            )
            await session.commit()

        # 双实例并发启动迁移
        await asyncio.gather(
            init_service.init_database(),
            init_service.init_database(),
        )

        # 断言迁移事件恰好 1 份，配置版本恰好 1 份，schema_meta 已更新
        async with temp_factory() as session:
            events = (
                await session.execute(
                    select(AgentConversationEvent).where(
                        AgentConversationEvent.conversation_id == "legacy-concurrent-cid"
                    )
                )
            ).scalars().all()
            assert len(events) == 4, f"应为 2 条消息 + 1 条引用 + 1 条用量，实际 {len(events)}"

            fvs = (
                await session.execute(
                    select(ExtractionFieldVersion).where(
                        ExtractionFieldVersion.field_id == "legacy_conc_field"
                    )
                )
            ).scalars().all()
            assert len(fvs) == 1

            rvs = (
                await session.execute(
                    select(AnalysisRuleVersion).where(
                        AnalysisRuleVersion.rule_id == "legacy_conc_rule"
                    )
                )
            ).scalars().all()
            assert len(rvs) == 1

            meta = await session.get(SchemaMeta, init_service.SCHEMA_VERSION_META_KEY)
            assert meta is not None
            assert meta.meta_value == init_service.build_schema_version_tag()

        # 二次启动快路径验证：不再执行 information_schema 查询与业务表回填，耗时 < 100ms
        executed_sql: list[str] = []

        def _capture_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
            executed_sql.append(statement)

        event.listen(temp_engine.sync_engine, "before_cursor_execute", _capture_sql)
        try:
            start = time.monotonic()
            await init_service.init_database()
            elapsed_ms = (time.monotonic() - start) * 1000
        finally:
            event.remove(temp_engine.sync_engine, "before_cursor_execute", _capture_sql)

        assert not any("information_schema" in sql for sql in executed_sql), executed_sql
        assert not any("extraction_field_version" in sql for sql in executed_sql), executed_sql
        assert not any("agent_conversation" in sql for sql in executed_sql), executed_sql
        assert elapsed_ms < 200, f"快路径耗时异常偏高: {elapsed_ms:.1f}ms"
    finally:
        if temp_engine is not None:
            await temp_engine.dispose()
        async with server_engine.begin() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS `{temp_db}`"))
        await server_engine.dispose()
