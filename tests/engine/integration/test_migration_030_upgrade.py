"""Migration 030 on a populated 029 database: deleted_rule_backups is added with the shape
icecream-backend builds on, no row changes, a definition must be JSON, the table refuses every
UPDATE and DELETE, and it stays closed to the portal's role.

The table cannot be cleaned, so every test writes rows under its own uid and asserts on that uid
only."""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from alembic import command
from alerts_bi_operations.review.publication import publish_run
from alerts_bi_shared.db.connection import Database, connect
from sqlalchemy.exc import DBAPIError, IntegrityError
from src.engine.config import load_config
from src.engine.db import migrate as migrations
from src.engine.db.repositories import PersistencePayload, persist_run
from src.readiness import check_schema

from tests.engine.helpers.sql import sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
PREVIOUS_HEAD = "029_team_department_group"
HEAD = "030_deleted_rule_backups"
BINARY = "Latin1_General_100_BIN2"
NOW = datetime(2026, 12, 10, 9, 0, 0)
RUN = "1" * 64
INSERT_BACKUP = (
    "INSERT INTO deleted_rule_backups (rule_uid, folder_uid, title, deleted_by, deleted_at, "
    "definition) VALUES (:rule_uid, :folder_uid, :title, :deleted_by, :now, :definition)"
)


def _uid() -> str:
    return f"icecream-it-{secrets.token_hex(6)}"


def _definition(uid: str) -> str:
    # The shape Grafana's provisioning API returns, cut to what the tests need.
    return json.dumps(
        {
            "uid": uid,
            "title": "Kafka consumer lag",
            "folderUID": "folder-1",
            "ruleGroup": "kafka",
            "data": [{"refId": "A", "model": {"expr": "kafka_consumergroup_lag > 1000"}}],
            "labels": {"severity": "warning"},
            "annotations": {"summary": "Consumer lag is high"},
        }
    )


def _reset_to(monkeypatch: pytest.MonkeyPatch, head: str) -> None:
    def to_head(sql: object, database: str) -> tuple[list[str], list[str]]:
        command.upgrade(migrations.alembic_config(CONFIG.sql, database), head)
        return [], []

    with monkeypatch.context() as patch:
        patch.setattr(migrations, "migrate", to_head)
        try:
            migrations.reset_test_database(CONFIG.sql, DB)
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"SQL Server is not reachable: {exc}")


def _counts(db: Database) -> dict[str, int]:
    return {
        table: db.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"]  # type: ignore[index]
        for table in ("runs", "alert_findings", "review_publications", "run_icecream_alerts")
    }


def _backup(db: Database, **overrides: Any) -> str:
    uid = str(overrides.pop("rule_uid", _uid()))
    row: dict[str, Any] = {
        "rule_uid": uid,
        "folder_uid": "folder-1",
        "title": "Kafka consumer lag",
        "deleted_by": "ana",
        "now": NOW,
        "definition": _definition(uid),
    }
    row.update(overrides)
    db.execute(INSERT_BACKUP, row)
    return uid


def _titles(db: Database, uid: str) -> list[str]:
    rows = db.query("SELECT title FROM deleted_rule_backups WHERE rule_uid = :uid", {"uid": uid})
    return [str(row["title"]) for row in rows]


@pytest.fixture(scope="module")
def upgraded() -> Iterator[Database]:
    with pytest.MonkeyPatch.context() as monkeypatch:
        _reset_to(monkeypatch, PREVIOUS_HEAD)
    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == PREVIOUS_HEAD
        persist_run(
            db,
            PersistencePayload(run=sample_run(run_id=RUN), findings=[sample_finding(run_id=RUN)]),
        )
        publish_run(db, RUN, allow_gap=True)
        db.commit()
        before = _counts(db)
        assert before == {
            "runs": 1,
            "alert_findings": 1,
            "review_publications": 1,
            "run_icecream_alerts": 1,
        }
        with pytest.raises(ValueError, match=HEAD):
            check_schema(db)
        db.rollback()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [HEAD]
    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == HEAD
        assert _counts(db) == before
        check_schema(db)
        yield db


def test_the_upgrade_writes_no_row(upgraded: Database) -> None:
    assert upgraded.query_one("SELECT COUNT(*) AS n FROM deleted_rule_backups") == {"n": 0}


