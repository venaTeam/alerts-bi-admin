"""What the admin app reads.

The admin app sees every run, while the portal queries only published weeks through its
views. Both use the application's SQL credential.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from alerts_bi_shared.db.connection import Database

__all__ = [
    "PAGE_SIZE",
    "alerts_with_findings",
    "all_decisions",
    "backfill_calendar",
    "compass_bounds",
    "compass_days",
    "compass_links",
    "compass_migrations",
    "compass_newest_weeks",
    "compass_range_applications",
    "compass_range_rules",
    "compass_range_sources",
    "compass_requests",
    "compass_rule_days",
    "compass_teams",
    "decision_count",
    "decision_history",
    "first_run_end",
    "other_publication",
    "run_publications",
    "team_log",
    "team_overview",
    "team_runs",
    "undecided_count",
    "undecided_findings",
]

PAGE_SIZE = 50

# Every finding of a currently published week with no decision for that week. A finding is what
# findings_on() lets a decision name: each core rule id, each readiness gap, and the model's
# principle when the model raised something. STRING_SPLIT yields them in no set order, so the
# listing orders by the finding id last.
_UNDECIDED = """
    FROM review_publications AS p
    JOIN runs AS r ON r.run_id = p.run_id
    JOIN alert_findings AS f ON f.run_id = p.run_id
    CROSS APPLY STRING_SPLIT(CONCAT(f.core_rule_ids, ',', f.readiness_rule_ids, ',',
        CASE WHEN f.quality_state IN ('llm_flagged', 'needs_review') THEN f.llm_principle_id END),
        ',') AS s
    WHERE p.withdrawn_at IS NULL {team}
      AND (f.core_rule_ids <> '' OR f.readiness_rule_ids <> ''
           OR f.quality_state IN ('llm_flagged', 'needs_review'))
      AND s.value <> ''
      AND NOT EXISTS (
        SELECT 1 FROM finding_decisions AS d
        WHERE d.run_id = p.run_id AND d.alert_schema = f.alert_schema
          AND d.application = f.application AND d.key_field = f.key_field
          AND d.finding_id = s.value)
