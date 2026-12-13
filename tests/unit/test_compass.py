"""The migration compass without SQL (decision 013): its measures and its two pages."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from src import compass

WEEK = timedelta(days=7)
DAY = timedelta(days=1)
#: The data: five published weeks, 2 Nov to 6 Dec 2026, Monday to Sunday.
FIRST, LAST = date(2026, 11, 2), date(2026, 12, 6)
NOW = datetime(2026, 12, 9)


def week(
    team: str, index: int, v1: int, v2: int, *, phase: str = "phase_1", **extra: Any
) -> dict[str, Any]:
    """A published week's saved summary, as ``queries.compass_newest_weeks`` reads it."""
    start = datetime(2026, 11, 2) + index * WEEK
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


WEEKS = [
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

#: Each team's alerts on every day of week ``i``, and the checks they failed that day.
DAYS: dict[str, Callable[[int], dict[str, int]]] = {
    "kafka": lambda i: (
        {"v1": 100 - 20 * i, "v2": 20 * i + 20}
        if i < 4
        else {"v1": 10, "v2": 90, "v1_fix": 6, "v2_fix": 30, "gaps": 30}
    ),
    "storage": lambda i: {"v1": 200, "v2": 10},
    "network": lambda i: {"v1": 300, "v2": 0},
}
CHECKS: dict[str, Callable[[int], dict[tuple[str, str], int]]] = {
    "kafka": lambda i: (
        {} if i < 4 else {("v1", "R1"): 4, ("v1", "R2"): 3, ("v1", "R5"): 2, ("v2", "R9"): 30}
    ),
    "storage": lambda i: {("v1", "R1"): 100},
}


def team(
    team_id: str, level: str | None, department: str | None, group: str | None
) -> dict[str, Any]:
    return {"team_id": team_id, "team_level": level, "department": department, "team_group": group}


APPS = [
    {"application": "kafka", "v1": 10, "v2": 90, "flagged": 36, "teams": 2, "team_id": "kafka"},
    {"application": "ceph", "v1": 200, "v2": 0, "flagged": 100, "teams": 1, "team_id": "storage"},
]

#: team -> (alerts from a Grafana rule, all alerts), a week on average
SOURCES = {"kafka": (80, 100), "storage": (0, 210), "network": (300, 300)}


def base() -> compass.Compass:
    return compass.build(
        {"kafka": "Kafka", "storage": "Object Storage", "network": "Networking", "mail": "Mail"},
        [],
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


def choose(
    since: str = "", until: str = "", interval: str = "", reason: str = "", **more: Any
) -> compass.View:
    choice = {"hide": False, "sort": "", **more}
    return compass.choose(FIRST, LAST, since, until, interval, reason, **choice)


def bucket(day: date, interval: str) -> date:
    """A day's bar as the SQL groups it: the day, its Monday, or its month's first day."""
    if interval == "week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1) if interval == "month" else day


def model(view: compass.View) -> tuple[compass.Compass, compass.Compass]:
    """The view's two compasses from rows shaped as the compass queries return them."""
    days: list[dict[str, Any]] = []
    reason: list[dict[str, Any]] = []
    checks: Counter[tuple[str, int, str, str]] = Counter()
    day = max(view.before, FIRST)
    while day < view.end and day <= LAST:
        i, side = (day - FIRST).days // 7, int(day >= view.start)
        for name, spec in DAYS.items():
            got = spec(i)
            days.append(
                {"team_id": name, "side": side, "bucket": bucket(day, view.interval), "days": 1}
                | {k: got.get(k, 0) for k in ("v1", "v2", "v1_fix", "v2_fix", "gaps")}
            )
            for (schema, rule_id), n in (CHECKS[name](i) if name in CHECKS else {}).items():
                checks[(name, side, schema, rule_id)] += n
                if side and rule_id == view.reason:
                    reason.append(
                        {"team_id": name, "bucket": bucket(day, view.interval), "alerts": n}
                    )
        day += DAY
    newest = {}
    for row in WEEKS:  # oldest first, so each team keeps its newest week touching the range
        if row["window_start"].date() < view.end and row["window_end"].date() > view.start:
            newest[row["team_id"]] = row
    return compass.ranged(
        base(),
        view,
        days,
        [
            {"team_id": t, "side": side, "alert_schema": schema, "rule_id": r, "alerts": n}
            for (t, side, schema, r), n in checks.items()
        ],
        list(newest.values()),
        reason,
    )


def last_week(**more: Any) -> compass.View:
    return choose("2026-11-30", "2026-12-06", **more)


def test_a_week_is_counted_from_its_saved_summary() -> None:
    cell = compass.facts(WEEKS[4])
    assert (cell["v1"], cell["v2"], cell["fix"]) == (10, 90, 36)
    assert cell["meets"] == 60  # V2 alerts with nothing to fix
    assert (cell["junk"], cell["junk_R1"], cell["junk_R2"]) == (6, 4, 2)  # each junk alert once
    # under each standard: V1 alerts to fix and hidden from panels, V2 alerts still to fix
    assert (cell["v1_fix"], cell["hidden"], cell["v2_fix"]) == (6, 2, 30)
    assert (cell["R1"], cell["R5"], cell["R9"], cell["v1_rules"]) == (4, 2, 30, 7)


def test_a_range_is_a_days_average_with_the_weekly_numbers_of_its_newest_week() -> None:
    span, _ = model(last_week())
    now, before = compass.total(span, compass.NOW), compass.total(span, 0)
    assert (now["v1"], now["teams"], before["v1"]) == (510, 3, 40 + 200 + 300)
    kafka = span.cells[("kafka", datetime(2026, 11, 30))]
    # a day's average from the daily rows: the checks summed over 7 days, then divided by 7
    assert (kafka["v1"], kafka["v2"], kafka["fix"], kafka["gaps"]) == (10, 90, 36, 30)
    assert (kafka["R1"], kafka["hidden"], kafka["R9"]) == (4, 2, 30)
    # only the newest week counts these
    assert (kafka["junk"], kafka["meets"], kafka["v1_rules"], kafka["week_v2"]) == (6, 60, 7, 90)
    assert span.phases[("kafka", datetime(2026, 11, 30))] == "phase_1"
    assert span.runs[("kafka", datetime(2026, 11, 30))] == "kafka-4"


def test_company_totals_pace_and_status() -> None:
    span, _ = model(last_week())
    assert compass._in_week(span, None, compass.NOW) == 9  # the team-less rows count here
    assert compass._to_date(span, ["kafka"], compass.NOW) == 8
    assert compass.pace(span, ["kafka"], compass.NOW) == 5 / 4
    assert compass.status(span, "kafka", compass.NOW) == "moving"
    assert compass.status(span, "storage", compass.NOW) == "stalled"  # none migrated in 4 weeks
    assert compass.status(span, "network", compass.NOW) == "not_started"
    assert compass.status(span, "mail", compass.NOW) == "unpublished"
    early, _ = model(choose("2026-11-09", "2026-11-15"))
    assert compass.status(early, "storage", compass.NOW) == "moving"  # too little data to call it


def test_bars_are_days_weeks_or_months_and_average_their_days() -> None:
    _, by_day = model(last_week())
    assert len(by_day.weeks) == 7 and by_day.cells[("kafka", datetime(2026, 12, 6))]["v1"] == 10

    view = choose("2026-11-04", "2026-12-06", "week")  # from a Wednesday
    assert compass.bars(view)[:2] == (
        (datetime(2026, 11, 4), datetime(2026, 11, 9)),  # the first week is cut by the range
        (datetime(2026, 11, 9), datetime(2026, 11, 16)),
    )
    _, by_week = model(view)
    assert by_week.cells[("kafka", datetime(2026, 11, 4))]["v1"] == 100
    assert by_week.cells[("kafka", datetime(2026, 11, 9))]["v1"] == 80

    _, by_month = model(choose("2026-11-02", "2026-12-06", "month"))
    assert by_month.weeks == (
        (datetime(2026, 11, 2), datetime(2026, 12, 1)),
        (datetime(2026, 12, 1), datetime(2026, 12, 7)),
    )
    # 28 days at 100, 80, 60 and 40, and 30 Nov at 10: 1,970 over 29 days
    assert compass.total(by_month, 0, ["kafka"])["v1"] == 68
    assert compass._in_week(by_month, None, 0) == 3 + 2
    assert compass._in_week(by_month, None, 1) == 9


def test_a_range_stays_inside_the_data_and_picks_its_bars() -> None:
    view = choose()
    assert (view.start, view.end, view.days) == (date(2026, 11, 7), date(2026, 12, 7), 30)
    assert (view.interval, view.auto, view.before) == ("day", True, date(2026, 10, 8))
    assert choose("2020-01-01", "2030-01-01").start == FIRST  # held to the data
    assert choose("2026-12-20", "").start == LAST  # a start after the data is its last day
    assert choose("nonsense", "2026-11-10").start == FIRST  # 30 days back, held to the data
    wide = compass.choose(date(2024, 1, 1), LAST, "2024-01-01", "", "day", "", False, "")
    assert wide.days == compass.MAX_DAYS and wide.interval == "week"  # 731 days: too many bars
    year = compass.choose(date(2026, 1, 1), LAST, "2026-01-01", "", "", "", False, "")
    assert year.interval == "month" and year.auto
    assert choose(department=None, group="Network").group is None  # no group alone


def test_overview_page_shows_the_company_and_every_team() -> None:
    view = last_week(rows="teams")
    page = compass.overview_page(*model(view), view, [], SOURCES, NOW)
    assert "30 Nov to 6 Dec 2026: 3 of 4 teams have data in this range" in page
    assert "Old standard (V1) alerts a day" in page and ">510</div>" in page
    assert "30 fewer than the range before" in page
    # the graphs come first, then the numbers under their standard, then the departments
    order = [
        "Alerts a day, old (V1)",
        "Have a finding",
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


def test_the_picker_moves_zooms_and_keeps_the_range_in_links() -> None:
    view = last_week()
    page = compass.overview_page(*model(view), view, [], SOURCES, NOW)
    assert 'name="from" value="2026-11-30" min="2026-11-02" max="2026-12-06"' in page
    assert 'name="to" value="2026-12-06"' in page
    # a Grafana-style picker: arrows, the range button, quick ranges, zoom out and bar size
    assert 'title="Earlier"' in page and 'title="Later: no data"' in page  # nothing after
    assert '<span class="abi-time-name">Last 7 days</span>' in page  # the newest 7 days
    assert ">This month<" in page and ">All data<" in page and ">Apply range<" in page
    assert ">Auto (day)</a>" in page and 'aria-current="true">Auto (day)' in page
    assert "Zoom out</a>" in page
    assert "from=2026-11-23&amp;to=2026-11-29" in page  # earlier: the 7 days before
    assert "/compass/teams/storage?from=2026-11-30&amp;to=2026-12-06" in page
    assert "Data from 2 Nov 2026 to 6 Dec 2026" in page
    by_week = choose("2026-11-02", "2026-12-06", "week")
    page = compass.overview_page(*model(by_week), by_week, [], SOURCES, NOW)
    assert "from=2026-11-09&amp;to=2026-11-15" in page  # a week's bar zooms into it
    assert "interval=week" in page and "Week of 9 Nov 2026" in page


def test_reason_and_hidden_names() -> None:
    view = last_week(reason="R1", hide=True, sort="name")
    page = compass.overview_page(*model(view), view, APPS, SOURCES, NOW)
    assert "Alerts that failed: Generic message, a day" in page
    assert "Alerts 104" in page  # kafka 4 and storage 100 a day
    assert "Kafka" not in page and "Team 4" in page and "/compass/teams/" not in page


def test_team_page_compares_checks_with_the_median_team() -> None:
    view = last_week()
    apps = [{"application": "kafka", "v1": 10, "v2": 90, "flagged": 6}]
    page = compass.team_page(*model(view), view, "kafka", apps, SOURCES, NOW)
    assert "LVL3" in page and "Consumer lag" in page and "asked by Mail" in page
    worse = page[page.index("Struggles with") : page.index("Every check")]
    assert "30% of alerts, median 0%" in RULE(worse, "R9")  # 30% of alerts against a median of 0%
    better = page[page.index("Does well") : page.index("Struggles with")]
    assert "No check is clearly different" in better  # R1 is 4% here and at the median team
    assert "90%" in page and "style=" not in page and "Open the newest week" in page
    empty = compass.team_page(*model(view), view, "mail", [], SOURCES, NOW)
    assert "This team has no data from 30 Nov to 6 Dec 2026" in empty


def RULE(text: str, rule_id: str) -> str:
    start = text.index(rule_id)
    return text[start : start + 200]


def test_no_published_week_yet() -> None:
    assert "No week is published yet" in compass.empty_page()


def test_departments_open_their_groups_and_teams() -> None:
    view = last_week()
    span, chart = model(view)
    page = compass.overview_page(span, chart, view, APPS, SOURCES, NOW)
    cards = page[page.index("By department") : page.index("Alerts with a finding, a day")]
    assert "department=Data+Platforms" in cards and "department=Infrastructure" in cards
    assert "No department set" in cards and 'department="' in cards  # Mail has none
    assert ">1 team<" in cards and "1 group, 2 teams" in cards
    assert "2 of 2 stalled or not started" in cards  # storage is stalled, network has not started

    view = last_week(rows="teams", department="Infrastructure")
    assert compass.scope(span, view) == ["storage", "network"]
    page = compass.overview_page(span, chart, view, [], SOURCES, NOW)
    assert "<h1>Infrastructure</h1>" in page and "Department, 2 teams." in page
    assert ">500</div>" in page and "Kafka" not in page  # its own teams only
    assert "By group" in page and "group=Network" in page and "No group set" in page
    assert "belong to no team folder" not in page  # the team-less rows are the company's

    group = last_week(rows="teams", department="Infrastructure", group="Network")
    assert compass.scope(span, group) == ["network"]
    page = compass.overview_page(span, chart, group, [], SOURCES, NOW)
    assert "<h1>Network</h1>" in page and "By group" not in page and "Object Storage" not in page


def test_rows_are_applications_unless_teams_are_asked_for() -> None:
    view = last_week()
    span, chart = model(view)
    page = compass.overview_page(span, chart, view, APPS, SOURCES, NOW)
    table = page[page.index("Progress by application") :]
    assert "Progress by team" not in page and "rows=teams" in page
    assert table.index(">ceph<") < table.index(">kafka<")  # most alerts first
    assert "2 teams" in table and "Object Storage</a>" in table  # one team: a link to it
    assert "V1 only" in table and "V1 and V2" in table and ">90%<" in table and ">50%<" in table
    by_share = last_week(sort="share")
    page = compass.overview_page(span, chart, by_share, APPS, SOURCES, NOW)
    table = page[page.index("Progress by application") :]
    assert table.index(">kafka<") < table.index(">ceph<")
    hidden = compass.overview_page(span, chart, last_week(hide=True), APPS, SOURCES, NOW)
    assert "Object Storage" not in hidden and "/compass/teams/" not in hidden


def test_where_alerts_come_from() -> None:
    view = last_week()
    span, chart = model(view)
    page = compass.overview_page(span, chart, view, APPS, SOURCES, NOW)
    pie = page[page.index("Where alerts come from") : page.index("Where teams are")]
    assert "Grafana rules <strong>62%</strong>" in pie and "380 alerts a week" in pie
    assert "Sent directly to the pipeline <strong>38%</strong>" in pie and "230 alerts" in pie
    infra = last_week(department="Infrastructure")
    assert "Grafana rules <strong>59%</strong>" in compass.overview_page(
        span, chart, infra, APPS, SOURCES, NOW
    )
    team = compass.team_page(span, chart, view, "kafka", [], SOURCES, NOW)
    assert "Grafana rules <strong>80%</strong>" in team
    assert "No alert is listed" in compass.overview_page(span, chart, infra, APPS, {}, NOW)


def test_tree_draws_every_team_under_its_department_and_group() -> None:
    view = last_week()
    page = compass.tree_page(model(view)[0], view)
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


def test_an_average_rounds_half_up_as_sql_server_does() -> None:
    assert (compass._half_up(1.5), compass._half_up(2.5), compass._half_up(2.49)) == (2, 3, 2)


def test_an_application_under_one_alert_a_day_still_shows_it_fires() -> None:
    view = last_week()
    rare = {"application": "rare", "v1": 0.2, "v2": 0.0, "flagged": 0.1, "teams": 1}
    page = compass.overview_page(*model(view), view, [{**rare, "team_id": "kafka"}], SOURCES, NOW)
    row = page[page.index(">rare<") :]
    assert ">V1 only<" in row and ">under 1<" in row and ">50%<" in row  # half failed a check
