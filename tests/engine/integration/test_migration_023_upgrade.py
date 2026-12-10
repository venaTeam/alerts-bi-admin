"""Migration 023 on a populated 022 database: the team tables hold what the registry will
store, enforce its rules, and stay closed to the portal's role."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

import pytest
from alembic import command
from alerts_bi_shared.db.connection import Database, connect
from sqlalchemy.exc import IntegrityError
from src.engine.config import load_config
from src.engine.db import migrate as migrations
from src.readiness import check_schema

from tests.engine.helpers.sql import persist_before_024, sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
PREVIOUS_HEAD = "022_long_key_fields"
BINARY = "Latin1_General_100_BIN2"
TABLES = ("teams", "team_operators", "team_folders", "team_changes")
CLOSED = (*TABLES, "icecream_team_operators")
NOW = datetime(2026, 12, 2, 9, 0, 0)
INSERT_TEAM = (
    "INSERT INTO teams (team_id, display_name, name_key, weekly_enabled, v1_rule_effort_days, "
    "panels, version, created_at, updated_at, updated_by) VALUES "
    "(:id, :name, :key, 1, NULL, N'[]', 1, NULL, :now, N'import')"
)
BLOCKER = "icecream_team_operators"


def _reset_to_previous_head(monkeypatch: pytest.MonkeyPatch) -> None:
    def to_previous_head(sql: object, database: str) -> tuple[list[str], list[str]]:
        command.upgrade(migrations.alembic_config(CONFIG.sql, database), PREVIOUS_HEAD)
        return [], []

    with monkeypatch.context() as patch:
        patch.setattr(migrations, "migrate", to_previous_head)
        try:
            migrations.reset_test_database(CONFIG.sql, DB)
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"SQL Server is not reachable: {exc}")


def _runs(db: Database) -> list[dict[str, object]]:
    return db.query("SELECT run_id, team_id, status FROM runs ORDER BY run_id")


def _team(db: Database, team_id: str, key: str) -> None:
    db.execute(INSERT_TEAM, {"id": team_id, "name": key.title(), "key": key, "now": NOW})


@pytest.fixture(scope="module")
def upgraded() -> Iterator[Database]:
    with pytest.MonkeyPatch.context() as monkeypatch:
        _reset_to_previous_head(monkeypatch)
    from src.engine.db.repositories import PersistencePayload

    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == PREVIOUS_HEAD
        persist_before_024(db, PersistencePayload(run=sample_run(), findings=[sample_finding()]))
        db.commit()
        before = _runs(db)
        assert before
        with pytest.raises(ValueError, match="023_teams"):
            check_schema(db)
        db.rollback()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [
        "023_teams",
        "024_icecream_alerts",
        "025_web_sessions",
        "026_rule_migrations",
        "027_rule_changes",
        "028_team_links_requests",
        "029_team_department_group",
        "030_deleted_rule_backups",
    ]
    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == "030_deleted_rule_backups"
        assert _runs(db) == before
        check_schema(db)
        yield db


def test_team_ids_and_operators_compare_exactly(upgraded: Database) -> None:
    rows = upgraded.query(
        "SELECT TABLE_NAME AS owner, COLUMN_NAME AS name, COLLATION_NAME AS collation "
        "FROM INFORMATION_SCHEMA.COLUMNS WHERE COLUMN_NAME IN "
        "(N'team_id', N'operator', N'folder_uid') AND TABLE_NAME IN "
        "(N'teams', N'team_operators', N'team_folders', N'team_changes', "
        "N'icecream_team_operators')"
    )
    assert {(r["owner"], r["name"]) for r in rows} == {
        ("teams", "team_id"),
        ("team_operators", "team_id"),
        ("team_operators", "operator"),
        ("team_folders", "team_id"),
        ("team_folders", "folder_uid"),
        ("team_changes", "team_id"),
        ("icecream_team_operators", "team_id"),
        ("icecream_team_operators", "operator"),
    }
    assert {r["collation"] for r in rows} == {BINARY}


def test_a_team_name_is_unique_and_team_ids_are_case_sensitive(upgraded: Database) -> None:
    _team(upgraded, "checkout", "checkout")
    _team(upgraded, "Checkout", "checkout-2")
    upgraded.commit()
    with pytest.raises(IntegrityError):
        _team(upgraded, "checkout-copy", "checkout")
    upgraded.rollback()
    with pytest.raises(IntegrityError):
        _team(upgraded, "checkout", "other")
    upgraded.rollback()


def test_operators_keep_position_and_duplicates_but_only_for_v1_and_v2(
    upgraded: Database,
) -> None:
    _team(upgraded, "ops", "ops")
    for schema, position, operator in (
        ("v1", 0, "batch"),
        ("v1", 1, "BATCH"),
        ("v1", 2, "batch"),
        ("v2", 0, "Pay-Core"),
    ):
        upgraded.execute(
            "INSERT INTO team_operators (team_id, [schema], position, operator) "
            "VALUES (N'ops', :schema, :position, :operator)",
            {"schema": schema, "position": position, "operator": operator},
        )
    upgraded.commit()
    assert upgraded.query(
        "SELECT [schema], position, operator FROM icecream_team_operators "
        "WHERE team_id = N'ops' ORDER BY [schema], position"
    ) == [
        {"schema": "v1", "position": 0, "operator": "batch"},
        {"schema": "v1", "position": 1, "operator": "BATCH"},
        {"schema": "v1", "position": 2, "operator": "batch"},
        {"schema": "v2", "position": 0, "operator": "Pay-Core"},
    ]
    for team, schema, position in (("ops", "v3", 0), ("nobody", "v1", 0), ("ops", "v1", 0)):
        with pytest.raises(IntegrityError):
            upgraded.execute(
                "INSERT INTO team_operators (team_id, [schema], position, operator) "
                "VALUES (:team, :schema, :position, N'x')",
                {"team": team, "schema": schema, "position": position},
            )
        upgraded.rollback()


def test_an_empty_display_name_is_refused(upgraded: Database) -> None:
    with pytest.raises(IntegrityError, match="ck_teams_display_name"):
        upgraded.execute(INSERT_TEAM, {"id": "nameless", "name": "", "key": "nameless", "now": NOW})
    upgraded.rollback()


@pytest.mark.parametrize("schema", ["v1", "v2"])
def test_an_empty_operator_is_refused(upgraded: Database, schema: str) -> None:
    team = f"blank-op-{schema}"
    _team(upgraded, team, team)
    upgraded.commit()  # so the refusal below is the CHECK, not the foreign key
    with pytest.raises(IntegrityError, match="ck_team_operators_operator"):
        upgraded.execute(
            "INSERT INTO team_operators (team_id, [schema], position, operator) "
            "VALUES (:team, :schema, 0, N'')",
            {"team": team, "schema": schema},
        )
    upgraded.rollback()


def test_a_folder_uid_is_stored_once_per_team(upgraded: Database) -> None:
    _team(upgraded, "folders", "folders")
    insert = (
        "INSERT INTO team_folders (team_id, position, folder_uid, url) "
        "VALUES (N'folders', :position, :uid, N'https://grafana.example/d/x')"
    )
    upgraded.execute(insert, {"position": 0, "uid": "abc"})
    upgraded.execute(insert, {"position": 1, "uid": "ABC"})
    upgraded.commit()
    with pytest.raises(IntegrityError):
        upgraded.execute(insert, {"position": 2, "uid": "abc"})
    upgraded.rollback()


def test_a_change_may_have_no_before_image(upgraded: Database) -> None:
    for before in (None, '{"version": 1}'):
        upgraded.execute(
            "INSERT INTO team_changes (team_id, changed_by, changed_at, before, after) "
            "VALUES (N'checkout', N'import', :now, :before, N'{}')",
            {"now": NOW, "before": before},
        )
    upgraded.commit()
    rows = upgraded.query("SELECT id, before FROM team_changes ORDER BY id")
    assert [r["before"] for r in rows] == [None, '{"version": 1}']
    assert rows[0]["id"] < rows[1]["id"]


@pytest.mark.parametrize("name", CLOSED)
def test_the_reader_role_cannot_touch_the_new_objects(upgraded: Database, name: str) -> None:
    upgraded.execute("IF USER_ID(N'teams_reader') IS NULL CREATE USER teams_reader WITHOUT LOGIN")
    upgraded.execute("ALTER ROLE alerts_bi_reader ADD MEMBER teams_reader")
    # Without a DENY, db_datareader would let this user read every new table.
    upgraded.execute("ALTER ROLE db_datareader ADD MEMBER teams_reader")
    upgraded.commit()
    upgraded.execute("EXECUTE AS USER = N'teams_reader'")
    try:
        with pytest.raises(Exception, match="permission was denied"):
            upgraded.query(f"SELECT TOP 1 * FROM {name}")
    finally:
        upgraded.execute("REVERT")
        upgraded.rollback()


def test_a_failed_023_rolls_back_completely_and_a_retry_applies_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_to_previous_head(monkeypatch)
    with connect(CONFIG.sql, DB) as db:
        # A table where the view belongs fails the last statement, after the tables exist.
        db.execute(f"CREATE TABLE {BLOCKER} (team_id INT)")
        db.commit()
    try:
        with pytest.raises(Exception, match=BLOCKER):
            migrations.migrate(CONFIG.sql, DB)
        with connect(CONFIG.sql, DB) as db:
            assert migrations.current_revision(db) == PREVIOUS_HEAD
            assert db.query_one(
                "SELECT COUNT(*) AS n FROM schema_migrations WHERE version = N'023_teams'"
            ) == {"n": 0}
            assert db.query_one("SELECT OBJECT_ID(N'teams') AS id") == {"id": None}
    finally:
        with connect(CONFIG.sql, DB) as db:
            db.execute(f"DROP TABLE IF EXISTS {BLOCKER}")
            db.commit()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [
        "023_teams",
        "024_icecream_alerts",
        "025_web_sessions",
        "026_rule_migrations",
        "027_rule_changes",
        "028_team_links_requests",
        "029_team_department_group",
        "030_deleted_rule_backups",
    ]
    with connect(CONFIG.sql, DB) as db:
        check_schema(db)
