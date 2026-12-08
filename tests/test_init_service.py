"""数据库启动迁移的安全性测试。"""

from __future__ import annotations

import pytest

from service.init_service import _ensure_config_identity_unique_index


class FakeResult:
    def __init__(self, *, scalar=None, rows=()):
        self._scalar = scalar
        self._rows = list(rows)

    def scalar(self):
        return self._scalar

    def fetchall(self):
        return self._rows


class FakeConnection:
    def __init__(self, *, table_exists=True, column_exists=True, indexes=(), duplicates=()):
        self.table_exists = table_exists
        self.column_exists = column_exists
        self.indexes = list(indexes)
        self.duplicates = list(duplicates)
        self.statements = []

    async def execute(self, statement, _params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "information_schema.TABLES" in sql:
            return FakeResult(scalar=int(self.table_exists))
        if "information_schema.COLUMNS" in sql:
            return FakeResult(scalar=int(self.column_exists))
        if "information_schema.STATISTICS" in sql:
            return FakeResult(rows=self.indexes)
        if sql.startswith("SELECT `field_id`") or sql.startswith("SELECT `rule_id`"):
            return FakeResult(rows=self.duplicates)
        return FakeResult()


class FakeAttachmentBlobConnection:
    def __init__(self, data_type):
        self.data_type = data_type
        self.statements = []

    async def execute(self, statement, _params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "information_schema.COLUMNS" in sql:
            return FakeResult(scalar=self.data_type)
        return FakeResult()


@pytest.mark.anyio
async def test_new_database_skips_legacy_index_migration():
    conn = FakeConnection(table_exists=False)

    await _ensure_config_identity_unique_index(
        conn,
        table_name="extraction_field",
        column_name="field_id",
        index_name="uq_extraction_field_field_id",
    )

    assert len(conn.statements) == 1


@pytest.mark.anyio
async def test_legacy_composite_primary_key_gets_single_column_unique_index():
    conn = FakeConnection(
        indexes=[
            ("PRIMARY", 0, 1, "project_id"),
            ("PRIMARY", 0, 2, "field_id"),
        ]
    )

    await _ensure_config_identity_unique_index(
        conn,
        table_name="extraction_field",
        column_name="field_id",
        index_name="uq_extraction_field_field_id",
    )

    assert any(
        "CREATE UNIQUE INDEX `uq_extraction_field_field_id`" in statement
        for statement in conn.statements
    )


@pytest.mark.anyio
async def test_existing_single_column_unique_index_is_preserved():
    conn = FakeConnection(indexes=[("uq_field_id", 0, 1, "field_id")])

    await _ensure_config_identity_unique_index(
        conn,
        table_name="extraction_field",
        column_name="field_id",
        index_name="uq_extraction_field_field_id",
    )

    assert not any("CREATE UNIQUE INDEX" in statement for statement in conn.statements)


@pytest.mark.anyio
async def test_legacy_agent_attachment_blob_is_upgraded_to_mediumblob():
    from service import init_service

    ensure = getattr(init_service, "_ensure_agent_attachment_mediumblob", None)
    assert callable(ensure)
    conn = FakeAttachmentBlobConnection("blob")

    await ensure(conn)

    assert any(
        "MODIFY COLUMN `image_bytes` MEDIUMBLOB NOT NULL" in statement
        for statement in conn.statements
    )


@pytest.mark.anyio
async def test_agent_attachment_mediumblob_is_not_altered_again():
    from service.init_service import _ensure_agent_attachment_mediumblob

    conn = FakeAttachmentBlobConnection("mediumblob")

    await _ensure_agent_attachment_mediumblob(conn)

    assert not any("ALTER TABLE" in statement for statement in conn.statements)


@pytest.mark.anyio
async def test_duplicate_legacy_ids_stop_migration_without_ddl():
    conn = FakeConnection(
        indexes=[("PRIMARY", 0, 1, "project_id"), ("PRIMARY", 0, 2, "rule_id")],
        duplicates=[("duplicate_rule", 2)],
    )

    with pytest.raises(RuntimeError, match="analysis_rule.rule_id.*duplicate_rule"):
        await _ensure_config_identity_unique_index(
            conn,
            table_name="analysis_rule",
            column_name="rule_id",
            index_name="uq_analysis_rule_rule_id",
        )

    assert not any("CREATE UNIQUE INDEX" in statement for statement in conn.statements)


@pytest.mark.anyio
async def test_startup_continues_when_milvus_is_unavailable(monkeypatch):
    from service import (
        agent_conversation_retention_service,
        analysis_task_store,
        init_service,
        invocation_log_service,
        retention_service,
    )

    class FakeSessionContext:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return None

    class FailedMilvusClient:
        def connect(self):
            raise RuntimeError("Milvus unavailable")

        def ensure_collection(self):
            raise AssertionError("must not check the collection after a failed connection")

    async def noop(*args, **kwargs):
        return None

    cleanup_args = {}
    agent_retention_calls = []

    async def capture_cleanup(session, *, milvus_client):
        cleanup_args["milvus_client"] = milvus_client

    async def fail_agent_retention(_session):
        agent_retention_calls.append(True)
        raise RuntimeError("temporary retention failure")

    monkeypatch.setattr(init_service, "init_database", noop)
    monkeypatch.setattr(init_service, "MilvusClient", FailedMilvusClient)
    monkeypatch.setattr(init_service, "get_session_factory", lambda: FakeSessionContext)
    monkeypatch.setattr(init_service, "recover_abnormal_status", noop)
    monkeypatch.setattr(init_service, "cleanup_garbage_data", capture_cleanup)
    monkeypatch.setattr(init_service, "cleanup_orphan_pdfs", noop)
    monkeypatch.setattr(
        agent_conversation_retention_service,
        "cleanup_expired_agent_conversations",
        fail_agent_retention,
    )
    monkeypatch.setattr(analysis_task_store, "recover_interrupted_tasks", noop)
    monkeypatch.setattr(invocation_log_service, "recover_interrupted_logs", noop)
    monkeypatch.setattr(retention_service, "enforce_pdf_retention", noop)

    await init_service.run_init()

    assert cleanup_args["milvus_client"] is None
    assert agent_retention_calls == [True]


@pytest.mark.anyio
async def test_garbage_cleanup_keeps_sql_cleanup_when_milvus_is_unavailable():
    from service.init_service import cleanup_garbage_data

    class FakeResult:
        def __init__(self, rows=()):
            self.rows = list(rows)

        def fetchall(self):
            return self.rows

    class FakeSession:
        def __init__(self):
            self.statements = []
            self.select_count = 0
            self.committed = False

        async def execute(self, statement):
            sql = str(statement)
            self.statements.append(sql)
            if sql.lstrip().upper().startswith("SELECT"):
                self.select_count += 1
                rows = [("failed-file",)] if self.select_count == 1 else []
                return FakeResult(rows)
            return FakeResult()

        async def commit(self):
            self.committed = True

    session = FakeSession()

    await cleanup_garbage_data(session, milvus_client=None)

    assert sum(sql.lstrip().upper().startswith("DELETE") for sql in session.statements) == 3
    assert session.committed
