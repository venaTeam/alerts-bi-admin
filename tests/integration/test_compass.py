"""The migration compass on real SQL Server (decision 013): its queries, pages and cost."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from time import perf_counter
from typing import Any

import pytest
from alerts_bi_operations.review.publication import publish_run
from alerts_bi_shared.db.connection import connect
from alerts_bi_shared.insights.stored import build_facts
from fastapi.testclient import TestClient
from src import compass, queries
from src.app import build_admin
from src.config import AdminConfig, AdminSettings
from src.engine.config import load_config
from src.engine.db.repositories import PersistencePayload, persist_run

from tests.helpers.sql import sample_daily, sample_finding, sample_run
from tests.helpers.teams import import_teams

pytestmark = pytest.mark.integration
CONFIG = load_config()
DB = CONFIG.sql.test_database
TEAM = "checkout-api"
RUN = "7" * 64
START, END = datetime(2026, 11, 30), datetime(2026, 12, 7)
WEEK = timedelta(days=7)
MIGRATION = (
    "INSERT INTO rule_migrations (original_uid, created_uid, folder_uid, deleted_original, "
    "created_via, migrated_at, team_id, source) VALUES (:uid, :copy, :folder, 0, :via, :at, "
    ":team, :source)"
)
FINDINGS = [
    sample_finding(
        run_id=RUN,
        key_field="generic",
        quality_state="rule_flagged",
        core_rule_ids="R1,R5",
        findings_evidence='[{"rule_id":"R1","matched_rows":4},{"rule_id":"R5","matched_rows":4}]',
    ),
    sample_finding(run_id=RUN, key_field="clean"),
    sample_finding(run_id=RUN, key_field="new", alert_schema="v2"),
    sample_finding(run_id=RUN, key_field="gap", alert_schema="v2", readiness_rule_ids="R9"),
]


def days(run: str, team: str = TEAM) -> dict[str, list[dict[str, Any]]]:
    """The run's saved days: V1 alerts on 1 and 2 Dec, V2 alerts on 1 Dec."""
    one, two = "2026-12-01", "2026-12-02"

    def day(schema: str, on: str, distinct: int, **more: Any) -> dict[str, Any]:
        at = datetime.fromisoformat(on)
        row = sample_daily(
            run_id=run,
            team_id=team,
            alert_schema=schema,
            snapshot_date=on,
            bucket_start=at,
            bucket_end=at + timedelta(days=1),
            alerts=distinct,
            distinct_alerts=distinct,
            flagged_by_rule=0,
            flagged_by_rule_distinct=0,
            suppressed=0,
        )
        return row | more

    def rule(schema: str, rule_id: str) -> dict[str, Any]:
        return {
            "run_id": run,
            "team_id": team,
            "alert_schema": schema,
            "snapshot_date": one,
            "rule_id": rule_id,
            "ruleset_version": "1.0.0",
            "match_count": 1,
            "distinct_count": 1,
        }

    def application(schema: str, on: str, distinct: int, flagged: int) -> dict[str, Any]:
        return {
            "run_id": run,
            "alert_schema": schema,
            "application": "checkout-api",
            "snapshot_date": on,
            "covered_hours": 24,
            "events": distinct,
            "distinct_alerts": distinct,
            "flagged_rows": flagged,
            "flagged_by_rule_distinct": flagged,
            "suppressed": 0,
            "unseen": None,
        }

    return {
        "daily_metrics": [
            day(
                "v1",
                one,
                3,
                flagged_by_rule=1,
                flagged_by_rule_distinct=1,
                flagged_by_llm_distinct=1,
            ),
            day("v1", two, 1),
            day("v2", one, 2, phase2_gaps=1),
        ],
        "rule_counts": [rule("v1", "R1"), rule("v1", "R5"), rule("v2", "R9")],
        "application_daily": [
            application("v1", one, 3, 1),
            application("v1", two, 1, 0),
            application("v2", one, 2, 0),
        ],
    }


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from alerts_bi_admin.engine.config import load_config; from alerts_bi_admin.engine.db.migrate import reset_test_database; config=load_config(); reset_test_database(config.sql, config.sql.test_database)",
            ],
            cwd=tmp_path_factory.mktemp("migrate"),
            check=True,
            capture_output=True,
        )
    except Exception as exc:
        pytest.skip(f"SQL Server unavailable: {exc}")
    import_teams(CONFIG.sql, DB)
    with connect(CONFIG.sql, DB) as db:
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(run_id=RUN, run_at=END, window_start=START, window_end=END),
                findings=FINDINGS,
                **days(RUN),
            ),
        )
        publish_run(db, RUN)
        with db.transaction():
            db.execute(
                "UPDATE teams SET department = N'Data Platforms', team_group = N'Streaming' "
                "WHERE team_id = :team",
                {"team": TEAM},
            )
            for uid, via, team, source, folder in (
                ("a", "clone", TEAM, "icecream", "f1"),
                ("b", "assistant", TEAM, "icecream", "f1"),
                ("c", "clone", None, "old tool", "no-team-folder"),
                ("d", "create", TEAM, "icecream", "f1"),  # a new rule, not a migration
            ):
                db.execute(
                    MIGRATION,
                    {
                        "uid": uid,
                        "copy": uid + "2",
                        "folder": folder,
                        "via": via,
                        "at": START + timedelta(days=1),
                        "team": team,
                        "source": source,
                    },
                )
    app = build_admin(AdminSettings(AdminConfig(CONFIG.sql), DB, "s" * 40))
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def test_queries_read_the_published_days_and_the_migration_log(client: TestClient) -> None:
    week, before = (date(2026, 11, 30), date(2026, 12, 7)), date(2026, 11, 23)
    with connect(CONFIG.sql, DB) as db:
        bounds = queries.compass_bounds(db)
        by_day = queries.compass_days(db, before, *week, "day")
        by_week = queries.compass_days(db, before, *week, "week")
        checks = queries.compass_range_rules(db, before, *week)
        newest = queries.compass_newest_weeks(db, *week)
        moved = queries.compass_migrations(db)
        r1 = queries.compass_rule_days(db, "R1", *week, "month")
    assert bounds == (date(2026, 11, 30), date(2026, 12, 6))
    got = {
        (r["bucket"], r["v1"], r["v2"], r["v1_fix"], r["v2_fix"], r["gaps"], r["days"])
        for r in by_day
    }
    # a check and the model each flagged one of 1 Dec's V1 alerts; one V2 alert lacks a runbook
    assert got == {(date(2026, 12, 1), 3, 2, 2, 0, 1, 1), (date(2026, 12, 2), 1, 0, 0, 0, 0, 1)}
    assert [(r["side"], r["bucket"], r["v1"], r["days"]) for r in by_week] == [
        (1, date(2026, 11, 30), 4, 2)  # the week of Monday 30 Nov, two days with data
    ]
    assert {(r["alert_schema"], r["rule_id"], r["alerts"]) for r in checks} == {
        ("v1", "R1", 1),
        ("v1", "R5", 1),
        ("v2", "R9", 1),
    }
    assert [(r["bucket"], r["alerts"]) for r in r1] == [(date(2026, 12, 1), 1)]
    assert len(newest) == 1 and newest[0]["team_id"] == TEAM
    cell = compass.facts(newest[0])
    assert (cell["v1"], cell["v2"], cell["fix"], cell["meets"]) == (2, 2, 2, 1)
    assert (cell["junk"], cell["R5"], cell["R9"]) == (1, 1, 1)
    assert {(r["team_id"], r["migrated"]) for r in moved} == {(TEAM, 2), (None, 1)}
    # V1: 3 and 1 alerts over the 2 days with data; V2: 2 alerts on one of them
    row = {
        "application": "checkout-api",
        "v1": 2,
        "v2": 1,
        "flagged": 0.5,  # unrounded, so an application under one alert a day still shows
        "teams": 1,
        "team_id": TEAM,
    }
    with connect(CONFIG.sql, DB) as db:
        org = {r["team_id"]: (r["department"], r["team_group"]) for r in queries.compass_teams(db)}
        assert org[TEAM] == ("Data Platforms", "Streaming")

        def apps(*scope: Any) -> list[dict[str, Any]]:
            return queries.compass_range_applications(db, *week, *scope)

        assert apps(None, None) == [row]
        assert apps("Data Platforms", "Streaming") == [row]
        assert apps(None, None, TEAM) == [row]
        assert apps(None, None, "someone-else") == []
        assert apps("data platforms", None) == []  # names compare exactly
        assert apps("", None) == []  # teams with none
        assert queries.compass_range_applications(db, before, week[0], None, None) == []
        # the sample alerts all carry provider grafana; one loses it and its rule link
        assert queries.compass_range_sources(db, *week) == {TEAM: (4, 4)}
        with db.transaction():
            db.execute(
                "UPDATE run_alert_list SET provider = N'api', alert_rule_url = NULL "
                "WHERE run_id = :run AND key_field = N'clean'",
                {"run": RUN},
            )
            db.execute(
                "UPDATE run_alert_list SET provider = NULL WHERE run_id = :run AND key_field = N'new'",
                {"run": RUN},
            )
        assert queries.compass_range_sources(db, *week) == {TEAM: (3, 4)}  # a rule link is enough
    # two published weeks, the earlier with no listed alert and no daily rows: the alert lists
    # give a week's average; the daily numbers count only the days that have data
    earlier = "8" * 64
    with connect(CONFIG.sql, DB) as db:
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id=earlier, run_at=START, window_start=START - WEEK, window_end=START
                ),
                findings=[],
            ),
        )
        publish_run(db, earlier)
        two = (before, week[1])
        assert queries.compass_range_sources(db, *two) == {TEAM: (2, 2)}  # 1.5 is 2
        averaged = queries.compass_range_applications(db, *two, None, None)
        assert [(r["application"], r["v1"], r["v2"]) for r in averaged] == [("checkout-api", 2, 1)]
        assert queries.compass_bounds(db) == (date(2026, 11, 23), date(2026, 12, 6))
        assert queries.compass_newest_weeks(db, *two)[0]["run_id"] == RUN


