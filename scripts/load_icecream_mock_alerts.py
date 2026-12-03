"""Append the Icecream sample's alerts to the local mock Elasticsearch for one week.

``python scripts/load_icecream_mock_alerts.py --sample <mock_teams.json> [--grafana-url URL]
[--dry-run]``

For each sample team (icecream-backend ``local/sample/mock_teams.json``) every alert of its latest
week becomes v1/v2 rows in the week ``WEEK_START`` to ``WEEK_END``, under the team's operators,
with the alert's application, component, node and message, and an ``alert_rule_url`` to the same
Grafana rule ``load_icecream_sample.py`` links. The engine's weekly run of that week then reads
them like any other alerts.

Rows follow the sample alert roughly, not by Grafana's evaluation cadence: about ``events`` rows,
``cycles`` firing cycles that each fire for ``active / cycles`` and end with a clear row. A
``Stuck`` alert fires all week with no clear; a ``Flapping`` one packs its cycles at most
``FLAP_PERIOD`` apart, and any other keeps at most two clears in 24 hours, so R6 reads the
sample's pattern.

Append only: every row's ``_id`` (and ``id``) starts with ``ID_PREFIX``. A load first deletes the
rows with that prefix, and nothing else, so running it again is safe. Indices and mappings are
never created or changed; the rows hold only the fields ``generate_mock_alerts`` maps.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.generate_mock_alerts import (
    ES_CONFIG,
    ES_URL,
    LOCAL_ES,
    _request,
    bulk_load,
    expand_v1,
    expand_v2,
    v1_key_field,
)
from scripts.load_icecream_sample import _seconds

ID_PREFIX = "icecream-mock-"
WEEK_START = datetime(2026, 11, 23, tzinfo=UTC)
WEEK_END = WEEK_START + timedelta(days=7)
WEEK = WEEK_END - WEEK_START
#: Cycles start this long after the week starts; rows stay this far inside it.
MARGIN = timedelta(minutes=30)
#: The clear row comes this long after a cycle's last firing row.
CLEAR_AFTER = timedelta(minutes=5)
#: Flapping cycles are at most this far apart, so three or more clears fall within 24 hours.
FLAP_PERIOD = timedelta(hours=6)
#: Other alerts keep at most this many cycles: spread over the week they are more than 12 hours
#: apart, so no 24 hours holds three clears and R6 does not call them flapping.
CALM_CYCLES = 12
#: The sample's severity words that are not names of the standard.
SEVERITY_ALIASES = {"warn": "warning"}


def _severity(rule: dict[str, Any], schema: str) -> str:
    name = rule["obs"].get("severity") or ("error" if schema == "v1" else "warning")
    return SEVERITY_ALIASES.get(name, name)


def _cycles(alert: dict[str, Any]) -> list[tuple[list[datetime], datetime | None]]:
    """Each cycle's firing row times and its clear row's time (None: still firing)."""
    events = max(1, int(alert["events"]))
    if alert["pattern"] == "Stuck" or events < 2:
        # One open episode across the week; a single row spans nothing and is never stuck.
        count = events
        step = (WEEK - 2 * MARGIN) / max(1, count - 1)
        return [([WEEK_START + MARGIN + i * step for i in range(count)], None)]
    flapping = alert["pattern"] == "Flapping"
    cycles = max(1, min(int(alert["cycles"]), events // 2))
    if not flapping:
        cycles = min(cycles, CALM_CYCLES)
    period = (WEEK - 2 * MARGIN) / cycles
    if flapping:
        period = min(period, FLAP_PERIOD)
    # Firing rows split as evenly as they can be, one row of each cycle being its clear.
    firing = [(events - cycles) // cycles + (k < (events - cycles) % cycles) for k in range(cycles)]
    active = min(timedelta(seconds=_seconds(alert["active"])) / cycles, period / 2)
    result: list[tuple[list[datetime], datetime | None]] = []
    for k, rows in enumerate(firing):
        start = WEEK_START + MARGIN + k * period
        step = active / (rows - 1) if rows > 1 else timedelta()
        times = [start + i * step for i in range(rows)]
        result.append((times, times[-1] + CLEAR_AFTER))
    return result


def team_rows(team: dict[str, Any], grafana: str) -> list[dict[str, Any]]:
    """The team's ``{"index", "doc"}`` rows for ``bulk_load``, ids deterministic."""
    rows: list[dict[str, Any]] = []
    keys: set[tuple[str, str, str]] = set()
    for number, alert in enumerate(team["alerts"]):
        schema = alert["schema"]
        rule = team["rules"][alert["rule"]]
        operators = team["v1ops"] if schema == "v1" else team["v2ops"]
        if not operators:
            raise ValueError(f"{team['id']} alert {alert['id']}: the team has no {schema} operator")
        operator = operators[number % len(operators)]
        node = alert.get("node")
        key = v1_key_field(alert["app"], alert["comp"], node) if schema == "v1" else None
        definition: dict[str, Any] = {
            "application": alert["app"],
            "obj": alert["comp"],
            "message": alert["msg"],
            "severity": _severity(rule, schema),
            "node_name": node,
            "alert_rule_url": f"{grafana}/alerting/grafana/{rule['uid']}/view",
            "operatorPick": operator,
        }
        # shortcut: the sample has alerts that share app, component and node (v1's key); the id
        # keeps them apart so each stays its own alert, as in the sample. Upgrade if it should merge.
        identity = (schema, alert["app"], key or f"{alert['rule']}:{node}")
        if identity in keys:
            definition["key_field"] = f"{key}:{alert['id']}" if key else f"{alert['id']}"
        keys.add(identity)
        expanded: list[dict[str, Any]] = []
        for times, clear in _cycles(alert):
            if schema == "v1":
                expanded += expand_v1(team, {**definition, "rowsAt": times})
                if clear:
                    expanded += expand_v1(
                        team, {**definition, "severity": "clear", "rowsAt": [clear]}
                    )
            else:
                at = times + ([clear] if clear else [])
                expanded += expand_v2(
                    {"v2Operator": operator}, {**definition, "rowsAt": at, "resolves": bool(clear)}
                )
        for row_number, row in enumerate(expanded):
            row["doc"]["id"] = f"{ID_PREFIX}{team['id']}-{alert['id']}-{row_number}"
        rows += expanded
    return rows