"""


def team_overview(db: Database) -> dict[str, dict[str, Any]]:
    """Per team: latest published week, the schedule's last outcome, the newest run with its
    publication state, and active (pending, queued or running) submissions."""
    published = db.query(
        """
        SELECT team_id, MAX(window_end) AS latest, COUNT(*) AS weeks
        FROM review_publications WHERE withdrawn_at IS NULL GROUP BY team_id
        """
    )
    last = db.query(
        """
        SELECT l.team_id, l.outcome, l.window_end, l.detail, l.invoked_at, l.run_id
        FROM weekly_review_log AS l
        JOIN (SELECT team_id, MAX(log_id) AS log_id FROM weekly_review_log GROUP BY team_id)
          AS m ON m.log_id = l.log_id
        """
    )
    overview: dict[str, dict[str, Any]] = {}
    for row in published:
        overview.setdefault(str(row["team_id"]), {}).update(
            latest=row["latest"], weeks=int(row["weeks"])
        )
    for row in last:
        overview.setdefault(str(row["team_id"]), {})["last"] = row
    for row in db.query("""
        SELECT team_id, COUNT(*) AS run_count, MAX(run_at) AS latest_run
        FROM runs GROUP BY team_id
    """):
        overview.setdefault(str(row["team_id"]), {}).update(row)
    for row in db.query("""
        SELECT r.*, (SELECT COALESCE(CAST(JSON_VALUE(s.payload,'$.schemas.v1.states.unassessed') AS BIGINT),0)+COALESCE(CAST(JSON_VALUE(s.payload,'$.schemas.v2.states.unassessed') AS BIGINT),0) FROM run_summaries s WHERE s.run_id=r.run_id AND s.scope_kind='team') AS unassessed,
               (SELECT TOP 1 p.publication_id FROM review_publications p
                 WHERE p.run_id=r.run_id AND p.withdrawn_at IS NULL) AS publication_id,
               (SELECT COUNT(*) FROM review_publications w
                 WHERE w.run_id=r.run_id AND w.withdrawn_at IS NOT NULL) AS withdrawn,
               (SELECT TOP 1 l.outcome FROM weekly_review_log l
                 WHERE l.run_id=r.run_id ORDER BY l.log_id DESC) AS schedule_outcome
        FROM (SELECT *, ROW_NUMBER() OVER
          (PARTITION BY team_id ORDER BY run_at DESC, completed_at DESC, run_id DESC) AS rn
          FROM runs) r WHERE r.rn=1
    """):
        overview.setdefault(str(row["team_id"]), {})["run"] = row
    for row in db.query(
        "SELECT job_id, team_id, run_at, status, started_at, submitted_at FROM run_jobs "
        "WHERE status IN ('pending','queued','running') ORDER BY run_at DESC"
    ):
        overview.setdefault(str(row["team_id"]), {}).setdefault("active", []).append(row)
    return overview


def team_runs(db: Database, team_id: str, limit: int = 20, page: int = 1) -> list[dict[str, Any]]:
    """A team's runs, newest week first, with each one's publication state."""
    return db.query(
        """
        SELECT r.run_id, r.team_id, r.team_display_name, r.error_summary,
               r.run_at, r.window_start, r.window_end, r.status, r.completed_at,
               r.model_version, r.llm_assessed, r.phase_derived, r.registry_version,
               r.ruleset_version, r.prompt_version,
               p.publication_id, p.published_at, p.published_by, p.review_note,
               (SELECT COUNT(*) FROM weekly_review_log l WHERE l.run_id=r.run_id) AS scheduled,
               (SELECT COUNT(*) FROM run_jobs j WHERE j.run_id=r.run_id AND j.backfill_id IS NOT NULL
                 AND j.status='completed') AS backfilled,
               (SELECT COALESCE(CAST(JSON_VALUE(s.payload,'$.schemas.v1.states.unassessed') AS BIGINT),0)+COALESCE(CAST(JSON_VALUE(s.payload,'$.schemas.v2.states.unassessed') AS BIGINT),0) FROM run_summaries s WHERE s.run_id=r.run_id AND s.scope_kind='team') AS unassessed,
               (SELECT COUNT(*) FROM review_publications w
                 WHERE w.run_id = r.run_id AND w.withdrawn_at IS NOT NULL) AS withdrawn
        FROM runs AS r
        LEFT JOIN review_publications AS p
          ON p.run_id = r.run_id AND p.withdrawn_at IS NULL
        WHERE r.team_id = :team_id
        ORDER BY r.run_at DESC, r.completed_at DESC, r.run_id DESC
        OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
        """,
        {"team_id": team_id, "limit": limit, "offset": (page - 1) * limit},
    )


def backfill_calendar(db: Database, team_id: str, earliest_end: datetime) -> dict[datetime, str]:
    """Each retained Monday window end's backfill state for the team.

    ``published`` and ``active`` (queued, pending or running) weeks are locked; ``completed``
    weeks have an unpublished run that a backfill replaces. Unlisted weeks have no run.
    """
    params = {"team_id": team_id, "earliest": earliest_end.replace(tzinfo=None)}
    states: dict[datetime, str] = {}
    for row in db.query(
        "SELECT DISTINCT window_end FROM runs WHERE team_id=:team_id AND status='completed' "
        "AND window_end>=:earliest",
        params,
    ):
        states[row["window_end"]] = "completed"
    for row in db.query(
        "SELECT DISTINCT run_at FROM run_jobs WHERE team_id=:team_id "
        "AND status IN ('queued','pending','running') AND run_at>=:earliest",
        params,
    ):
        states[row["run_at"]] = "active"
    for row in db.query(
        "SELECT DISTINCT window_end FROM review_publications WHERE team_id=:team_id "
        "AND withdrawn_at IS NULL AND window_end>=:earliest",
        params,
    ):
        states[row["window_end"]] = "published"
    return states


def team_log(db: Database, team_id: str, limit: int = 30) -> list[dict[str, Any]]:
    return db.query(
        """
        SELECT TOP (:limit) invoked_at, window_end, outcome, run_id, detail
        FROM weekly_review_log WHERE team_id = :team_id ORDER BY log_id DESC
        """,
        {"team_id": team_id, "limit": limit},
    )


def alerts_with_findings(db: Database, run_id: str, page: int) -> tuple[list[dict[str, Any]], int]:
    """One page of a run's alerts that carry any finding, in the portal's work-list order."""
    where = (
        "run_id = :run_id AND (quality_state IN ('rule_flagged', 'llm_flagged', 'needs_review') "
        "OR readiness_rule_ids <> '')"
    )
    total_row = db.query_one(
        f"SELECT COUNT(*) AS n FROM run_alert_list WHERE {where}", {"run_id": run_id}
    )
    total = int(total_row["n"]) if total_row else 0
    rows = db.query(
        f"""
        WITH selected AS (
            SELECT alert_schema,application,key_field,attention_rank,row_count
            FROM run_alert_list WHERE {where}
            ORDER BY attention_rank,row_count DESC,alert_schema,application,key_field
            OFFSET :offset ROWS FETCH NEXT :size ROWS ONLY
        )
        SELECT f.alert_schema,f.application,f.key_field,f.message,f.component,f.severity,f.environment,f.row_count,
               f.core_rule_ids,f.readiness_rule_ids,f.quality_state,f.llm_principle_id,
               f.llm_confidence,f.llm_justification,f.findings_evidence,f.representative_doc,
               f.first_seen,f.last_seen
        FROM selected s JOIN alert_findings f ON f.run_id=:run_id AND f.alert_schema=s.alert_schema
          AND f.application=s.application AND f.key_field=s.key_field
        ORDER BY s.attention_rank,s.row_count DESC,s.alert_schema,s.application,s.key_field
        """,
        {"run_id": run_id, "offset": (max(page, 1) - 1) * PAGE_SIZE, "size": PAGE_SIZE},
    )
    return rows, total


def decision_history(
    db: Database, identities: list[tuple[str, str, str]], team_id: str
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """Every decision on these exact identities, oldest first."""
    history: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    if not identities:
        return history
    wanted = set(identities)
    params = {"identities": json.dumps(identities)}
    rows = db.query(
        """
        SELECT alert_schema, application, key_field, finding_id, state, note, decided_at,
               run_id
        FROM finding_decisions d WHERE team_id = :team_id AND EXISTS (
          SELECT 1 FROM OPENJSON(:identities) WITH
          (s NVARCHAR(2) '$[0]', a NVARCHAR(256) '$[1]', k NVARCHAR(800) '$[2]') i
          WHERE i.s=d.alert_schema AND i.a=d.application AND i.k=d.key_field)
        ORDER BY decided_at ASC, decision_id ASC
        """,
        {**params, "team_id": team_id},
    )
    for row in rows:
        key = (str(row["alert_schema"]), str(row["application"]), str(row["key_field"]))
        if key in wanted:
            history.setdefault(key, []).append(row)
    return history


def run_decisions(db: Database, run_id: str, page: int = 1) -> tuple[list[dict[str, Any]], int]:
    total = db.query_one(
        "SELECT COUNT(*) AS n FROM finding_decisions WHERE run_id = :run_id", {"run_id": run_id}
    )
    rows = db.query(
        """
        SELECT alert_schema, application, key_field, finding_id, state, note, decided_at
        FROM finding_decisions WHERE run_id = :run_id
        ORDER BY decided_at DESC, decision_id DESC
        OFFSET :offset ROWS FETCH NEXT :size ROWS ONLY
    """,
        {"run_id": run_id, "offset": (page - 1) * PAGE_SIZE, "size": PAGE_SIZE},
    )
    return rows, int(total["n"]) if total else 0


def all_decisions(
    db: Database, page: int = 1, team: str = "", state: str = ""
) -> tuple[list[dict[str, Any]], int]:
    """Decisions across teams and runs, newest first, optionally for one team or state."""
    where: list[str] = []
    params: dict[str, Any] = {"offset": (page - 1) * PAGE_SIZE, "size": PAGE_SIZE}
    if team:
        where.append("d.team_id = :team")
        params["team"] = team
    if state:
        where.append("d.state = :state")
        params["state"] = state
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    total = db.query_one(f"SELECT COUNT(*) AS n FROM finding_decisions d {clause}", params)
    rows = db.query(
        f"""
        SELECT d.*, r.team_display_name, r.window_start, r.window_end
        FROM finding_decisions d JOIN runs r ON r.run_id=d.run_id {clause}
        ORDER BY d.decided_at DESC, d.decision_id DESC
        OFFSET :offset ROWS FETCH NEXT :size ROWS ONLY
    """,
        params,
    )
    return rows, int(total["n"]) if total else 0


def decision_count(db: Database, team: str = "") -> int:
    """How many decisions are recorded, optionally for one team."""
    clause, params = ("WHERE team_id = :team", {"team": team}) if team else ("", {})
    row = db.query_one(f"SELECT COUNT(*) AS n FROM finding_decisions {clause}", params)
    return int(row["n"]) if row else 0


def undecided_count(db: Database, team: str = "") -> int:
    """How many findings of published weeks have no decision, optionally for one team."""
    clause, params = ("AND p.team_id = :team", {"team": team}) if team else ("", {})
    row = db.query_one("SELECT COUNT(*) AS n " + _UNDECIDED.format(team=clause), params)
    return int(row["n"]) if row else 0


def undecided_findings(
    db: Database, page: int = 1, team: str = ""
) -> tuple[list[dict[str, Any]], int]:
    """Findings of published weeks with no decision: newest week first, then team, then the
    alerts with the most events."""
    clause = "AND p.team_id = :team" if team else ""
    params: dict[str, Any] = {"offset": (page - 1) * PAGE_SIZE, "size": PAGE_SIZE}
    if team:
        params["team"] = team
    rows = db.query(
        """
        SELECT r.team_id, r.team_display_name, r.window_start, r.window_end, p.published_at,
               f.run_id, f.alert_schema, f.application, f.key_field, f.component, f.row_count,
               f.quality_state, f.llm_principle_id, f.llm_justification, f.findings_evidence,
               f.core_rule_ids, f.readiness_rule_ids, s.value AS finding_id
        """
        + _UNDECIDED.format(team=clause)
        + """
        ORDER BY r.window_end DESC, r.team_display_name, r.team_id, f.row_count DESC,
                 f.alert_schema, f.application, f.key_field, s.value
        OFFSET :offset ROWS FETCH NEXT :size ROWS ONLY
        """,
        params,
    )
    return rows, undecided_count(db, team)


def first_run_end(db: Database, team_id: str) -> datetime | None:
    """When the team's earliest stored run window ended, if it has any run."""
    row = db.query_one(
        "SELECT MIN(window_end) AS ended FROM runs WHERE team_id=:team_id", {"team_id": team_id}
    )
    return row["ended"] if row and row["ended"] is not None else None


