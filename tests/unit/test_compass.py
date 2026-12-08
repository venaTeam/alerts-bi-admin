"""The migration compass without SQL (decision 013): its measures and its two pages."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from src import compass

WEEK = timedelta(days=7)
FIRST = datetime(2026, 11, 2)
NOW = datetime(2026, 12, 9)


def week(
    team: str, index: int, v1: int, v2: int, *, phase: str = "phase_1", **extra: Any
) -> dict[str, Any]:
    start = FIRST + index * WEEK
    return {
        "team_id": team,
        "run_id": f"{team}-{index}",
        "window_start": start,
        "window_end": start + WEEK,
        "phase_derived": phase,
        "v1_alerts": v1,
        "v1_needs": extra.get("v1_needs", 0),
        "v1_ready": 0,
        "v1_rules": json.dumps(extra.get("v1_rules", {})),
        "v1_primary": json.dumps(extra.get("v1_primary", {})),
        "v2_alerts": v2,
        "v2_needs": extra.get("v2_needs", 0),
        "v2_ready": extra.get("v2_ready", v2),
        "v2_rules": json.dumps(extra.get("v2_rules", {})),
        "v2_primary": "{}",
        "v1_rules_fired": extra.get("fired", 0),
    }


def model() -> compass.Compass:
    weeks = [
        *(week("kafka", i, 100 - 20 * i, 20 * i + 20) for i in range(4)),
        week(
            "kafka",
            4,
            10,
            90,
            v1_needs=6,
            v2_needs=30,
            v1_rules={"R1": [40, 4], "R2": [9, 3], "R5": [5, 2]},
            v1_primary={"R1": 4, "R2": 2},
            v2_rules={"R9": [0, 30]},
            fired=7,
        ),
        *(week("storage", i, 200, 10, v1_rules={"R1": [0, 100]}) for i in range(5)),
        *(week("network", i, 300, 0, phase="phase_0") for i in range(5)),
    ]
    return compass.build(
        {"kafka": "Kafka", "storage": "Object Storage", "network": "Networking", "mail": "Mail"},
        weeks,
        [
            {"team_id": "kafka", "day": date(2026, 12, 1), "migrated": 5},
            {"team_id": "kafka", "day": date(2026, 11, 3), "migrated": 3},
            {"team_id": "storage", "day": date(2026, 11, 3), "migrated": 2},
            {"team_id": None, "day": date(2026, 12, 2), "migrated": 4},
        ],
        [{"team_id": "kafka", "team_level": "L3"}, {"team_id": "mail", "team_level": "L2"}],
        [{"l3_team_id": "kafka", "l2_team_id": "mail"}],
        [
            {
                "from_team_id": "mail",
                "to_team_id": "kafka",
                "rule_title": "Consumer lag",
                "requested_at": datetime(2026, 11, 30),
            }
        ],
    )


def test_a_week_is_counted_from_its_saved_summary() -> None:
    cell = model().cells[("kafka", FIRST + 4 * WEEK)]
    assert (cell["v1"], cell["v2"], cell["fix"]) == (10, 90, 36)
    assert cell["meets"] == 60  # V2 alerts with nothing to fix
    assert (cell["junk"], cell["junk_R1"], cell["junk_R2"]) == (6, 4, 2)  # each junk alert once
    assert (cell["R1"], cell["R5"], cell["R9"], cell["v1_rules"]) == (4, 2, 30, 7)


def test_company_totals_pace_and_status() -> None:
    c = model()
    assert compass.total(c, 4)["v1"] == 510 and compass.total(c, 4)["teams"] == 3
    assert compass._in_week(c, None, 4) == 9  # the old tool's team-less rows count here
    assert compass._to_date(c, ["kafka"], 4) == 8
    assert compass.pace(c, ["kafka"], 4) == 5 / 4
    assert compass.status(c, "kafka", 4) == "moving"
    assert compass.status(c, "storage", 4) == "stalled"  # V1 fires, nothing migrated in 4 weeks
    assert compass.status(c, "storage", 2) == "moving"  # too few weeks in view to call it
    assert compass.status(c, "network", 4) == "not_started"
    assert compass.status(c, "mail", 4) == "unpublished"


def test_overview_page_shows_the_company_and_every_team() -> None:
    c = model()
    page = compass.overview_page(c, compass.choose(c, "", "", False, ""), NOW)
    assert "3 of 4 teams have a published week" in page
    assert "Old standard (V1) alerts" in page and "<strong>510</strong>" in page
    assert "4 migrated rules of the old tool belong to no team folder" in page
    table = page[page.index("Progress by team") :]
    assert table.index("Kafka</a>") < table.index("Object Storage</a>")  # by V2 share
    assert "1 migration requests" in page and "oldest for 9 days" in page
    assert "style=" not in page  # the console's CSP forbids inline styles


def test_reason_week_and_hidden_names() -> None:
    c = model()
    view = compass.choose(c, "2026-11-09", "R1", True, "name")
    assert view.week == 1
    page = compass.overview_page(c, view, NOW)
    assert "Alerts that need fixing: Generic message" in page
    assert "Kafka" not in page and "Team 1" in page and "/compass/teams/" not in page
    assert compass.choose(c, "2020-01-06", "", False, "").week == 4  # unknown week: the newest


def test_team_page_compares_checks_with_the_median_team() -> None:
    c = model()
    apps = [
        {
            "application": "kafka",
            "schema": "v1",
            "alerts": 10,
            "rule_flagged_alerts": 6,
            "llm_flagged_alerts": 0,
        },
        {
            "application": "kafka",
            "schema": "v2",
            "alerts": 90,
            "rule_flagged_alerts": 0,
            "llm_flagged_alerts": 0,
        },
    ]
    page = compass.team_page(c, compass.choose(c, "", "", False, ""), "kafka", apps, NOW)
    assert "LVL3" in page and "Consumer lag" in page and "asked by Mail" in page
    worse = page[page.index("Struggles with") : page.index("Every check")]
    assert "30% of alerts, median 0%" in RULE(worse, "R9")  # 30% of alerts against a median of 0%
    better = page[page.index("Does well") : page.index("Struggles with")]
    assert "No check is clearly different" in better  # R1 is 4% here and at the median team
    assert "90%" in page and "style=" not in page
    empty = compass.team_page(c, compass.choose(c, "", "", False, ""), "mail", [], NOW)
    assert "No week is published for this team" in empty


def RULE(text: str, rule_id: str) -> str:
    start = text.index(rule_id)
    return text[start : start + 200]


def test_no_published_week_yet() -> None:
    c = compass.build({"kafka": "Kafka"}, [], [], [], [], [])
    assert "No week is published yet" in compass.overview_page(
        c, compass.choose(c, "", "", False, ""), NOW
    )
