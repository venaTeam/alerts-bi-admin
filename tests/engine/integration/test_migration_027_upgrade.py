"""Migration 027 on a populated 026 database: rule_changes is added with the shape icecream-backend
builds on, no row changes, the table refuses every UPDATE and DELETE, and it stays closed to the
portal's role.

The table cannot be cleaned, so every test writes rows under its own uid and asserts on that uid
only."""

from __future__ import annotations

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
PREVIOUS_HEAD = "026_rule_migrations"
BINARY = "Latin1_General_100_BIN2"
NOW = datetime(2026, 12, 2, 9, 0, 0)
RUN = "1" * 64
INSERT_CHANGE = (
    "INSERT INTO rule_changes (rule_uid, rule_title, folder_uid, team_id, action, fields, "
    "reopened_original_uid, changed_by, changed_at) VALUES (:rule_uid, :rule_title, "
    ":folder_uid, :team_id, :action, :fields, :reopened_original_uid, :changed_by, :now)"
)
INSERT_MIGRATION = (
    "INSERT INTO rule_migrations (original_uid, original_title, created_uid, created_title, "
    "folder_uid, deleted_original, created_via, migrated_by, migrated_at, team_id, source, "
    "source_id) VALUES (:original_uid, N'Disk full', N'copy-1', N'Disk full -v2', N'folder-1', "
    "0, N'create', N'ana', :now, N'checkout-api', N'icecream', NULL)"
)


def _uid() -> str:
    return f"icecream-it-{secrets.token_hex(6)}"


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
        for table in (
            "runs",
            "alert_findings",
            "review_publications",
            "run_icecream_alerts",
            "rule_migrations",
        )
    }


def _change(db: Database, **overrides: Any) -> str:
    row: dict[str, Any] = {
        "rule_uid": _uid(),
        "rule_title": "Disk full",
        "folder_uid": "folder-1",
        "team_id": "checkout-api",
        "action": "edit_v2",
        "fields": '["for","severity"]',
        "reopened_original_uid": None,
        "changed_by": "ana",
        "now": NOW,
    }
    row.update(overrides)
    db.execute(INSERT_CHANGE, row)
    return str(row["rule_uid"])


def _titles(db: Database, uid: str) -> list[str]:
    rows = db.query("SELECT rule_title FROM rule_changes WHERE rule_uid = :uid", {"uid": uid})
    return [str(row["rule_title"]) for row in rows]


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
        db.execute(INSERT_MIGRATION, {"original_uid": "orig-1", "now": NOW})
        db.commit()
        before = _counts(db)
        assert before == {
            "runs": 1,
            "alert_findings": 1,
            "review_publications": 1,
            "run_icecream_alerts": 1,
            "rule_migrations": 1,
        }
        with pytest.raises(ValueError, match="027_rule_changes"):
            check_schema(db)
        db.rollback()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [
        "027_rule_changes",
        "028_team_links_requests",
        "029_team_department_group",
        "030_deleted_rule_backups",
    ]
    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == "030_deleted_rule_backups"
        assert _counts(db) == before
        check_schema(db)
        yield db


def test_the_upgrade_writes_no_row(upgraded: Database) -> None:
    assert upgraded.query_one("SELECT COUNT(*) AS n FROM rule_changes") == {"n": 0}


def test_rule_changes_has_the_planned_columns_and_index(upgraded: Database) -> None:
    rows = upgraded.query(
        "SELECT COLUMN_NAME AS name, DATA_TYPE AS type, CHARACTER_MAXIMUM_LENGTH AS length, "
        "DATETIME_PRECISION AS precision, IS_NULLABLE AS nullable, COLLATION_NAME AS collation "
        "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = N'rule_changes' "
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
        "rule_title": "nvarchar(512) not null",
        "folder_uid": "nvarchar(64) not null bin2",
        "team_id": "nvarchar(128) null bin2",
        "action": "nvarchar(16) not null",
        "fields": "nvarchar(-1) null",
        "reopened_original_uid": "nvarchar(64) null bin2",
        "changed_by": "nvarchar(256) not null",
        "changed_at": "datetime2(3) not null",
    }
    indexes = upgraded.query(
        "SELECT i.name AS name, c.name AS column_name, i.is_unique AS is_unique "
        "FROM sys.indexes AS i "
        "JOIN sys.index_columns AS ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
        "JOIN sys.columns AS c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
        "WHERE i.object_id = OBJECT_ID(N'rule_changes') AND i.name IS NOT NULL "
        "ORDER BY i.name, ic.key_ordinal"
    )
    found: dict[str, tuple[list[str], bool]] = {}
    for row in indexes:
        found.setdefault(str(row["name"]), ([], bool(row["is_unique"])))[0].append(
            str(row["column_name"])
        )
    assert found == {
        "pk_rule_changes": (["id"], True),
        "ix_rule_changes_rule": (["rule_uid", "changed_at"], False),
    }


