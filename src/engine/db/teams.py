"""The team registry in SQL: read it as the registry file's entries, import the file once.

Tables are migration 023. ``[schema]`` is bracketed because SCHEMA is a T-SQL reserved word.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from alerts_bi_operations.registry import (
    LoadedRegistry,
    entry_document,
    load_registry,
    registry_from_rows,
    snapshot_team_entry,
)
from alerts_bi_shared.db.connection import Database
from alerts_bi_shared.hashing import compact_json

__all__ = [
    "TeamNameClash",
    "TeamNotStorable",
    "TeamsAlreadyImported",
    "TeamsImportRefused",
    "import_registry",
    "load_registry_from_db",
    "load_team_registry",
]


class TeamsImportRefused(Exception):
    """The import was refused and nothing was written."""


class TeamsAlreadyImported(TeamsImportRefused):
    def __init__(self) -> None:
        super().__init__("the teams table already has rows; the file is imported only once")


class TeamNameClash(TeamsImportRefused):
    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names
        listed = ", ".join(f'"{name}"' for name in names)
        super().__init__(f"team names clash when case and surrounding spaces are ignored: {listed}")


class TeamNotStorable(TeamsImportRefused):
    """The tables would read a team back different from its file entry."""

    def __init__(self, problems: dict[str, tuple[str, ...]]) -> None:
        self.problems = problems
        listed = "; ".join(f'"{team}" ({", ".join(keys)})' for team, keys in problems.items())
        super().__init__(
            f"the tables would read these teams back different from the file: {listed}. "
            "Weekly review off is a missing weekly_review, planning needs "
            "v1_rule_effort_days, and effort days are written without a trailing .0"
        )


def load_registry_from_db(db: Database) -> LoadedRegistry:
    return registry_from_rows(
        db.query(
            "SELECT team_id, display_name, name_key, weekly_enabled, v1_rule_effort_days, "
            "panels, version, created_at, updated_at, updated_by FROM teams ORDER BY team_id"
        ),
        db.query(
            "SELECT team_id, [schema], position, operator FROM team_operators "
            "ORDER BY team_id, [schema], position"
        ),
        db.query(
            "SELECT team_id, position, folder_uid, url FROM team_folders ORDER BY team_id, position"
        ),
    )


def load_team_registry(db: Database, path: str | None) -> LoadedRegistry:
    """The file at ``path`` when one is named (``--registry`` forces it), else SQL's teams."""
    return load_registry(path) if path else load_registry_from_db(db)


def _canonical(value: Any) -> str:
    """The text ``LoadedRegistry.entry_sha256`` hashes, so equal text is an equal hash."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _differing_keys(file_entry: dict[str, Any], rebuilt: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        sorted(
            key
            for key in file_entry.keys() | rebuilt.keys()
            if (key in file_entry, _canonical(file_entry.get(key)))
            != (key in rebuilt, _canonical(rebuilt.get(key)))
        )
    )


def import_registry(
    db: Database, loaded: LoadedRegistry, *, actor: str, allow_existing: bool = False
) -> int:
    """Write every team of the file into SQL, once. All or nothing; returns the team count.

    ``allow_existing`` is for the local sample loader, which adds its own teams to a table that
    holds others. The unique name key still refuses a name that is taken.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    teams: list[dict[str, Any]] = []
    operators: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    for team in loaded.teams:
        document = entry_document(team)
        teams.append(
            {
                "team_id": team.team_id,
                "display_name": team.display_name,
                # Computed here, not left to the column's collation: the clash check must not
                # depend on it.
                "name_key": team.display_name.strip().lower(),
                "weekly_enabled": team.weekly_review,
                "v1_rule_effort_days": team.v1_rule_effort_days,
                # The column is NOT NULL: JSON null stands for a file entry with no panels.
                "panels": compact_json(document["panels"]) if "panels" in document else "null",
                "version": 1,
                "created_at": None,
                "updated_at": now,
                "updated_by": actor,
            }
        )
        for schema, names in (("v1", team.v1_operators), ("v2", team.v2_operators)):
            operators += [
                {"team_id": team.team_id, "schema": schema, "position": i, "operator": name}
                for i, name in enumerate(names)
            ]
        changes.append(
            {
                "team_id": team.team_id,
                "actor": actor,
                "now": now,
                "after": snapshot_team_entry(team),
            }
        )

    with db.transaction():
        row = db.query_one("SELECT COUNT(*) AS n FROM teams")
        if not allow_existing and row is not None and row["n"]:
            raise TeamsAlreadyImported
        by_key: dict[str, list[str]] = defaultdict(list)
        for team_row in teams:
            by_key[team_row["name_key"]].append(team_row["display_name"])
        if clashes := tuple(n for names in by_key.values() if len(names) > 1 for n in names):
            raise TeamNameClash(clashes)
        # Rebuild from exactly the rows about to be written: an entry the tables cannot hold
        # as spelled would change on its first read, and a second import is refused.
        rebuilt = {
            team.team_id: entry_document(team)
            for team in registry_from_rows(teams, operators, []).teams
        }
        problems = {
            team.team_id: keys
            for team in loaded.teams
            if (keys := _differing_keys(entry_document(team), rebuilt.get(team.team_id, {})))
        }
        if problems:
            raise TeamNotStorable(problems)
        db.execute_many(
            "INSERT INTO teams (team_id, display_name, name_key, weekly_enabled, "
            "v1_rule_effort_days, panels, version, created_at, updated_at, updated_by) VALUES "
            "(:team_id, :display_name, :name_key, :weekly_enabled, :v1_rule_effort_days, "
            ":panels, :version, :created_at, :updated_at, :updated_by)",
            teams,
        )
        db.execute_many(
            "INSERT INTO team_operators (team_id, [schema], position, operator) VALUES "
            "(:team_id, :schema, :position, :operator)",
            operators,
        )
        db.execute_many(
            "INSERT INTO team_changes (team_id, changed_by, changed_at, before, after) VALUES "
            "(:team_id, :actor, :now, NULL, :after)",
            changes,
        )
    return len(teams)