def run_publications(db: Database, run_id: str) -> list[dict[str, Any]]:
    """Every publication of a run, current and withdrawn, newest first."""
    return db.query(
        "SELECT * FROM review_publications WHERE run_id=:run_id ORDER BY publication_id DESC",
        {"run_id": run_id},
    )


def other_publication(db: Database, team_id: str, window_end: datetime, run_id: str) -> bool:
    """Whether another run of the same team and week is currently published."""
    return (
        db.query_one(
            "SELECT TOP 1 run_id FROM review_publications WHERE team_id=:team_id "
            "AND window_end=:window_end AND run_id<>:run_id AND withdrawn_at IS NULL",
            {"team_id": team_id, "window_end": window_end, "run_id": run_id},
        )
        is not None
    )


def finding_page(db: Database, run_id: str, key: str) -> int:
    """Locate an exact finding from a decision link, preserving the SQL list order."""
    from alerts_bi_operations.review.decisions import findings_on

    from .pages import finding_key

    rows = db.query(
        """
        SELECT alert_schema, application, key_field, core_rule_ids, readiness_rule_ids,
               quality_state, llm_principle_id
        FROM alert_findings WHERE run_id=:run_id AND
          (quality_state IN ('rule_flagged', 'llm_flagged', 'needs_review') OR readiness_rule_ids <> '')
        ORDER BY CASE quality_state WHEN 'rule_flagged' THEN 0 WHEN 'llm_flagged' THEN 1
          WHEN 'needs_review' THEN 2 ELSE 3 END, row_count DESC, alert_schema, application, key_field
    """,
        {"run_id": run_id},
    )
    for index, row in enumerate(rows):
        if any(finding_key(row, finding) == key for finding in findings_on(row)):
            return index // PAGE_SIZE + 1
    return 1


