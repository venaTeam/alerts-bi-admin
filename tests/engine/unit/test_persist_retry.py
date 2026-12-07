"""persist_run stores the run again when the SQL connection died while the model ran."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from src.engine.db import repositories
from src.engine.db.repositories import PersistencePayload, persist_run


def _failing(monkeypatch: pytest.MonkeyPatch, *, invalidated: bool) -> list[Any]:
    calls: list[Any] = []

    def fake(db: Any, payload: PersistencePayload) -> None:
        calls.append(payload)
        if len(calls) == 1:
            raise DBAPIError("stmt", {}, Exception("dead"), connection_invalidated=invalidated)

    monkeypatch.setattr(repositories, "_persist_run", fake)
    return calls


def test_a_dead_connection_is_retried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _failing(monkeypatch, invalidated=True)
    persist_run(None, PersistencePayload(run={"run_id": "1" * 64}))  # type: ignore[arg-type]
    assert len(calls) == 2


def test_any_other_sql_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _failing(monkeypatch, invalidated=False)
    with pytest.raises(DBAPIError):
        persist_run(None, PersistencePayload(run={"run_id": "1" * 64}))  # type: ignore[arg-type]
    assert len(calls) == 1
