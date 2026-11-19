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
