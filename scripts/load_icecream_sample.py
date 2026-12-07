"""Load the Icecream sample teams into SQL (the mock's six, or the five cloud teams).

``python scripts/load_icecream_sample.py --sample <mock_teams.json> [--big-week N]
[--grafana-url URL] [--teams-only]``

The sample is the mock's invented data (icecream-backend ``local/sample/mock_teams.json``). For each
team the loader clears the team's earlier rows (its ``team_changes`` too), writes the team (``import_registry``), six published
weeks (``persist_run`` plus the rows Icecream reads), and the registry rows of its migrated rules.

``--teams-only`` writes the teams, their folders, panels and migrated rules, and no week: for the
five cloud teams (icecream-backend ``local/sample/cloud_teams.json``), whose weeks the engine's runs
make from their mock alerts (``load_icecream_mock_alerts.py``). Their clear step deletes those runs too.

Runs on the database of ``SQL_*``, and refuses any but the configured test database
(``SQL_TEST_DATABASE``, whose name must contain "test", as ``reset_test_database`` requires) and
``icecream_local``: the clear step deletes whatever runs and teams the sample's team ids
already have. A sample with another team id is refused too (exit 2).

Not one transaction for a team: ``persist_run``, ``delete_run`` and ``import_registry`` each commit
their own. A week is invisible until its rows and publication commit together, and a team is
cleared before it is written, so a load that stops half-way is repaired by running it again.

``--grafana-url`` is the Grafana the alerts' ``rule_url`` links point at; the sample's own
``grafana`` (an example host) when it is not given.

Prints step names and counts only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alerts_bi_operations.registry import LoadedRegistry, Panel, TeamEntry, snapshot_team_entry
from alerts_bi_shared.config.env import load_dotenv
from alerts_bi_shared.config.sql import SqlConfig, load_sql_config
from alerts_bi_shared.db.connection import Database, connect
from src.engine.db.bulk import insert_rows
from src.engine.db.icecream_models import (
    COLUMNS,
    CRITICAL_NO_RUNBOOK,
    FLAPPING,
    GENERIC_MESSAGE,
    HEARTBEAT,
    HIDDEN_IN_PANEL,
    STUCK,
    alert_id_of,
    write_icecream_alerts,
)
from src.engine.db.repositories import PersistencePayload, persist_run
from src.engine.db.teams import import_registry
from src.runs import delete_run
from tests.engine.helpers.sql import sample_run

#: The end of the latest week; week ``i`` ends ``7 * i`` days before it.
END = datetime(2026, 11, 23)
WEEKS = 6
#: The only teams the loader clears and writes (the mock's six, then the five cloud teams), and
#: the only database besides the test one it runs on.
TEAM_IDS = frozenset(
    {"checkout", "payments", "batch", "data", "identity", "mobile"}
    | {"streaming", "compute", "openshift", "object-storage", "llm-platform"}
)
DISPOSABLE_DATABASE = "icecream_local"
STRANGER_TEAM = "refusing: the sample has a team that is not one of the sample teams"
#: Written to ``teams.updated_by``, ``runs.app_version`` and ``review_publications.published_by``.
ACTOR = "icecream-sample"
#: The mock's own times of day for this week's alerts ("Nov 16, 08:12" to "Nov 22, 23:40").
FIRST_SEEN = datetime(2026, 11, 16, 8, 12)
LAST_SEEN = datetime(2026, 11, 22, 23, 40)

#: The mock's PROBLEM_FILTERS, and its two patterns, as the bits of migration 024. The masks are
#: written directly: the engine leaves the v1 "Critical, no runbook" bit (4) to ICE-2, so
#: ``build_icecream_alerts`` cannot give the mock's v1 alerts that bit.
BITS = {
    "Heartbeat": HEARTBEAT,
    "Hidden in panel": HIDDEN_IN_PANEL,
    "Stuck": STUCK,
    "Flapping": FLAPPING,
    "Generic message": GENERIC_MESSAGE,
    "Critical, no runbook": CRITICAL_NO_RUNBOOK,
}
FOLDER_COLUMNS = ("team_id", "position", "folder_uid", "url")
MIGRATION_COLUMNS = (
    "original_uid",
    "original_title",
    "created_uid",
    "created_title",
    "folder_uid",
    "deleted_original",
    "created_via",
    "migrated_by",
    "migrated_at",
    "team_id",
    "source",
    "source_id",
)


def _at(text: str) -> datetime:
    """``"Nov 16, 08:12"`` in 2026, UTC."""
    return datetime.strptime(f"2026 {text}", "%Y %b %d, %H:%M")


def _seconds(text: str) -> int:
    """``"6 d 20 h"``, ``"25 min"`` or ``"1 h"``."""
    parts = re.fullmatch(r"(?:(\d+) d ?)?(?:(\d+) h ?)?(?:(\d+) min)?", text.strip())
    if parts is None or not any(parts.groups()):
        raise ValueError(f"cannot read {text!r} as a duration")
    days, hours, minutes = (int(part or 0) for part in parts.groups())
    return days * 86400 + hours * 3600 + minutes * 60


def _phase(number: int) -> str:
    return "done" if number == 3 else f"phase_{number}"


def _mask(alert: dict[str, Any]) -> int:
    mask = 0
    for name in (*alert["problems"], alert["pattern"]):
        if name:
            mask |= BITS[name]
    return mask


def _split(total: int, parts: int) -> list[int]:
    """``parts`` whole numbers that add to ``total``, as even as they can be."""
    return [total // parts + (j < total % parts) for j in range(parts)] if parts else []


def _run_id(team_id: str, week: int) -> str:
    return sha256(f"icecream-sample:{team_id}:{week}".encode()).hexdigest()


def _row(run_id: str, grafana: str, **fields: Any) -> dict[str, Any]:
    """One ``run_icecream_alerts`` row; ``fields`` name the columns that differ from a clean one."""
    row: dict[str, Any] = {
        "component": None,
        "node_name": None,
        "message": None,
        "severity": None,
        "problem_mask": 0,
        "checked": True,
        "active_seconds": None,
        **fields,
        "run_id": run_id,
    }
    row["alert_id"] = alert_id_of(row["alert_schema"], row["application"], row["key_field"])
    row["rule_url"] = f"{grafana}/alerting/grafana/{row['rule_uid']}/view"
    assert set(row) == set(COLUMNS), set(row) ^ set(COLUMNS)
    return row


def _this_week(run_id: str, grafana: str, team: dict[str, Any], count: int) -> list[dict[str, Any]]:
    """The mock's alerts; a ``count`` beyond them repeats them under new keys."""
    alerts = team["alerts"]
    rows = []
    for j in range(count):
        a = alerts[j % len(alerts)]
        rule = team["rules"][a["rule"]]
        key = a["id"] if j < len(alerts) else f"{a['id']}-{j // len(alerts)}"
        rows.append(
            _row(
                run_id,
                grafana,
                alert_schema=a["schema"],
                application=a["app"],
                key_field=key,
                component=a["comp"],
                node_name=a.get("node"),
                message=a["msg"],
                severity=rule["obs"].get("severity"),
                rule_uid=rule["uid"],
                problem_mask=_mask(a),
                checked=a.get("checked") is not False,
                cycles=a["cycles"],
                events=a["events"],
                active_seconds=_seconds(a["active"]),
                first_seen=_at(a["firstSeen"]),
                last_seen=_at(a["lastSeen"]),
            )
        )
    return rows