# ------------------------------------------------------------------ migration compass
#
# Every query below is bounded by teams times days of the range, or by the migration log, and
# reads only published runs. None reads alerts: a day's numbers come from the daily rows its run
# saved, found by run id (the first column of their primary key).

_COMPASS_SCHEMA = """
       CAST(JSON_VALUE(s.payload, '$.schemas.{v}.distinct_alerts') AS BIGINT) AS {v}_alerts,
       CAST(JSON_VALUE(s.payload, '$.schemas.{v}.needs_attention') AS BIGINT) AS {v}_needs,
       CAST(JSON_VALUE(s.payload, '$.schemas.{v}.ready') AS BIGINT) AS {v}_ready,
       JSON_QUERY(s.payload, '$.schemas.{v}.rules') AS {v}_rules,
       JSON_QUERY(s.payload, '$.schemas.{v}.primary') AS {v}_primary,"""

#: What Icecream counts as a migration (its HISTORY_MIGRATED_SQL).
_MIGRATIONS = "N'clone', N'clone-and-delete', N'assistant', N'request'"


#: A day's bar: the day, its week's Monday (1 Jan 1900 was a Monday), or its month's first day.
_BUCKET = {
    "day": "{c}",
    "week": "DATEADD(day, -(DATEDIFF(day, '19000101', {c}) % 7), {c})",
    "month": "DATEFROMPARTS(YEAR({c}), MONTH({c}), 1)",
}
#: The published runs whose window touches [:before, :end), and their daily rows in it.
_IN_RANGE = """
        FROM portal_reviews AS p
        JOIN {table} AS d ON d.run_id = p.run_id
        WHERE p.window_start < :end AND p.window_end > :before
          AND d.snapshot_date >= :before AND d.snapshot_date < :end"""
