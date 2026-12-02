"""Put a registry file's teams into SQL, where a run reads them (migration 023)."""

from __future__ import annotations

from pathlib import Path

from alerts_bi_operations.registry import DEFAULT_REGISTRY_PATH, LoadedRegistry, load_registry
from alerts_bi_shared.config.sql import SqlConfig
from alerts_bi_shared.db.connection import connect
from src.engine.db.teams import import_registry

__all__ = ["import_teams"]


def import_teams(
    sql: SqlConfig, database: str, path: Path | str = DEFAULT_REGISTRY_PATH
) -> LoadedRegistry:
    """Import ``path`` (the packaged mock registry by default) into empty team tables."""
    loaded = load_registry(path)
    with connect(sql, database) as db:
        import_registry(db, loaded, actor="test")
    return loaded