def _v1_uids(team: dict[str, Any], distinct: int) -> list[str]:
    """``distinct`` v1 rule uids: those that fired this week, the team's others, then made-up
    ones. The mock's history names more rules in an early week than the team has now."""
    fired = list(
        dict.fromkeys(
            team["rules"][a["rule"]]["uid"] for a in team["alerts"] if a["schema"] == "v1"
        )
    )
    others = [
        r["uid"] for r in team["rules"].values() if r["schema"] == "v1" and r["uid"] not in fired
    ]
    known = (fired + others)[:distinct]
    return known + [f"earlier-{team['id']}-{k}" for k in range(1, distinct - len(known) + 1)]


def _earlier_week(
    run_id: str, grafana: str, team: dict[str, Any], week: int, h: dict[str, Any]
) -> list[dict[str, Any]]:
    """Synthetic rows whose totals are the mock's history row ``h``."""
    if h["v1a"] < h["rl"]:
        raise ValueError(
            f"{team['id']} week {week}: {h['rl']} rules cannot fire in {h['v1a']} alerts"
        )
    if h["v1a"] and not h["rl"]:
        raise ValueError(f"{team['id']} week {week}: {h['v1a']} v1 alerts and no rule fired them")
    titles = {r["uid"]: r["title"] for r in team["rules"].values()}
    severities = {r["uid"]: r["obs"].get("severity") for r in team["rules"].values()}
    apps = sorted({a["app"] for a in team["alerts"]})
    v2_uids = [r["uid"] for r in team["rules"].values() if r["schema"] == "v2"] or [
        f"earlier-{team['id']}-v2"
    ]
    shift = timedelta(days=7 * week)
    rows = []
    for schema, uids, count, cycles, events, meeting in (
        ("v1", _v1_uids(team, h["rl"]), h["v1a"], h["v1c"], h["v1e"], 0),
        ("v2", v2_uids, h["v2a"], h["v2c"], h["v2e"], h["v2ok"]),
    ):
        for j, (c, e) in enumerate(zip(_split(cycles, count), _split(events, count), strict=True)):
            uid = uids[j % len(uids)]
            rows.append(
                _row(
                    run_id,
                    grafana,
                    alert_schema=schema,
                    application=apps[j % len(apps)],
                    key_field=f"w{week}-{schema}-{j}",
                    message=titles.get(uid, "Rule since removed"),
                    severity=severities.get(uid),
                    rule_uid=uid,
                    # A v2 alert meets the standard with no problem; the others have a generic
                    # message.
                    problem_mask=GENERIC_MESSAGE if schema == "v2" and j >= meeting else 0,
                    cycles=c,
                    events=e,
                    first_seen=FIRST_SEEN - shift,
                    last_seen=LAST_SEEN - shift,
                )
            )
    return rows