def _iso_z(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def delete_previous() -> int:
    """Delete this script's earlier rows, and only those; return how many."""
    body = json.dumps({"query": {"prefix": {"id": ID_PREFIX}}}).encode("utf-8")
    indices = f"{ES_CONFIG.v1_index},{ES_CONFIG.v2_index}"
    response = _request(
        "POST",
        f"/{indices}/_delete_by_query?refresh=true&conflicts=proceed",
        body,
        "application/json",
    )
    return int((response or {}).get("deleted", 0))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sample", type=Path, required=True, help="mock_teams.json")
    parser.add_argument(
        "--grafana-url", help="the Grafana the rule links point at (default: the sample's)"
    )
    parser.add_argument("--dry-run", action="store_true", help="print the counts, write nothing")
    args = parser.parse_args(argv)
    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    grafana = (args.grafana_url or sample["grafana"]).rstrip("/")

    rows: list[dict[str, Any]] = []
    for team in sample["teams"]:
        team_docs = team_rows(team, grafana)
        rows += team_docs
        per_operator = Counter(
            f"{'v1' if r['index'] == ES_CONFIG.v1_index else 'v2'} {r['doc']['operator']}"
            for r in team_docs
        )
        print(
            f"{team['id']}: {len(team['alerts'])} alerts, {len(team_docs)} rows "
            f"{dict(sorted(per_operator.items()))}"
        )
    print(f"total: {len(rows)} rows for {_iso_z(WEEK_START)} to {_iso_z(WEEK_END)}")
    if args.dry_run:
        return 0
    if not LOCAL_ES.match(ES_URL):
        print("refusing: ES_URL is not a local mock endpoint", file=sys.stderr)
        return 2
    print(f"deleted {delete_previous()} earlier {ID_PREFIX}* rows")
    bulk_load(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
