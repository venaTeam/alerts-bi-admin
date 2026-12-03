"""The Icecream mock alerts read back through R6 as the sample's alerts."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from scripts.generate_mock_alerts import ES_CONFIG
from scripts.load_icecream_mock_alerts import ID_PREFIX, WEEK_END, WEEK_START, team_rows
from src.engine.domain.normalize import normalize_row
from src.engine.rules.firing import firing_facts


def _alert(
    id_: str, schema: str, events: int, cycles: int, active: str, pattern: str | None
) -> dict[str, Any]:
    return {
        "id": id_,
        "msg": f"Message {id_}",
        "app": "app",
        "comp": "comp",
        "schema": schema,
        "events": events,
        "cycles": cycles,
        "active": active,
        "pattern": pattern,
        "rule": "r",
        "node": "n-1",  # every alert shares app/comp/node: each must still be its own identity
    }


TEAM = {
    "id": "t",
    "v1ops": ["op-a", "op-b"],
    "v2ops": ["op-v2"],
    "rules": {"r": {"uid": "rule-uid", "schema": "v1", "obs": {"severity": "warn"}}},
    "alerts": [
        _alert("stuck", "v1", 342, 1, "6 d 20 h", "Stuck"),
        _alert("flap", "v1", 140, 28, "4 h", "Flapping"),
        _alert("calm", "v1", 270, 135, "21 h", None),
        _alert("v2flap", "v2", 12, 14, "3 h", "Flapping"),
        _alert("one", "v2", 1, 1, "3 h", None),
    ],
}


def test_rows_follow_the_sample_alerts() -> None:
    rows = team_rows(TEAM, "http://grafana.local")
    ids = [row["doc"]["id"] for row in rows]
    assert len(set(ids)) == len(ids) and all(i.startswith(f"{ID_PREFIX}t-") for i in ids)

    by_alert = defaultdict(list)
    for row in rows:
        schema = "v1" if row["index"] == ES_CONFIG.v1_index else "v2"
        record = normalize_row(schema, row["doc"])
        assert WEEK_START <= record.timestamp < WEEK_END
        assert record.alert_rule_url == "http://grafana.local/alerting/grafana/rule-uid/view"
        by_alert[row["doc"]["id"].split("-")[3]].append(record)

    assert {a: len({r.identity for r in recs}) for a, recs in by_alert.items()} == dict.fromkeys(
        by_alert, 1
    )
    assert len({recs[0].identity for recs in by_alert.values()}) == len(TEAM["alerts"])
    assert {a: len(recs) for a, recs in by_alert.items()} == {
        "stuck": 342,
        "flap": 140,
        "calm": 270,
        "v2flap": 12,
        "one": 1,
    }
    facts = {a: firing_facts(recs[0].schema, recs, "grafana") for a, recs in by_alert.items()}
    assert {a: f.pattern for a, f in facts.items()} == {
        "stuck": "stuck",
        "flap": "flapping",
        "calm": None,
        "v2flap": "flapping",
        "one": None,
    }
    assert facts["calm"].cycles == 12 and facts["flap"].cycles == 28