def test_pages_render_from_sql(client: TestClient) -> None:
    page = client.get("/compass")
    assert page.status_code == 200
    assert "have data in this range" in page.text and "Checkout API</a>" in page.text
    assert "Old standard (V1) alerts a day" in page.text
    assert "1 migrated rules of the old tool belong to no team folder" in page.text
    assert 'href="/compass" aria-current=page' in page.text
    team = client.get(f"/compass/teams/{TEAM}?reason=R1&from=2026-11-30&to=2026-12-06")
    assert team.status_code == 200
    assert "Alerts that failed: Generic message, a day" in team.text
    assert "Open the newest week" in team.text and ">checkout-api<" in team.text
    assert "Progress by application" in page.text and ">checkout-api<" in page.text
    assert "Where alerts come from" in page.text and "Grafana rules <strong>" in page.text
    assert "Progress by team" in client.get("/compass?rows=teams").text
    department = client.get("/compass?department=Data+Platforms")
    assert department.status_code == 200 and "<h1>Data Platforms</h1>" in department.text
    assert "group=Streaming" in department.text and ">checkout-api<" in department.text
    group = client.get("/compass?department=Data+Platforms&group=Streaming")
    assert "<h1>Streaming</h1>" in group.text
    assert client.get("/compass?department=").status_code == 200  # teams with no department
    assert client.get("/compass?department=No+Such").status_code == 404
    tree = client.get("/compass/tree")
    assert tree.status_code == 200 and "Data Platforms" in tree.text and "Streaming" in tree.text
    assert "/compass/tree" in page.text
    assert client.get("/compass?names=hide").text.count("Checkout API") == 0
    assert client.get("/compass?from=nonsense").status_code == 422
    assert client.get("/compass?interval=year").status_code == 422
    by_week = client.get("/compass?from=2026-11-30&to=2026-12-06&interval=week")
    assert by_week.status_code == 200 and "Week of 30 Nov 2026" in by_week.text
    assert client.get("/compass/teams/no-such-team").status_code == 404


