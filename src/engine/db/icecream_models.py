"""The rows Icecream reads: one for each Grafana alert of a run, written with the run.

``build_icecream_alerts`` maps stored findings onto ``run_icecream_alerts`` and
``write_icecream_alerts`` replaces a run's rows. Both the run's own transaction and
``backfill_icecream_alerts``, which fills the runs stored before, go through these two, so past
and new rows come from one mapping.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Any, Final

from alerts_bi_shared.db.connection import Database
from alerts_bi_shared.insights.estimate import rule_uid_of
from alerts_bi_shared.logging_setup import log

from ..rules.text import normalize_field_value
from .bulk import insert_rows

COLUMNS: Final = (
    "run_id",
    "alert_id",
    "alert_schema",
    "application",
    "key_field",
    "component",
    "node_name",
    "message",
    "severity",
    "rule_uid",
    "rule_url",
    "problem_mask",
    "checked",
    "cycles",
    "events",
    "active_seconds",
    "first_seen",
    "last_seen",
)

HEARTBEAT: Final = 1
GENERIC_MESSAGE: Final = 2
CRITICAL_NO_RUNBOOK: Final = 4
STUCK: Final = 8
FLAPPING: Final = 16
HIDDEN_IN_PANEL: Final = 32

#: The states the model writes. ``rule_flagged`` (a rule found it, the model never saw it) and
#: ``unassessed`` (the model did not answer) are not checked.
_CHECKED: Final = frozenset({"llm_flagged", "needs_review", "assessed_good"})

#: ``message`` and ``rule_uid`` are the two columns narrower than the finding's own, so a value
#: can overflow them. SQL Server counts their width in UTF-16 code units.
_MESSAGE_UNITS: Final = 512
_UID_UNITS: Final = 64


def alert_id_of(schema: str, application: str, key_field: str) -> bytes:
    """The SHA-256 of the identity, case-exact, with a separator no part can contain."""
    return sha256("\x1f".join((schema, application, key_field)).encode()).digest()


def _ids(value: Any) -> set[str]:
    return set(str(value or "").split(","))


def _problem_mask(finding: Mapping[str, Any]) -> int:
    core = _ids(finding.get("core_rule_ids"))
    mask = 0
    if "R2" in core:
        mask |= HEARTBEAT
    if "R1" in core:
        mask |= GENERIC_MESSAGE
    # shortcut: a v1 alert never sets this bit, because nothing names its runbook field.
    # ICE-2 must name it (OQ-10), then this condition can drop the schema check.
    if (
        finding["alert_schema"] == "v2"
        and "R9" in _ids(finding.get("readiness_rule_ids"))
        and (finding.get("severity") or "").lower() == "critical"
    ):
        mask |= CRITICAL_NO_RUNBOOK
    pattern = finding.get("fire_pattern")
    if pattern == "stuck":
        mask |= STUCK
    elif pattern == "flapping":
        mask |= FLAPPING
    if "R5" in core:
        mask |= HIDDEN_IN_PANEL
    return mask


def _units(text: str) -> bytes:
    return text.encode("utf-16-le", "surrogatepass")


def _fit(message: str | None) -> str | None:
    """Cut to the column's width without splitting a surrogate pair."""
    if message is None:
        return None
    units = _units(message)
    if len(units) <= 2 * _MESSAGE_UNITS:
        return message
    return units[: 2 * _MESSAGE_UNITS].decode("utf-16-le", "ignore")


def _rule_uid(url: str | None) -> str | None:
    """The rule uid in the link, or None when the link has none or what it has is too long to
    be one (Grafana's are 40 characters), so a stray link cannot stop the run from storing."""
    uid = rule_uid_of(url)
    return uid if uid is None or len(_units(uid)) <= 2 * _UID_UNITS else None


