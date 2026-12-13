"""The migration compass on real SQL Server (decision 013): its queries, pages and cost."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta
from time import perf_counter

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

from tests.helpers.sql import sample_finding, sample_run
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


def test_queries_read_the_published_week_and_the_migration_log(client: TestClient) -> None:
    with connect(CONFIG.sql, DB) as db:
        weeks = queries.compass_weeks(db)
        moved = queries.compass_migrations(db)
        apps = queries.compass_applications(db, RUN)
    assert len(weeks) == 1 and weeks[0]["team_id"] == TEAM
    cell = compass.facts(weeks[0])
    assert (cell["v1"], cell["v2"], cell["fix"], cell["meets"]) == (2, 2, 2, 1)
    assert (cell["junk"], cell["R5"], cell["R9"]) == (1, 1, 1)
    assert {(r["team_id"], r["migrated"]) for r in moved} == {(TEAM, 2), (None, 1)}
    assert {(a["application"], a["schema"], a["alerts"]) for a in apps} == {
        ("checkout-api", "v1", 2),
        ("checkout-api", "v2", 2),
    }
    row = {
        "application": "checkout-api",
        "v1": 2,
        "v2": 2,
        "flagged": 1,
        "teams": 1,
        "team_id": TEAM,
    }
    with connect(CONFIG.sql, DB) as db:
        org = {r["team_id"]: (r["department"], r["team_group"]) for r in queries.compass_teams(db)}
        assert org[TEAM] == ("Data Platforms", "Streaming")
        assert queries.compass_week_applications(db, START, None, None) == [row]
        assert queries.compass_week_applications(db, START, "Data Platforms", "Streaming") == [row]
        assert queries.compass_week_applications(db, START, "data platforms", None) == []  # exact
        assert queries.compass_week_applications(db, START, "", None) == []  # teams with none
        assert queries.compass_week_applications(db, START - WEEK, None, None) == []
        # the sample alerts all carry provider grafana; one loses it and its rule link
        assert queries.compass_week_sources(db, START) == {TEAM: (4, 4)}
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
        assert queries.compass_week_sources(db, START) == {TEAM: (3, 4)}  # a rule link is enough
    # a month or a quarter: the team's two published weeks, one with no listed alert, give a
    # week's average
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
        assert queries.compass_week_sources(db, START - WEEK, END) == {TEAM: (2, 2)}  # 1.5 is 2
        averaged = queries.compass_week_applications(db, START - WEEK, None, None, END)
        assert [(r["application"], r["v1"], r["v2"]) for r in averaged] == [("checkout-api", 1, 1)]


def test_pages_render_from_sql(client: TestClient) -> None:
    page = client.get("/compass")
    assert page.status_code == 200
    assert "have a published week" in page.text and "Checkout API</a>" in page.text
    assert "1 migrated rules of the old tool belong to no team folder" in page.text
    assert 'href="/compass" aria-current=page' in page.text
    team = client.get(f"/compass/teams/{TEAM}?reason=R1")
    assert team.status_code == 200
    assert "Alerts that need fixing: Generic message" in team.text
    assert "Open this week" in team.text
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
    assert client.get("/compass?week=nonsense").status_code == 422
    assert client.get("/compass/teams/no-such-team").status_code == 404


def test_cost_at_many_teams(client: TestClient) -> None:
    """300 teams with a year of published weeks each and 60,000 logged migrations. The week
    window reads the newest 12 weeks (3,600 summary rows by primary key), the quarter window a
    year (15,600 rows); each makes one grouped pass of the log. No alert is read but the listed
    alerts of the week or quarter on screen."""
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
            {"start": START - 2 * WEEK},
        )
    began = perf_counter()
    page = client.get("/compass")
    overview = perf_counter() - began
    began = perf_counter()
    team = client.get("/compass/teams/load-0007")
    one = perf_counter() - began
    began = perf_counter()
    busy = client.get(f"/compass?week={(START - 2 * WEEK).date()}")  # a week all 300 published
    full = perf_counter() - began
    began = perf_counter()
    quarter = client.get(f"/compass?window=quarter&week={(START - 2 * WEEK).date()}")
    by_quarter = perf_counter() - began
    began = perf_counter()
    team_quarter = client.get("/compass/teams/load-0007?window=quarter")
    one_quarter = perf_counter() - began
    print(
        f"\ncompass at {teams} teams x {weeks} weeks: overview {overview:.2f}s, "
        f"a week of {teams} teams by application {full:.2f}s, team {one:.2f}s, "
        f"a quarter {by_quarter:.2f}s, a team's quarter {one_quarter:.2f}s"
    )
    assert quarter.status_code == 200 and team_quarter.status_code == 200
    assert (
        "a week on average in each quarter" in quarter.text and by_quarter < 5 and one_quarter < 5
    )
    assert page.status_code == 200 and team.status_code == 200
    assert busy.status_code == 200 and "300 teams" in busy.text and full < 5
    assert "225,000 alerts" in busy.text  # three in four of the 300,000 are Grafana's
    assert "load-0007" in team.text  # not in the registry file, so shown by its id
    assert overview < 5 and one < 5
