"""The sample loader writes the mock's six teams so Icecream's views show the mock's numbers.

Real SQL Server, ``alerts_bi_test``. The sample is the icecream-backend's ``mock_teams.json``: the
file ``ICECREAM_SAMPLE`` names, or else the one in the ``icecream-backend`` checkout next to this
one (a worktree's, two folders up). A file ``ICECREAM_SAMPLE`` names that is missing fails the tests;
with the variable unset and no default file they skip, and say so.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import scripts.load_icecream_sample as loader
from alerts_bi_operations.registry import LoadedRegistry, TeamEntry
from alerts_bi_shared.db.connection import Database, connect
from scripts.load_icecream_sample import ACTOR, _allowed, _phase, _seconds, load, main
from src.engine.config import load_config
from src.engine.db.migrate import reset_test_database
from src.engine.db.repositories import PersistencePayload, persist_run
from src.engine.db.teams import import_registry

from tests.engine.helpers.sql import sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
ROOT = Path(__file__).resolve().parents[3]


def _default_sample() -> Path:
    """The ``icecream-backend`` main checkout's file: a sibling of this checkout, or of the
    ``worktrees`` folder it is in."""
    for folder in (ROOT.parent, ROOT.parent.parent):
        found = folder / "icecream-backend" / "local" / "sample" / "mock_teams.json"
        if found.exists():
            break
    return found


SAMPLE = Path(os.environ.get("ICECREAM_SAMPLE") or _default_sample())
LATEST = datetime(2026, 11, 23)
TEAMS = ("checkout", "payments", "batch", "data", "identity", "mobile")


def _read_sample() -> dict[str, Any]:
    if not SAMPLE.exists():
        message = f"the sample file is missing: {SAMPLE} (set ICECREAM_SAMPLE)"
        # A file that was named and is not there is a mistake, not a reason to skip the whole file.
        if os.environ.get("ICECREAM_SAMPLE"):
            pytest.fail(message)
        pytest.skip(message)
    data: dict[str, Any] = json.loads(SAMPLE.read_text(encoding="utf-8"))
    return data


@pytest.fixture(scope="module")
def sample() -> dict[str, Any]:
    return _read_sample()


@pytest.fixture(scope="module")
def db(sample: dict[str, Any]) -> Iterator[Database]:
    try:
        reset_test_database(CONFIG.sql, CONFIG.sql.test_database)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server is not reachable: {exc}")
    with connect(CONFIG.sql, CONFIG.sql.test_database) as connection:
        load(connection, sample)
        yield connection


def _one(db: Database, sql: str, **params: Any) -> dict[str, Any]:
    row = db.query_one(sql, params)
    assert row is not None
    return row


def _latest(db: Database, team: str, where: str = "1 = 1") -> dict[str, Any]:
    return _one(
        db,
        "SELECT COUNT(*) AS n, SUM(cycles) AS cycles, SUM(events) AS events "
        f"FROM icecream_alerts WHERE team_id = :team AND window_end = :end AND {where}",
        team=team,
        end=LATEST,
    )


def _counts(db: Database) -> dict[str, int]:
    tables = ("teams", "team_operators", "team_folders", "runs", "run_icecream_alerts")
    counts = {t: int(_one(db, f"SELECT COUNT(*) AS n FROM {t}")["n"]) for t in tables}
    counts["rule_migrations"] = int(_one(db, "SELECT COUNT(*) AS n FROM rule_migrations")["n"])
    counts["published"] = int(_one(db, "SELECT COUNT(*) AS n FROM icecream_weeks")["n"])
    counts["team_changes"] = int(_one(db, "SELECT COUNT(*) AS n FROM team_changes")["n"])
    return counts


def test_checkout_numbers(db: Database) -> None:
    assert _latest(db, "checkout") == {"n": 13, "cycles": 107, "events": 1164}


def test_data_pipelines_221(db: Database) -> None:
    assert _latest(db, "data")["n"] == 221


def test_history_totals(db: Database) -> None:
    week = _one(
        db,
        "SELECT SUM(CASE WHEN alert_schema = 'v1' THEN 1 ELSE 0 END) AS v1a, "
        "SUM(CASE WHEN alert_schema = 'v1' THEN cycles ELSE 0 END) AS v1c, "
        "COUNT(DISTINCT CASE WHEN alert_schema = 'v1' THEN rule_uid END) AS rl "
        "FROM icecream_alerts WHERE team_id = 'checkout' AND window_end = '2026-11-09'",
    )
    assert week == {"v1a": 13, "v1c": 112, "rl": 6}


def test_every_history_row_is_met(db: Database, sample: dict[str, Any]) -> None:
    for team in sample["teams"]:
        for i, h in enumerate(team["history"], start=1):
            totals = _one(
                db,
                "SELECT "
                + ", ".join(
                    f"COALESCE(SUM(CASE WHEN alert_schema = '{s}' THEN {expr} END), 0) AS {s}{name}"
                    for s in ("v1", "v2")
                    for name, expr in (("a", "1"), ("c", "cycles"), ("e", "events"))
                )
                + ", COUNT(DISTINCT CASE WHEN alert_schema = 'v1' THEN rule_uid END) AS rl, "
                "SUM(CASE WHEN alert_schema = 'v2' AND problem_mask = 0 AND checked = 1 "
                "THEN 1 ELSE 0 END) AS v2ok "
                "FROM icecream_alerts WHERE team_id = :team AND window_end = DATEADD(day, :back, :end)",
                team=team["id"],
                back=-7 * i,
                end=LATEST,
            )
            assert {k: int(totals[k] or 0) for k in totals} == {
                **{k: h[k] for k in ("v1a", "v1c", "v1e", "v2a", "v2c", "v2e", "rl")},
                "v2ok": h["v2ok"],
            }, (team["id"], i)


def test_the_weeks_and_their_phases(db: Database, sample: dict[str, Any]) -> None:
    for team in sample["teams"]:
        phases = [
            r["phase_derived"]
            for r in db.query(
                "SELECT r.phase_derived FROM icecream_weeks AS w JOIN runs AS r ON r.run_id = w.run_id "
                "WHERE w.team_id = :team ORDER BY w.window_end DESC",
                {"team": team["id"]},
            )
        ]
        expected = (
            [_phase(team["phaseIdx"]), *(_phase(h["phase"]) for h in team["history"])]
            if team["alerts"]
            else []
        )
        assert phases == expected, team["id"]
    assert _phase(3) == "done"


def test_batch_v1_critical_in_review(db: Database) -> None:
    rows = db.query(
        "SELECT problem_mask, alert_schema FROM icecream_alerts "
        "WHERE team_id = 'batch' AND window_end = :end AND rule_uid = 'nightly-export'",
        {"end": LATEST},
    )
    assert len(rows) == 2
    assert all(r["alert_schema"] == "v1" and r["problem_mask"] & 4 for r in rows)


def test_this_week_rows_carry_the_mocks_values(db: Database) -> None:
    row = _one(
        db,
        "SELECT * FROM icecream_alerts WHERE team_id = 'checkout' AND window_end = :end "
        "AND key_field = 'c1'",
        end=LATEST,
    )
    # "Heartbeat" and "Hidden in panel", pattern "Stuck", not checked, "6 d 20 h".
    assert row["problem_mask"] == 1 | 32 | 8
    assert row["checked"] is False
    assert row["rule_uid"] == "pg-disk-usage"
    assert row["rule_url"] == "https://grafana.example.com/alerting/grafana/pg-disk-usage/view"
    assert (row["cycles"], row["events"]) == (1, 342)
    assert row["active_seconds"] == 6 * 86400 + 20 * 3600
    assert (row["first_seen"], row["last_seen"]) == (
        datetime(2026, 11, 16, 8, 12),
        datetime(2026, 11, 22, 23, 40),
    )


def test_durations() -> None:
    assert [_seconds(t) for t in ("6 d 20 h", "25 min", "1 h")] == [
        6 * 86400 + 20 * 3600,
        1500,
        3600,
    ]
    with pytest.raises(ValueError, match="duration"):
        _seconds("soon")


def test_the_teams_and_their_folders(db: Database) -> None:
    names = db.query(
        "SELECT team_id FROM teams WHERE updated_by = :a ORDER BY team_id", {"a": ACTOR}
    )
    assert [r["team_id"] for r in names] == sorted(TEAMS)
    folders = db.query(
        "SELECT position, folder_uid FROM team_folders WHERE team_id = 'checkout' ORDER BY position"
    )
    assert [r["folder_uid"] for r in folders] == ["ckt-api", "ckt-db", "ckt-workers"]
    operators = db.query(
        "SELECT operator FROM team_operators WHERE team_id = 'checkout' AND [schema] = 'v2' "
        "ORDER BY position"
    )
    assert [r["operator"] for r in operators] == ["Appchi - checkout", "Appchi - cart"]


def test_registry_rows_in_their_weeks(db: Database) -> None:
    row = _one(
        db,
        "SELECT * FROM rule_migrations WHERE team_id = 'checkout' "
        "AND original_title = 'Payment error rate'",
    )
    assert row["migrated_at"] == datetime(2026, 11, 12, 12, 0)
    assert (row["source"], row["created_via"], row["migrated_by"]) == (
        "icecream",
        "clone",
        "noa.cohen",
    )
    assert (row["original_uid"], row["created_uid"]) == ("pay-err-rate", "pay-err-rate-v2")
    week = _one(
        db,
        "SELECT window_end FROM icecream_weeks WHERE team_id = 'checkout' "
        "AND window_start <= :at AND :at < window_end",
        at=row["migrated_at"],
    )
    assert week["window_end"] == datetime(2026, 11, 16)


BYSTANDER_RUN = "e" * 64


def _add_bystander(db: Database) -> None:
    """Everything of a team the loader must leave alone: its row, operators, folder, a run with a
    finding and its Icecream row, a registry row, and a registry row that belongs to no team."""
    entry = TeamEntry(
        team_id="bystander", display_name="Bystander", v1_operators=("by",), v2_operators=()
    )
    import_registry(
        db,
        LoadedRegistry({"teams": []}, "x", "0" * 64, None, (entry,)),
        actor="test",
        allow_existing=True,
    )
    db.execute(
        "INSERT INTO team_folders (team_id, position, folder_uid, url) "
        "VALUES ('bystander', 0, 'by-folder', 'https://grafana.example.com/dashboards/f/by-folder')"
    )
    persist_run(
        db,
        PersistencePayload(
            run=sample_run(run_id=BYSTANDER_RUN, team_id="bystander"),
            findings=[sample_finding(run_id=BYSTANDER_RUN)],
        ),
    )
    for team, source_id in (("bystander", "mine"), (None, "unowned")):
        db.execute(
            "INSERT INTO rule_migrations (original_uid, deleted_original, created_via, "
            "migrated_at, team_id, source, source_id) VALUES "
            "('by-rule', 0, 'clone', '2026-11-01T12:00:00', :team, 'old tool', :source_id)",
            {"team": team, "source_id": source_id},
        )
    db.commit()


def _bystander(db: Database) -> dict[str, int]:
    run = {"run": BYSTANDER_RUN}
    queries = {
        "teams": ("SELECT COUNT(*) AS n FROM teams WHERE team_id = 'bystander'", {}),
        "operators": ("SELECT COUNT(*) AS n FROM team_operators WHERE team_id = 'bystander'", {}),
        "folders": ("SELECT COUNT(*) AS n FROM team_folders WHERE team_id = 'bystander'", {}),
        "runs": ("SELECT COUNT(*) AS n FROM runs WHERE run_id = :run", run),
        "findings": ("SELECT COUNT(*) AS n FROM alert_findings WHERE run_id = :run", run),
        "rows": ("SELECT COUNT(*) AS n FROM run_icecream_alerts WHERE run_id = :run", run),
        "migrations": ("SELECT COUNT(*) AS n FROM rule_migrations WHERE team_id = 'bystander'", {}),
        "changes": ("SELECT COUNT(*) AS n FROM team_changes WHERE team_id = 'bystander'", {}),
        "unowned": ("SELECT COUNT(*) AS n FROM rule_migrations WHERE team_id IS NULL", {}),
    }
    return {name: int(_one(db, sql, **params)["n"]) for name, (sql, params) in queries.items()}


def test_load_twice_same_counts(db: Database, sample: dict[str, Any]) -> None:
    _add_bystander(db)
    untouched = dict.fromkeys(("teams", "operators", "folders", "runs", "findings", "rows"), 1)
    untouched |= {"migrations": 1, "unowned": 1, "changes": 1}
    before = _counts(db)
    assert _bystander(db) == untouched

    for _ in range(2):
        load(db, sample)
        assert _counts(db) == before
        assert _bystander(db) == untouched
    assert before["published"] == 4 * 6
    assert _latest(db, "checkout") == {"n": 13, "cycles": 107, "events": 1164}
    assert _one(db, "SELECT COUNT(*) AS n FROM teams WHERE updated_by = :a", a=ACTOR) == {"n": 6}


def test_a_load_that_stopped_midway_is_repaired(
    db: Database, sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _counts(db)

    def stop(*_args: Any) -> list[dict[str, Any]]:
        raise RuntimeError("the load stops in Checkout's second week")

    with monkeypatch.context() as patch:
        patch.setattr(loader, "_earlier_week", stop)
        with pytest.raises(RuntimeError, match="stops"):
            load(db, sample)
    db.rollback()
    weeks = _one(db, "SELECT COUNT(*) AS n FROM icecream_weeks WHERE team_id = 'checkout'")
    assert weeks == {"n": 1}
    assert _counts(db) != before

    load(db, sample)
    assert _counts(db) == before
    assert _latest(db, "checkout") == {"n": 13, "cycles": 107, "events": 1164}


def test_big_week(db: Database, sample: dict[str, Any]) -> None:
    try:
        load(db, sample, big_week=50_000)
        assert _latest(db, "data")["n"] == 50_000
        assert _latest(db, "checkout")["n"] == 13
        # Only the latest week is replaced.
        assert _one(
            db,
            "SELECT COUNT(*) AS n FROM icecream_alerts WHERE team_id = 'data' "
            "AND window_end = '2026-11-16'",
        ) == {"n": 236 + 15}
    finally:
        load(db, sample)
    assert _latest(db, "data")["n"] == 221


def test_load_keeps_one_team_change_for_each_sample_team(
    db: Database, sample: dict[str, Any]
) -> None:
    # import_registry writes a row; clearing the team first keeps `up` from adding one each time.
    for _ in range(2):
        load(db, sample)
        changes = db.query(
            "SELECT team_id, COUNT(*) AS n FROM team_changes WHERE changed_by = :a GROUP BY team_id",
            {"a": ACTOR},
        )
        assert {r["team_id"]: r["n"] for r in changes} == dict.fromkeys(TEAMS, 1)


def test_grafana_url_points_the_alert_links_at_that_grafana(
    db: Database, sample: dict[str, Any]
) -> None:
    local = "http://127.0.0.1:3400"
    try:
        load(db, sample, grafana_url=f"{local}/")
        urls = [r["rule_url"] for r in db.query("SELECT rule_url FROM icecream_alerts")]
        assert urls
        assert all(u.startswith(f"{local}/alerting/grafana/") for u in urls)
    finally:
        load(db, sample)
    assert _one(
        db,
        "SELECT COUNT(*) AS n FROM icecream_alerts WHERE rule_url LIKE :local",
        local=f"{local}%",
    ) == {"n": 0}


def test_the_cli_passes_grafana_url_on(
    sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setenv("SQL_DATABASE", "icecream_local")
    monkeypatch.setattr(loader, "connect", lambda config: nullcontext("db"))
    monkeypatch.setattr(loader, "load", lambda db, sample, **options: seen.append(options))

    assert main(["--sample", str(SAMPLE), "--grafana-url", "http://127.0.0.1:3400"]) == 0
    assert main(["--sample", str(SAMPLE)]) == 0
    assert main(["--sample", str(SAMPLE), "--teams-only"]) == 0

    assert seen == [
        {"big_week": None, "grafana_url": "http://127.0.0.1:3400", "teams_only": False},
        {"big_week": None, "grafana_url": None, "teams_only": False},  # the sample's own
        {"big_week": None, "grafana_url": None, "teams_only": True},
    ]


def test_a_week_with_alerts_and_no_rule_to_fire_them_names_the_team(sample: dict[str, Any]) -> None:
    team = next(t for t in sample["teams"] if t["id"] == "checkout")
    history = {**team["history"][0], "rl": 0}
    assert history["v1a"] > 0
    with pytest.raises(ValueError, match="checkout week 1: .* no rule"):
        loader._earlier_week("r" * 64, "https://g", team, 1, history)


def test_a_named_sample_that_is_missing_fails_and_an_unnamed_one_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "SAMPLE", tmp_path / "gone.json")
    monkeypatch.delenv("ICECREAM_SAMPLE", raising=False)
    with pytest.raises(pytest.skip.Exception, match="ICECREAM_SAMPLE"):
        _read_sample()
    monkeypatch.setenv("ICECREAM_SAMPLE", str(tmp_path / "gone.json"))
    with pytest.raises(pytest.fail.Exception, match="gone.json"):
        _read_sample()


def test_a_sample_with_another_team_is_refused_before_anything_is_deleted(
    db: Database, sample: dict[str, Any]
) -> None:
    before = _counts(db)
    stranger = {**sample, "teams": [sample["teams"][0], {**sample["teams"][1], "id": "stranger"}]}
    with pytest.raises(ValueError, match="stranger"):
        load(db, stranger)
    assert _counts(db) == before


def test_the_cli_refuses_a_sample_with_another_team_without_a_traceback(
    sample: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stranger = {**sample, "teams": [sample["teams"][0], {**sample["teams"][1], "id": "stranger"}]}
    file = tmp_path / "stranger.json"
    file.write_text(json.dumps(stranger), encoding="utf-8")
    monkeypatch.setenv("SQL_DATABASE", "icecream_local")

    assert main(["--sample", str(file)]) == 2

    shown = capsys.readouterr()
    assert shown.err.strip() == loader.STRANGER_TEAM
    assert "stranger" not in shown.out + shown.err


@pytest.mark.parametrize("big_week", [0, -5])
def test_a_big_week_below_one_is_refused(
    db: Database, sample: dict[str, Any], big_week: int
) -> None:
    before = _counts(db)
    with pytest.raises(ValueError, match="at least 1"):
        load(db, sample, big_week=big_week)
    assert _counts(db) == before


def test_the_cli_refuses_a_big_week_below_one(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--sample", str(SAMPLE), "--big-week", "0"])
    assert stopped.value.code == 2
    assert "at least 1" in capsys.readouterr().err


def test_the_database_must_be_the_test_one_or_icecream_local() -> None:
    sql = CONFIG.sql
    assert _allowed(replace(sql, database=sql.test_database))
    assert _allowed(replace(sql, database="icecream_local"))
    for name in (
        "alerts_bi_latest",
        "icecream_local_prod",
        "alerts_bi",
        "alerts_bi_dev",
        "contest",
    ):
        assert not _allowed(replace(sql, database=name)), name


def test_a_test_database_must_say_test_in_its_name() -> None:
    sql = CONFIG.sql
    # As `reset_test_database` requires: a mistyped SQL_TEST_DATABASE cannot name a real store.
    assert _allowed(replace(sql, database="alerts_bi_test", test_database="alerts_bi_test"))
    assert not _allowed(replace(sql, database="alerts_bi_dev", test_database="alerts_bi_dev"))
    assert _allowed(replace(sql, database="icecream_local", test_database="alerts_bi_dev"))


@pytest.mark.parametrize("name", ["alerts_bi_latest", "icecream_local_prod", "alerts_bi"])
def test_the_cli_refuses_another_database(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SQL_DATABASE", name)
    assert main(["--sample", str(SAMPLE)]) == 2
    assert "refusing" in capsys.readouterr().err


def test_the_cloud_teams_load_without_weeks(db: Database) -> None:
    """The five cloud teams: their teams, operators, folders, panels and migrations, no week."""
    cloud_file = SAMPLE.with_name("cloud_teams.json")
    if not cloud_file.exists():
        pytest.skip(f"no cloud teams next to the sample: {cloud_file}")
    cloud = json.loads(cloud_file.read_text(encoding="utf-8"))
    ids = sorted(t["id"] for t in cloud["teams"])
    before = _counts(db)
    try:
        load(db, cloud, teams_only=True)
        where = "team_id IN ('" + "','".join(ids) + "')"
        operators = db.query(
            f"SELECT team_id, operator FROM team_operators WHERE {where} AND [schema] = 'v2'"
        )
        assert {r["team_id"]: r["operator"] for r in operators} == {
            t["id"]: t["v2ops"][0] for t in cloud["teams"]
        }
        assert _one(db, f"SELECT COUNT(*) AS n FROM team_operators WHERE {where}") == {"n": 16}
        assert _one(db, f"SELECT COUNT(*) AS n FROM team_folders WHERE {where}") == {"n": 9}
        assert _one(db, f"SELECT COUNT(*) AS n FROM rule_migrations WHERE {where}") == {"n": 6}
        assert _one(db, f"SELECT COUNT(*) AS n FROM runs WHERE {where}") == {"n": 0}
        panels = _one(db, "SELECT panels FROM teams WHERE team_id = 'compute'")["panels"]
        assert "NOT LIKE 'canary-%'" in panels
    finally:
        for team_id in ids:
            loader._clear(db, team_id)
    assert _counts(db) == before
