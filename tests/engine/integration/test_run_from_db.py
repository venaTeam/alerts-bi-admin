"""A run reads its team from SQL: a hash per team, and a team may have several v2 operators.

Real SQL Server (``alerts_bi_test``) and the mock Elasticsearch. Every test starts from a
fresh database holding the packaged mock registry, imported once.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from alerts_bi_operations.registry import LoadedRegistry, select_team
from alerts_bi_operations.review.publication import publish_run
from alerts_bi_shared.db.connection import Database, connect
from alerts_bi_shared.window import build_run_window
from src.cli import main
from src.engine.api import jobs
from src.engine.api.schemas import RunRequest
from src.engine.config import ApiSettings, load_config
from src.engine.db.migrate import reset_test_database
from src.engine.db.repositories import persist_run
from src.engine.db.teams import load_registry_from_db
from src.engine.es.client import EsClient
from src.engine.es.reader import read_schema, read_team_alerts
from src.engine.run.orchestrator import compute_run_id, execute_run
from src.engine.run.streaming import analyze_team

from tests.helpers.teams import import_teams

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
#: The Monday the mock dataset's week ends on.
RUN_AT = datetime(2026, 8, 24, tzinfo=UTC)
TEAM, OTHER = "checkout-api", "payments-core"
#: Another mock team's v2 operator, so the mock has alerts for both.
SECOND_V2 = "search-platform"


@pytest.fixture
def imported() -> LoadedRegistry:
    try:
        reset_test_database(CONFIG.sql, DB)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server is not reachable: {exc}")
    return import_teams(CONFIG.sql, DB)


@pytest.fixture
def db(imported: LoadedRegistry) -> Iterator[Database]:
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


def _add_second_v2(db: Database) -> None:
    db.execute("UPDATE teams SET version = version + 1 WHERE team_id = :t", {"t": TEAM})
    db.execute(
        "INSERT INTO team_operators (team_id, [schema], position, operator) "
        "VALUES (:t, 'v2', 1, :op)",
        {"t": TEAM, "op": SECOND_V2},
    )
    db.commit()


def _run_id(loaded: LoadedRegistry, team_id: str) -> str:
    window = build_run_window(RUN_AT)
    return compute_run_id(
        team_id=team_id,
        run_at=window.run_at,
        window_start=window.window_start,
        registry_sha256=loaded.entry_sha256(team_id),
        model_version=None,
    )


def test_run_reads_team_from_db(
    imported: LoadedRegistry, es_client: EsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_REGISTRY_PATH", "")
    command = ["run", "--team", TEAM, "--database", DB, "--no-llm"]
    assert main([*command, "--run-at", "2026-08-24T00:00:00Z"]) == 0
    with connect(CONFIG.sql, DB) as db:
        row = db.query_one(
            "SELECT registry_sha256, registry_version FROM runs WHERE team_id = :t", {"t": TEAM}
        )
    assert row is not None
    assert row["registry_sha256"] == imported.entry_sha256(TEAM)
    # The team's own version, not the file's registry_version: the run read SQL.
    assert row["registry_version"] == "1"


def test_edit_changes_only_that_team(db: Database) -> None:
    before = load_registry_from_db(db)
    _add_second_v2(db)
    after = load_registry_from_db(db)
    assert _run_id(after, TEAM) != _run_id(before, TEAM)
    assert _run_id(after, OTHER) == _run_id(before, OTHER)
    assert (after.version_of(TEAM), after.version_of(OTHER)) == ("2", "1")


def test_two_v2_operators(db: Database, es_client: EsClient) -> None:
    _add_second_v2(db)
    team = select_team(load_registry_from_db(db), TEAM)
    assert team.v2_operators == (TEAM, SECOND_V2)
    window = build_run_window(RUN_AT)
    alone = [len(read_schema(es_client, "v2", [op], window).rows) for op in team.v2_operators]
    assert all(alone), "the mock must hold v2 alerts of both operators"
    assert len(read_team_alerts(es_client, team, window)["v2"].rows) == sum(alone)
    assert analyze_team(es_client, team, window)["v2"].row_count == sum(alone)


def test_snapshot_keeps_first_v2_operator(db: Database, es_client: EsClient) -> None:
    _add_second_v2(db)
    payload, summary = execute_run(
        team_id=TEAM,
        run_at=RUN_AT,
        config=CONFIG,
        es_client=es_client,
        llm_client=None,
        llm_disabled_reason="off",
        db=db,
    )
    persist_run(db, payload)
    publish_run(db, summary.run_id)
    snapshot = json.loads(payload.run["registry_entry_snapshot"])
    assert snapshot["v2_operator"] == TEAM
    assert snapshot["v2_operators"] == [TEAM, SECOND_V2]
    row = db.query_one(
        "SELECT v2_operator FROM portal_reviews WHERE run_id = :r", {"r": summary.run_id}
    )
    assert row is not None and row["v2_operator"] == TEAM


def test_job_from_file_hash_is_refused(
    imported: LoadedRegistry, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = ApiSettings(CONFIG, database=DB)
    body = RunRequest(team=TEAM, run_at=RUN_AT, llm="off")
    row = jobs.submit_job(settings, body, uuid4().hex)
    with connect(CONFIG.sql, DB) as db:
        # A job submitted before the switch stored the whole file's hash.
        db.execute(
            "UPDATE run_jobs SET registry_sha256 = :h WHERE job_id = :id",
            {"h": imported.file_sha256, "id": row["job_id"]},
        )
        db.commit()

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a job under a whole-file hash must be refused before the engine runs")

    monkeypatch.setattr(jobs, "execute_request", unexpected)
    assert jobs.work_once(settings)
    with connect(CONFIG.sql, DB) as db:
        assert jobs.get_job(db, row["job_id"])["status"] == "failed"
    assert "Registry changed since submission" in capsys.readouterr().err
