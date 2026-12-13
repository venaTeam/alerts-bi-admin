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


def team(
    team_id: str, level: str | None, department: str | None, group: str | None
) -> dict[str, Any]:
    return {"team_id": team_id, "team_level": level, "department": department, "team_group": group}


APPS = [
    {"application": "kafka", "v1": 10, "v2": 90, "flagged": 36, "teams": 2, "team_id": "kafka"},
    {"application": "ceph", "v1": 200, "v2": 0, "flagged": 100, "teams": 1, "team_id": "storage"},
]

#: team -> (alerts from a Grafana rule, all alerts) in the week on screen
SOURCES = {"kafka": (80, 100), "storage": (0, 210), "network": (300, 300)}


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
        [
            team("kafka", "L3", "Data Platforms", "Streaming"),
            team("storage", None, "Infrastructure", None),
            team("network", None, "Infrastructure", "Network"),
            team("mail", "L2", None, None),
        ],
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
    # under each standard: V1 alerts to fix and hidden from panels, V2 alerts still to fix
    assert (cell["v1_fix"], cell["hidden"], cell["v2_fix"]) == (6, 2, 30)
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
    page = compass.overview_page(c, compass.choose(c, "", "", False, "", "teams"), [], SOURCES, NOW)
    assert "3 of 4 teams have a published week" in page
    assert "Old standard (V1)" in page and ">510</div>" in page
    # the graphs come first, then the numbers under their standard, then the departments
    order = [
        "V1 alerts per week",
        "Need fixing",
        "New standard (V2)",
        "Meet the standard",
        "By department",
    ]
    assert [page.index(text) for text in order] == sorted(page.index(text) for text in order)
    assert "4 migrated rules of the old tool belong to no team folder" in page
    table = page[page.index("Progress by team") :]
    assert table.index("Kafka</a>") < table.index("Object Storage</a>")  # by V2 share
    assert "1 migration requests" in page and "oldest for 9 days" in page
    assert "style=" not in page  # the console's CSP forbids inline styles


def test_reason_week_and_hidden_names() -> None:
    c = model()
    view = compass.choose(c, "2026-11-09", "R1", True, "name")
    assert view.week == 1
    page = compass.overview_page(c, view, APPS, SOURCES, NOW)
    assert "Alerts that need fixing: Generic message" in page
    assert "Kafka" not in page and "Team 4" in page and "/compass/teams/" not in page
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
    page = compass.team_page(c, compass.choose(c, "", "", False, ""), "kafka", apps, SOURCES, NOW)
    assert "LVL3" in page and "Consumer lag" in page and "asked by Mail" in page
    worse = page[page.index("Struggles with") : page.index("Every check")]
    assert "30% of alerts, median 0%" in RULE(worse, "R9")  # 30% of alerts against a median of 0%
    better = page[page.index("Does well") : page.index("Struggles with")]
    assert "No check is clearly different" in better  # R1 is 4% here and at the median team
    assert "90%" in page and "style=" not in page
    empty = compass.team_page(c, compass.choose(c, "", "", False, ""), "mail", [], SOURCES, NOW)
    assert "No week is published for this team" in empty


def RULE(text: str, rule_id: str) -> str:
    start = text.index(rule_id)
    return text[start : start + 200]


def test_no_published_week_yet() -> None:
    c = compass.build({"kafka": "Kafka"}, [], [], [], [], [])
    assert "No week is published yet" in compass.overview_page(
        c, compass.choose(c, "", "", False, ""), [], {}, NOW
    )


def test_departments_open_their_groups_and_teams() -> None:
    c = model()
    page = compass.overview_page(c, compass.choose(c, "", "", False, ""), APPS, SOURCES, NOW)
    cards = page[page.index("By department") : page.index("Alerts that need fixing")]
    assert "department=Data+Platforms" in cards and "department=Infrastructure" in cards
    assert "No department set" in cards and 'department="' in cards  # Mail has none
    assert ">1 team<" in cards and "1 group, 2 teams" in cards
    assert "2 of 2 stalled or not started" in cards  # storage is stalled, network has not started

    view = compass.choose(c, "", "", False, "", "teams", "Infrastructure")
    assert compass.scope(c, view) == ["storage", "network"]
    page = compass.overview_page(c, view, [], SOURCES, NOW)
    assert "<h1>Infrastructure</h1>" in page and "Department, 2 teams." in page
    assert ">500</div>" in page and "Kafka" not in page  # its own teams only
    assert "By group" in page and "group=Network" in page and "No group set" in page
    assert "belong to no team folder" not in page  # the team-less rows are the company's

    group = compass.choose(c, "", "", False, "", "teams", "Infrastructure", "Network")
    assert compass.scope(c, group) == ["network"]
    page = compass.overview_page(c, group, [], SOURCES, NOW)
    assert "<h1>Network</h1>" in page and "By group" not in page and "Object Storage" not in page
    assert compass.choose(c, "", "", False, "", "", None, "Network").group is None  # no group alone


def test_rows_are_applications_unless_teams_are_asked_for() -> None:
    c = model()
    page = compass.overview_page(c, compass.choose(c, "", "", False, ""), APPS, SOURCES, NOW)
    table = page[page.index("Progress by application") :]
    assert "Progress by team" not in page and "rows=teams" in page
    assert table.index(">ceph<") < table.index(">kafka<")  # most alerts first
    assert "2 teams" in table and "Object Storage</a>" in table  # one team: a link to it
    assert "V1 only" in table and "V1 and V2" in table and ">90%<" in table and ">50%<" in table
    by_share = compass.overview_page(
        c, compass.choose(c, "", "", False, "share"), APPS, SOURCES, NOW
    )
    table = by_share[by_share.index("Progress by application") :]
    assert table.index(">kafka<") < table.index(">ceph<")
    hidden = compass.overview_page(c, compass.choose(c, "", "", True, ""), APPS, SOURCES, NOW)
    assert "Object Storage" not in hidden and "/compass/teams/" not in hidden