#: An alert with a finding that day: a check, the model, or the model unsure. A run gives each
#: alert one of these states, so they add up without counting an alert twice.
_FOUND = "d.flagged_by_rule_distinct + d.flagged_by_llm_distinct + d.needs_review"


def compass_bounds(db: Database) -> tuple[date, date] | None:
    """The first and the last day any published run covers."""
    row = db.query_one(
        "SELECT MIN(window_start) AS first, MAX(window_end) AS last FROM portal_reviews"
    )
    if not row or row["first"] is None:
        return None
    # a window ends at midnight, which is the next day's start
    return row["first"].date(), (row["last"] - timedelta(microseconds=1)).date()


def compass_days(
    db: Database, before: date, start: date, end: date, interval: str
) -> list[dict[str, Any]]:
    """Per team, side and bar: distinct alerts summed over the days, and how many days the team
    has. Side 0 is the range before [before, start), side 1 the range [start, end)."""
    bucket = _BUCKET[interval].format(c="d.snapshot_date")
    side = "CASE WHEN d.snapshot_date < :start THEN 0 ELSE 1 END"
    return db.query(
        f"""
        SELECT p.team_id, {side} AS side, {bucket} AS bucket,
               SUM(CASE WHEN d.alert_schema = 'v1' THEN d.distinct_alerts ELSE 0 END) AS v1,
               SUM(CASE WHEN d.alert_schema = 'v2' THEN d.distinct_alerts ELSE 0 END) AS v2,
               SUM(CASE WHEN d.alert_schema = 'v1' THEN {_FOUND} ELSE 0 END) AS v1_fix,
               SUM(CASE WHEN d.alert_schema = 'v2' THEN {_FOUND} ELSE 0 END) AS v2_fix,
               SUM(CASE WHEN d.alert_schema = 'v2' THEN d.phase2_gaps ELSE 0 END) AS gaps,
               COUNT(DISTINCT d.snapshot_date) AS days
        {_IN_RANGE.format(table="daily_metrics")}
        GROUP BY p.team_id, {side}, {bucket}
        """,
        {"before": before, "start": start, "end": end},
    )


