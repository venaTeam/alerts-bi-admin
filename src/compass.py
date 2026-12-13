"""The migration compass: every team's V1 to V2 progress on one page (decision 013).

It shows any range of days, as Grafana and Kibana do, from what published weekly runs already
saved: each team's daily rows (alerts, findings and checks per UTC day), its newest week's
summary for what is counted by week only (phase, junk, readiness, the V1 rules that fired),
the migration log grouped by day, each team's level, department and group, the links between
teams, and the open requests. It never reads alerts, Elasticsearch or Grafana.

An alert number is a day's average over the range: the distinct alerts that fired on each day,
averaged over the days the team has data (product owner, 2026-12-13). An alert that fires on
several days counts on each. A rule that stayed silent is not counted.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from alerts_bi_shared.catalogs import CORE_RULE_IDS, V2_READINESS_RULE_IDS
from alerts_bi_shared.phase import PHASE_LABELS
from alerts_bi_shared.team_urls import encode_team_id
from alerts_bi_shared.ui.charts import Segment, level_bar, nice_step, stacked_bar
from alerts_bi_shared.ui.explain import RULE_TEXT
from alerts_bi_shared.ui.html import h

from .pages import chip, icon, layout, summary_link

__all__ = [
    "INTERVALS",
    "NOW",
    "SORTS",
    "Compass",
    "View",
    "build",
    "choose",
    "empty_page",
    "overview_page",
    "ranged",
    "scope",
    "team_page",
    "tree_page",
]

RULES = (*CORE_RULE_IDS, *V2_READINESS_RULE_IDS)
#: "Junk" alerts: generic message, heartbeat, placeholder identity (product owner, 2026-12-08).
JUNK = ("R1", "R2", "R3")
HIDDEN = "R5"
PACE_WEEKS = 4
#: A chart's bar: a day, a week (from Monday) or a month. "Auto" picks by the range's length.
INTERVALS = ("day", "week", "month")
AUTO = ((45, "day"), (200, "week"))
#: The longest range read, and the most bars a chart draws: past them a longer bar is used.
#: The read grows with teams x days (tests/integration/test_compass.py times a year).
MAX_DAYS, MAX_BARS = 731, 120
DEFAULT_DAYS = 30
#: Quick ranges, each ending on the newest day with data.
QUICK = (("7 days", 7), ("30 days", 30), ("90 days", 90), ("6 months", 182), ("year", 365))
#: In a range compass, index 1 is the range on screen and index 0 the same length before it.
NOW = 1
SORTS = ("share", "name", "phase", "migrated", "pace", "fix", "ready", "status", "alerts")
#: Applications listed before the rest are summed up in one line.
APPLICATIONS_SHOWN = 50
PHASES = ("no_data", "phase_0", "phase_1", "phase_2", "done")
STATUS = {
    "not_started": ("Not started", "warn"),
    "stalled": ("Stalled", "amber"),
    "moving": ("Moving", ""),
    "done": ("Done", "good"),
    "no_data": ("No data", "none"),
    "unpublished": ("No published week", "none"),
}
BETTER, WORSE = 0.8, 1.25


@dataclass(frozen=True, slots=True)
class Compass:
    weeks: tuple[tuple[datetime, datetime], ...]
    """Periods in view, oldest first: the range before and the range, or a chart's bars."""
    names: Mapping[str, str]
    cells: Mapping[tuple[str, datetime], Counter[str]]
    phases: Mapping[tuple[str, datetime], str]
    runs: Mapping[tuple[str, datetime], str]
    moved: Mapping[str | None, Sequence[tuple[date, int]]]
    """Rules migrated per team and day; the ``None`` team holds rows no team could be given."""
    levels: Mapping[str, str]
    org: Mapping[str, tuple[str, str]]
    """(department, group) as an admin typed them on the team; "" where not set."""
    links: Sequence[tuple[str, str]]
    """(LVL3 team, LVL2 team)."""
    requests: Sequence[Mapping[str, Any]]
    since: datetime | None = None
    """The first day any run covers; pace and stalled never look before it."""


@dataclass(frozen=True, slots=True)
class View:
    start: date
    end: date
    """The range is [start, end): ``end`` is the day after the last one shown."""
    interval: str = "day"
    auto: bool = True
    first: date = date.min
    last: date = date.max
    """The days any published run covers: the picker stays inside them."""
    reason: str = ""
    hide: bool = False
    sort: str = ""
    rows: str = ""
    """"teams" lists teams; anything else lists applications."""
    department: str | None = None
    """None is the whole company; "" is the teams with no department."""
    group: str | None = None

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    @property
    def before(self) -> date:
        return self.start - (self.end - self.start)


def facts(row: Mapping[str, Any]) -> Counter[str]:
    """One published team week, as counts of distinct alerts."""
    cell: Counter[str] = Counter(teams=1, v1_rules=int(row["v1_rules_fired"] or 0))
    for schema in ("v1", "v2"):
        cell[schema] = int(row[f"{schema}_alerts"] or 0)
        cell[f"{schema}_fix"] = int(row[f"{schema}_needs"] or 0)
        cell["fix"] += cell[f"{schema}_fix"]
        for rule_id, counts in json.loads(row[f"{schema}_rules"] or "{}").items():
            cell[rule_id] += int(counts[1])
            if schema == "v1" and rule_id == HIDDEN:
                cell["hidden"] = int(counts[1])
    # Junk and hidden are shown under the old standard, so they count V1 alerts only. An
    # alert's primary rule is its first in catalogue order, so the three junk rules, which
    # come first, count each junk alert once.
    primary = json.loads(row["v1_primary"] or "{}")
    for rule_id in JUNK:
        cell["junk"] += int(primary.get(rule_id, 0))
        cell[f"junk_{rule_id}"] += int(primary.get(rule_id, 0))
    cell["meets"] = cell["v2"] - cell["v2_fix"]
    cell["ready"] = int(row["v2_ready"] or 0)
    return cell


def build(
    names: Mapping[str, str],
    week_rows: Sequence[Mapping[str, Any]],
    migration_rows: Sequence[Mapping[str, Any]],
    team_rows: Sequence[Mapping[str, Any]],
    link_rows: Sequence[Mapping[str, Any]],
    request_rows: Sequence[Mapping[str, Any]],
) -> Compass:
    cells = {(str(r["team_id"]), r["window_start"]): facts(r) for r in week_rows}
    shown = dict(names)
    for team, _ in cells:
        shown.setdefault(team, team)
    moved: dict[str | None, list[tuple[date, int]]] = {}
    for row in migration_rows:
        owner = None if row["team_id"] is None else str(row["team_id"])
        moved.setdefault(owner, []).append((row["day"], int(row["migrated"])))
    return Compass(
        weeks=tuple(sorted({(r["window_start"], r["window_end"]) for r in week_rows})),
        names=shown,
        cells=cells,
        phases={(str(r["team_id"]), r["window_start"]): str(r["phase_derived"]) for r in week_rows},
        runs={(str(r["team_id"]), r["window_start"]): str(r["run_id"]) for r in week_rows},
        moved=moved,
        levels={str(r["team_id"]): str(r["team_level"]) for r in team_rows if r["team_level"]},
        org={
            str(r["team_id"]): (str(r["department"] or ""), str(r["team_group"] or ""))
            for r in team_rows
        },
        links=[(str(r["l3_team_id"]), str(r["l2_team_id"])) for r in link_rows],
        requests=list(request_rows),
    )


def _half_up(value: float) -> int:
    """A count's average rounded as SQL Server's ROUND does (1.5 is 2, 2.5 is 3)."""
    return int(value + 0.5)


def _at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day)


def _day(value: Any) -> date:
    return value.date() if isinstance(value, datetime) else value