def build_icecream_alerts(
    run_id: str, findings: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """One row for each Grafana finding. ``cycles`` and ``active_seconds`` are NULL for a
    stored finding, which does not keep them."""
    rows = []
    for finding in findings:
        # The same reading of the provider as R4, so "Grafana" is Grafana here too.
        if normalize_field_value(finding.get("provider")) != "grafana":
            continue
        schema, application, key_field = (
            finding["alert_schema"],
            finding["application"],
            finding["key_field"],
        )
        rows.append(
            {
                "run_id": run_id,
                "alert_id": alert_id_of(schema, application, key_field),
                "alert_schema": schema,
                "application": application,
                "key_field": key_field,
                "component": finding.get("component"),
                "node_name": finding.get("node_name"),
                "message": _fit(finding.get("message")),
                "severity": finding.get("severity"),
                "rule_uid": _rule_uid(finding.get("alert_rule_url")),
                "rule_url": finding.get("alert_rule_url"),
                "problem_mask": _problem_mask(finding),
                "checked": finding.get("quality_state") in _CHECKED,
                "cycles": finding.get("cycles"),
                "events": finding["row_count"],
                "active_seconds": finding.get("active_seconds"),
                "first_seen": finding["first_seen"],
                "last_seen": finding["last_seen"],
            }
        )
    return rows


def write_icecream_alerts(db: Database, run_id: str, rows: list[dict[str, Any]]) -> None:
    """Replace the run's rows; the caller holds the transaction."""
    db.execute("DELETE FROM run_icecream_alerts WHERE run_id = :run_id", {"run_id": run_id})
    insert_rows(db, "run_icecream_alerts", COLUMNS, rows)


#: Completed runs with no row (the views show only completed runs). A withdrawn week is filled too:
#: the views hide it and a later publication shows it. A run with no Grafana alert never gets a
#: row, so it stays in this set and each pass looks at it again.
_UNFILLED: Final = (
    "FROM runs AS r WHERE r.status = 'completed' AND NOT EXISTS "
    "(SELECT 1 FROM run_icecream_alerts AS a WHERE a.run_id = r.run_id)"
)

#: What ``build_icecream_alerts`` reads of a finding that ``alert_findings`` keeps, under the same
#: names and in the same form (the rule ids are the comma-joined strings the run wrote). It is not
#: ``SELECT *``: that would load every alert document. ``cycles`` and ``active_seconds`` are not
#: stored, so the rows get NULL for them.
_STORED_FINDING: Final = (
    "alert_schema, application, key_field, component, node_name, message, severity, provider, "
    "alert_rule_url, core_rule_ids, readiness_rule_ids, fire_pattern, quality_state, row_count, "
    "first_seen, last_seen"
)


def backfill_icecream_alerts(db: Database, *, batch_runs: int = 20) -> int:
    """Fill the rows of each completed run that has none from its stored findings; return how many
    runs got rows. One transaction for each run, so a failure keeps the runs before it and a
    repeat starts after them. ``batch_runs`` is how many runs one look for work names."""
    if batch_runs < 1:
        raise ValueError("batch_runs must be at least 1")
    # repositories imports this module for persist_run, so the lock comes in here.
    from .repositories import _lock_persistence

    filled, after = 0, ""
    while True:
        with db.transaction():
            # Keyed by run_id, so a run that gets no row is not asked for again.
            run_ids = [
                row["run_id"]
                for row in db.query(
                    f"SELECT TOP (:batch) r.run_id {_UNFILLED} AND r.run_id > :after "
                    "ORDER BY r.run_id",
                    {"batch": batch_runs, "after": after},
                )
            ]
        for run_id in run_ids:
            with db.transaction():
                # Under the lock a run stores with, so a run stored again meanwhile (which wrote
                # its own rows) is seen as it is now.
                _lock_persistence(db)
                if not db.query_one(
                    f"SELECT 1 AS due {_UNFILLED} AND r.run_id = :run_id", {"run_id": run_id}
                ):
                    continue
                findings = db.query(
                    f"SELECT {_STORED_FINDING} FROM alert_findings WHERE run_id = :run_id",
                    {"run_id": run_id},
                )
                rows = build_icecream_alerts(run_id, findings)
                if rows:
                    write_icecream_alerts(db, run_id, rows)
                    filled += 1
                    log.info(
                        "icecream.backfilled",
                        "Filled {rows:,} Icecream rows of run {run}",
                        rows=len(rows),
                        run=run_id[:16],
                    )
        if len(run_ids) < batch_runs:
            return filled
        after = run_ids[-1]
