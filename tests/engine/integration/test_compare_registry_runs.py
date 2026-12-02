"""A run from the teams in SQL equals the same run from the registry file.

Real SQL Server (``alerts_bi_test``) and the mock Elasticsearch. Each test that runs starts from a
fresh database holding the packaged mock registry, imported once.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from alerts_bi_operations.registry import DEFAULT_REGISTRY_PATH
from alerts_bi_shared.db.connection import connect
from scripts.compare_registry_runs import SHOWN, _differences, compare
from src.engine.config import load_config
from src.engine.db.migrate import reset_test_database
from src.engine.es.client import EsClient

from tests.helpers.teams import import_teams

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
TEAM = "checkout-api"
#: Two consecutive weeks of the mock dataset, which ends 2026-08-25.
WEEKS = (datetime(2026, 8, 24, tzinfo=UTC), datetime(2026, 8, 17, tzinfo=UTC))


@pytest.fixture
def imported() -> None:
    try:
        reset_test_database(CONFIG.sql, DB)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server is not reachable: {exc}")
    import_teams(CONFIG.sql, DB)
    client = EsClient(CONFIG.es)
    try:
        available = client.index_exists(CONFIG.es.v2_index)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"mock Elasticsearch is not reachable: {exc}")
    if not available:
        pytest.skip("mock Elasticsearch is missing the configured v2 index")


@pytest.mark.usefixtures("imported")
@pytest.mark.parametrize("run_at", WEEKS, ids=lambda at: at.date().isoformat())
def test_database_run_equals_file_run(run_at: datetime) -> None:
    assert compare(TEAM, run_at, registry_path=DEFAULT_REGISTRY_PATH, database=DB) == []
    # Equal empty weeks would prove nothing.
    with connect(CONFIG.sql, DB) as db:
        row = db.query_one("SELECT COUNT(*) AS n FROM alert_findings")
    assert row is not None and row["n"] > 0


@pytest.mark.usefixtures("imported")
def test_an_edited_team_is_reported() -> None:
    with connect(CONFIG.sql, DB) as db:
        db.execute("UPDATE teams SET version = version + 1 WHERE team_id = :t", {"t": TEAM})
        db.execute(
            "INSERT INTO team_operators (team_id, [schema], position, operator) "
            "VALUES (:t, 'v2', 1, 'search-platform')",
            {"t": TEAM},
        )
        db.commit()
    differences = compare(TEAM, WEEKS[0], registry_path=DEFAULT_REGISTRY_PATH, database=DB)
    assert any(line.startswith("run_id") for line in differences)
    assert any(line.startswith("alert_findings") for line in differences)


def test_differences_name_the_row_and_column() -> None:
    file_rows = [{"run_id": "a", "x": 1, "y": 2}, {"run_id": "a", "x": 3, "y": 4}]
    sql_rows = [{"run_id": "b", "x": 1, "y": 9}, {"run_id": "b", "x": 5, "y": 4}]
    assert _differences("t", file_rows, sql_rows, ()) == [
        "t row 0 y: file 2, SQL 9",
        "t row 1 x: file 3, SQL 5",
    ]
    assert _differences("t", file_rows, sql_rows, ("x", "y")) == []
    assert _differences("t", file_rows, sql_rows[:1], ()) == ["t: 2 rows from the file, 1 from SQL"]
    many = [{"x": n} for n in range(SHOWN + 3)]
    assert len(_differences("t", many, [{"x": -1}] * len(many), ())) == SHOWN + 1
