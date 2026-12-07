"""A run from the teams in SQL equals the same run from the registry file.

Real SQL Server (``alerts_bi_test``) and the mock Elasticsearch. Each test that runs starts from a
fresh database holding the packaged mock registry, imported once.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alerts_bi_operations.registry import DEFAULT_REGISTRY_PATH
from alerts_bi_shared.db.connection import connect
from scripts.compare_registry_runs import compare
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


@pytest.mark.usefixtures("imported")
def test_an_empty_week_is_reported() -> None:
    before_the_mock = datetime(2026, 1, 5, tzinfo=UTC)
    differences = compare(TEAM, before_the_mock, registry_path=DEFAULT_REGISTRY_PATH, database=DB)
    assert differences == [
        "alert_findings: the file run stored no rows, so equal runs prove nothing"
    ]


@pytest.mark.usefixtures("imported")
def test_equal_versions_are_reported(tmp_path: Path) -> None:
    # The team in SQL is at version 1; a file that also says 1 cannot show which one a run read.
    document = json.loads(Path(DEFAULT_REGISTRY_PATH).read_text(encoding="utf-8"))
    document["registry_version"] = "1"
    registry = tmp_path / "teams.json"
    registry.write_text(json.dumps(document), encoding="utf-8")
    differences = compare(TEAM, WEEKS[0], registry_path=registry, database=DB)
    assert [line for line in differences if "both say" in line]