def compass_range_rules(db: Database, before: date, start: date, end: date) -> list[dict[str, Any]]:
    """Per team, side, schema and check: alerts that failed it, summed over the days."""
    side = "CASE WHEN d.snapshot_date < :start THEN 0 ELSE 1 END"
    return db.query(
        f"""
        SELECT p.team_id, {side} AS side, d.alert_schema, d.rule_id,
               SUM(d.distinct_count) AS alerts
        {_IN_RANGE.format(table="daily_rule_counts")}
        GROUP BY p.team_id, {side}, d.alert_schema, d.rule_id
        """,
        {"before": before, "start": start, "end": end},
    )


def compass_rule_days(
    db: Database, rule_id: str, start: date, end: date, interval: str
) -> list[dict[str, Any]]:
    """Per team and bar of [start, end): alerts that failed one check, summed over the days."""
    bucket = _BUCKET[interval].format(c="d.snapshot_date")
    return db.query(
        f"""
        SELECT p.team_id, {bucket} AS bucket, SUM(d.distinct_count) AS alerts
        {_IN_RANGE.format(table="daily_rule_counts")} AND d.rule_id = :rule_id
        GROUP BY p.team_id, {bucket}
        """,
        {"before": start, "end": end, "rule_id": rule_id},
    )


def compass_newest_weeks(db: Database, start: date, end: date) -> list[dict[str, Any]]:
    """Each team's newest published week that touches [start, end), from its saved summary:
    what is counted by week only (phase, junk, readiness, the V1 rules that fired)."""
    return db.query(
        f"""
        SELECT * FROM (
            SELECT p.team_id, p.run_id, p.window_start, p.window_end, p.phase_derived,
                   {_COMPASS_SCHEMA.format(v="v1")}{_COMPASS_SCHEMA.format(v="v2")}
                   (SELECT COUNT(DISTINCT x.rule_hash) FROM run_v1_rules AS x
                     WHERE x.run_id = p.run_id) AS v1_rules_fired,
                   ROW_NUMBER() OVER (PARTITION BY p.team_id ORDER BY p.window_start DESC) AS n
            FROM portal_reviews AS p
            JOIN run_summaries AS s ON s.run_id = p.run_id AND s.scope_kind = 'team'
            WHERE p.window_start < :end AND p.window_end > :start
        ) AS w WHERE w.n = 1
        """,
        {"start": start, "end": end},
    )


def compass_migrations(db: Database) -> list[dict[str, Any]]:
    """Rules migrated per team and UTC day. A row of the old tool has no team and takes its
    folder's; with no such folder it stays without a team and counts for the company only."""
    return db.query(
        f"""
        SELECT COALESCE(m.team_id, f.team_id) AS team_id, CAST(m.migrated_at AS DATE) AS day,
               COUNT(*) AS migrated
        FROM rule_migrations AS m
        LEFT JOIN (SELECT folder_uid, MIN(team_id) AS team_id FROM team_folders
                   GROUP BY folder_uid) AS f
          ON m.team_id IS NULL AND f.folder_uid = m.folder_uid
        WHERE m.original_uid IS NOT NULL AND m.created_via IN ({_MIGRATIONS})
        GROUP BY COALESCE(m.team_id, f.team_id), CAST(m.migrated_at AS DATE)
        """
    )


def compass_teams(db: Database) -> list[dict[str, Any]]:
    """Each team's level, department and group, as an admin set them in Icecream."""
    return db.query("SELECT team_id, team_level, department, team_group FROM teams")


def compass_links(db: Database) -> list[dict[str, Any]]:
    return db.query("SELECT l3_team_id, l2_team_id FROM team_links")


def compass_requests(db: Database) -> list[dict[str, Any]]:
    """Migration requests still waiting for an answer."""
    return db.query(
        "SELECT from_team_id, to_team_id, rule_title, requested_at FROM migration_requests "
        "WHERE state = N'requested' ORDER BY requested_at"
    )