def _registry(team: dict[str, Any]) -> LoadedRegistry:
    entry = TeamEntry(
        team_id=team["id"],
        display_name=team["name"],
        v1_operators=tuple(team["v1ops"]),
        v2_operators=tuple(team["v2ops"]),
        panels=tuple(Panel.from_dict(panel) for panel in team.get("panels", ())),
    )
    return LoadedRegistry({"teams": []}, ACTOR, "0" * 64, None, (entry,))


def _folders(team: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for position, url in enumerate(team["folders"]):
        found = re.search(r"/dashboards/f/([^/?#\s]+)", url)
        if found is None:
            raise ValueError(f"no folder uid in {url!r}")
        rows.append(
            {"team_id": team["id"], "position": position, "folder_uid": found[1], "url": url}
        )
    return rows


def _migrations(team: dict[str, Any]) -> list[dict[str, Any]]:
    rules = list(team["rules"].values())
    rows = []
    for rule in rules:
        if rule["schema"] != "v1" or not rule.get("migrated"):
            continue
        copy = next((c for c in rules if c.get("copyOf") == rule["id"]), None)
        rows.append(
            {
                "original_uid": rule["uid"],
                "original_title": rule["title"],
                "created_uid": copy and copy["uid"],
                "created_title": copy and copy["title"],
                "folder_uid": rule["folder"],
                "deleted_original": False,
                "created_via": "clone",
                "migrated_by": rule["migratedBy"],
                "migrated_at": datetime.strptime(rule["migratedAt"], "%d %b %Y").replace(hour=12),
                "team_id": team["id"],
                "source": "icecream",
                "source_id": None,
            }
        )
    return rows


def _clear(db: Database, team_id: str) -> None:
    with db.transaction():
        run_ids = [
            row["run_id"]
            for row in db.query("SELECT run_id FROM runs WHERE team_id = :t", {"t": team_id})
        ]
    for run_id in run_ids:
        delete_run(db, run_id)
    with db.transaction():
        db.execute("DELETE FROM rule_migrations WHERE team_id = :t", {"t": team_id})
        # team_changes has no foreign key (its history outlives a team) and no trigger, so the
        # sample teams' rows go with them: `up` would otherwise add one for each load.
        for table in ("team_changes", "team_folders", "team_operators", "teams"):
            db.execute(f"DELETE FROM {table} WHERE team_id = :t", {"t": team_id})


def _publish_week(
    db: Database,
    loaded: LoadedRegistry,
    team: dict[str, Any],
    week: int,
    run_id: str,
    rows: list[dict[str, Any]],
) -> None:
    """Store the week's run, then its rows and its publication together."""
    team_id = team["id"]
    end = END - timedelta(days=7 * week)
    number = team["phaseIdx"] if week == 0 else team["history"][week - 1]["phase"]
    entry = loaded.teams[0]
    run = sample_run(
        run_id=run_id,
        run_at=end,
        team_id=team_id,
        team_display_name=team["name"],
        window_start=end - timedelta(days=7),
        window_end=end,
        registry_version=loaded.registry_version,
        registry_sha256=loaded.entry_sha256(team_id),
        registry_entry_snapshot=snapshot_team_entry(entry),
        model_version=None,
        llm_assessed=False,
        phase_derived=_phase(number),
        phase2_readiness_pct=None,
        app_version=ACTOR,
        started_at=end,
        completed_at=end,
    )
    persist_run(db, PersistencePayload(run=run))
    with db.transaction():
        write_icecream_alerts(db, run_id, rows)
        db.execute(
            "INSERT INTO review_publications (run_id, team_id, window_start, window_end, "
            "published_at, published_by) SELECT run_id, team_id, window_start, window_end, "
            "window_end, :by FROM runs WHERE run_id = :run",
            {"run": run_id, "by": ACTOR},
        )


def _check(sample: dict[str, Any], big_week: int | None) -> None:
    """Refuse before anything is deleted: the clear step is only for the sample teams (TEAM_IDS)."""
    if strangers := {t["id"] for t in sample["teams"]} - TEAM_IDS:
        raise ValueError(f"not a sample team: {', '.join(sorted(strangers))}")
    if big_week is not None and big_week < 1:
        raise ValueError("--big-week must be at least 1")


def _allowed(config: SqlConfig) -> bool:
    if config.database == DISPOSABLE_DATABASE:
        return True
    return config.database == config.test_database and "test" in config.database.lower()


def load(
    db: Database,
    sample: dict[str, Any],
    *,
    big_week: int | None = None,
    grafana_url: str | None = None,
    teams_only: bool = False,
) -> None:
    _check(sample, big_week)
    grafana = (grafana_url or sample["grafana"]).rstrip("/")
    for team in sample["teams"]:
        _clear(db, team["id"])
        loaded = _registry(team)
        import_registry(db, loaded, actor=ACTOR, allow_existing=True)
        with db.transaction():
            insert_rows(db, "team_folders", FOLDER_COLUMNS, _folders(team))
        weeks = rows = 0
        # A team with no alerts has no history either, so it has no published week.
        for week in range(WEEKS if team["alerts"] and not teams_only else 0):
            run_id = _run_id(team["id"], week)
            if week == 0:
                big = big_week if team["id"] == "data" else None
                week_rows = _this_week(run_id, grafana, team, big or len(team["alerts"]))
            else:
                week_rows = _earlier_week(run_id, grafana, team, week, team["history"][week - 1])
            _publish_week(db, loaded, team, week, run_id, week_rows)
            weeks += 1
            rows += len(week_rows)
        migrations = _migrations(team)
        with db.transaction():
            insert_rows(db, "rule_migrations", MIGRATION_COLUMNS, migrations)
        print(
            f"{team['name']}: {weeks} weeks, {rows:,} alert rows, {len(migrations)} migrated rules"
        )


def _positive(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sample", type=Path, required=True, help="mock_teams.json")
    parser.add_argument(
        "--big-week", type=_positive, help="alerts in Data Pipelines' latest week (at least 1)"
    )
    parser.add_argument(
        "--grafana-url", help="the Grafana the alert links point at (default: the sample's)"
    )
    parser.add_argument(
        "--teams-only", action="store_true", help="the teams and their rules only, no weeks"
    )
    args = parser.parse_args(argv)
    load_dotenv()
    config = load_sql_config()
    if not _allowed(config):
        print(
            f'refusing: SQL_DATABASE must be SQL_TEST_DATABASE or "{DISPOSABLE_DATABASE}"',
            file=sys.stderr,
        )
        return 2
    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    try:
        _check(sample, args.big_week)
    except ValueError:
        # A fixed text: the sample's own ids are not echoed into a terminal.
        print(STRANGER_TEAM, file=sys.stderr)
        return 2
    with connect(config) as db:
        load(
            db,
            sample,
            big_week=args.big_week,
            grafana_url=args.grafana_url,
            teams_only=args.teams_only,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