def _parse(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _bars(days: int, interval: str) -> int:
    """At most how many bars ``days`` days make: a partial week or month at each end."""
    return {"day": days, "week": days // 7 + 2}.get(interval, days // 28 + 2)


def choose(
    first: date,
    last: date,
    since: str,
    until: str,
    interval: str,
    reason: str,
    hide: bool,
    sort: str,
    rows: str = "",
    department: str | None = None,
    group: str | None = None,
) -> View:
    """The range a request asks for, kept inside the days with data [first, last]. ``since``
    and ``until`` are its first and last day; without them, the newest 30 days. ``interval``
    is a bar's length, or "" to pick one by the range's length."""
    end = max(min(_parse(until) or last, last), first)
    start = _parse(since) or end - timedelta(days=DEFAULT_DAYS - 1)
    start = max(min(max(start, first), end), end - timedelta(days=MAX_DAYS - 1))
    days = (end - start).days + 1
    auto = interval not in INTERVALS
    chosen = next((name for most, name in AUTO if days <= most), "month") if auto else interval
    while _bars(days, chosen) > MAX_BARS:
        chosen = INTERVALS[INTERVALS.index(chosen) + 1]
    group = None if department is None else group
    return View(
        start,
        end + timedelta(days=1),
        chosen,
        auto,
        first,
        last,
        reason,
        hide,
        sort,
        rows,
        department,
        group,
    )


def bars(view: View) -> tuple[tuple[datetime, datetime], ...]:
    """The chart's bars over the range: each day, each week from Monday, or each month; the
    first and the last may be cut by the range."""
    out = []
    day = view.start
    while day < view.end:
        if view.interval == "day":
            after = day + timedelta(days=1)
        elif view.interval == "week":
            after = day + timedelta(days=7 - day.weekday())
        else:
            after = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
        out.append((_at(day), _at(min(after, view.end))))
        day = after
    return tuple(out)


def _average(summed: Counter[str]) -> Counter[str]:
    """A team's sums over some days as a day's average; ``days`` is how many it has data."""
    days = summed.pop("days", 0) or 1
    cell = Counter({key: value / days for key, value in summed.items()})
    cell["fix"] = cell["v1_fix"] + cell["v2_fix"]
    cell["teams"] = 1
    return cell


DAILY = ("v1", "v2", "v1_fix", "v2_fix", "gaps", "days")
#: What only a week's summary counts, taken from each team's newest week in the range.
WEEKLY = ("junk", *(f"junk_{rule_id}" for rule_id in JUNK), "ready", "meets", "v1_rules")


def ranged(
    base: Compass,
    view: View,
    day_rows: Sequence[Mapping[str, Any]],
    rule_rows: Sequence[Mapping[str, Any]],
    newest_rows: Sequence[Mapping[str, Any]],
    reason_rows: Sequence[Mapping[str, Any]] = (),
) -> tuple[Compass, Compass]:
    """(the range and the one before it, at ``NOW`` and 0; the range's chart bars) from the
    daily rows of ``queries.compass_days`` and ``compass_range_rules``, each team's newest
    week, and the bars of the view's reason check. Every alert number is the team's day
    average over the days it has data there."""
    spans = ((_at(view.before), _at(view.start)), (_at(view.start), _at(view.end)))
    sums: dict[tuple[str, datetime], Counter[str]] = {}
    per_bar: dict[tuple[str, datetime], Counter[str]] = {}

    def bar(team: str, bucket: Any) -> tuple[str, datetime]:
        # SQL starts a week or month bar before the range; here it starts with the range
        return team, _at(max(_day(bucket), view.start))

    for row in day_rows:
        team, side = str(row["team_id"]), int(row["side"])
        got = Counter({key: int(row[key] or 0) for key in DAILY})
        sums.setdefault((team, spans[side][0]), Counter()).update(got)
        if side == NOW:
            per_bar.setdefault(bar(team, row["bucket"]), Counter()).update(got)
    for row in rule_rows:
        summed = sums.get((str(row["team_id"]), spans[int(row["side"])][0]))
        if summed is not None:
            summed[str(row["rule_id"])] += int(row["alerts"])
            if row["alert_schema"] == "v1" and row["rule_id"] == HIDDEN:
                summed["hidden"] += int(row["alerts"])
    for row in reason_rows:
        if (key := bar(str(row["team_id"]), row["bucket"])) in per_bar:
            per_bar[key][view.reason] += int(row["alerts"])

    cells = {key: _average(summed) for key, summed in sums.items()}
    phases: dict[tuple[str, datetime], str] = {}
    runs: dict[tuple[str, datetime], str] = {}
    for row in newest_rows:
        key = (str(row["team_id"]), spans[NOW][0])
        if key in cells:
            week = facts(row)
            cells[key].update({name: week[name] for name in WEEKLY})
            cells[key]["week_v2"] = week["v2"]
            phases[key] = str(row["phase_derived"])
            runs[key] = str(row["run_id"])
    names = dict(base.names)
    for team, _ in cells:
        names.setdefault(team, team)
    since = _at(view.first)
    return (
        replace(base, weeks=spans, names=names, cells=cells, phases=phases, runs=runs, since=since),
        replace(
            base,
            weeks=bars(view),
            names=names,
            cells={key: _average(summed) for key, summed in per_bar.items()},
            phases={},
            runs={},
            since=since,
        ),
    )


def scope(compass: Compass, view: View) -> list[str]:
    """The teams of the view's department and group; every team for the whole company."""
    return [
        team
        for team in compass.names
        if view.department in (None, compass.org.get(team, ("", ""))[0])
        and view.group in (None, compass.org.get(team, ("", ""))[1])
    ]


# ------------------------------------------------------------------ measures


def total(compass: Compass, index: int, teams: Iterable[str] | None = None) -> Counter[str]:
    """The teams' cells of a period added up, each number rounded once at the end."""
    start = compass.weeks[index][0]
    out: Counter[str] = Counter()
    for team in compass.names if teams is None else teams:
        out.update(compass.cells.get((team, start), {}))
    return Counter({key: _half_up(value) for key, value in out.items()})


def migrated(compass: Compass, teams: Iterable[str | None] | None, since: date, until: date) -> int:
    keys = compass.moved.keys() if teams is None else teams
    return sum(n for key in keys for day, n in compass.moved.get(key, ()) if since <= day < until)


def _in_week(compass: Compass, teams: Iterable[str | None] | None, index: int) -> int:
    start, end = compass.weeks[index]
    return migrated(compass, teams, start.date(), end.date())


def _to_date(compass: Compass, teams: Iterable[str | None] | None, index: int) -> int:
    return migrated(compass, teams, date.min, compass.weeks[index][1].date())


def pace(compass: Compass, teams: Iterable[str | None] | None, index: int) -> float:
    """Rules migrated a week, averaged over the last ``PACE_WEEKS`` weeks before the end of
    the period at ``index`` (fewer when the data starts later)."""
    until = compass.weeks[index][1].date()
    since = max(until - timedelta(weeks=PACE_WEEKS), (compass.since or compass.weeks[0][0]).date())
    keys = None if teams is None else list(teams)
    return migrated(compass, keys, since, until) / max(1, round((until - since).days / 7))


def status(compass: Compass, team: str, index: int) -> str:
    start = compass.weeks[index][0]
    cell = compass.cells.get((team, start))
    if cell is None:
        return "unpublished"
    phase = compass.phases[(team, start)]
    if phase in ("done", "no_data"):
        return phase
    if phase == "phase_0":
        return "not_started"
    # Stalled: V1 alerts still fire and no rule was migrated in the last PACE_WEEKS weeks.
    seen = compass.weeks[index][1] - (compass.since or compass.weeks[0][0])
    if cell["v1"] and seen >= timedelta(weeks=PACE_WEEKS) and pace(compass, [team], index) == 0:
        return "stalled"
    return "moving"


def _share(cell: Mapping[str, int]) -> float | None:
    alerts = cell.get("v1", 0) + cell.get("v2", 0)
    return cell.get("v2", 0) / alerts if alerts else None


def _pct(part: float, whole: float) -> str:
    return f"{round(100 * part / whole)}%" if whole else "n/a"


# ------------------------------------------------------------------ rendering


def _label(compass: Compass, view: View, team: str) -> str:
    if view.hide:
        return f"Team {sorted(compass.names).index(team) + 1}"
    return compass.names[team]


def _bar_name(view: View, start: datetime) -> str:
    if view.interval == "day":
        return f"{start.day} {start:%b %Y}"
    if view.interval == "week":
        return f"Week of {start.day} {start:%b %Y}"
    return f"{start:%B %Y}"


def _range_name(start: date, end: date) -> str:
    """[start, end) as people say it: "3 Nov to 2 Dec 2026", or one day."""
    last = end - timedelta(days=1)
    if start == last:
        return f"{last.day} {last:%b %Y}"
    year = f" {start.year}" if start.year != last.year else ""
    return f"{start.day} {start:%b}{year} to {last.day} {last:%b %Y}"


def _href(view: View, path: str = "/compass", **changes: Any) -> str:
    start, end = changes.get("span", (view.start, view.end))
    query = {
        "from": start.isoformat(),
        "to": (end - timedelta(days=1)).isoformat(),
        "interval": changes.get("interval", "" if view.auto else view.interval),
        "reason": changes.get("reason", view.reason),
    }
    if path == "/compass":
        query["names"] = "hide" if view.hide else ""
        query["sort"] = changes.get("sort", view.sort)
        query["rows"] = changes.get("rows", view.rows)
    query = {k: v for k, v in query.items() if v}
    if path == "/compass":
        department, group = changes.get("scope", (view.department, view.group))
        # An empty value is kept: it is the teams with no department, or with no group.
        if department is not None:
            query["department"] = department
            if group is not None:
                query["group"] = group
    return path + "?" + urlencode(query)


def _a_day(number: float) -> str:
    """An average a day: rounded, or "under 1" for what fires but less than daily."""
    return f"{_half_up(number):,}" if number >= 0.5 or not number else "under 1"


def _count(number: int, word: str) -> str:
    return f"{number:,} {word}" + ("" if number == 1 else "s")


def _team_path(team: str) -> str:
    return "/compass/teams/" + encode_team_id(team)


def _change(now: Counter[str], before: Counter[str] | None, key: str) -> str:
    if before is None:
        return ""
    if now[key] == before[key]:
        return "Same as the range before"
    more = "more" if now[key] > before[key] else "fewer"
    return f"{abs(now[key] - before[key]):,} {more} than the range before"


#: A chart's drawing box: width, height, and the margins left, right, top and bottom. A small
#: chart, one of three in a row, draws in a narrower box so its text stays readable.
CHART = (720, 200, 52, 12, 16, 28)
SMALL = (380, 190, 40, 8, 16, 28)


def _bar_chart(
    chart: Compass,
    view: View,
    path: str,
    title: str,
    series: Sequence[tuple[str, str, Callable[[int], int | None]]],
    note: str = "",
    box: tuple[int, int, int, int, int, int] = CHART,
) -> str:
    """Bars over the range, stacked when there are several series, each (css class, name,
    value of the bar at an index). A week's or month's bar opens it; the numbers show on
    hover, so 120 bars stay readable."""
    width, height, left, right, top, bottom = box
    values = [[value(i) for _, _, value in series] for i in range(len(chart.weeks))]
    sums = [sum(v or 0 for v in row) for row in values]
    if not any(v is not None for row in values for v in row):
        body = '<p class="abi-muted">No data in this range.</p>'
    else:
        step = nice_step(max([*sums, 4]) / 4)
        peak = math.ceil(max([*sums, 4]) * 1.1 / step) * step
        slot = (width - left - right) / len(values)
        every = math.ceil(len(values) / (9 if box == CHART else 4))
        parts = []
        for tick in range(round(peak / step) + 1):
            y = top + (1 - tick * step / peak) * (height - top - bottom)
            parts.append(
                f'<line class="grid" x1="{left}" x2="{width - right}" y1="{y:.1f}" y2="{y:.1f}"/>'
                f'<text class="tick" x="{left - 6}" y="{y + 3.5:.1f}" text-anchor="end">{int(tick * step):,}</text>'
            )
        for i, (start, end) in enumerate(chart.weeks):
            x, base = left + i * slot, float(height - bottom)
            bars = []
            for (css, _, _), value in zip(series, values[i], strict=True):
                if value:
                    tall = value / peak * (height - top - bottom)
                    base -= tall
                    bars.append(
                        f'<rect class="bar {css}" x="{x + slot * 0.11:.1f}" y="{base:.1f}" '
                        f'width="{max(1.0, slot * 0.78):.1f}" height="{tall:.1f}"/>'
                    )
            said = ", ".join(
                f"{name} {value:,}"
                for (_, name, _), value in zip(series, values[i], strict=True)
                if value is not None
            )
            mark = (
                f"<title>{h(_bar_name(view, start))}: {h(said or 'no data')}</title>"
                f'<rect class="hit" x="{x:.1f}" y="{top}" width="{slot:.1f}" height="{height - top - bottom}"/>'
                + "".join(bars)
            )
            parts.append(
                mark
                if view.interval == "day"
                else f'<a href="{h(_href(view, path, span=(start.date(), end.date()), interval=""))}">{mark}</a>'
            )
            if i % every == 0:
                label = f"{start:%b %Y}" if view.interval == "month" else f"{start.day} {start:%b}"
                parts.append(
                    f'<text class="tick" x="{x + slot / 2:.1f}" y="{height - bottom + 16}" text-anchor="middle">{label}</text>'
                )
        parts.append(
            f'<line class="axis" x1="{left}" x2="{width - right}" y1="{height - bottom}" y2="{height - bottom}"/>'
        )
        body = (
            f'<svg class="chart abi-bars" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="{h(title)}">{"".join(parts)}</svg>'
        )
        if len(series) > 1:
            body += (
                '<p class="abi-small">'
                + " ".join(
                    f'<span class="abi-key {css}"></span>{h(name)}' for css, name, _ in series
                )
                + "</p>"
            )
    return (
        f'<section class="abi-panel tight"><h3>{h(title)}</h3>{body}'
        + (f'<p class="abi-tiny abi-muted">{h(note)}</p>' if note else "")
        + "</section>"
    )


def _charts(chart: Compass, view: View, path: str, teams: Sequence[str] | None) -> tuple[str, str]:
    """(V1 and V2 alerts a day, the other charts), each bar from the chart compass."""

    # each bar's total once, for all the charts
    cells = [total(chart, index, teams) for index in range(len(chart.weeks))]

    def of(key: str) -> Callable[[int], int | None]:
        return lambda index: cells[index][key] if cells[index]["teams"] else None

    reason = RULE_TEXT[view.reason].title if view.reason else ""
    bar = {
        "day": "Each bar is one UTC day.",
        "week": "Each bar is a week's average day. Select a bar to zoom into its week.",
        "month": "Each bar is a month's average day. Select a bar to zoom into its month.",
    }[view.interval]
    top = _bar_chart(
        chart,
        view,
        path,
        "Alerts a day, old (V1) and new (V2) standard",
        (("v1", "V1", of("v1")), ("v2", "V2", of("v2"))),
        bar,
    )
    rest = (
        '<div class="abi-compass-grid three">'
        + _bar_chart(
            chart,
            view,
            path,
            f"Alerts that failed: {reason}, a day" if reason else "Alerts with a finding, a day",
            (("fix", "Alerts", of(view.reason or "fix")),),
            "V1 and V2 alerts that failed this check that day."
            if reason
            else "V1 and V2 alerts that failed a check, or that the model flagged or was unsure of. "
            "Choose a reason above to see one check.",
            SMALL,
        )
        + _bar_chart(
            chart,
            view,
            path,
            "V2 alerts missing impact or runbook, a day",
            (("gaps", "Alerts", of("gaps")),),
            "What keeps a V2 alert from meeting the standard once its message is right.",
            SMALL,
        )
        + _bar_chart(
            chart,
            view,
            path,
            f"Rules migrated per {view.interval}",
            (("meets", "Rules", lambda index: _in_week(chart, teams, index)),),
            "Totals from the migration log.",
            SMALL,
        )
        + "</div>"
    )
    return top, rest


def _sources(grafana: int, alerts: int) -> str:
    """Where alerts come from: Grafana rules, or sent straight to the pipeline. The runs list
    alerts by week only, so this is a week's average over the weeks in the range."""
    if not alerts:
        body = '<p class="abi-muted">No alert is listed for the weeks in this range.</p>'
    else:
        share = grafana / alerts
        rows = (
            ("grafana", "Grafana rules", grafana),
            ("direct", "Sent directly to the pipeline", alerts - grafana),
        )
        # A circle of radius 8 with a stroke 16 wide fills the disc; its dash is the slice.
        body = (
            '<div class="abi-compass-pie"><svg class="abi-pie" viewBox="0 0 32 32" role="img" '
            f'aria-label="Grafana rules {round(share * 100)}%, sent directly {100 - round(share * 100)}%">'
            '<circle class="direct" cx="16" cy="16" r="16"/>'
            f'<circle class="grafana" cx="16" cy="16" r="8" stroke-dasharray="{share * 50.2655:.3f} 50.2655" '
            'transform="rotate(-90 16 16)"/></svg><ul class="abi-compass-list">'
            + "".join(
                f'<li><span class="abi-key {css}"></span>{h(name)} <strong>{_pct(count, alerts)}</strong> '
                f'<span class="abi-muted abi-small">{count:,} alerts a week</span></li>'
                for css, name, count in rows
            )
            + "</ul></div>"
        )
    return (
        f'<section class="abi-panel tight"><h3>Where alerts come from</h3>{body}'
        '<p class="abi-tiny abi-muted">From the weekly alert lists, a week on average. An alert is '
        "Grafana's when its source says so or it carries an alert rule link.</p></section>"
    )


def _source_total(
    sources: Mapping[str, tuple[int, int]], teams: Iterable[str] | None
) -> tuple[int, int]:
    """(alerts from Grafana, all alerts) over the teams; every team when ``teams`` is None."""
    chosen = sources.values() if teams is None else [sources.get(t, (0, 0)) for t in teams]
    return sum(g for g, _ in chosen), sum(a for _, a in chosen)


def _numbers(
    compass: Compass, view: View, teams: Sequence[str] | None, source: tuple[int, int]
) -> str:
    """The range's numbers, each detail under the standard it belongs to."""
    now = total(compass, NOW, teams)
    earlier = total(compass, 0, teams)
    before = earlier if earlier["teams"] else None
    alerts = now["v1"] + now["v2"]
    junk = ", ".join(
        f"{RULE_TEXT[r].title.lower()} {now[f'junk_{r}']:,}" for r in JUNK if now[f"junk_{r}"]
    )

    def group(css: str, title: str, key: str, line: str, *details: tuple[str, int, str]) -> str:
        change = _change(now, before, key)
        return (
            f'<section class="abi-panel tight abi-compass-group {css}">'
            f'<div class="abi-total-name">{h(title)}</div>'
            f'<div class="abi-compass-big">{now[key]:,}</div>'
            f'<p class="abi-small abi-muted">{h(line)}{". " + h(change) if change else ""}</p>'
            '<div class="abi-compass-stats">'
            + "".join(
                f'<div><div class="abi-total-name">{h(name)}</div><strong>{value:,}</strong>'
                f'<div class="abi-tiny abi-muted">{h(note)}</div></div>'
                for name, value, note in details
            )
            + "</div></section>"
        )

    return (
        '<p class="abi-small abi-muted">Alert numbers are a day\'s average over the range, each '
        "team over the days it has data; an alert that fires on several days counts on each. "
        "Numbers marked newest week come from each team's newest published week in the range. "
        "Rules migrated are totals.</p>"
        '<div class="abi-compass-grid three">'
        + group(
            "v1",
            "Old standard (V1) alerts a day",
            "v1",
            f"{_pct(now['v1'], alerts)} of {alerts:,} alerts a day",
            (
                "Have a finding",
                now["v1_fix"],
                f"{_pct(now['v1_fix'], now['v1'])} of V1 alerts a day",
            ),
            ("Hidden from panels", now["hidden"], "a day: no panel of the team shows them"),
            ("Junk alerts", now["junk"], f"newest week: {junk}" if junk else "none, newest week"),
            ("V1 rules that fired", now["v1_rules"], "newest week"),
        )
        + group(
            "v2",
            "New standard (V2) alerts a day",
            "v2",
            f"{_pct(now['v2'], alerts)} of alerts",
            (
                "Have a finding",
                now["v2_fix"],
                f"{_pct(now['v2_fix'], now['v2'])} of V2 alerts a day",
            ),
            (
                "Missing impact or runbook",
                now["gaps"],
                f"{_pct(now['gaps'], now['v2'])} of V2 alerts a day",
            ),
            (
                "Meet the standard",
                now["meets"],
                f"newest week, {_pct(now['meets'], now['week_v2'])} of its V2 alerts",
            ),
            (
                "Rules migrated",
                _to_date(compass, teams, NOW),
                f"{_in_week(compass, teams, NOW):,} in this range, "
                f"{pace(compass, teams, NOW):.1f} a week lately",
            ),
        )
        + _sources(*source)
        + "</div>"
    )


def _quick(view: View) -> list[tuple[str, date, date]]:
    """Quick ranges, Grafana's way: relative to the newest published day, held to the data."""
    end = view.last + timedelta(days=1)
    month = view.last.replace(day=1)
    before = (month - timedelta(days=1)).replace(day=1)
    quarter = month.replace(month=(month.month - 1) // 3 * 3 + 1)
    previous = (quarter - timedelta(days=1)).replace(day=1)
    previous = previous.replace(month=(previous.month - 1) // 3 * 3 + 1)
    ranges = [(f"Last {name}", end - timedelta(days=n), end) for name, n in QUICK]
    ranges += [
        ("This month", month, end),
        ("Last month", before, month),
        ("This quarter", quarter, end),
        ("Last quarter", previous, quarter),
        ("All data", view.first, end),
    ]
    held = [(name, max(start, view.first), stop) for name, start, stop in ranges]
    return [r for r in held if r[1] < r[2] and r[1] <= view.last]


def _hidden(view: View, path: str, drop: Iterable[str]) -> str:
    """The view's other choices as hidden fields, so a form changes only its own."""
    return "".join(
        f'<input type="hidden" name="{h(key)}" value="{h(value)}">'
        for key, value in parse_qsl(urlsplit(_href(view, path)).query, keep_blank_values=True)
        if key not in drop
    )


def _controls(view: View, path: str, names: bool) -> str:
    """The time picker as in Grafana or Kibana: arrows, the range button with its quick and
    absolute ranges, zoom out and the bar size; the other filters sit apart from it."""
    days = timedelta(days=view.days)
    last = view.end - timedelta(days=1)
    quick = _quick(view)
    name = next(
        (n for n, start, end in quick if (start, end) == (view.start, view.end)), "Custom range"
    )

    def move(label: str, glyph: str, span: tuple[date, date] | None) -> str:
        inside = '<span class="abi-sr">' + label + "</span>" + glyph
        if span is None:
            return f'<span class="abi-btn abi-time-arrow" aria-disabled="true" title="{label}: no data">{inside}</span>'
        return f'<a class="abi-btn abi-time-arrow" href="{h(_href(view, path, span=span))}" title="{label}">{inside}</a>'

    left, right = (
        '<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M10 3 5 8l5 5" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>',
        (
            '<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="m6 3 5 5-5 5" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>'
        ),
    )
    bounds = f'min="{view.first.isoformat()}" max="{view.last.isoformat()}"'
    items = "".join(
        f'<li><a href="{h(_href(view, path, span=(start, end)))}" aria-current="{str((start, end) == (view.start, view.end)).lower()}">'
        f'<span class="abi-pop-week">{h(n)}</span><span class="abi-pop-state">{h(_range_name(start, end))}</span></a></li>'
        for n, start, end in quick
    )
    picker = (
        '<details class="abi-picker abi-time-pick">'
        f'<summary aria-label="Time range: {h(name)}, {h(_range_name(view.start, view.end))}. Change it">'
        f'{icon("schedule")}<span class="abi-time-name">{h(name)}</span>'
        f'<span class="abi-time-span">{h(_range_name(view.start, view.end))}</span>{icon("down")}</summary>'
        '<div class="abi-pop abi-time-pop">'
        f'<form class="abi-time-custom" method="get" action="{h(path)}"><p class="abi-time-head">Absolute range</p>'
        f'<div class="abi-field"><label for="compass-from">From</label><input type="date" id="compass-from" name="from" value="{view.start.isoformat()}" {bounds} required></div>'
        f'<div class="abi-field"><label for="compass-to">To</label><input type="date" id="compass-to" name="to" value="{last.isoformat()}" {bounds} required></div>'
        + _hidden(view, path, ("from", "to"))
        + '<button type="submit" class="abi-btn primary">Apply range</button>'
        f'<p class="abi-small abi-muted">Days are UTC. Data from {view.first.day} {view.first:%b %Y} to '
        f"{view.last.day} {view.last:%b %Y}, the newest published run.</p></form>"
        f'<div class="abi-time-quick"><p class="abi-time-head">Quick ranges</p><ul>{items}</ul></div>'
        "</div></details>"
    )
    widen = view.start > view.first or last < view.last
    bars = "".join(
        f'<a href="{h(_href(view, path, interval=i))}" aria-current="{str(i == ("" if view.auto else view.interval)).lower()}">'
        f"{h(text)}</a>"
        for i, text in (
            ("", f"Auto ({view.interval})" if view.auto else "Auto"),
            *((i, i.capitalize()) for i in INTERVALS),
        )
    )
    bar = (
        '<div class="abi-time" role="group" aria-label="Time range">'
        + move(
            "Earlier", left, (view.start - days, view.start) if view.start > view.first else None
        )
        + picker
        + move("Later", right, (view.end, view.end + days) if last < view.last else None)
        + (
            f'<a class="abi-btn" href="{h(_href(view, path, span=(view.start - days // 2, view.end + days // 2)))}">Zoom out</a>'
            if widen
            else '<span class="abi-btn" aria-disabled="true">Zoom out</span>'
        )
        + f'<span class="abi-time-bars" role="group" aria-label="Bars"><span class="abi-time-label">Bars</span>{bars}</span>'
        "</div>"
    )
    reasons = '<option value="">All reasons</option>' + "".join(
        f'<option value="{r}"{" selected" if r == view.reason else ""}>{r} {h(RULE_TEXT[r].title)}</option>'
        for r in RULES
    )
    shown = (
        '<div class="abi-field"><label for="compass-names">Team names</label>'
        '<select id="compass-names" name="names"><option value="">Shown</option>'
        f'<option value="hide"{" selected" if view.hide else ""}>Hidden</option></select></div>'
        if names
        else ""
    )
    filters = (
        f'<form class="abi-filters abi-time-filters" method="get" action="{h(path)}">'
        f'<div class="abi-field"><label for="compass-reason">Reason to fix</label><select id="compass-reason" name="reason">{reasons}</select></div>'
        f"{shown}"
        + _hidden(view, path, ("reason", "names"))
        + '<button type="submit" class="abi-btn">Show</button></form>'
    )
    return bar + filters


def _spark(values: Sequence[float | None]) -> str:
    points = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(points) < 2:
        return ""
    step = 80 / max(1, len(values) - 1)
    path = " ".join(f"{2 + i * step:.1f},{19 - v * 16:.1f}" for i, v in points)
    return f'<svg class="abi-spark" viewBox="0 0 84 22" aria-hidden="true"><polyline points="{path}"/></svg>'


def _wrap(body: str) -> str:
    """The shared chart colours follow the system theme; the console is light only."""
    return f'<div class="abi-compass">{body}</div>'


def empty_page() -> str:
    """The compass before any week is published."""
    return layout(
        "Migration compass",
        '<div><h1>Migration compass</h1></div><section class="abi-panel abi-empty">'
        "<p>No week is published yet. The compass fills in when the first weekly review is published.</p></section>",
        nav="compass",
        wide=True,
    )


def _mini(chart: Compass, teams: Sequence[str]) -> str:
    """V1 and V2 alerts a day over the range's bars, on one scale."""
    cells = [total(chart, index, teams) for index in range(len(chart.weeks))]
    top = max((max(c["v1"], c["v2"]) for c in cells), default=0) or 1
    step = 252 / max(1, len(cells) - 1)

    def line(key: str) -> str:
        points = " ".join(
            f"{4 + i * step:.1f},{60 - c[key] / top * 56:.1f}"
            for i, c in enumerate(cells)
            if c["teams"]
        )
        return f'<polyline class="{key}" points="{points}"/>'

    return (
        '<svg class="abi-mini" viewBox="0 0 260 64" preserveAspectRatio="none" role="img" '
        f'aria-label="V1 and V2 alerts a day over the range">{line("v1")}{line("v2")}</svg>'
    )


def _phase_bar(compass: Compass, teams: Sequence[str], index: int, label: str) -> tuple[str, str]:
    """(the teams by phase as one bar, where most of them are)."""
    start = compass.weeks[index][0]
    phases = Counter(compass.phases[(t, start)] for t in teams if (t, start) in compass.phases)
    if not phases:
        return '<p class="abi-small abi-muted">No team has data in this range.</p>', ""
    most = max(PHASES, key=lambda p: phases[p])
    return (
        stacked_bar([Segment(f"ph-{p}", PHASE_LABELS[p], phases[p]) for p in PHASES], label=label),
        f"Most teams: {PHASE_LABELS[most]} ({phases[most]} of {sum(phases.values())})",
    )


def _children(compass: Compass, chart: Compass, view: View, teams: Sequence[str]) -> str:
    """One card for each department of the company, or each group of a department."""
    if view.group is not None:
        return ""
    level = 0 if view.department is None else 1
    word = ("department", "group")[level]
    parts: dict[str, list[str]] = {}
    for team in teams:
        parts.setdefault(compass.org.get(team, ("", ""))[level], []).append(team)
    if set(parts) <= {""}:
        return (
            f'<p class="abi-small abi-muted">No team {"of this department " if level else ""}has a {word} yet. '
            "An admin sets it on the team in Icecream.</p>"
        )
    cards = []
    for key in sorted(parts, key=lambda k: (k == "", k.lower())):
        members = parts[key]
        cell = total(compass, NOW, members)
        waiting = sum(status(compass, t, NOW) in ("stalled", "not_started") for t in members)
        groups = {compass.org.get(t, ("", ""))[1] for t in members} - {""}
        bar, most = _phase_bar(compass, members, NOW, f"Teams by phase, {key or word}")
        href = _href(view, sort="", scope=(key, None) if level == 0 else (view.department, key))
        cards.append(
            f'<section class="abi-panel tight"><h3><a href="{h(href)}">{h(key or f"No {word} set")}</a></h3>'
            f'<p class="abi-small abi-muted">{(_count(len(groups), "group") + ", ") if groups else ""}'
            f"{_count(len(members), 'team')}</p>"
            + _mini(chart, members)
            + f'<p class="abi-small">A day: <span class="abi-key v1"></span>V1 <strong>{cell["v1"]:,}</strong> '
            f'<span class="abi-key v2"></span>V2 <strong>{cell["v2"]:,}</strong> · V2 share '
            f"<strong>{_pct(cell['v2'], cell['v1'] + cell['v2'])}</strong></p>"
            + bar.split('<ul class="legend">')[
                0
            ]  # the bar alone; the page's own bar has the legend
            + (f'<p class="abi-small abi-muted">{h(most)}</p>' if most else "")
            + "<p>"
            + (
                chip(f"{waiting} of {len(members)} stalled or not started", "amber")
                if waiting
                else chip("None stalled", "good")
            )
            + "</p></section>"
        )
    return (
        f"<h2>By {word}</h2>"
        f'<p class="abi-small abi-muted">Old and new alerts a day over the range, and where most of its teams are. '
        f"Select a {word} to open it.</p>"
        f'<div class="abi-compass-grid three">{"".join(cards)}</div>'
    )


def _th(view: View, sort: str, key: str, label: str, css: str = "") -> str:
    current = (
        ' aria-sort="descending"'
        if sort == key and key != "name"
        else (' aria-sort="ascending"' if sort == key else "")
    )
    return f'<th scope="col"{css}{current}><a href="{h(_href(view, sort=key))}">{h(label)}</a></th>'


NUM = ' class="num"'


def _application_table(
    compass: Compass, view: View, applications: Sequence[Mapping[str, Any]]
) -> str:
    """One row per application, whichever teams' alerts carry it (decision 013: a technology
    is an application, so its LVL2 and LVL3 teams count together)."""
    sort = view.sort if view.sort in ("alerts", "share", "name", "fix") else "alerts"
    keys: dict[str, Callable[[Mapping[str, Any]], Any]] = {
        "alerts": lambda a: -(a["v1"] + a["v2"]),
        "share": lambda a: -(a["v2"] / ((a["v1"] + a["v2"]) or 1)),
        "name": lambda a: str(a["application"]).lower(),
        "fix": lambda a: -(a["flagged"] / ((a["v1"] + a["v2"]) or 1)),
    }
    ranked = sorted(applications, key=keys[sort])
    rows = []
    for a in ranked[:APPLICATIONS_SHOWN]:
        alerts = a["v1"] + a["v2"]
        team = str(a["team_id"])
        if a["teams"] != 1:
            owner = _count(a["teams"], "team")
        elif view.hide or team not in compass.names:
            owner = h(_label(compass, view, team) if team in compass.names else team)
        else:
            owner = f'<a href="{h(_href(view, _team_path(team)))}">{h(compass.names[team])}</a>'
        standard = "V1 and V2" if a["v1"] and a["v2"] else ("V2 only" if a["v2"] else "V1 only")
        rows.append(
            f'<tr><td class="keep">{h(a["application"])}</td><td class="keep">{owner}</td>'
            f'<td class="keep">{standard}</td><td class="num">{_a_day(alerts)}</td>'
            f'<td class="abi-compass-bar">{level_bar(a["v2"], alerts, css="c-v2")}</td>'
            f'<td class="num">{_pct(a["v2"], alerts)}</td>'
            f'<td class="num">{_pct(a["flagged"], alerts)}</td></tr>'
        )
    body = "".join(rows) or '<tr><td colspan="7">No application has alerts in this range.</td></tr>'

    def th(key: str, label: str, css: str = "") -> str:
        return _th(view, sort, key, label, css)

    return (
        '<div class="abi-table-wrap"><table class="abi-table"><caption>Progress by application</caption><thead><tr>'
        + th("name", "Application")
        + '<th scope="col">Team</th><th scope="col">Standard</th>'
        + th("alerts", "Alerts a day", NUM)
        + '<th scope="col"><span class="abi-sr">V2 share bar</span></th>'
        + th("share", "V2 share", NUM)
        + th("fix", "Failed a check", NUM)
        + f"</tr></thead><tbody>{body}</tbody></table></div>"
        + (
            f'<p class="abi-small abi-muted">And {len(ranked) - APPLICATIONS_SHOWN:,} more applications further down this order.</p>'
            if len(ranked) > APPLICATIONS_SHOWN
            else ""
        )
    )


def overview_page(
    compass: Compass,
    chart: Compass,
    view: View,
    applications: Sequence[Mapping[str, Any]],
    sources: Mapping[str, tuple[int, int]],
    now: datetime,
) -> str:
    """The company, one department or one group: the same page over the teams in it.
    ``compass`` holds the range and the one before it, ``chart`` the range's bars."""
    index = NOW
    start = compass.weeks[index][0]
    teams = scope(compass, view)
    whole = view.department is None
    #: ``None`` also counts the migrations that no team could be given.
    counted = None if whole else teams
    cells = {team: compass.cells.get((team, start)) for team in teams}
    published = [team for team in teams if cells[team] is not None]
    company = total(compass, index, counted)
    alerts = company["v1"] + company["v2"]

    def name(team: str) -> str:
        label = h(_label(compass, view, team))
        return label if view.hide else f'<a href="{h(_href(view, _team_path(team)))}">{label}</a>'

    states = {team: status(compass, team, index) for team in teams}
    phase_bar, most = _phase_bar(compass, teams, index, "Teams by phase")

    attention = sorted(
        (t for t in published if states[t] in ("stalled", "not_started")),
        key=lambda t: -compass.cells[(t, start)]["v1"],
    )
    waiting = [
        (now - r["requested_at"]).days
        for r in compass.requests
        if whole or r["from_team_id"] in cells or r["to_team_id"] in cells
    ]
    attention_rows = (
        "".join(
            f"<tr><td>{chip(*STATUS[states[t]])} {name(t)}</td>"
            f'<td class="num">{_half_up(compass.cells[(t, start)]["v1"]):,} V1 alerts a day</td></tr>'
            for t in attention
        )
        or '<tr><td colspan="2">No team is stalled or waiting to start in this range.</td></tr>'
    )
    requests = (
        f"{len(waiting)} migration requests between LVL2 and LVL3 teams are waiting; the oldest for {max(waiting)} days."
        if waiting
        else "No migration request between LVL2 and LVL3 teams is waiting."
    )

    worst = sorted(RULES, key=lambda r: -company[r])[:6]
    top = max((company[r] for r in worst), default=0)
    wrong_rows = (
        "".join(
            f'<tr><td><span class="abi-mono">{r}</span> {h(RULE_TEXT[r].title)}</td>'
            f'<td class="abi-compass-bar">{level_bar(company[r], top, css="c-fix")}</td>'
            f'<td class="num">{company[r]:,} a day · {_pct(company[r], alerts)}</td></tr>'
            for r in worst
            if company[r]
        )
        or '<tr><td colspan="3">No alert failed a check in this range.</td></tr>'
    )

    if view.rows == "teams":
        table = _team_table(compass, chart, view, teams, cells, states, name)
        switch = (
            f'Showing teams. <a href="{h(_href(view, rows="", sort=""))}">Show applications</a>'
        )
    else:
        table = _application_table(compass, view, applications)
        switch = (
            "Showing applications: an application's alerts count together, whichever team they reach. "
            f'<a href="{h(_href(view, rows="teams", sort=""))}">Show teams</a>'
        )

    if whole:
        title, back = "Migration compass", ""
        sub = "V1 to V2 Alert Standard, all teams."
    else:
        group = view.group is not None
        title = (view.group if group else view.department) or (
            "No group set" if group else "No department set"
        )
        back = f'<a class="abi-back" href="{h(_href(view, sort="", scope=(None, None)))}">{icon("back")}Company</a>'
        if group:
            back += (
                f'<a class="abi-back" href="{h(_href(view, sort="", scope=(view.department, None)))}">'
                f"{icon('back')}{h(view.department or 'No department set')}</a>"
            )
        sub = f"{'Group' if group else 'Department'}, {_count(len(teams), 'team')}."
    unassigned = _to_date(compass, [None], index) if whole else 0
    top_charts, rest_charts = _charts(chart, view, "/compass", counted)
    body = (
        back + f'<div class="abi-head"><div><h1>{h(title)}</h1>'
        f'<p class="abi-sub">{h(sub)} Counts are distinct alerts that fired, from the published '
        "weekly runs; a rule that stayed silent is not counted.</p></div></div>"
        + _controls(view, "/compass", names=True)
        + f'<p class="abi-small abi-muted">{h(_range_name(view.start, view.end))}: {len(published)} of {len(teams)} teams have data in this range.'
        + (
            f" {unassigned:,} migrated rules of the old tool belong to no team folder and count for the company only."
            if unassigned
            else ""
        )
        + (
            f' <a href="{h(_href(view, "/compass/tree"))}">Departments, groups and teams as a tree</a>'
            if whole
            else ""
        )
        + "</p>"
        + top_charts
        + _numbers(compass, view, counted, _source_total(sources, counted))
        + f'<section class="abi-panel tight"><h3>Where teams are in the migration</h3>{phase_bar}'
        + '<p class="abi-tiny abi-muted">Each team\'s phase in its newest published week in the range.</p>'
        + (f'<p class="abi-small abi-muted">{h(most)}</p>' if most else "")
        + "</section>"
        + _children(compass, chart, view, teams)
        + rest_charts
        + '<div class="abi-compass-grid">'
        f'<section class="abi-panel tight"><h3>Needs attention</h3><table class="abi-table"><tbody>{attention_rows}</tbody></table>'
        f'<p class="abi-small">{h(requests)}</p></section>'
        f'<section class="abi-panel tight"><h3>What {"the company" if whole else "it"} gets wrong most</h3>'
        f'<table class="abi-table"><tbody>{wrong_rows}</tbody></table></section></div>'
        f'<p class="abi-small abi-muted">{switch}</p>' + table
    )
    return layout(
        f"{title} · Compass" if not whole else title, _wrap(body), nav="compass", wide=True
    )


def _team_table(
    compass: Compass,
    chart: Compass,
    view: View,
    teams: Sequence[str],
    cells: Mapping[str, Counter[str] | None],
    states: Mapping[str, str],
    name: Callable[[str], str],
) -> str:
    index = NOW
    start = compass.weeks[index][0]
    sort = view.sort if view.sort in SORTS and view.sort != "alerts" else "share"
    found = {team: cells[team] or Counter() for team in teams}
    keys: dict[str, Callable[[str], Any]] = {
        "share": lambda t: -(-1.0 if (got := _share(found[t])) is None else got),
        "name": lambda t: _label(compass, view, t).lower(),
        "phase": lambda t: -PHASES.index(compass.phases.get((t, start), "no_data")),
        "migrated": lambda t: -_to_date(compass, [t], index),
        "pace": lambda t: -pace(compass, [t], index),
        "fix": lambda t: -(found[t]["fix"] / ((found[t]["v1"] + found[t]["v2"]) or 1)),
        "ready": lambda t: -(found[t]["ready"] / (found[t]["week_v2"] or 1)),
        "status": lambda t: list(STATUS).index(states[t]),
    }
    rows = []
    for team in sorted(teams, key=keys[sort]):
        cell = found[team]
        share = _share(cell)
        level = compass.levels.get(team)
        history = [_share(chart.cells.get((team, s), {})) for s, _ in chart.weeks]
        rows.append(
            f'<tr><td class="keep">{name(team)}</td><td>{chip("LVL" + level[1:]) if level else ""}</td>'
            f'<td class="keep">{h(PHASE_LABELS[compass.phases.get((team, start), "no_data")]) if cells[team] is not None else ""}</td>'
            + (
                f'<td class="abi-compass-bar">{level_bar(share, 1, css="c-v2")}</td><td class="num">{round(share * 100)}%</td>'
                if share is not None
                else '<td></td><td class="num">n/a</td>'
            )
            + f"<td>{_spark(history)}</td>"
            f'<td class="num">{_to_date(compass, [team], index):,}</td>'
            f'<td class="num">{pace(compass, [team], index):.1f}</td>'
            f'<td class="num">{_pct(cell["fix"], cell["v1"] + cell["v2"])}</td>'
            f'<td class="num">{_pct(cell["ready"], cell["week_v2"])}</td>'
            f"<td>{chip(*STATUS[states[team]])}</td></tr>"
        )

    def th(key: str, label: str, css: str = "") -> str:
        return _th(view, sort, key, label, css)

    return (
        '<div class="abi-table-wrap"><table class="abi-table"><caption>Progress by team</caption><thead><tr>'
        + th("name", "Team")
        + '<th scope="col">Level</th>'
        + th("phase", "Phase")
        + '<th scope="col"><span class="abi-sr">V2 share bar</span></th>'
        + th("share", "V2 share", NUM)
        + '<th scope="col">Over the range</th>'
        + th("migrated", "Rules migrated", NUM)
        + th("pace", "Pace a week", NUM)
        + th("fix", "Have a finding", NUM)
        + th("ready", "V2 ready, newest week", NUM)
        + th("status", "Status")
        + f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


NODE_W, NODE_H, COLUMN, ROW = 220, 42, 290, 54


def tree_page(compass: Compass, view: View) -> str:
    """The company as a tree of nodes: departments, their groups, and each group's teams, as
    admins mapped them in Icecream. Drawn left to right, a parent beside the middle of its
    children."""
    index = NOW
    tree: dict[str, dict[str, list[str]]] = {}
    for team in compass.names:
        department, group = compass.org.get(team, ("", ""))
        tree.setdefault(department, {}).setdefault(group, []).append(team)

    def unset_last(key: str) -> tuple[bool, str]:
        return key == "", key.lower()

    def summary(members: Sequence[str]) -> str:
        cell = total(compass, index, members)
        return (
            f"{_count(len(members), 'team')} · V2 share {_pct(cell['v2'], cell['v1'] + cell['v2'])}"
        )

    #: (depth, top, title, second line, link, css of the box, css of the status mark)
    nodes: list[tuple[int, float, str, str, str, str, str]] = []
    links: list[tuple[int, float, float]] = []  # (depth of the parent, parent's top, child's top)

    def parent(
        depth: int, tops: Sequence[float], title: str, note: str, href: str, css: str
    ) -> float:
        top = (tops[0] + tops[-1]) / 2
        nodes.append((depth, top, title, note, href, css, ""))
        links.extend((depth, top, child) for child in tops)
        return top

    row = 0
    department_tops = []
    for department in sorted(tree, key=unset_last):
        group_tops = []
        for group in sorted(tree[department], key=unset_last):
            team_tops = []
            for team in sorted(tree[department][group], key=lambda t: compass.names[t].lower()):
                state = status(compass, team, index)
                level = compass.levels.get(team)
                note = STATUS[state][0] + (f" · LVL{level[1:]}" if level else "")
                href = _href(view, _team_path(team))
                nodes.append((3, row * ROW, compass.names[team], note, href, "", f"st-{state}"))
                team_tops.append(float(row * ROW))
                row += 1
            group_tops.append(
                parent(
                    2,
                    team_tops,
                    group or "No group set",
                    summary(tree[department][group]),
                    _href(view, "/compass", scope=(department, group)),
                    "" if group else "unset",
                )
            )
        members = [team for group in tree[department].values() for team in group]
        department_tops.append(
            parent(
                1,
                group_tops,
                department or "No department set",
                summary(members),
                _href(view, "/compass", scope=(department, None)),
                "" if department else "unset",
            )
        )
    mapped = len(compass.names) - sum(len(g) for g in tree.get("", {}).values())
    parent(
        0,
        department_tops,
        "Company",
        summary(list(compass.names)),
        _href(view, "/compass", scope=(None, None)),
        "root",
    )

    def clip(text: str) -> str:
        return text if len(text) <= 28 else text[:27] + "…"

    lines = "".join(
        f'<path d="M{depth * COLUMN + NODE_W},{top + NODE_H / 2:.1f} '
        f"C{depth * COLUMN + NODE_W + 35},{top + NODE_H / 2:.1f} "
        f"{(depth + 1) * COLUMN - 35},{child + NODE_H / 2:.1f} "
        f'{(depth + 1) * COLUMN},{child + NODE_H / 2:.1f}"/>'
        for depth, top, child in links
    )
    boxes = "".join(
        f'<a href="{h(href)}"><title>{h(title)}: {h(note)}</title>'
        f'<rect class="node {css}" x="{depth * COLUMN}" y="{top:.1f}" width="{NODE_W}" height="{NODE_H}" rx="8"/>'
        + (
            f'<rect class="{mark}" x="{depth * COLUMN + 8}" y="{top + 9:.1f}" width="4" height="{NODE_H - 18}" rx="2"/>'
            if mark
            else ""
        )
        + f'<text class="name" x="{depth * COLUMN + (20 if mark else 12)}" y="{top + 18:.1f}">{h(clip(title))}</text>'
        f'<text class="note" x="{depth * COLUMN + (20 if mark else 12)}" y="{top + 33:.1f}">{h(note)}</text></a>'
        for depth, top, title, note, href, css, mark in sorted(nodes)
    )
    width, height = 3 * COLUMN + NODE_W + 2, (row - 1) * ROW + NODE_H + 2
    body = (
        f'<a class="abi-back" href="{h(_href(view, "/compass", scope=(None, None)))}">{icon("back")}Company</a>'
        '<div class="abi-head"><div><h1>Departments, groups and teams</h1>'
        f'<p class="abi-sub">{mapped} of {_count(len(compass.names), "team")} have a department. '
        "An admin sets a team's department and group on the team in Icecream. Select a node to open it.</p></div></div>"
        '<section class="abi-panel tight abi-compass-treewrap">'
        f'<svg class="abi-tree" viewBox="-1 -1 {width} {height}" width="{width}" height="{height}" role="img" '
        f'aria-label="The company, its departments, their groups and their teams">{lines}{boxes}</svg></section>'
    )
    return layout("Departments · Compass", _wrap(body), nav="compass", wide=True)


def _compare_bar(value: float, middle: float, top: float, css: str) -> str:
    """The team's share as a bar, with the median team as a vertical mark."""
    scale = 100 / top if top else 0
    return (
        '<svg class="hbar abi-compare" viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true">'
        '<rect class="track" x="0" y="0" width="100" height="8" rx="2"/>'
        f'<rect class="{css}" x="0" y="0" width="{value * scale:.2f}" height="8" rx="2"/>'
        f'<rect class="mark" x="{max(0.0, middle * scale - 0.5):.2f}" y="0" width="1" height="8"/></svg>'
    )


def team_page(
    compass: Compass,
    chart: Compass,
    view: View,
    team: str,
    applications: Sequence[Mapping[str, Any]],
    sources: Mapping[str, tuple[int, int]],
    now: datetime,
) -> str:
    """One team over the range; ``applications`` are its rows of
    ``queries.compass_range_applications``."""
    index = NOW
    start = compass.weeks[index][0]
    path = _team_path(team)
    cell = compass.cells.get((team, start))
    state = status(compass, team, index)
    level = compass.levels.get(team)
    linked = [l2 for l3, l2 in compass.links if l3 == team] + [
        l3 for l3, l2 in compass.links if l2 == team
    ]
    links = ('<span class="abi-muted abi-small">Linked teams</span> ' if linked else "") + " ".join(
        f'<a class="abi-chip none" href="{h(_href(view, _team_path(t)))}">{h(compass.names.get(t, t))}</a>'
        for t in linked
    )
    department, group = compass.org.get(team, ("", ""))
    head = (
        f'<a class="abi-back" href="{h(_href(view, scope=(None, None)))}">{icon("back")}Company</a>'
        + (
            f'<a class="abi-back" href="{h(_href(view, scope=(department, None)))}">{icon("back")}{h(department)}</a>'
            if department
            else ""
        )
        + (
            f'<a class="abi-back" href="{h(_href(view, scope=(department, group)))}">{icon("back")}{h(group)}</a>'
            if department and group
            else ""
        )
        + f'<div class="abi-head"><div><h1>{h(compass.names[team])}</h1><p class="abi-sub">'
        + (chip("LVL" + level[1:]) + " " if level else "")
        + (
            h(PHASE_LABELS[compass.phases[(team, start)]]) + " "
            if (team, start) in compass.phases
            else ""
        )
        + f"{chip(*STATUS[state])} {links}</p></div></div>"
        + _controls(view, path, names=False)
    )
    top_charts, rest_charts = _charts(chart, view, path, [team])
    if cell is None:
        body = (
            head
            + (
                f'<section class="abi-panel abi-empty"><p>This team has no data from {h(_range_name(view.start, view.end))}. '
                "This does not mean the team has finished.</p></section>"
            )
            + top_charts
            + rest_charts
        )
        return layout(f"{compass.names[team]} · Compass", _wrap(body), nav="compass", wide=True)

    alerts = cell["v1"] + cell["v2"]
    live = [c for (t, s), c in compass.cells.items() if s == start and c["v1"] + c["v2"]]
    compared = []
    for rule_id in RULES:
        mine = cell[rule_id] / alerts if alerts else 0.0
        middle = median(c[rule_id] / (c["v1"] + c["v2"]) for c in live) if live else 0.0
        verdict = (
            "Worse"
            if mine > middle * WORSE and mine > 0
            else "Better"
            if mine < middle * BETTER
            else "Typical"
        )
        compared.append((rule_id, mine, middle, verdict))
    top = max((max(mine, middle) for _, mine, middle, _ in compared), default=0.0)
    tones = {
        "Worse": ("warn", "c-fix"),
        "Better": ("good", "c-good"),
        "Typical": ("none", "c-plain"),
    }
    check_rows = "".join(
        f'<tr><td><span class="abi-mono">{r}</span> {h(RULE_TEXT[r].title)}</td>'
        f'<td class="abi-compass-bar wide">{_compare_bar(mine, middle, top, tones[verdict][1])}</td>'
        f'<td class="num">{round(mine * 100)}% · median {round(middle * 100)}%</td>'
        f"<td>{chip(verdict, tones[verdict][0])}</td></tr>"
        for r, mine, middle, verdict in compared
    )

    def short(verdict: str, reverse: bool) -> str:
        chosen = sorted(
            (c for c in compared if c[3] == verdict),
            key=lambda c: c[1] - c[2],
            reverse=reverse,
        )[:3]
        return (
            "".join(
                f'<li><span class="abi-mono">{r}</span> {h(RULE_TEXT[r].title)} '
                f'<span class="abi-muted abi-small">{round(mine * 100)}% of alerts, median {round(middle * 100)}%</span></li>'
                for r, mine, middle, _ in chosen
            )
            or '<li class="abi-muted">No check is clearly different from the median team.</li>'
        )

    apps: dict[str, Counter[str]] = {}
    for row in applications:
        app = apps.setdefault(str(row["application"]), Counter())
        app.update({key: float(row[key]) for key in ("v1", "v2", "flagged")})
    ranked = sorted(apps.items(), key=lambda item: -(item[1]["v1"] + item[1]["v2"]))
    app_rows = (
        "".join(
            f'<tr><td>{h(name)}</td><td class="num">{_a_day(a["v1"] + a["v2"])}</td>'
            f'<td class="abi-compass-bar">{level_bar(a["v2"], a["v1"] + a["v2"], css="c-v2")}</td>'
            f'<td class="num">{_pct(a["v2"], a["v1"] + a["v2"])}</td>'
            f'<td class="num">{_pct(a["flagged"], a["v1"] + a["v2"])}</td></tr>'
            for name, a in ranked[:15]
        )
        or '<tr><td colspan="5">No application has alerts in this range.</td></tr>'
    )
    more = (
        f'<p class="abi-small abi-muted">And {len(ranked) - 15} more applications with fewer alerts.</p>'
        if len(ranked) > 15
        else ""
    )

    mine_requests = [r for r in compass.requests if team in (r["from_team_id"], r["to_team_id"])]
    request_rows = (
        "".join(
            f"<tr><td>{h(r['rule_title'])}</td><td>"
            + (
                f"asked of {h(compass.names.get(str(r['to_team_id']), str(r['to_team_id'])))}"
                if r["from_team_id"] == team
                else f"asked by {h(compass.names.get(str(r['from_team_id']), str(r['from_team_id'])))}"
            )
            + f'</td><td class="num">waiting {(now - r["requested_at"]).days} days</td></tr>'
            for r in mine_requests
        )
        or '<tr><td colspan="3">No migration request is waiting for this team.</td></tr>'
    )

    body = (
        head
        + top_charts
        + _numbers(compass, view, [team], _source_total(sources, [team]))
        + rest_charts
        + '<div class="abi-compass-grid">'
        f'<section class="abi-panel tight"><h3>Does well</h3><ul class="abi-compass-list">{short("Better", False)}</ul></section>'
        f'<section class="abi-panel tight"><h3>Struggles with</h3><ul class="abi-compass-list">{short("Worse", True)}</ul></section></div>'
        '<section class="abi-panel tight"><h3>Every check against the median team</h3>'
        '<p class="abi-small abi-muted">Bar: share of this team\'s alerts that failed the check. Dark mark: the median team. Lower is better.</p>'
        f'<table class="abi-table"><tbody>{check_rows}</tbody></table></section>'
        '<div class="abi-compass-grid">'
        '<section class="abi-panel tight"><h3>By application</h3><table class="abi-table"><thead><tr><th scope="col">Application</th>'
        '<th scope="col" class="num">Alerts a day</th><th scope="col"><span class="abi-sr">V2 share bar</span></th>'
        '<th scope="col" class="num">V2 share</th><th scope="col" class="num">Failed a check</th></tr></thead>'
        f"<tbody>{app_rows}</tbody></table>{more}</section>"
        f'<section class="abi-panel tight"><h3>Migration requests</h3><table class="abi-table"><tbody>{request_rows}</tbody></table></section></div>'
        + (
            f'<p><a href="{h(summary_link(team, compass.runs[(team, start)]))}">Open the newest week\'s full summary</a></p>'
            if (team, start) in compass.runs
            else ""
        )
    )
    return layout(f"{compass.names[team]} · Compass", _wrap(body), nav="compass", wide=True)