def compass_range_applications(
    db: Database,
    start: date,
    end: date,
    department: str | None,
    group: str | None,
    team: str | None = None,
) -> list[dict[str, Any]]:
    """One row per application over [start, end), summed over the teams of a department and
    group (``None`` is any; "" is the teams with none), or over one team, from the daily rows
    the runs saved, and divided by the days that have data: a day's average. "flagged" is
    alerts that failed a check. Names compare exactly, as everywhere else."""
    binary = "COLLATE Latin1_General_100_BIN2"
    return db.query(
        f"""
        SELECT d.application {binary} AS application,
               -- unrounded: an application under one alert a day still shows that it fires
               CAST(SUM(CASE WHEN d.alert_schema = 'v1' THEN d.distinct_alerts ELSE 0 END) AS FLOAT) / w.days AS v1,
               CAST(SUM(CASE WHEN d.alert_schema = 'v2' THEN d.distinct_alerts ELSE 0 END) AS FLOAT) / w.days AS v2,
               CAST(SUM(d.flagged_by_rule_distinct) AS FLOAT) / w.days AS flagged,
               COUNT(DISTINCT p.team_id) AS teams, MIN(p.team_id) AS team_id
        FROM portal_reviews AS p
        JOIN run_application_daily AS d ON d.run_id = p.run_id
        LEFT JOIN teams AS t ON t.team_id = p.team_id
        -- the days with data, of the one team when one is asked for
        CROSS JOIN (SELECT COUNT(DISTINCT q.snapshot_date) AS days FROM portal_reviews AS r
                    JOIN run_application_daily AS q ON q.run_id = r.run_id
                    WHERE r.window_start < :end AND r.window_end > :before
                      AND q.snapshot_date >= :before AND q.snapshot_date < :end
                      AND (:any_team = 1 OR r.team_id = :team)) AS w
        WHERE p.window_start < :end AND p.window_end > :before
          AND d.snapshot_date >= :before AND d.snapshot_date < :end
          AND (:any_department = 1 OR ISNULL(t.department, N'') = :department {binary})
          AND (:any_group = 1 OR ISNULL(t.team_group, N'') = :team_group {binary})
          AND (:any_team = 1 OR p.team_id = :team)
        GROUP BY d.application {binary}, w.days
        """,
        {
            "before": start,
            "end": end,
            "any_department": int(department is None),
            "department": department or "",
            "any_group": int(group is None),
            "team_group": group or "",
            "any_team": int(team is None),
            "team": team or "",
        },
    )


def compass_range_sources(db: Database, start: date, end: date) -> dict[str, tuple[int, int]]:
    """Per team for the published weeks that touch [start, end): (alerts from a Grafana rule,
    all alerts), counted in SQL over the runs' saved alert lists, which are kept by week only,
    and divided by the team's weeks there: a week's average. An alert is Grafana's when
    its provider says so or it carries an alert rule link (product owner, 2026-12-09); the rest
    were sent directly."""
    rows = db.query(
        """
        -- rounded as the compass rounds a team's other averages
        SELECT p.team_id, CAST(ROUND(COUNT(l.run_id) * 1.0 / COUNT(DISTINCT p.window_start), 0) AS BIGINT) AS alerts,
               CAST(ROUND(SUM(CASE WHEN LOWER(LTRIM(RTRIM(l.provider))) = N'grafana'
                          OR l.alert_rule_url <> N'' THEN 1 ELSE 0 END) * 1.0
                 / COUNT(DISTINCT p.window_start), 0) AS BIGINT) AS grafana
        FROM portal_reviews AS p
        -- LEFT: a published week with no listed alert still counts as one of the team's weeks
        LEFT JOIN run_alert_list AS l ON l.run_id = p.run_id
        WHERE p.window_start < :end AND p.window_end > :start
        GROUP BY p.team_id
        """,
        {"start": start, "end": end},
    )
    return {str(r["team_id"]): (int(r["grafana"]), int(r["alerts"])) for r in rows}
