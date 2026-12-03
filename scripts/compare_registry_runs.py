"""Prove that a run from the teams in SQL equals the same run from the registry file.

It runs one team and week twice with ``--no-llm``, once with ``--registry <file>`` and once from
SQL, and compares what each run stored and exported: the alert findings, the daily metrics, the
daily rule counts, the rows Icecream reads and the three CSVs, row for row. The team must already
be in SQL (``alerts-bi-admin teams import --registry <file>``), unchanged.

Both runs are stored, as completed runs, in ``database``, so it must be the disposable test database
and ``compare`` refuses any other.

Left out on purpose:

* ``run_id`` in every table and CSV. A run's ID hashes the team's entry, so it is checked as its
  own line instead: equal IDs are what an unchanged import must give.
* ``runs.registry_version``. The file run stores the file's version, the SQL run the team's own
  version ("1" after an import), so the two always differ. It is checked against the version of
  the source each run was told to read, which also proves the SQL run did not read the file; two
  equal versions are reported, because that proof would then say nothing.
* ``runs.started_at`` and ``completed_at``, which are the wall clock.

A week in which the file run stored no findings or no daily rows is reported: two empty runs are
equal whatever the code does. The CSV headers are compared as well as their rows.

The two runs share ``database``. When their run IDs are equal the second replaces the first, so
each run is read back before the next one starts.
"""

from __future__ import annotations

import csv
import io
import os
import re
import tempfile
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from alerts_bi_operations.registry import load_registry
from alerts_bi_shared.db.connection import Database, connect
from src.cli import main
from src.engine.config import load_config
from src.engine.db.teams import load_registry_from_db

Rows = list[dict[str, Any]]

#: A table, how its rows are ordered, and the columns left out of the comparison.
TABLES = {
    "alert_findings": ("alert_schema, identity_hash", ()),
    "daily_metrics": ("alert_schema, snapshot_date", ()),
    "daily_rule_counts": ("alert_schema, snapshot_date, rule_id", ()),
    "run_icecream_alerts": ("alert_id", ()),
    "runs": ("run_id", ("registry_version", "started_at", "completed_at")),
}
CSV_FILES = ("daily_metrics.csv", "rule_counts.csv", "alert_worklist.csv")
#: A systematic fault shows in the first rows; a thousand lines of it help nobody.
SHOWN = 10


def _run(team_id: str, run_at: datetime, database: str, out: Path, registry: Path | None) -> str:
    """The CLI's own ``run``, as an operator types it; returns the run ID it printed."""
    argv = ["run", "--team", team_id, "--run-at", run_at.isoformat(), "--database", database]
    argv += ["--no-llm", "--out", str(out)]
    if registry:
        argv += ["--registry", str(registry)]
    printed = io.StringIO()
    # An ADMIN_REGISTRY_PATH in the environment would force the file on the SQL run too.
    with redirect_stdout(printed), patch.dict(os.environ, {"ADMIN_REGISTRY_PATH": ""}):
        if main(argv) != 0:
            raise RuntimeError(f"the run for {team_id} failed ({'file' if registry else 'SQL'})")
    found = re.search(r"^run_id:\s+(\w+)$", printed.getvalue(), re.MULTILINE)
    if found is None:
        raise RuntimeError("the run printed no run_id")
    return found.group(1)


def _stored(db: Database, run_id: str, out: Path) -> dict[str, Rows]:
    """Everything one run stored and exported, each table in a fixed order."""
    stored: dict[str, Rows] = {}
    for table, (order, _) in TABLES.items():
        stored[table] = db.query(
            f"SELECT * FROM {table} WHERE run_id = :run_id ORDER BY {order}", {"run_id": run_id}
        )
    for name in CSV_FILES:
        with (out / name).open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            stored[name] = list(reader)
            stored[f"{name} header"] = [{"columns": reader.fieldnames}]
    return stored


def _differences(
    name: str, file_rows: Rows, sql_rows: Rows, left_out: tuple[str, ...]
) -> list[str]:
    if len(file_rows) != len(sql_rows):
        return [f"{name}: {len(file_rows)} rows from the file, {len(sql_rows)} from SQL"]
    skipped = {"run_id", *left_out}
    found = []
    for index, (a, b) in enumerate(zip(file_rows, sql_rows, strict=True)):
        if a.keys() != b.keys():
            found.append(f"{name} row {index}: columns {sorted(a.keys() ^ b.keys())} in one only")
            continue
        for column in sorted(a.keys() - skipped):
            if a[column] != b[column]:
                found.append(f"{name} row {index} {column}: file {a[column]!r}, SQL {b[column]!r}")
    return found[:SHOWN] + (
        [f"{name}: and {len(found) - SHOWN} more"] if len(found) > SHOWN else []
    )


def compare(team_id: str, run_at: datetime, *, registry_path: Path, database: str) -> list[str]:
    """Run the week from ``registry_path`` and from SQL; return the differences, none if equal."""
    sql = load_config().sql
    if database != sql.test_database:
        raise ValueError(
            f"{database} is not the test database {sql.test_database}; refusing to run"
        )
    with tempfile.TemporaryDirectory() as file_out, tempfile.TemporaryDirectory() as sql_out:
        file_id = _run(team_id, run_at, database, Path(file_out), registry_path)
        with connect(sql, database) as db:
            from_file = _stored(db, file_id, Path(file_out))
        sql_id = _run(team_id, run_at, database, Path(sql_out), None)
        with connect(sql, database) as db:
            from_sql = _stored(db, sql_id, Path(sql_out))
            sql_version = load_registry_from_db(db).version_of(team_id)
    file_version = load_registry(registry_path).version_of(team_id)

    found = [] if file_id == sql_id else [f"run_id: file {file_id}, SQL {sql_id}"]
    found += [
        f"{table}: the file run stored no rows, so equal runs prove nothing"
        for table in ("alert_findings", "daily_metrics")
        if not from_file[table]
    ]
    for name, rows in from_file.items():
        left_out = TABLES[name][1] if name in TABLES else ()
        found += _differences(name, rows, from_sql[name], left_out)
    if file_version == sql_version:
        found.append(
            f"runs registry_version: the file and SQL both say {file_version!r}, so it cannot "
            "show that the SQL run read SQL"
        )
    for source, run, expected in (
        ("file", from_file["runs"], file_version),
        ("SQL", from_sql["runs"], sql_version),
    ):
        if run[0]["registry_version"] != expected:
            found.append(
                f"runs registry_version: the {source} run stored {run[0]['registry_version']!r}, "
                f"its source says {expected!r}"
            )
    return found
