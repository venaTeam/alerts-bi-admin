"""A past run gets the rows a new run gets, from its stored findings."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
from alerts_bi_operations.review.publication import publish_run, unpublish_run
from alerts_bi_shared.db.connection import Database, connect
from src.cli import main
from src.engine.config import load_config
from src.engine.db import icecream_models, repositories
from src.engine.db.icecream_models import (
    COLUMNS,
    backfill_icecream_alerts,
    build_icecream_alerts,
)
from src.engine.db.migrate import reset_test_database
from src.engine.db.repositories import PersistencePayload, persist_run
from src.runs import delete_run

from tests.engine.helpers.sql import persist_before_024, sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
URL = "https://grafana.example/alerting/grafana/{uid}/view"
RUN_A, RUN_B, RUN_C = "a" * 64, "b" * 64, "c" * 64


@pytest.fixture(scope="module")
def db() -> Iterator[Database]:
    try:
        reset_test_database(CONFIG.sql, CONFIG.sql.test_database)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server is not reachable: {exc}")
    with connect(CONFIG.sql, CONFIG.sql.test_database) as connection:
        yield connection


@pytest.fixture(autouse=True)
def _no_runs(db: Database) -> None:
    """Every test counts the runs it fills, so it starts with none."""
    for row in db.query("SELECT run_id FROM runs"):
        delete_run(db, row["run_id"])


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


def _past_run(db: Database, run_id: str, findings: list[dict[str, Any]], **run: Any) -> None:
    """A run stored before its rows were written."""
    payload = PersistencePayload(run=sample_run(run_id=run_id, **run), findings=findings)
    persist_before_024(db, payload)


def _rows(db: Database, run_id: str) -> list[dict[str, Any]]:
    rows = db.query(
        f"SELECT {', '.join(COLUMNS)} FROM run_icecream_alerts WHERE run_id = :run_id "
        "ORDER BY key_field",
        {"run_id": run_id},
    )
    return [{**row, "alert_id": bytes(row["alert_id"])} for row in rows]


def test_a_past_run_gets_the_rows_a_new_run_gets_without_cycles(db: Database) -> None:
    findings = [
        _finding(RUN_A, "heartbeat", core_rule_ids="R2", quality_state="rule_flagged"),
        _finding(RUN_A, "both", core_rule_ids="R1,R5", fire_pattern="stuck"),
        _finding(
            RUN_A,
            "v2",
            alert_schema="v2",
            severity="Critical",
            readiness_rule_ids="R8,R9",
            fire_pattern="flapping",
            quality_state="unassessed",
            unassessed_reason="not asked",
        ),
        _finding(RUN_A, "spelled", provider=" Grafana "),
        _finding(RUN_A, "long", message="\U0001f525" * 400, alert_rule_url=None),
        _finding(RUN_A, "other", provider="api"),
    ]
    _past_run(db, RUN_A, findings)
    assert _rows(db, RUN_A) == []

    assert backfill_icecream_alerts(db) == 1

    built = build_icecream_alerts(RUN_A, findings)
    assert all(row["cycles"] == 2 for row in built)
    expected = sorted(
        ({**row, "cycles": None, "active_seconds": None} for row in built),
        key=lambda row: row["key_field"],
    )
    assert [row["key_field"] for row in expected] == ["both", "heartbeat", "long", "spelled", "v2"]
    assert _rows(db, RUN_A) == expected
    assert {row["key_field"]: row["problem_mask"] for row in _rows(db, RUN_A)} == {
        "heartbeat": 1,
        "both": 2 | 32 | 8,
        "v2": 4 | 16,
        "spelled": 0,
        "long": 0,
    }
    # The rows themselves are what a new run writes, except that the cycles are gone.
    assert all(row["cycles"] is None and row["active_seconds"] is None for row in _rows(db, RUN_A))
    assert [bool(row["checked"]) for row in _rows(db, RUN_A)] == [True, False, True, True, False]


def test_a_second_backfill_fills_nothing(db: Database) -> None:
    _past_run(db, RUN_A, [_finding(RUN_A, "x")])
    _past_run(db, RUN_B, [_finding(RUN_B, "x")])
    assert backfill_icecream_alerts(db) == 2
    before = [_rows(db, RUN_A), _rows(db, RUN_B)]
    assert backfill_icecream_alerts(db) == 0
    assert [_rows(db, RUN_A), _rows(db, RUN_B)] == before


def test_a_run_that_has_rows_is_skipped(db: Database) -> None:
    persist_run(
        db, PersistencePayload(run=sample_run(run_id=RUN_A), findings=[_finding(RUN_A, "x")])
    )
    _past_run(db, RUN_B, [_finding(RUN_B, "x")])
    assert backfill_icecream_alerts(db) == 1
    # The row a new run wrote keeps its cycles; the back-fill would have made them NULL.
    assert [(r["cycles"], r["active_seconds"]) for r in _rows(db, RUN_A)] == [(2, 3600)]
    assert [(r["cycles"], r["active_seconds"]) for r in _rows(db, RUN_B)] == [(None, None)]


def test_a_withdrawn_week_is_filled_and_a_failed_run_is_not(db: Database) -> None:
    published, withdrawn = RUN_A, RUN_B
    _past_run(db, published, [_finding(published, "x")], team_id="published-team")
    _past_run(db, withdrawn, [_finding(withdrawn, "y")], team_id="withdrawn-team")
    _past_run(
        db,
        RUN_C,
        [_finding(RUN_C, "z")],
        team_id="failed-team",
        status="failed",
        error_summary="boom",
    )
    publish_run(db, published, allow_gap=True)
    publish_run(db, withdrawn, allow_gap=True)
    unpublish_run(db, withdrawn, reason="the week needs correcting")

    assert backfill_icecream_alerts(db) == 2

    assert [r["key_field"] for r in _rows(db, published)] == ["x"]
    assert [r["key_field"] for r in _rows(db, withdrawn)] == ["y"]
    assert _rows(db, RUN_C) == []
    # Only the week still published reaches Icecream; the withdrawn one is filled and hidden.
    assert {a["run_id"] for a in db.query("SELECT run_id FROM icecream_alerts")} == {published}
    assert {w["run_id"] for w in db.query("SELECT run_id FROM icecream_weeks")} == {published}


def test_runs_with_no_grafana_alert_end_the_loop_in_every_batch_size(db: Database) -> None:
    runs = [chr(ord("1") + i) * 64 for i in range(5)]
    for index, run in enumerate(runs):
        # The second and the last have no Grafana alert, so they never get a row.
        provider = "api" if index in (1, 4) else "grafana"
        _past_run(db, run, [_finding(run, "x", provider=provider)])

    assert backfill_icecream_alerts(db, batch_runs=1) == 3
    assert [bool(_rows(db, run)) for run in runs] == [True, False, True, True, False]
    assert backfill_icecream_alerts(db, batch_runs=2) == 0
    with pytest.raises(ValueError, match="batch_runs"):
        backfill_icecream_alerts(db, batch_runs=0)


def test_a_failed_run_keeps_the_runs_before_it_and_a_second_pass_finishes(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = "1" * 64, "2" * 64
    _past_run(db, first, [_finding(first, "x")])
    _past_run(db, second, [_finding(second, "y")])
    write = icecream_models.write_icecream_alerts

    def fail_on_second(database: Database, run_id: str, rows: list[dict[str, Any]]) -> None:
        write(database, run_id, rows)
        if run_id == second:
            raise RuntimeError("the second run stops after its rows")

    monkeypatch.setattr(icecream_models, "write_icecream_alerts", fail_on_second)
    with pytest.raises(RuntimeError, match="second run stops"):
        backfill_icecream_alerts(db)
    assert len(_rows(db, first)) == 1
    assert _rows(db, second) == []

    monkeypatch.undo()
    assert backfill_icecream_alerts(db) == 1
    assert len(_rows(db, second)) == 1


def test_a_run_stored_while_the_backfill_waits_for_the_lock_keeps_its_own_rows(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored, past = RUN_A, RUN_B
    _past_run(db, stored, [_finding(stored, "x")])
    _past_run(db, past, [_finding(past, "y")])
    lock = repositories._lock_persistence
    again = {"done": False}

    def store_first_then_lock(database: Database) -> None:
        # What a worker does while the backfill waits for the lock: it stores the run again, with
        # its own rows (cycles included), before the backfill gets the lock.
        if not again["done"]:
            again["done"] = True
            persist_run(
                database,
                PersistencePayload(run=sample_run(run_id=stored), findings=[_finding(stored, "x")]),
            )
        lock(database)

    monkeypatch.setattr(repositories, "_lock_persistence", store_first_then_lock)

    # The backfill had named the stored run as due, saw its rows under the lock and left it alone.
    assert backfill_icecream_alerts(db) == 1
    assert [(r["key_field"], r["cycles"], r["active_seconds"]) for r in _rows(db, stored)] == [
        ("x", 2, 3600)
    ]
    assert [(r["key_field"], r["cycles"]) for r in _rows(db, past)] == [("y", None)]


def test_the_command_fills_the_past_and_says_what_it_did(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    _past_run(db, RUN_A, [_finding(RUN_A, "x"), _finding(RUN_A, "y")])
    _past_run(db, RUN_B, [_finding(RUN_B, "z")])
    database = CONFIG.sql.test_database

    assert main(["icecream", "backfill", "--database", database]) == 0
    assert re.fullmatch(r"filled 2 runs with 3 rows in \d+\.\d seconds\n", capsys.readouterr().out)
    assert main(["icecream", "backfill", "--database", database]) == 0
    assert re.fullmatch(r"filled 0 runs with 0 rows in \d+\.\d seconds\n", capsys.readouterr().out)