def test_deleted_rule_backups_has_the_planned_columns_and_index(upgraded: Database) -> None:
    rows = upgraded.query(
        "SELECT COLUMN_NAME AS name, DATA_TYPE AS type, CHARACTER_MAXIMUM_LENGTH AS length, "
        "DATETIME_PRECISION AS precision, IS_NULLABLE AS nullable, COLLATION_NAME AS collation "
        "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = N'deleted_rule_backups' "
        "ORDER BY ORDINAL_POSITION"
    )
    shapes = {}
    for row in rows:
        size = row["length"] if row["length"] is not None else row["precision"]
        sized = row["type"] if size is None else f"{row['type']}({size})"
        shapes[str(row["name"])] = (
            f"{sized} {'null' if row['nullable'] == 'YES' else 'not null'}"
            f"{' bin2' if row['collation'] == BINARY else ''}"
        )
    assert shapes == {
        "id": "bigint not null",
        "rule_uid": "nvarchar(64) not null bin2",
        "folder_uid": "nvarchar(64) not null bin2",
        "title": "nvarchar(512) not null",
        "deleted_by": "nvarchar(256) not null",
        "deleted_at": "datetime2(3) not null",
        "definition": "nvarchar(-1) not null",
    }
    indexes = upgraded.query(
        "SELECT i.name AS name, c.name AS column_name, i.is_unique AS is_unique "
        "FROM sys.indexes AS i "
        "JOIN sys.index_columns AS ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
        "JOIN sys.columns AS c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
        "WHERE i.object_id = OBJECT_ID(N'deleted_rule_backups') AND i.name IS NOT NULL "
        "ORDER BY i.name, ic.key_ordinal"
    )
    found: dict[str, tuple[list[str], bool]] = {}
    for row in indexes:
        found.setdefault(str(row["name"]), ([], bool(row["is_unique"])))[0].append(
            str(row["column_name"])
        )
    assert found == {
        "pk_deleted_rule_backups": (["id"], True),
        "ix_deleted_rule_backups_rule": (["rule_uid", "deleted_at"], False),
    }


def test_a_backup_is_stored_and_its_definition_kept_as_written(upgraded: Database) -> None:
    uid = _backup(upgraded)
    upgraded.commit()
    stored = upgraded.query_one(
        "SELECT folder_uid, title, deleted_by, definition FROM deleted_rule_backups "
        "WHERE rule_uid = :uid",
        {"uid": uid},
    )
    assert stored == {
        "folder_uid": "folder-1",
        "title": "Kafka consumer lag",
        "deleted_by": "ana",
        "definition": _definition(uid),
    }


def test_a_rule_deleted_twice_keeps_both_backups(upgraded: Database) -> None:
    uid = _backup(upgraded)
    _backup(upgraded, rule_uid=uid, title="Kafka consumer lag (recreated)")
    upgraded.commit()
    assert sorted(_titles(upgraded, uid)) == [
        "Kafka consumer lag",
        "Kafka consumer lag (recreated)",
    ]


@pytest.mark.parametrize("definition", ["not json", '{"uid": ', ""])
def test_a_definition_that_is_not_json_is_refused(upgraded: Database, definition: str) -> None:
    with pytest.raises(IntegrityError, match="ck_deleted_rule_backups_definition"):
        _backup(upgraded, definition=definition)
    upgraded.rollback()


def test_rule_uids_compare_exactly(upgraded: Database) -> None:
    upper = _uid().upper()
    _backup(upgraded, rule_uid=upper)
    _backup(upgraded, rule_uid=upper.lower())
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT COUNT(*) AS n FROM deleted_rule_backups WHERE rule_uid = :uid", {"uid": upper}
    ) == {"n": 1}


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE deleted_rule_backups SET title = N'changed' WHERE rule_uid = :uid",
        "DELETE FROM deleted_rule_backups WHERE rule_uid = :uid",
    ],
)
def test_a_backup_cannot_be_updated_or_deleted(upgraded: Database, statement: str) -> None:
    uid = _backup(upgraded)
    upgraded.commit()
    with pytest.raises(DBAPIError, match=r"50030.*deleted_rule_backups is append-only"):
        upgraded.execute(statement, {"uid": uid})
    upgraded.rollback()
    assert _titles(upgraded, uid) == ["Kafka consumer lag"]


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT TOP 1 * FROM deleted_rule_backups",
        "INSERT INTO deleted_rule_backups (rule_uid, folder_uid, title, deleted_by, deleted_at, "
        "definition) VALUES (N'x', N'x', N'x', N'x', SYSUTCDATETIME(), N'{}')",
    ],
)
def test_the_reader_role_cannot_touch_deleted_rule_backups(
    upgraded: Database, statement: str
) -> None:
    upgraded.execute(
        "IF USER_ID(N'backups_reader') IS NULL CREATE USER backups_reader WITHOUT LOGIN"
    )
    upgraded.execute("ALTER ROLE alerts_bi_reader ADD MEMBER backups_reader")
    # Without a DENY, db_datareader would let this user read the table.
    upgraded.execute("ALTER ROLE db_datareader ADD MEMBER backups_reader")
    upgraded.commit()
    upgraded.execute("EXECUTE AS USER = N'backups_reader'")
    try:
        with pytest.raises(Exception, match="permission was denied"):
            upgraded.query(statement)
    finally:
        upgraded.execute("REVERT")
        upgraded.rollback()
