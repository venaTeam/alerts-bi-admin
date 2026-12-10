"""Migration 024 on a populated 023 database: the Icecream table and views are added, no row
changes, and a past published week appears in the week list without alerts."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from alembic import command
from alerts_bi_operations.review.publication import publish_run
from alerts_bi_shared.db.connection import Database, connect
from src.engine.config import load_config
from src.engine.db import migrate as migrations
from src.engine.db.repositories import PersistencePayload, persist_run
from src.readiness import check_schema

from tests.engine.helpers.sql import persist_before_024, sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
PREVIOUS_HEAD = "023_teams"
BINARY = "Latin1_General_100_BIN2"
PAST = "1" * 64
BLOCKER = "icecream_weeks"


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


def _counts(db: Database) -> dict[str, int]:
    return {
        table: db.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"]  # type: ignore[index]
        for table in ("runs", "alert_findings", "review_publications")
    }


@pytest.fixture(scope="module")
def upgraded() -> Iterator[Database]:
    with pytest.MonkeyPatch.context() as monkeypatch:
        _reset_to_previous_head(monkeypatch)
    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == PREVIOUS_HEAD
        run = sample_run(run_id=PAST)
        persist_before_024(db, PersistencePayload(run=run, findings=[sample_finding(run_id=PAST)]))
        publish_run(db, PAST, allow_gap=True)
        db.commit()
        before = _counts(db)
        assert before == {"runs": 1, "alert_findings": 1, "review_publications": 1}
        with pytest.raises(ValueError, match="024_icecream_alerts"):
            check_schema(db)
        db.rollback()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [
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
        assert _counts(db) == before
        check_schema(db)
        yield db


def test_the_upgrade_writes_no_row(upgraded: Database) -> None:
    assert upgraded.query_one("SELECT COUNT(*) AS n FROM run_icecream_alerts") == {"n": 0}


def test_a_past_published_week_lists_without_alerts_until_it_is_filled(
    upgraded: Database,
) -> None:
    (week,) = upgraded.query("SELECT team_id, run_id FROM icecream_weeks")
    assert week == {"team_id": "checkout-api", "run_id": PAST}
    assert upgraded.query("SELECT * FROM icecream_alerts") == []


def test_identities_and_rule_uids_compare_exactly(upgraded: Database) -> None:
    rows = upgraded.query(
        "SELECT TABLE_NAME AS owner, COLUMN_NAME AS name, COLLATION_NAME AS collation "
        "FROM INFORMATION_SCHEMA.COLUMNS WHERE COLUMN_NAME IN "
        "(N'application', N'key_field', N'rule_uid', N'team_id') AND TABLE_NAME IN "
        "(N'run_icecream_alerts', N'icecream_alerts', N'icecream_weeks')"
    )
    assert {(r["owner"], r["name"]) for r in rows} == {
        ("run_icecream_alerts", "application"),
        ("run_icecream_alerts", "key_field"),
        ("run_icecream_alerts", "rule_uid"),
        ("icecream_alerts", "application"),
        ("icecream_alerts", "key_field"),
        ("icecream_alerts", "rule_uid"),
        ("icecream_alerts", "team_id"),
        ("icecream_weeks", "team_id"),
    }
    assert {r["collation"] for r in rows} == {BINARY}


def test_the_rule_index_has_the_planned_columns_and_none_names_key_field(
    upgraded: Database,
) -> None:
    rows = upgraded.query(
        "SELECT i.name AS index_name, c.name AS column_name, ic.is_included_column AS included "
        "FROM sys.indexes AS i "
        "JOIN sys.index_columns AS ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
        "JOIN sys.columns AS c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
        "WHERE i.object_id = OBJECT_ID(N'run_icecream_alerts') AND i.name IS NOT NULL "
        "ORDER BY i.name, ic.key_ordinal, c.name"
    )
    by_index: dict[str, tuple[list[str], list[str]]] = {}
    for row in rows:
        keys, included = by_index.setdefault(str(row["index_name"]), ([], []))
        (included if row["included"] else keys).append(str(row["column_name"]))
    assert by_index["pk_run_icecream_alerts"] == (["run_id", "alert_id"], [])
    keys, included = by_index["ix_run_icecream_alerts_rule"]
    assert keys == ["run_id", "rule_uid"]
    assert sorted(included) == sorted(
        ["alert_schema", "problem_mask", "checked", "cycles", "events", "application"]
    )
    assert "key_field" not in {c for k, i in by_index.values() for c in (*k, *i)}


def test_a_run_stored_after_the_upgrade_writes_its_rows(upgraded: Database) -> None:
    run = "2" * 64
    persist_run(
        upgraded,
        PersistencePayload(
            run=sample_run(run_id=run, window_start=sample_run()["window_start"]),
            findings=[sample_finding(run_id=run)],
        ),
    )
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT COUNT(*) AS n FROM run_icecream_alerts WHERE run_id = :r", {"r": run}
    ) == {"n": 1}
    # No open transaction when the next test resets the database under this connection.
    upgraded.rollback()


# Last: it resets the database to 023 under the connection the module-scoped fixture holds.
def test_a_failed_024_rolls_back_completely_and_a_retry_applies_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_to_previous_head(monkeypatch)
    with connect(CONFIG.sql, DB) as db:
        # A table where the last view belongs fails that statement, after the table exists.
        db.execute(f"CREATE TABLE {BLOCKER} (team_id INT)")
        db.commit()
    try:
        with pytest.raises(Exception, match=BLOCKER):
            migrations.migrate(CONFIG.sql, DB)
        with connect(CONFIG.sql, DB) as db:
            assert migrations.current_revision(db) == PREVIOUS_HEAD
            assert db.query_one(
                "SELECT COUNT(*) AS n FROM schema_migrations WHERE version = N'024_icecream_alerts'"
            ) == {"n": 0}
            assert db.query_one("SELECT OBJECT_ID(N'run_icecream_alerts') AS id") == {"id": None}
            assert db.query_one("SELECT OBJECT_ID(N'icecream_alerts') AS id") == {"id": None}
    finally:
        with connect(CONFIG.sql, DB) as db:
            db.execute(f"DROP TABLE IF EXISTS {BLOCKER}")
            db.commit()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [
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