def test_where_alerts_come_from() -> None:
    c = model()
    page = compass.overview_page(c, compass.choose(c, "", "", False, ""), APPS, SOURCES, NOW)
    pie = page[page.index("Where alerts come from") : page.index("Where teams are")]
    assert "Grafana rules <strong>62%</strong>" in pie and "380 alerts" in pie  # 380 of 610
    assert "Sent directly to the pipeline <strong>38%</strong>" in pie and "230 alerts" in pie
    view = compass.choose(c, "", "", False, "", "", "Infrastructure")
    assert "Grafana rules <strong>59%</strong>" in compass.overview_page(
        c, view, APPS, SOURCES, NOW
    )
    team = compass.team_page(c, compass.choose(c, "", "", False, ""), "kafka", [], SOURCES, NOW)
    assert "Grafana rules <strong>80%</strong>" in team
    assert "No alert is listed" in compass.overview_page(c, view, APPS, {}, NOW)


def test_tree_draws_every_team_under_its_department_and_group() -> None:
    c = model()
    page = compass.tree_page(c, compass.choose(c, "", "", False, ""))
    assert "3 of 4 teams have a department" in page

    def top(title: str) -> float:  # the y of the node's box
        box = page[page.index(f"<title>{title}:") :]
        return float(box[box.index(' y="') + 4 :].split('"')[0])

    # leaves in order, unset last; a parent sits beside the middle of its children
    assert [top(t) for t in ("Kafka", "Networking", "Object Storage", "Mail")] == [0, 54, 108, 162]
    assert top("Streaming") == top("Data Platforms") == top("Kafka")
    assert top("Infrastructure") == 81 and top("No department set") == 162 and top("Company") == 81
    drawn = page[page.index('class="abi-tree"') :]
    assert drawn.count("<path ") == 11  # one line to each of 3 departments, 4 groups and 4 teams
    assert "department=Infrastructure&amp;group=Network" in page and "/compass/teams/kafka" in page
    assert "2 teams · V2 share 2%" in page and "Stalled" in page and "Moving · LVL3" in page
    assert "style=" not in page


def test_a_month_or_a_quarter_is_a_week_on_average_and_migrations_stay_totals() -> None:
    weekly = model()
    by_month = compass.periods(weekly, "month")
    # weeks of 2 Nov to 30 Nov all start in November: one period, from the first start to the last end
    assert by_month.weeks == ((FIRST, FIRST + 5 * WEEK),)
    kafka = by_month.cells[("kafka", FIRST)]
    assert kafka["v1"] == round((100 + 80 + 60 + 40 + 10) / 5) and kafka["teams"] == 1
    assert by_month.phases[("kafka", FIRST)] == "phase_1"
    assert by_month.runs[("kafka", FIRST)] == "kafka-4"  # the newest week's run
    assert compass.total(by_month, 0)["v1"] == 58 + 200 + 300
    assert (
        compass._in_week(by_month, None, 0) == 3 + 2 + 5 + 4
    )  # the month's migrations, all of them
    assert compass.pace(by_month, ["kafka"], 0) == compass.pace(weekly, ["kafka"], 4)
    assert compass.periods(weekly, "quarter").weeks == by_month.weeks
    assert compass.periods(weekly, "week") is weekly

    view = compass.choose(
        by_month, (FIRST + 2 * WEEK).date().isoformat(), "", False, "", window="month"
    )
    assert (view.week, view.window) == (0, "month")
    page = compass.overview_page(by_month, view, [], SOURCES, NOW)
    assert "November 2026" in page and "a week on average in each month" in page
    assert "Rules migrated per month" in page and "window=month" in page
    assert '<option value="month" selected>Month</option>' in page


def test_a_week_inside_a_period_opens_that_period_and_a_bad_window_is_a_week() -> None:
    c = model()
    assert (
        compass.choose(c, (FIRST + WEEK + timedelta(days=3)).date().isoformat(), "", False, "").week
        == 1
    )
    assert compass.choose(c, "", "", False, "", window="year").window == "week"


def test_a_teams_applications_over_several_runs_are_a_weeks_average() -> None:
    rows = [
        {
            "application": "kafka",
            "schema": "v1",
            "alerts": 10,
            "rule_flagged_alerts": 2,
            "llm_flagged_alerts": 0,
        },
        {
            "application": "kafka",
            "schema": "v1",
            "alerts": 30,
            "rule_flagged_alerts": 4,
            "llm_flagged_alerts": 2,
        },
        {
            "application": "kafka",
            "schema": "v2",
            "alerts": 8,
            "rule_flagged_alerts": 0,
            "llm_flagged_alerts": 0,
        },
    ]
    averaged = {(r["application"], r["schema"]): r for r in compass.average_applications(rows, 2)}
    assert (
        averaged[("kafka", "v1")]["alerts"] == 20
        and averaged[("kafka", "v1")]["rule_flagged_alerts"] == 3
    )
    assert averaged[("kafka", "v2")]["alerts"] == 4


def test_an_average_rounds_half_up_as_sql_server_does() -> None:
    assert (compass._half_up(1.5), compass._half_up(2.5), compass._half_up(2.49)) == (2, 3, 2)
