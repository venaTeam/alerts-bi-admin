"""Migrations 025 and 026 on a populated 024 database: the session and migration registry
tables are added with the shapes icecream-backend builds on, no row changes, and the tables
stay closed to the portal's role."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from hashlib import sha256
from typing import Any

import pytest
from alembic import command
from alerts_bi_operations.review.publication import publish_run
from alerts_bi_shared.db.connection import Database, connect
from sqlalchemy.exc import IntegrityError
from src.engine.config import load_config
from src.engine.db import migrate as migrations
from src.engine.db.repositories import PersistencePayload, persist_run
from src.readiness import check_schema

from tests.engine.helpers.sql import sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
PREVIOUS_HEAD = "024_icecream_alerts"
NEW = ["025_web_sessions", "026_rule_migrations"]
BINARY = "Latin1_General_100_BIN2"
CLOSED = ("web_sessions", "rule_migrations", "rule_migration_seed_scans")
NOW = datetime(2026, 12, 2, 9, 0, 0)
RUN = "1" * 64
BLOCKER = "rule_migration_seed_scans"
INSERT_MIGRATION = (
    "INSERT INTO rule_migrations (original_uid, original_title, created_uid, created_title, "
    "folder_uid, deleted_original, created_via, migrated_by, migrated_at, team_id, source, "
    "source_id) VALUES (:original_uid, :original_title, :created_uid, :created_title, "
    ":folder_uid, 0, :created_via, :migrated_by, :now, :team_id, :source, :source_id)"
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


def _migration(db: Database, **overrides: Any) -> None:
    row = {
        "original_uid": "orig-1",
        "original_title": "Disk full",
        "created_uid": "copy-1",
        "created_title": "Disk full -v2",
        "folder_uid": "folder-1",
        "created_via": "clone",
        "migrated_by": "ana",
        "now": NOW,
        "team_id": "checkout-api",
        "source": "icecream",
        "source_id": None,
    }
    db.execute(INSERT_MIGRATION, {**row, **overrides})


def _columns(db: Database, table: str) -> dict[str, str]:
    rows = db.query(
        "SELECT COLUMN_NAME AS name, DATA_TYPE AS type, CHARACTER_MAXIMUM_LENGTH AS length, "
        "DATETIME_PRECISION AS precision, IS_NULLABLE AS nullable, COLLATION_NAME AS collation "
        "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = :table ORDER BY ORDINAL_POSITION",
        {"table": table},
    )
    shapes = {}
    for row in rows:
        size = row["length"] if row["length"] is not None else row["precision"]
        sized = row["type"] if size is None else f"{row['type']}({size})"
        shapes[str(row["name"])] = (
            f"{sized} {'null' if row['nullable'] == 'YES' else 'not null'}"
            f"{' bin2' if row['collation'] == BINARY else ''}"
        )
    return shapes


def _indexes(db: Database, table: str) -> dict[str, tuple[list[str], bool, str | None]]:
    rows = db.query(
        "SELECT i.name AS name, c.name AS column_name, i.is_unique AS is_unique, "
        "i.filter_definition AS filter FROM sys.indexes AS i "
        "JOIN sys.index_columns AS ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
        "JOIN sys.columns AS c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
        "WHERE i.object_id = OBJECT_ID(:table) AND i.name IS NOT NULL "
        "ORDER BY i.name, ic.key_ordinal",
        {"table": table},
    )
    found: dict[str, tuple[list[str], bool, str | None]] = {}
    for row in rows:
        keys, _unique, _filter = found.setdefault(
            str(row["name"]), ([], bool(row["is_unique"]), row["filter"])
        )
        keys.append(str(row["column_name"]))
    return found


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
        with pytest.raises(ValueError, match="025_web_sessions"):
            check_schema(db)
        db.rollback()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [
        *NEW,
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
    for table in CLOSED:
        assert upgraded.query_one(f"SELECT COUNT(*) AS n FROM {table}") == {"n": 0}, table


def test_web_sessions_has_the_planned_columns_and_nothing_that_could_hold_a_password(
    upgraded: Database,
) -> None:
    assert _columns(upgraded, "web_sessions") == {
        "id_hash": "binary(32) not null",
        "login": "nvarchar(256) not null",
        "user_id": "int not null",
        "org_role": "nvarchar(32) not null",
        "teams": "nvarchar(-1) not null",
        "created_at": "datetime2(3) not null",
        "last_used_at": "datetime2(3) not null",
        "last_verified_at": "datetime2(3) not null",
    }
    assert (
        upgraded.query(
            "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_NAME = N'web_sessions' AND COLUMN_NAME LIKE N'%pass%'"
        )
        == []
    )
    assert _indexes(upgraded, "web_sessions") == {
        "pk_web_sessions": (["id_hash"], True, None),
        "ix_web_sessions_last_used": (["last_used_at"], False, None),
    }


def test_a_session_is_stored_once_for_each_id_hash(upgraded: Database) -> None:
    insert = (
        "INSERT INTO web_sessions (id_hash, login, user_id, org_role, teams, created_at, "
        "last_used_at, last_verified_at) VALUES (:id, N'ana', 7, N'Editor', N'[\"a\",\"B\"]', "
        ":now, :now, :now)"
    )
    digest = sha256(b"session-id").digest()
    upgraded.execute(insert, {"id": digest, "now": NOW})
    upgraded.commit()
    assert upgraded.query_one("SELECT id_hash, teams FROM web_sessions") == {
        "id_hash": digest,
        "teams": '["a","B"]',
    }
    with pytest.raises(IntegrityError):
        upgraded.execute(insert, {"id": digest, "now": NOW})
    upgraded.rollback()
    upgraded.execute("DELETE FROM web_sessions")
    upgraded.commit()


def test_the_registry_tables_have_the_planned_columns_and_indexes(upgraded: Database) -> None:
    assert _columns(upgraded, "rule_migrations") == {
        "id": "bigint not null",
        "original_uid": "nvarchar(64) null bin2",
        "original_title": "nvarchar(512) null",
        "created_uid": "nvarchar(64) null bin2",
        "created_title": "nvarchar(512) null",
        "folder_uid": "nvarchar(64) null bin2",
        "deleted_original": "bit not null",
        "created_via": "nvarchar(32) not null",
        "migrated_by": "nvarchar(256) null",
        "migrated_at": "datetime2(3) not null",
        "team_id": "nvarchar(128) null bin2",
        "source": "nvarchar(16) not null",
        "source_id": "nvarchar(64) null",
    }
    assert _columns(upgraded, "rule_migration_seed_scans") == {
        "folder_uid": "nvarchar(64) not null bin2",
        "seeded_at": "datetime2(3) not null",
        "pairs_found": "int not null",
    }
    indexes = _indexes(upgraded, "rule_migrations")
    unique_source = indexes.pop("ux_rule_migrations_source")
    assert unique_source[:2] == (["source", "source_id"], True)
    assert unique_source[2] is not None and "IS NOT NULL" in unique_source[2]
    assert indexes == {
        "pk_rule_migrations": (["id"], True, None),
        "ix_rule_migrations_original": (["original_uid"], False, None),
        "ix_rule_migrations_created": (["created_uid"], False, None),
        "ix_rule_migrations_team": (["team_id"], False, None),
        "ix_rule_migrations_folder": (["folder_uid"], False, None),
    }
    assert _indexes(upgraded, "rule_migration_seed_scans") == {
        "pk_rule_migration_seed_scans": (["folder_uid"], True, None)
    }


def test_a_source_id_is_unique_within_its_source(upgraded: Database) -> None:
    _migration(upgraded, source="old tool", source_id="7")
    _migration(upgraded, source="icecream", source_id="7")
    upgraded.commit()
    with pytest.raises(IntegrityError):
        _migration(upgraded, source="old tool", source_id="7", original_uid="other")
    upgraded.rollback()


def test_rows_without_a_source_id_are_not_limited(upgraded: Database) -> None:
    for _ in range(2):
        _migration(upgraded, source="icecream", source_id=None)
        _migration(upgraded, source="old tool", source_id=None)
    upgraded.commit()


def test_a_created_rule_has_no_original(upgraded: Database) -> None:
    _migration(
        upgraded,
        original_uid=None,
        original_title=None,
        created_via="create",
        source="old tool",
        source_id="21",
    )
    # What the backend writes for a seeded pair: nobody migrated it, and nothing ties it to a team.
    _migration(upgraded, created_via="seed", migrated_by=None, team_id=None)
    upgraded.commit()
    row = upgraded.query_one(
        "SELECT original_uid, original_title, created_uid FROM rule_migrations "
        "WHERE source_id = N'21'"
    )
    assert row == {"original_uid": None, "original_title": None, "created_uid": "copy-1"}


def test_a_row_of_the_old_tool_may_have_no_folder(upgraded: Database) -> None:
    # The old tool's own file allows it, and the import is one transaction.
    _migration(upgraded, folder_uid=None, source="old tool", source_id="31")
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT folder_uid, created_uid FROM rule_migrations WHERE source_id = N'31'"
    ) == {"folder_uid": None, "created_uid": "copy-1"}


def test_a_source_is_the_icecream_or_the_old_tool(upgraded: Database) -> None:
    with pytest.raises(IntegrityError):
        _migration(upgraded, source="somewhere else")
    upgraded.rollback()


def test_rule_uids_and_teams_compare_exactly(upgraded: Database) -> None:
    _migration(upgraded, original_uid="Abc", team_id="Checkout")
    _migration(upgraded, original_uid="abc", team_id="checkout")
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT COUNT(*) AS n FROM rule_migrations WHERE original_uid = N'Abc' "
        "AND team_id = N'Checkout'"
    ) == {"n": 1}


def test_a_folder_is_scanned_once(upgraded: Database) -> None:
    insert = (
        "INSERT INTO rule_migration_seed_scans (folder_uid, seeded_at, pairs_found) "
        "VALUES (:folder, :now, 3)"
    )
    upgraded.execute(insert, {"folder": "f1", "now": NOW})
    upgraded.execute(insert, {"folder": "F1", "now": NOW})
    upgraded.commit()
    with pytest.raises(IntegrityError):
        upgraded.execute(insert, {"folder": "f1", "now": NOW})
    upgraded.rollback()


@pytest.mark.parametrize("name", CLOSED)
def test_the_reader_role_cannot_touch_the_new_tables(upgraded: Database, name: str) -> None:
    upgraded.execute(
        "IF USER_ID(N'registry_reader') IS NULL CREATE USER registry_reader WITHOUT LOGIN"
    )
    upgraded.execute("ALTER ROLE alerts_bi_reader ADD MEMBER registry_reader")
    # Without a DENY, db_datareader would let this user read every new table.
    upgraded.execute("ALTER ROLE db_datareader ADD MEMBER registry_reader")
    upgraded.commit()
    upgraded.execute("EXECUTE AS USER = N'registry_reader'")
    try:
        with pytest.raises(Exception, match="permission was denied"):
            upgraded.query(f"SELECT TOP 1 * FROM {name}")
    finally:
        upgraded.execute("REVERT")
        upgraded.rollback()


# Last: it resets the database to 025 under the connection the module-scoped fixture holds.
def test_a_failed_026_rolls_back_completely_and_a_retry_applies_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A run with several pending is one transaction: 026 fails, so nothing that follows applies.
    _reset_to(monkeypatch, "025_web_sessions")
    with connect(CONFIG.sql, DB) as db:
        # A table where the last one belongs fails that statement, after rule_migrations exists.
        db.execute(f"CREATE TABLE {BLOCKER} (folder_uid INT)")
        db.commit()
    try:
        with pytest.raises(Exception, match=BLOCKER):
            migrations.migrate(CONFIG.sql, DB)
        with connect(CONFIG.sql, DB) as db:
            assert migrations.current_revision(db) == "025_web_sessions"
            assert db.query_one(
                "SELECT COUNT(*) AS n FROM schema_migrations WHERE version = N'026_rule_migrations'"
            ) == {"n": 0}
            assert db.query_one("SELECT OBJECT_ID(N'rule_migrations') AS id") == {"id": None}
    finally:
        with connect(CONFIG.sql, DB) as db:
            db.execute(f"DROP TABLE IF EXISTS {BLOCKER}")
            db.commit()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [
        "026_rule_migrations",
        "027_rule_changes",
        "028_team_links_requests",
        "029_team_department_group",
        "030_deleted_rule_backups",
    ]
    with connect(CONFIG.sql, DB) as db:
        check_schema(db)
