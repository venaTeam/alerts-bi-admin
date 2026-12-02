"""The team registry in SQL: read it as the registry file's entries, import the file once.

Tables are migration 023. ``[schema]`` is bracketed because SCHEMA is a T-SQL reserved word.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime

from alerts_bi_operations.registry import (
    LoadedRegistry,
    entry_document,
    registry_from_rows,
    snapshot_team_entry,
)
from alerts_bi_shared.db.connection import Database
from alerts_bi_shared.hashing import compact_json

__all__ = [
    "TeamNameClash",
    "TeamsAlreadyImported",
    "TeamsImportRefused",
    "import_registry",
    "load_registry_from_db",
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


def import_registry(db: Database, loaded: LoadedRegistry, *, actor: str) -> int:
    """Write every team of the file into SQL, once. All or nothing; returns the team count."""
    # Computed here, not left to the column's collation: the check must not depend on it.
    by_key: dict[str, list[str]] = defaultdict(list)
    for team in loaded.teams:
        by_key[team.display_name.strip().lower()].append(team.display_name)
    clashes = tuple(name for names in by_key.values() if len(names) > 1 for name in names)

    now = datetime.now(UTC).replace(tzinfo=None)
    teams, operators, changes = [], [], []
    for team in loaded.teams:
        document = entry_document(team)
        teams.append(
            {
                "team_id": team.team_id,
                "display_name": team.display_name,
                "name_key": team.display_name.strip().lower(),
                "weekly_enabled": team.weekly_review,
                "days": team.v1_rule_effort_days,
                "panels": compact_json(document.get("panels", [])),
                "now": now,
                "actor": actor,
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
        if row is not None and row["n"]:
            raise TeamsAlreadyImported
        if clashes:
            raise TeamNameClash(clashes)
        db.execute_many(
            "INSERT INTO teams (team_id, display_name, name_key, weekly_enabled, "
            "v1_rule_effort_days, panels, version, created_at, updated_at, updated_by) VALUES "
            "(:team_id, :display_name, :name_key, :weekly_enabled, :days, :panels, 1, NULL, "
            ":now, :actor)",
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