def test_cost_at_many_teams(client: TestClient) -> None:
    """300 teams with a year of published weeks each, every day saved (218,400 daily rows, as
    many per check and per application) and 60,000 logged migrations. A range reads the daily
    rows of the runs that touch it and the one before it, found by run id; no alert is read
    but the listed alerts of the weeks on screen."""
    teams, weeks = 300, 52
    payload = json.dumps(build_facts(FINDINGS), separators=(",", ":"))
    runs = [
        sample_run(
            run_id=f"{team:04d}{week:02d}".ljust(64, "e"),
            team_id=f"load-{team:04d}",
            team_display_name=f"Load {team}",
            run_at=START - week * WEEK,
            window_start=START - (week + 1) * WEEK,
            window_end=START - week * WEEK,
        )
        for team in range(teams)
        for week in range(1, weeks + 1)
    ]
    columns = ", ".join(runs[0])
    each_day = """
        FROM runs AS r
        CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6)) AS d(i)
        CROSS JOIN (VALUES ('v1'), ('v2')) AS s(alert_schema)
        WHERE r.team_id LIKE 'load-%'"""
    with connect(CONFIG.sql, DB) as db, db.transaction():
        db.execute_many(
            f"INSERT INTO runs ({columns}) VALUES ({', '.join(':' + c for c in runs[0])})", runs
        )
        db.execute_many(
            "INSERT INTO run_summaries (run_id, scope_kind, application, payload) "
            "VALUES (:run_id, 'team', '', :payload)",
            [{"run_id": r["run_id"], "payload": payload} for r in runs],
        )
        db.execute_many(
            "INSERT INTO review_publications (run_id, team_id, window_start, window_end, "
            "published_at, published_by) VALUES (:run_id, :team_id, :window_start, "
            ":window_end, :window_end, 'load')",
            runs,
        )
        db.execute(
            f"""
            INSERT INTO daily_metrics (run_id, team_id, alert_schema, snapshot_date, bucket_start,
                bucket_end, covered_hours, alerts, distinct_alerts, alerts_per_hour,
                node_name_numerator, node_name_denominator, key_inflation_numerator,
                key_inflation_denominator, flagged_by_rule, flagged_by_rule_distinct,
                flagged_by_llm, flagged_by_llm_distinct, needs_review, assessed_good, unassessed,
                phase2_gaps, suppressed, suppression_unmeasured)
            SELECT r.run_id, r.team_id, s.alert_schema,
                   CAST(DATEADD(day, d.i, r.window_start) AS DATE),
                   DATEADD(day, d.i, r.window_start), DATEADD(day, d.i + 1, r.window_start),
                   24, 40, 10, 1, 0, 0, 0, 0, 3, 3, 1, 1, 0, 5, 1, 1, 0, 0
            {each_day}
            """
        )
        db.execute(
            f"""
            INSERT INTO daily_rule_counts (run_id, team_id, alert_schema, snapshot_date, rule_id,
                ruleset_version, match_count, distinct_count)
            SELECT r.run_id, r.team_id, s.alert_schema,
                   CAST(DATEADD(day, d.i, r.window_start) AS DATE), N'R1', N'1.0.0', 2, 2
            {each_day}
            """
        )
        db.execute(
            f"""
            INSERT INTO run_application_daily (run_id, alert_schema, application, snapshot_date,
                covered_hours, events, distinct_alerts, flagged_rows, flagged_by_rule_distinct,
                suppressed)
            SELECT r.run_id, s.alert_schema, CONCAT('app', RIGHT(r.team_id, 2)),
                   CAST(DATEADD(day, d.i, r.window_start) AS DATE), 24, 40, 10, 3, 3, 0
            {each_day}
            """
        )
        db.execute(
            """
            WITH n AS (SELECT TOP (60000) ROW_NUMBER() OVER (ORDER BY (SELECT 1)) AS i
                       FROM sys.all_objects a CROSS JOIN sys.all_objects b)
            INSERT INTO rule_migrations (original_uid, created_uid, folder_uid,
                deleted_original, created_via, migrated_at, team_id, source)
            SELECT CONCAT('o', i), CONCAT('c', i), 'f', 0, N'clone',
                   DATEADD(minute, -i * 2, :newest),
                   CONCAT('load-', RIGHT(CONCAT('0000', i % 300), 4)), N'icecream'
            FROM n
            """,
            {"newest": START},
        )
    busy_week = START - 2 * WEEK
    with connect(CONFIG.sql, DB) as db, db.transaction():
        # 1,000 listed alerts for each of the 300 teams in one week: 300,000 rows to count
        db.execute(
            """
            WITH n AS (SELECT TOP (1000) ROW_NUMBER() OVER (ORDER BY (SELECT 1)) AS i
                       FROM sys.all_objects)
            INSERT INTO run_alert_list (run_id, alert_schema, application, key_field, provider,
                alert_rule_url, row_count, first_seen, last_seen, quality_state, core_rule_ids,
                readiness_rule_ids, clear_count, max_clear_cycles_24h, max_episode_firing_rows,
                attention_rank)
            SELECT r.run_id, 'v1', CONCAT('app', i % 20), CONCAT('key', i),
                   CASE WHEN i % 4 = 0 THEN N'api' ELSE N'grafana' END, NULL, 1,
                   r.window_start, r.window_end, N'clean', N'', N'', 0, 0, 0, 0
            FROM runs AS r CROSS JOIN n WHERE r.window_start = :start
            """,
            {"start": busy_week},
        )
    oldest = (START - (weeks + 1) * WEEK).date()
    newest = (START - WEEK - timedelta(days=1)).date()
    timed: dict[str, float] = {}

    def get(name: str, url: str) -> str:
        began = perf_counter()
        response = client.get(url)
        timed[name] = perf_counter() - began
        assert response.status_code == 200, url
        return response.text

    # the first read after loading 650,000 rows waits for SQL Server to build statistics on
    # them; it is timed and printed, and the limit applies to the reads after it
    began = perf_counter()
    page = client.get("/compass").text
    cold = perf_counter() - began
    get("overview, 30 days", "/compass")
    week = get(
        "a week of 300 teams",
        f"/compass?from={busy_week.date()}&to={(busy_week + WEEK - timedelta(days=1)).date()}",
    )
    year = get("a year by month", f"/compass?from={oldest}&to={newest}")
    weekly = get("a year by week", f"/compass?from={oldest}&to={newest}&interval=week")
    get("a year by team", f"/compass?from={oldest}&to={newest}&rows=teams")
    team = get("a team, a year", f"/compass/teams/load-0007?from={oldest}&to={newest}")
    get(
        "a team, 90 days by day",
        f"/compass/teams/load-0007?from={newest - timedelta(days=89)}&interval=day",
    )
    print(
        f"\ncompass at {teams} teams x {weeks} weeks: first read {cold:.2f}s, "
        + ", ".join(f"{k} {v:.2f}s" for k, v in timed.items())
    )
    assert "Each bar is a month" in year and "Each bar is a week" in weekly
    assert "300 of" in week and "225,000 alerts a week" in week  # three in four of 300,000
    assert "load-0007" in team  # not in the registry file, so shown by its id
    assert "Alerts a day" in page
    assert all(seconds < 5 for seconds in timed.values()), timed
