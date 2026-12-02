"""A checkpoint saved in an older format is discarded and the week is read again.

Real SQL Server (``alerts_bi_test``) and the mock Elasticsearch. The format is part of both
the checkpoint's key and its source hash, so an old payload (without the cycle facts) is
never decoded, and it is not an input of the run's identity.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from alerts_bi_shared.db.connection import Database, connect
from src.engine.config import load_config
from src.engine.db.migrate import reset_test_database
from src.engine.es.client import EsClient
from src.engine.run import checkpoint
from src.engine.run.orchestrator import execute_run
from src.engine.run.streaming import analyze_team

from tests.helpers.teams import import_teams

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
RUN_AT = datetime(2026, 8, 24, tzinfo=UTC)
TEAM = "checkout-api"


@pytest.fixture
def db() -> Iterator[Database]:
    try:
        reset_test_database(CONFIG.sql, DB)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server is not reachable: {exc}")
    import_teams(CONFIG.sql, DB)
    with connect(CONFIG.sql, DB) as connection:
        yield connection


@pytest.fixture(scope="module")
def es_client() -> EsClient:
    client = EsClient(CONFIG.es)
    try:
        available = client.index_exists(CONFIG.es.v2_index)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"mock Elasticsearch is not reachable: {exc}")
    if not available:
        pytest.skip("mock Elasticsearch is missing the configured v2 index")
    return client


def _run(
    db: Database, es_client: EsClient, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, list[Any]]:
    """Resume-capable run; returns its id and every analysis it read from Elasticsearch."""
    scans: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        scans.append(args)
        return analyze_team(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("src.engine.run.orchestrator.analyze_team", spy)
        _, summary = execute_run(
            team_id=TEAM,
            run_at=RUN_AT,
            config=CONFIG,
            es_client=es_client,
            llm_client=None,
            llm_disabled_reason="off",
            db=db,
            resume_analysis=True,
        )
    return summary.run_id, scans


def _formats(db: Database, run_id: str) -> list[int]:
    rows = db.query(
        "SELECT format_version FROM run_analysis_checkpoints WHERE run_id=:run", {"run": run_id}
    )
    return [int(row["format_version"]) for row in rows]


def test_a_format_1_checkpoint_is_discarded_and_the_week_is_read_again(
    db: Database, es_client: EsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert checkpoint.FORMAT == 2
    with monkeypatch.context() as old:
        old.setattr(checkpoint, "FORMAT", 1)
        run_id, scans = _run(db, es_client, monkeypatch)
        assert len(scans) == 1
        assert _formats(db, run_id) == [1]

    # A retry under the current format finds no usable checkpoint and reads the week again.
    again_id, scans = _run(db, es_client, monkeypatch)
    assert len(scans) == 1
    assert _formats(db, again_id) == [2]
    # The format is not an input of the run's identity.
    assert again_id == run_id

    # A second retry now resumes from the new checkpoint without reading Elasticsearch.
    resumed_id, scans = _run(db, es_client, monkeypatch)
    assert scans == []
    assert resumed_id == run_id
