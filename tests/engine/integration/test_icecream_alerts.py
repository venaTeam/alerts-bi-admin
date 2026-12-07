"""run_icecream_alerts is written with each run and reaches Icecream only through the views of
published, not withdrawn, weeks."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from alerts_bi_operations.review.publication import publish_run, unpublish_run
from alerts_bi_shared.db.connection import Database, connect
from src.engine.config import load_config
from src.engine.db import repositories
from src.engine.db.icecream_models import alert_id_of, write_icecream_alerts
from src.engine.db.migrate import reset_test_database
from src.engine.db.repositories import PersistencePayload, persist_run
from src.runs import delete_run

from tests.engine.helpers.sql import sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
URL = "https://grafana.example/alerting/grafana/{uid}/view"
FIRST = datetime(2026, 8, 20, 9, 0, 0)
LAST = datetime(2026, 8, 20, 12, 0, 0)
RUN_A = "a" * 64
RUN_B = "b" * 64
OBJECTS = ("run_icecream_alerts", "icecream_alerts", "icecream_weeks")


@pytest.fixture(scope="module")
def db() -> Iterator[Database]:
    try:
        reset_test_database(CONFIG.sql, CONFIG.sql.test_database)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server is not reachable: {exc}")
    with connect(CONFIG.sql, CONFIG.sql.test_database) as connection:
        yield connection


def _finding(run_id: str, key: str, **overrides: Any) -> dict[str, Any]:
    return sample_finding(
        **{
            "run_id": run_id,
            "application": "kafka-broker",
            "key_field": key,
            "alert_rule_url": URL.format(uid=f"uid-{key}"),
            "cycles": 2,
            "active_seconds": 3600,
            **overrides,
        }
    )


def _persist(db: Database, run_id: str, findings: list[dict[str, Any]], **run: Any) -> None:
    persist_run(db, PersistencePayload(run=sample_run(run_id=run_id, **run), findings=findings))


def _rows(db: Database, run_id: str) -> list[dict[str, Any]]:
    return db.query(
        "SELECT * FROM run_icecream_alerts WHERE run_id = :run_id ORDER BY key_field",
        {"run_id": run_id},
    )


def test_rows_written_with_run(db: Database) -> None:
    findings = [
        _finding(RUN_A, "one", core_rule_ids="R2", quality_state="rule_flagged"),
        _finding(RUN_A, "two", fire_pattern="stuck", max_episode_firing_rows=9),
        _finding(RUN_A, "api", provider="api", alert_rule_url=None),
    ]
    _persist(db, RUN_A, findings)

    rows = _rows(db, RUN_A)
    assert [r["key_field"] for r in rows] == ["one", "two"]
    one, two = rows
    assert one["alert_id"] == alert_id_of("v1", "kafka-broker", "one")
    assert (one["problem_mask"], one["checked"], one["rule_uid"]) == (1, False, "uid-one")
    assert (two["problem_mask"], two["checked"]) == (8, True)
    assert (two["cycles"], two["events"], two["active_seconds"]) == (2, 4, 3600)
    assert (two["first_seen"], two["last_seen"]) == (FIRST, LAST)
    assert two["rule_url"] == URL.format(uid="uid-two")
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM alert_findings WHERE run_id = :r", {"r": RUN_A}
    ) == {"n": 3}


def test_a_rerun_replaces_the_rows_instead_of_doubling_them(db: Database) -> None:
    _persist(db, RUN_B, [_finding(RUN_B, "x"), _finding(RUN_B, "y")])
    assert [r["key_field"] for r in _rows(db, RUN_B)] == ["x", "y"]

    _persist(db, RUN_B, [_finding(RUN_B, "y", core_rule_ids="R1"), _finding(RUN_B, "z")])
    rows = _rows(db, RUN_B)
    assert [(r["key_field"], r["problem_mask"]) for r in rows] == [("y", 2), ("z", 0)]
    # Another run's rows stay.
    assert len(_rows(db, RUN_A)) == 2


def test_a_run_with_no_grafana_alert_has_no_rows_and_clears_old_ones(db: Database) -> None:
    run = "c" * 64
    _persist(db, run, [_finding(run, "x")])
    assert len(_rows(db, run)) == 1
    _persist(db, run, [_finding(run, "x", provider="api")])
    assert _rows(db, run) == []


def test_a_failure_after_the_rows_are_written_rolls_the_run_back(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = "d" * 64

    def write_then_fail(database: Database, run_id: str, rows: list[dict[str, Any]]) -> None:
        write_icecream_alerts(database, run_id, rows)
        assert len(_rows(database, run_id)) == 1
        raise RuntimeError("the run stops after its rows")

    monkeypatch.setattr(repositories, "write_icecream_alerts", write_then_fail)
    with pytest.raises(RuntimeError, match="stops after its rows"):
        _persist(db, run, [_finding(run, "x")])
    db.rollback()
    assert db.query_one("SELECT COUNT(*) AS n FROM runs WHERE run_id = :r", {"r": run}) == {"n": 0}
    assert _rows(db, run) == []


def test_a_stored_finding_without_cycles_gives_null(db: Database) -> None:
    run = "e" * 64
    finding = sample_finding(run_id=run)
    assert "cycles" not in finding
    _persist(db, run, [finding])
    (row,) = _rows(db, run)
    assert row["cycles"] is None and row["active_seconds"] is None


def test_a_long_key_and_a_long_message_fit(db: Database) -> None:
    run = "f" * 64
    key = "k" * 800
    _persist(
        db,
        run,
        [_finding(run, key, message="\U0001f525" * 400, alert_rule_url=URL.format(uid=key))],
    )
    (row,) = _rows(db, run)
    assert row["key_field"] == key
    assert row["message"] == "\U0001f525" * 256
    # A link whose uid is too long for its column gives no uid; the link itself is kept.
    assert row["rule_uid"] is None and row["rule_url"] == URL.format(uid=key)


def test_keys_that_differ_only_in_case_are_two_rows(db: Database) -> None:
    run = "1" * 64
    _persist(db, run, [_finding(run, "Disk:Full"), _finding(run, "disk:full")])
    rows = _rows(db, run)
    assert sorted(r["key_field"] for r in rows) == ["Disk:Full", "disk:full"]
    assert len({bytes(r["alert_id"]) for r in rows}) == 2
    for key in ("Disk:Full", "disk:full"):
        assert db.query(
            "SELECT key_field FROM run_icecream_alerts WHERE run_id = :r AND key_field = :k",
            {"r": run, "k": key},
        ) == [{"key_field": key}]


def test_withdrawn_week_hidden(db: Database) -> None:
    run = "2" * 64
    team = "icecream-team"
    _persist(db, run, [_finding(run, "x"), _finding(run, "y")], team_id=team)
    assert db.query("SELECT * FROM icecream_alerts WHERE run_id = :r", {"r": run}) == []
    assert db.query("SELECT * FROM icecream_weeks WHERE run_id = :r", {"r": run}) == []

    publish_run(db, run, allow_gap=True)
    alerts = db.query(
        "SELECT * FROM icecream_alerts WHERE run_id = :r ORDER BY key_field", {"r": run}
    )
    assert [a["key_field"] for a in alerts] == ["x", "y"]
    assert {a["team_id"] for a in alerts} == {team}
    stored = db.query_one("SELECT window_start, window_end FROM runs WHERE run_id = :r", {"r": run})
    assert stored is not None
    assert {(a["window_start"], a["window_end"]) for a in alerts} == {
        (stored["window_start"], stored["window_end"])
    }
    (week,) = db.query("SELECT * FROM icecream_weeks WHERE team_id = :t", {"t": team})
    assert week["run_id"] == run
    assert (week["window_start"], week["window_end"]) == (
        stored["window_start"],
        stored["window_end"],
    )
    assert week["published_at"] is not None

    unpublish_run(db, run, reason="the week needs correcting")
    assert db.query("SELECT * FROM icecream_alerts WHERE run_id = :r", {"r": run}) == []
    assert db.query("SELECT * FROM icecream_weeks WHERE team_id = :t", {"t": team}) == []
    # The rows themselves stay for a later publication.
    assert len(_rows(db, run)) == 2


def test_only_a_completed_run_shows(db: Database) -> None:
    run = "3" * 64
    _persist(
        db, run, [_finding(run, "x")], team_id="failed-team", status="failed", error_summary="boom"
    )
    db.execute(
        "INSERT INTO review_publications (run_id, team_id, window_start, window_end, "
        "published_at, published_by, review_note) "
        "SELECT run_id, team_id, window_start, window_end, SYSUTCDATETIME(), N'', NULL "
        "FROM runs WHERE run_id = :r",
        {"r": run},
    )
    assert db.query("SELECT * FROM icecream_alerts WHERE run_id = :r", {"r": run}) == []
    assert db.query("SELECT * FROM icecream_weeks WHERE run_id = :r", {"r": run}) == []


def test_delete_run_deletes_rows(db: Database) -> None:
    run = "4" * 64
    _persist(db, run, [_finding(run, "x")], team_id="deleted-team")
    assert len(_rows(db, run)) == 1
    assert delete_run(db, run) == "deleted-team"
    assert _rows(db, run) == []


def test_deleting_a_run_row_cascades(db: Database) -> None:
    run = "5" * 64
    _persist(db, run, [_finding(run, "x")])
    db.execute("DELETE FROM runs WHERE run_id = :r", {"r": run})
    assert _rows(db, run) == []


@pytest.mark.parametrize("name", OBJECTS)
def test_the_reader_role_cannot_read_the_icecream_objects(db: Database, name: str) -> None:
    db.execute("IF USER_ID(N'icecream_reader') IS NULL CREATE USER icecream_reader WITHOUT LOGIN")
    db.execute("ALTER ROLE alerts_bi_reader ADD MEMBER icecream_reader")
    # Without a DENY, db_datareader would let this user read every new object.
    db.execute("ALTER ROLE db_datareader ADD MEMBER icecream_reader")
    db.commit()
    db.execute("EXECUTE AS USER = N'icecream_reader'")
    try:
        with pytest.raises(Exception, match="permission was denied"):
            db.query(f"SELECT TOP 1 * FROM {name}")
    finally:
        db.execute("REVERT")
        db.rollback()
