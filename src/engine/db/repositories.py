"""Repositories over the run store.

Two write scopes exist and they are deliberately different:

- Run-scoped rows (metrics, rule counts, findings, batch attempts, panels) are replaced
  wholesale when a run id is re-persisted, so a restarted run cannot leave a mixture of two
  attempts behind.
- Durable rows (``llm_verdicts``, ``panel_parses``) are inserted only when absent. A stored
  verdict is never recomputed except on a version bump, and a frozen panel interpretation
  must stay stable between runs on identical input.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from alerts_bi_operations.db.reports import (
    get_batch_attempts,
    get_daily_metrics,
    get_findings,
    get_latest_run,
    get_rule_counts,
    get_run,
    get_run_panels,
)
from alerts_bi_shared.db.connection import Database
from alerts_bi_shared.logging_setup import bind_log_context, log
from sqlalchemy.exc import DBAPIError

from .bulk import insert_rows
from .icecream_models import build_icecream_alerts, write_icecream_alerts

__all__ = [
    "PersistencePayload",
    "RunIsPublished",
    "find_panel_parse",
    "find_verdicts",
    "get_batch_attempts",
    "get_daily_metrics",
    "get_findings",
    "get_latest_run",
    "get_rule_counts",
    "get_run",
    "get_run_panels",
    "persist_run",
    "verdict_key",
]


class RunIsPublished(ValueError):
    """A run readers can currently see may not be re-persisted underneath them."""


#: Runs store one at a time, even when the worker runs several (design "Parallel runs across
#: teams"). The durable inserts below check for a row and then insert it, and replacing a
#: big run can escalate to table locks; two runs storing at once could collide or deadlock.
PERSIST_LOCK_RESOURCE: Final = "alerts-bi-persist"
#: Storing takes seconds; a wait this long means the other run is stuck, so fail and retry.
PERSIST_LOCK_TIMEOUT_MS: Final = 10 * 60 * 1000
#: One lock request waits at most this long. The driver aborts any statement, lock waits
#: included, after SQL_REQUEST_TIMEOUT_MS (at least 1000), so the wait is many short requests.
PERSIST_LOCK_ATTEMPT_MS: Final = 500


def _lock_persistence(db: Database) -> None:
    """Hold the storage lock until this transaction ends, waiting up to the timeout above."""
    deadline = time.monotonic() + PERSIST_LOCK_TIMEOUT_MS / 1000
    while True:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        row = db.query_one(
            "SET NOCOUNT ON; DECLARE @result INT; "
            "EXEC @result = sp_getapplock @Resource=:resource, @LockMode='Exclusive', "
            "@LockOwner='Transaction', @LockTimeout=:timeout; SELECT @result AS result",
            {
                "resource": PERSIST_LOCK_RESOURCE,
                "timeout": max(0, min(PERSIST_LOCK_ATTEMPT_MS, remaining_ms)),
            },
        )
        result = None if row is None else int(row["result"])
        if result is not None and result >= 0:
            return
        if result != -1:
            # Not a timeout: cancelled, chosen as a deadlock victim, or a parameter error.
            raise RuntimeError(f"the storage lock was refused ({result}); this run was not stored")
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "another run kept storing its results longer than this run could wait; "
                "this run was not stored"
            )


def verdict_key(application: str, key_field: str) -> str:
    """Map key for a durable verdict lookup.

    Length-prefixed rather than joined with a separator: application and key_field are
    free text from the sending team, so any printable separator could appear inside a value
    and make two different alerts collide on one key.
    """
    return f"{len(application)}:{application}|{len(key_field)}:{key_field}"


def identity_hash_sql(application: str, key_field: str) -> str:
    """SQL for the stored ``identity_hash`` of two NVARCHAR expressions (migrations 018, 022).

    This is the computed column's definition, so a lookup that compares against it seeks the
    primary key of ``alert_findings`` or ``llm_verdicts`` instead of scanning.
    """
    return (
        "CAST(HASHBYTES('SHA2_256',\n"
        f"    CAST(CAST(DATALENGTH(RTRIM({application})) AS INT) AS BINARY(4))\n"
        f"    + CAST(RTRIM({application}) AS VARBINARY(MAX))\n"
        f"    + CAST(RTRIM({key_field}) AS VARBINARY(MAX))) AS BINARY(32))"
    )


#: The hash of the ``:application`` and ``:key_field`` parameters. NVARCHAR(MAX) never
#: truncates, so a value longer than its column can only hash to a different identity.
_PARAMETER_IDENTITY_HASH: Final = identity_hash_sql(
    "CAST(:application AS NVARCHAR(MAX))", "CAST(:key_field AS NVARCHAR(MAX))"
)


_DAILY_METRIC_COLUMNS = (
    "run_id",
    "team_id",
    "alert_schema",
    "snapshot_date",
    "bucket_start",
    "bucket_end",
    "covered_hours",
    "alerts",
    "distinct_alerts",
    "alerts_per_hour",
    "node_name_numerator",
    "node_name_denominator",
    "node_name_ratio",
    "key_inflation_numerator",
    "key_inflation_denominator",
    "key_inflation_ratio",
    "flagged_by_rule",
    "flagged_by_rule_distinct",
    "flagged_by_llm",
    "flagged_by_llm_distinct",
    "needs_review",
    "assessed_good",
    "unassessed",
    "phase2_gaps",
    "suppressed",
    "suppression_unmeasured",
    "unseen",
    "unseen_unmeasured",
)

_RULE_COUNT_COLUMNS = (
    "run_id",
    "team_id",
    "alert_schema",
    "snapshot_date",
    "rule_id",
    "ruleset_version",
    "match_count",
    "distinct_count",
)

_FINDING_COLUMNS = (
    "run_id",
    "alert_schema",
    "application",
    "key_field",
    "representative_at",
    "representative_hash",
    "representative_doc",
    "message",
    "severity",
    "component",
    "node_name",
    "environment",
    "provider",
    "alert_rule_url",
    "row_count",
    "first_seen",
    "last_seen",
    "core_rule_ids",
    "readiness_rule_ids",
    "findings_evidence",
    "quality_state",
    "llm_principle_id",
    "llm_confidence",
    "llm_justification",
    "unassessed_reason",
    "clear_count",
    "max_clear_cycles_24h",
    "fire_pattern",
    "unseen",
    "max_episode_firing_rows",
    "open_since",
)

_BATCH_ATTEMPT_COLUMNS = (
    "run_id",
    "batch_id",
    "attempt_number",
    "group_type",
    "group_value",
    "partition_index",
    "partition_count",
    "alert_count",
    "alert_ids",
    "request_hash",
    "request_payload",
    "status",
    "failure_reason",
    "duration_ms",
    "created_at",
)

_RUN_PANEL_COLUMNS = (
    "run_id",
    "panel_id",
    "alert_schema",
    "sql_text_hash",
    "parser_version",
    "suppression_leaves",
    "unmeasured_leaves",
    "notes",
)

_RUN_COLUMNS = (
    "run_id",
    "run_at",
    "team_id",
    "team_display_name",
    "window_start",
    "window_end",
    "registry_version",
    "registry_sha256",
    "registry_entry_snapshot",
    "ruleset_version",
    "prompt_version",
    "model_version",
    "llm_assessed",
    "phase_derived",
    "phase2_readiness_pct",
    "app_version",
    "status",
    "started_at",
    "completed_at",
    "error_summary",
)

_VERDICT_COLUMNS = (
    "application",
    "key_field",
    "prompt_version",
    "model_version",
    "alert_schema",
    "assessment",
    "principle_id",
    "confidence",
    "justification",
    "representative_doc",
    "doc_hash",
    "classified_at",
    "ruleset_version",
    "first_run_id",
)

_PANEL_PARSE_COLUMNS = (
    "sql_text_hash",
    "parser_version",
    "parsed_result",
    "safety_state",
    "unmeasured_reason",
    "created_at",
)


def _insert_statement(table: str, columns: Sequence[str]) -> str:
    names = ", ".join(columns)
    placeholders = ", ".join(f":{name}" for name in columns)
    return f"INSERT INTO {table} ({names}) VALUES ({placeholders})"


#: Columns whose absence means a counted zero rather than NULL: the R6 facts are counts, and
#: a row built before they existed simply observed no clears.
_ZERO_DEFAULTS: Final = frozenset(
    {"clear_count", "max_clear_cycles_24h", "max_episode_firing_rows"}
)


def _project(rows: Sequence[dict[str, Any]], columns: Sequence[str]) -> list[dict[str, Any]]:
    """Keep exactly the declared columns, defaulting anything absent to NULL (or 0 for a
    count in ``_ZERO_DEFAULTS``)."""
    return [
        {name: row.get(name, 0 if name in _ZERO_DEFAULTS else None) for name in columns}
        for row in rows
    ]


@dataclass(slots=True)
class PersistencePayload:
    run: dict[str, Any]
    daily_metrics: list[dict[str, Any]] = field(default_factory=list)
    rule_counts: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    batch_attempts: list[dict[str, Any]] = field(default_factory=list)
    verdicts: list[dict[str, Any]] = field(default_factory=list)
    panel_parses: list[dict[str, Any]] = field(default_factory=list)
    run_panels: list[dict[str, Any]] = field(default_factory=list)
    application_daily: list[dict[str, Any]] = field(default_factory=list)


def persist_run(db: Database, payload: PersistencePayload) -> None:
    """Persist a complete run atomically.

    All of it or none of it: a half-written run is indistinguishable from a complete one
    once the report is rendered from SQL, which is exactly the failure the store exists to
    prevent.
    """
    try:
        _persist_run(db, payload)
    except DBAPIError as exc:
        # The connection waits unused through the model phase, which can take hours, and the
        # server may close it by then. SQLAlchemy has already dropped the dead connection and
        # opens a new one on the next statement; the transaction wrote nothing, so the run is
        # stored again from the start instead of losing a whole week of model work.
        if not exc.connection_invalidated:
            raise
        log.warn(
            "run.persist_retried",
            "The SQL connection was closed before the run was stored; storing it again on a "
            "new connection",
        )
        _persist_run(db, payload)


def _persist_run(db: Database, payload: PersistencePayload) -> None:
    run_id = payload.run["run_id"]
    bind_log_context(run_id=run_id, stage="persist")
    clock = time.monotonic()

    with db.transaction():
        _lock_persistence(db)
        # A published week is what readers are looking at; replacing its rows underneath
        # them would change a review nobody re-published (design section 7.10).
        if db.query_one(
            "SELECT 1 AS published FROM review_publications "
            "WHERE run_id = :run_id AND withdrawn_at IS NULL",
            {"run_id": run_id},
        ):
            raise RunIsPublished(
                f"run {run_id[:16]} is published as a weekly review; withdraw it with "
                "`alerts-bi unpublish` before re-persisting it"
            )

        # Replace this run's own rows. ON DELETE CASCADE covers the children, but they are
        # deleted explicitly so the intent survives a future schema change.
        for table in (
            "daily_metrics",
            "daily_rule_counts",
            "alert_findings",
            "llm_batch_attempts",
            "run_panels",
        ):
            db.execute(f"DELETE FROM {table} WHERE run_id = :run_id", {"run_id": run_id})

        # The run row itself is updated in place rather than deleted: a withdrawn
        # publication still references it, and that audit row must survive a rerun.
        run_values = {name: payload.run.get(name) for name in _RUN_COLUMNS}
        if db.query_one("SELECT 1 AS present FROM runs WHERE run_id = :run_id", {"run_id": run_id}):
            assignments = ", ".join(
                f"{name} = :{name}" for name in _RUN_COLUMNS if name != "run_id"
            )
            db.execute(f"UPDATE runs SET {assignments} WHERE run_id = :run_id", run_values)
        else:
            db.execute(_insert_statement("runs", _RUN_COLUMNS), run_values)

        insert_rows(
            db,
            "daily_metrics",
            _DAILY_METRIC_COLUMNS,
            _project(payload.daily_metrics, _DAILY_METRIC_COLUMNS),
        )
        insert_rows(
            db,
            "daily_rule_counts",
            _RULE_COUNT_COLUMNS,
            _project(payload.rule_counts, _RULE_COUNT_COLUMNS),
        )
        insert_rows(
            db, "alert_findings", _FINDING_COLUMNS, _project(payload.findings, _FINDING_COLUMNS)
        )
        insert_rows(
            db,
            "llm_batch_attempts",
            _BATCH_ATTEMPT_COLUMNS,
            _project(payload.batch_attempts, _BATCH_ATTEMPT_COLUMNS),
        )
        insert_rows(
            db, "run_panels", _RUN_PANEL_COLUMNS, _project(payload.run_panels, _RUN_PANEL_COLUMNS)
        )

        for verdict in payload.verdicts:
            insert_verdict_if_absent(db, verdict)
        for parse in payload.panel_parses:
            insert_panel_parse_if_absent(db, parse)
        from .read_models import rebuild_read_models

        db.execute("DELETE FROM run_application_daily WHERE run_id=:run", {"run": run_id})
        if payload.application_daily:
            columns = tuple(payload.application_daily[0])
            insert_rows(db, "run_application_daily", columns, payload.application_daily)
        rebuild_read_models(db, str(run_id), payload.findings)
        write_icecream_alerts(db, str(run_id), build_icecream_alerts(str(run_id), payload.findings))
        if payload.run.get("llm_assessed") and not any(
            row.get("quality_state") == "unassessed" for row in payload.findings
        ):
            db.execute("DELETE FROM run_analysis_checkpoints WHERE run_id=:run", {"run": run_id})
    bind_log_context(stage=None)
    log.info(
        "run.persisted",
        "Stored the run in {elapsed_seconds:dur}: {findings:,} alert findings, {days:,} daily "
        "rows, {verdicts:,} new model verdicts",
        elapsed_seconds=round(time.monotonic() - clock, 3),
        findings=len(payload.findings),
        days=len(payload.daily_metrics),
        verdicts=len(payload.verdicts),
        batch_attempts=len(payload.batch_attempts),
    )


def insert_verdict_if_absent(db: Database, verdict: dict[str, Any]) -> None:
    """Insert a verdict only when its cache key is not already present.

    A stored verdict belongs to the prompt and model version that produced it and is never
    recomputed under the same pair, so an existing row always wins.
    """
    names = ", ".join(_VERDICT_COLUMNS)
    placeholders = ", ".join(f":{name}" for name in _VERDICT_COLUMNS)
    db.execute(
        f"""
        IF NOT EXISTS (
          SELECT 1 FROM llm_verdicts
          WHERE identity_hash = {_PARAMETER_IDENTITY_HASH}
            AND prompt_version = :prompt_version AND model_version = :model_version
        )
        INSERT INTO llm_verdicts ({names}) VALUES ({placeholders})
        """,
        {name: verdict.get(name) for name in _VERDICT_COLUMNS},
    )


def insert_panel_parse_if_absent(db: Database, parse: dict[str, Any]) -> None:
    names = ", ".join(_PANEL_PARSE_COLUMNS)
    placeholders = ", ".join(f":{name}" for name in _PANEL_PARSE_COLUMNS)
    db.execute(
        f"""
        IF NOT EXISTS (
          SELECT 1 FROM panel_parses
          WHERE sql_text_hash = :sql_text_hash AND parser_version = :parser_version
        )
        INSERT INTO panel_parses ({names}) VALUES ({placeholders})
        """,
        {name: parse.get(name) for name in _PANEL_PARSE_COLUMNS},
    )


def find_verdicts(
    db: Database,
    prompt_version: str,
    model_version: str,
    keys: Sequence[tuple[str, str]],
) -> dict[str, dict[str, Any]]:
    """Durable verdict lookup for one prompt/model pair.

    Section 3.3 measured that keys do not recur across days, so the real work happens
    within a run; a cross-run hit is a bonus from overlapping windows, never a saving to
    plan around.
    """
    found: dict[str, dict[str, Any]] = {}
    if not keys:
        return found

    chunk_size = 400
    for start in range(0, len(keys), chunk_size):
        chunk = keys[start : start + chunk_size]
        params: dict[str, Any] = {
            "prompt_version": prompt_version,
            "model_version": model_version,
        }
        wanted = []
        for index, (application, key_field) in enumerate(chunk):
            params[f"app_{index}"] = application
            params[f"key_{index}"] = key_field
            wanted.append(f"(:app_{index}, :key_{index})")

        # Each wanted pair seeks pk_llm_verdicts by its hash, which matches exactly the pairs
        # the key's own comparison matches.
        identity_hash = identity_hash_sql(
            "CAST(k.application AS NVARCHAR(MAX))", "CAST(k.key_field AS NVARCHAR(MAX))"
        )
        rows = db.query(
            f"""
            SELECT v.* FROM (VALUES {", ".join(wanted)}) AS k(application, key_field)
            JOIN llm_verdicts AS v ON v.identity_hash = {identity_hash}
            WHERE v.prompt_version = :prompt_version AND v.model_version = :model_version
            """,
            params,
        )
        for row in rows:
            found[verdict_key(str(row["application"]), str(row["key_field"]))] = row
    return found


def find_panel_parse(
    db: Database, sql_text_hash: str, parser_version: str
) -> dict[str, Any] | None:
    return db.query_one(
        "SELECT * FROM panel_parses WHERE sql_text_hash = :hash AND parser_version = :version",
        {"hash": sql_text_hash, "version": parser_version},
    )
