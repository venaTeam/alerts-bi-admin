"""The migration compass: every team's V1 to V2 progress on one page (decision 013).

It reads only what published weekly runs already saved: one summary row per team and week,
the migration log grouped by day, team levels and links, and the open requests. It never
reads alerts, Elasticsearch or Grafana. Every count is of distinct alerts that fired in the
published week, so a rule that stayed silent is not counted.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from statistics import median
from typing import Any
from urllib.parse import urlencode

from alerts_bi_shared.catalogs import CORE_RULE_IDS, V2_READINESS_RULE_IDS
from alerts_bi_shared.phase import PHASE_LABELS
from alerts_bi_shared.team_urls import encode_team_id
from alerts_bi_shared.ui.charts import ChartPoint, Segment, level_bar, line_chart, stacked_bar
from alerts_bi_shared.ui.explain import RULE_TEXT, format_week
from alerts_bi_shared.ui.html import h

from .pages import chip, icon, layout, summary_link

__all__ = ["SORTS", "Compass", "View", "build", "choose", "overview_page", "team_page"]

RULES = (*CORE_RULE_IDS, *V2_READINESS_RULE_IDS)
#: "Junk" alerts: generic message, heartbeat, placeholder identity (product owner, 2026-12-08).
JUNK = ("R1", "R2", "R3")
HIDDEN = "R5"
PACE_WEEKS = 4
SORTS = ("share", "name", "phase", "migrated", "pace", "fix", "ready", "status")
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
    """Published weeks in view, oldest first."""
    names: Mapping[str, str]
    cells: Mapping[tuple[str, datetime], Counter[str]]
    phases: Mapping[tuple[str, datetime], str]
    runs: Mapping[tuple[str, datetime], str]
    moved: Mapping[str | None, Sequence[tuple[date, int]]]
    """Rules migrated per team and day; the ``None`` team holds rows no team could be given."""
    levels: Mapping[str, str]
    links: Sequence[tuple[str, str]]
    """(LVL3 team, LVL2 team)."""
    requests: Sequence[Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class View:
    week: int
    reason: str = ""
    hide: bool = False
    sort: str = "share"


def facts(row: Mapping[str, Any]) -> Counter[str]:
    """One published team week, as counts of distinct alerts."""
    cell: Counter[str] = Counter(teams=1, v1_rules=int(row["v1_rules_fired"] or 0))
    for schema in ("v1", "v2"):
        cell[schema] = int(row[f"{schema}_alerts"] or 0)
        cell["fix"] += int(row[f"{schema}_needs"] or 0)
        for rule_id, counts in json.loads(row[f"{schema}_rules"] or "{}").items():
            cell[rule_id] += int(counts[1])
        # An alert's primary rule is its first in catalogue order, so the three junk rules,
        # which come first, count each junk alert once.
        primary = json.loads(row[f"{schema}_primary"] or "{}")
        for rule_id in JUNK:
            cell["junk"] += int(primary.get(rule_id, 0))
            cell[f"junk_{rule_id}"] += int(primary.get(rule_id, 0))
    cell["meets"] = cell["v2"] - int(row["v2_needs"] or 0)
    cell["ready"] = int(row["v2_ready"] or 0)
    return cell


def build(
    names: Mapping[str, str],
    week_rows: Sequence[Mapping[str, Any]],
    migration_rows: Sequence[Mapping[str, Any]],
    level_rows: Sequence[Mapping[str, Any]],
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
        levels={str(r["team_id"]): str(r["team_level"]) for r in level_rows},
        links=[(str(r["l3_team_id"]), str(r["l2_team_id"])) for r in link_rows],
        requests=list(request_rows),
    )


def choose(compass: Compass, week: str, reason: str, hide: bool, sort: str) -> View:
    """The view a request asks for; an unknown week falls back to the newest."""
    starts = [start.date().isoformat() for start, _ in compass.weeks]
    index = starts.index(week) if week in starts else len(starts) - 1
    return View(index, reason, hide, sort or "share")


# ------------------------------------------------------------------ measures


def total(compass: Compass, index: int, teams: Iterable[str] | None = None) -> Counter[str]:
    start = compass.weeks[index][0]
    out: Counter[str] = Counter()
    for team in compass.names if teams is None else teams:
        out.update(compass.cells.get((team, start), {}))
    return out


def migrated(compass: Compass, teams: Iterable[str | None] | None, since: date, until: date) -> int:
    keys = compass.moved.keys() if teams is None else teams
    return sum(n for key in keys for day, n in compass.moved.get(key, ()) if since <= day < until)


def _in_week(compass: Compass, teams: Iterable[str | None] | None, index: int) -> int:
    start, end = compass.weeks[index]
    return migrated(compass, teams, start.date(), end.date())


def _to_date(compass: Compass, teams: Iterable[str | None] | None, index: int) -> int:
    return migrated(compass, teams, date.min, compass.weeks[index][1].date())


def pace(compass: Compass, teams: Iterable[str | None] | None, index: int) -> float:
    """Rules migrated a week, averaged over the last ``PACE_WEEKS`` weeks in view."""
    first = max(0, index - PACE_WEEKS + 1)
    keys = None if teams is None else list(teams)
    moved = migrated(compass, keys, compass.weeks[first][0].date(), compass.weeks[index][1].date())
    return moved / (index - first + 1)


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
    if cell["v1"] and index >= PACE_WEEKS - 1 and pace(compass, [team], index) == 0:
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


def _href(compass: Compass, view: View, path: str = "/compass", **changes: Any) -> str:
    week = changes.get("week", view.week)
    params = {
        "week": compass.weeks[week][0].date().isoformat(),
        "reason": changes.get("reason", view.reason),
        "names": "hide" if view.hide else "",
        "sort": changes.get("sort", view.sort),
    }
    return path + "?" + urlencode({k: v for k, v in params.items() if v and v != "share"})


def _team_path(team: str) -> str:
    return "/compass/teams/" + encode_team_id(team)


def _tile(name: str, value: str, line: str, change: str = "") -> str:
    return (
        f'<div class="abi-total"><div class="abi-total-name">{h(name)}</div>'
        f'<div class="abi-total-line"><strong>{h(value)}</strong> {h(line)}</div>'
        + (f'<div class="abi-tiny abi-muted">{h(change)}</div>' if change else "")
        + "</div>"
    )


def _change(now: Counter[str], before: Counter[str] | None, key: str) -> str:
    if before is None:
        return ""
    if now[key] == before[key]:
        return "Same as the week before"
    more = "more" if now[key] > before[key] else "fewer"
    return f"{abs(now[key] - before[key]):,} {more} than the week before"


def _chart(
    compass: Compass,
    view: View,
    path: str,
    title: str,
    series: str,
    value: Callable[[int], int | None],
    note: str = "",
) -> str:
    points = []
    for index, (start, end) in enumerate(compass.weeks):
        number = value(index)
        if number is not None:
            points.append(
                ChartPoint(
                    label=f"{start.day} {start:%b}",
                    value=number,
                    window_start=start,
                    window_end=end,
                    href=_href(compass, view, path, week=index),
                    title=f"{format_week(start, end)}: {number:,}",
                    selected=index == view.week,
                )
            )
    body = (
        line_chart(points, series=series, label=title)
        if points
        else '<p class="abi-muted">No published week in view.</p>'
    )
    return (
        f'<section class="abi-panel tight"><h3>{h(title)}</h3>{body}'
        + (f'<p class="abi-tiny abi-muted">{h(note)}</p>' if note else "")
        + "</section>"
    )


def _trends(
    compass: Compass, view: View, path: str, teams: Sequence[str] | None, last: str = ""
) -> str:
    def cell(index: int) -> Counter[str] | None:
        got = total(compass, index, teams)
        return got if got["teams"] else None

    def of(key: str) -> Callable[[int], int | None]:
        return lambda index: None if (got := cell(index)) is None else got[key]

    reason = RULE_TEXT[view.reason].title if view.reason else ""
    return (
        '<div class="abi-compass-grid">'
        + _chart(compass, view, path, "Old standard: V1 alerts per week", "v1", of("v1"))
        + _chart(compass, view, path, "New standard: V2 alerts per week", "v2", of("v2"))
        + _chart(
            compass,
            view,
            path,
            f"Alerts that need fixing: {reason}" if reason else "Alerts that need fixing",
            "fix",
            of(view.reason or "fix"),
            "Alerts that failed this check. An alert that fails several checks counts under each."
            if reason
            else "Alerts with at least one finding. Choose a reason above to see one check.",
        )
        + _chart(
            compass,
            view,
            path,
            "Alerts that meet the standard",
            "meets",
            of("meets"),
            "V2 alerts with no finding and no missing impact or runbook.",
        )
        + _chart(
            compass,
            view,
            path,
            "Rules migrated per week",
            "v2",
            lambda index: _in_week(compass, teams, index),
        )
        + last
        + "</div>"
    )


def _tiles(compass: Compass, view: View, teams: Sequence[str] | None) -> str:
    now = total(compass, view.week, teams)
    before = total(compass, view.week - 1, teams) if view.week else None
    if before is not None and not before["teams"]:
        before = None
    alerts = now["v1"] + now["v2"]
    junk = ", ".join(
        f"{RULE_TEXT[r].title.lower()} {now[f'junk_{r}']:,}" for r in JUNK if now[f"junk_{r}"]
    )
    return (
        '<div class="abi-totals">'
        + _tile(
            "Old standard (V1) alerts",
            f"{now['v1']:,}",
            f"{_pct(now['v1'], alerts)} of {alerts:,} alerts",
            _change(now, before, "v1"),
        )
        + _tile(
            "New standard (V2) alerts",
            f"{now['v2']:,}",
            f"{_pct(now['v2'], alerts)} of alerts",
            _change(now, before, "v2"),
        )
        + _tile(
            "Meet the standard",
            f"{now['meets']:,}",
            f"{_pct(now['meets'], now['v2'])} of V2 alerts",
            _change(now, before, "meets"),
        )
        + _tile(
            "Need fixing",
            f"{now['fix']:,}",
            f"{_pct(now['fix'], alerts)} of alerts have a finding",
            _change(now, before, "fix"),
        )
        + _tile("Junk alerts", f"{now['junk']:,}", junk or "none this week")
        + _tile("Hidden from panels", f"{now[HIDDEN]:,}", "alerts that no panel of the team shows")
        + _tile(
            "Rules migrated",
            f"{_to_date(compass, teams, view.week):,}",
            f"{_in_week(compass, teams, view.week):,} this week, "
            f"{pace(compass, teams, view.week):.1f} a week lately",
        )
        + _tile(
            "V1 rules that fired",
            f"{now['v1_rules']:,}",
            "distinct V1 rules behind this week's alerts",
        )
        + "</div>"
    )


def _controls(compass: Compass, view: View, path: str, names: bool) -> str:
    weeks = "".join(
        f'<option value="{start.date().isoformat()}"{" selected" if i == view.week else ""}>'
        f"{h(format_week(start, end))}</option>"
        for i, (start, end) in reversed(list(enumerate(compass.weeks)))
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
    return (
        f'<form class="abi-filters" method="get" action="{h(path)}">'
        f'<div class="abi-field"><label for="compass-week">Week</label><select id="compass-week" name="week">{weeks}</select></div>'
        f'<div class="abi-field"><label for="compass-reason">Reason to fix</label><select id="compass-reason" name="reason">{reasons}</select></div>'
        f"{shown}"
        + (f'<input type="hidden" name="sort" value="{h(view.sort)}">' if names else "")
        + '<button type="submit" class="abi-btn">Show</button></form>'
    )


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


def _empty() -> str:
    return layout(
        "Migration compass",
        '<div><h1>Migration compass</h1></div><section class="abi-panel abi-empty">'
        "<p>No week is published yet. The compass fills in when the first weekly review is published.</p></section>",
        nav="compass",
        wide=True,
    )


def overview_page(compass: Compass, view: View, now: datetime) -> str:
    if not compass.weeks:
        return _empty()
    index = view.week
    start, end = compass.weeks[index]
    teams = list(compass.names)
    cells = {team: compass.cells.get((team, start)) for team in teams}
    published = [team for team in teams if cells[team] is not None]
    company = total(compass, index)
    alerts = company["v1"] + company["v2"]

    def name(team: str) -> str:
        label = h(_label(compass, view, team))
        return (
            label
            if view.hide
            else f'<a href="{h(_href(compass, view, _team_path(team)))}">{label}</a>'
        )

    states = {team: status(compass, team, index) for team in teams}
    phases = Counter(compass.phases[(team, start)] for team in published)
    phase_bar = stacked_bar(
        [Segment(f"ph-{p}", PHASE_LABELS[p], phases[p]) for p in PHASES],
        label="Teams by phase",
    )

    attention = sorted(
        (t for t in published if states[t] in ("stalled", "not_started")),
        key=lambda t: -compass.cells[(t, start)]["v1"],
    )
    waiting = [(now - r["requested_at"]).days for r in compass.requests]
    attention_rows = (
        "".join(
            f"<tr><td>{chip(*STATUS[states[t]])} {name(t)}</td>"
            f'<td class="num">{compass.cells[(t, start)]["v1"]:,} V1 alerts</td></tr>'
            for t in attention
        )
        or '<tr><td colspan="2">No team is stalled or waiting to start this week.</td></tr>'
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
            f'<td class="num">{company[r]:,} · {_pct(company[r], alerts)}</td></tr>'
            for r in worst
            if company[r]
        )
        or '<tr><td colspan="3">No alert failed a check this week.</td></tr>'
    )

    found = {team: cells[team] or Counter() for team in teams}
    keys: dict[str, Callable[[str], Any]] = {
        "share": lambda t: -(-1.0 if (got := _share(found[t])) is None else got),
        "name": lambda t: _label(compass, view, t).lower(),
        "phase": lambda t: -PHASES.index(compass.phases.get((t, start), "no_data")),
        "migrated": lambda t: -_to_date(compass, [t], index),
        "pace": lambda t: -pace(compass, [t], index),
        "fix": lambda t: -(found[t]["fix"] / ((found[t]["v1"] + found[t]["v2"]) or 1)),
        "ready": lambda t: -(found[t]["ready"] / (found[t]["v2"] or 1)),
        "status": lambda t: list(STATUS).index(states[t]),
    }
    rows = []
    for team in sorted(teams, key=keys[view.sort]):
        cell = found[team]
        share = _share(cell)
        level = compass.levels.get(team)
        history = [_share(compass.cells.get((team, s), {})) for s, _ in compass.weeks[: index + 1]]
        rows.append(
            f'<tr><td class="keep">{name(team)}</td><td>{chip("LVL" + level[1:]) if level else ""}</td>'
            f'<td class="keep">{h(PHASE_LABELS[compass.phases[(team, start)]]) if cells[team] is not None else ""}</td>'
            + (
                f'<td class="abi-compass-bar">{level_bar(share, 1, css="c-v2")}</td><td class="num">{round(share * 100)}%</td>'
                if share is not None
                else '<td></td><td class="num">n/a</td>'
            )
            + f"<td>{_spark(history)}</td>"
            f'<td class="num">{_to_date(compass, [team], index):,}</td>'
            f'<td class="num">{pace(compass, [team], index):.1f}</td>'
            f'<td class="num">{_pct(cell["fix"], cell["v1"] + cell["v2"])}</td>'
            f'<td class="num">{_pct(cell["ready"], cell["v2"])}</td>'
            f"<td>{chip(*STATUS[states[team]])}</td></tr>"
        )

    def th(key: str, label: str, css: str = "") -> str:
        current = (
            ' aria-sort="descending"'
            if view.sort == key and key != "name"
            else (' aria-sort="ascending"' if view.sort == key else "")
        )
        return f'<th scope="col"{css}{current}><a href="{h(_href(compass, view, sort=key))}">{h(label)}</a></th>'

    num = ' class="num"'
    table = (
        '<div class="abi-table-wrap"><table class="abi-table"><caption>Progress by team</caption><thead><tr>'
        + th("name", "Team")
        + '<th scope="col">Level</th>'
        + th("phase", "Phase")
        + '<th scope="col"><span class="abi-sr">V2 share bar</span></th>'
        + th("share", "V2 share", num)
        + '<th scope="col">Weeks in view</th>'
        + th("migrated", "Rules migrated", num)
        + th("pace", "Pace a week", num)
        + th("fix", "Need fixing", num)
        + th("ready", "V2 ready", num)
        + th("status", "Status")
        + f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )
    unassigned = _to_date(compass, [None], index)
    body = (
        '<div class="abi-head"><div><h1>Migration compass</h1>'
        '<p class="abi-sub">V1 to V2 Alert Standard, all teams. Counts are distinct alerts that fired in the '
        "published week; a rule that stayed silent is not counted.</p></div></div>"
        + _controls(compass, view, "/compass", names=True)
        + f'<p class="abi-small abi-muted">{h(format_week(start, end))}: {len(published)} of {len(teams)} teams have a published week.'
        + (
            f" {unassigned:,} migrated rules of the old tool belong to no team folder and count for the company only."
            if unassigned
            else ""
        )
        + "</p>"
        + _tiles(compass, view, None)
        + _trends(
            compass,
            view,
            "/compass",
            None,
            f'<section class="abi-panel tight"><h3>Teams by phase</h3>{phase_bar}</section>',
        )
        + '<div class="abi-compass-grid">'
        f'<section class="abi-panel tight"><h3>Needs attention</h3><table class="abi-table"><tbody>{attention_rows}</tbody></table>'
        f'<p class="abi-small">{h(requests)}</p></section>'
        '<section class="abi-panel tight"><h3>What the company gets wrong most</h3>'
        f'<table class="abi-table"><tbody>{wrong_rows}</tbody></table></section></div>' + table
    )
    return layout("Migration compass", _wrap(body), nav="compass", wide=True)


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
    view: View,
    team: str,
    applications: Sequence[Mapping[str, Any]],
    now: datetime,
) -> str:
    if not compass.weeks:
        return _empty()
    index = view.week
    start, end = compass.weeks[index]
    path = _team_path(team)
    cell = compass.cells.get((team, start))
    state = status(compass, team, index)
    level = compass.levels.get(team)
    linked = [l2 for l3, l2 in compass.links if l3 == team] + [
        l3 for l3, l2 in compass.links if l2 == team
    ]
    links = ('<span class="abi-muted abi-small">Linked teams</span> ' if linked else "") + " ".join(
        f'<a class="abi-chip none" href="{h(_href(compass, view, _team_path(t)))}">{h(compass.names.get(t, t))}</a>'
        for t in linked
    )
    head = (
        f'<a class="abi-back" href="{h(_href(compass, view))}">{icon("back")}All teams</a>'
        f'<div class="abi-head"><div><h1>{h(compass.names[team])}</h1><p class="abi-sub">'
        + (chip("LVL" + level[1:]) + " " if level else "")
        + (h(PHASE_LABELS[compass.phases[(team, start)]]) + " " if cell is not None else "")
        + f"{chip(*STATUS[state])} {links}</p></div></div>"
        + _controls(compass, view, path, names=False)
    )
    if cell is None:
        body = (
            head
            + (
                f'<section class="abi-panel abi-empty"><p>No week is published for this team for {h(format_week(start, end))}. '
                "This does not mean the team has finished.</p></section>"
            )
            + _trends(compass, view, path, [team])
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
        app[str(row["schema"])] += int(row["alerts"])
        app["flagged"] += int(row["rule_flagged_alerts"]) + int(row["llm_flagged_alerts"])
    ranked = sorted(apps.items(), key=lambda item: -(item[1]["v1"] + item[1]["v2"]))
    app_rows = (
        "".join(
            f'<tr><td>{h(name)}</td><td class="num">{a["v1"] + a["v2"]:,}</td>'
            f'<td class="abi-compass-bar">{level_bar(a["v2"], a["v1"] + a["v2"], css="c-v2")}</td>'
            f'<td class="num">{_pct(a["v2"], a["v1"] + a["v2"])}</td>'
            f'<td class="num">{_pct(a["flagged"], a["v1"] + a["v2"])}</td></tr>'
            for name, a in ranked[:15]
        )
        or '<tr><td colspan="5">No application has alerts this week.</td></tr>'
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
        + _tiles(compass, view, [team])
        + _trends(compass, view, path, [team])
        + '<div class="abi-compass-grid">'
        f'<section class="abi-panel tight"><h3>Does well</h3><ul class="abi-compass-list">{short("Better", False)}</ul></section>'
        f'<section class="abi-panel tight"><h3>Struggles with</h3><ul class="abi-compass-list">{short("Worse", True)}</ul></section></div>'
        '<section class="abi-panel tight"><h3>Every check against the median team</h3>'
        '<p class="abi-small abi-muted">Bar: share of this team\'s alerts that failed the check. Dark mark: the median team. Lower is better.</p>'
        f'<table class="abi-table"><tbody>{check_rows}</tbody></table></section>'
        '<div class="abi-compass-grid">'
        '<section class="abi-panel tight"><h3>By application</h3><table class="abi-table"><thead><tr><th scope="col">Application</th>'
        '<th scope="col" class="num">Alerts</th><th scope="col"><span class="abi-sr">V2 share bar</span></th>'
        '<th scope="col" class="num">V2 share</th><th scope="col" class="num">Flagged</th></tr></thead>'
        f"<tbody>{app_rows}</tbody></table>{more}</section>"
        f'<section class="abi-panel tight"><h3>Migration requests</h3><table class="abi-table"><tbody>{request_rows}</tbody></table></section></div>'
        f'<p><a href="{h(summary_link(team, compass.runs[(team, start)]))}">Open this week\'s full summary</a></p>'
    )
    return layout(f"{compass.names[team]} · Compass", _wrap(body), nav="compass", wide=True)