@pytest.mark.parametrize("action", ["edit_v1", "edit_v2", "delete", "delete_original"])
def test_a_change_of_each_action_is_stored(upgraded: Database, action: str) -> None:
    uid = _change(
        upgraded, action=action, fields=None, team_id=None, reopened_original_uid="orig-1"
    )
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT action, fields, team_id, reopened_original_uid FROM rule_changes "
        "WHERE rule_uid = :uid",
        {"uid": uid},
    ) == {"action": action, "fields": None, "team_id": None, "reopened_original_uid": "orig-1"}


def test_the_fields_are_kept_as_written(upgraded: Database) -> None:
    uid = _change(upgraded, fields='["annotations.summary","for"]')
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT fields FROM rule_changes WHERE rule_uid = :uid", {"uid": uid}
    ) == {"fields": '["annotations.summary","for"]'}


def test_an_action_outside_the_four_is_refused(upgraded: Database) -> None:
    with pytest.raises(IntegrityError):
        _change(upgraded, action="rename")
    upgraded.rollback()


def test_rule_uids_and_teams_compare_exactly(upgraded: Database) -> None:
    upper = _uid().upper()
    _change(upgraded, rule_uid=upper, team_id="Checkout")
    _change(upgraded, rule_uid=upper.lower(), team_id="checkout")
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT COUNT(*) AS n FROM rule_changes WHERE rule_uid = :uid AND team_id = N'Checkout'",
        {"uid": upper},
    ) == {"n": 1}


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE rule_changes SET rule_title = N'changed' WHERE rule_uid = :uid",
        "DELETE FROM rule_changes WHERE rule_uid = :uid",
    ],
)
def test_a_change_cannot_be_updated_or_deleted(upgraded: Database, statement: str) -> None:
    uid = _change(upgraded)
    upgraded.commit()
    with pytest.raises(DBAPIError, match=r"50027.*rule_changes is append-only"):
        upgraded.execute(statement, {"uid": uid})
    upgraded.rollback()
    assert _titles(upgraded, uid) == ["Disk full"]


def test_a_rule_made_from_scratch_has_no_original_in_the_registry(upgraded: Database) -> None:
    # 026 already allows it; this guards 027 and later revisions against tightening it.
    upgraded.execute(INSERT_MIGRATION, {"original_uid": None, "now": NOW})
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT COUNT(*) AS n FROM rule_migrations WHERE original_uid IS NULL"
    ) == {"n": 1}


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT TOP 1 * FROM rule_changes",
        "INSERT INTO rule_changes (rule_uid, rule_title, folder_uid, action, changed_by, "
        "changed_at) VALUES (N'x', N'x', N'x', N'delete', N'x', SYSUTCDATETIME())",
    ],
)
def test_the_reader_role_cannot_touch_rule_changes(upgraded: Database, statement: str) -> None:
    upgraded.execute(
        "IF USER_ID(N'changes_reader') IS NULL CREATE USER changes_reader WITHOUT LOGIN"
    )
    upgraded.execute("ALTER ROLE alerts_bi_reader ADD MEMBER changes_reader")
    # Without a DENY, db_datareader would let this user read the table.
    upgraded.execute("ALTER ROLE db_datareader ADD MEMBER changes_reader")
    upgraded.commit()
    upgraded.execute("EXECUTE AS USER = N'changes_reader'")
    try:
        with pytest.raises(Exception, match="permission was denied"):
            upgraded.query(statement)
    finally:
        upgraded.execute("REVERT")
        upgraded.rollback()
