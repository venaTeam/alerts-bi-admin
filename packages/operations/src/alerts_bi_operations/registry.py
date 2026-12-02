"""Team registry loading and validation (design section 3.1, flow step 1).

Ownership is supplied, never inferred. Validation completes before any Elasticsearch
query, because a registry mistake silently changes which alerts belong to a team and that
error is invisible in the output.
"""

from __future__ import annotations

import json
import unicodedata
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

from alerts_bi_shared.hashing import sha256_text
from jsonschema import Draft202012Validator

__all__ = [
    "DB_REGISTRY_VERSION",
    "DEFAULT_REGISTRY_PATH",
    "SCHEMA_PATH",
    "LoadedRegistry",
    "Panel",
    "PanelVariable",
    "RegistryError",
    "TeamEntry",
    "entry_document",
    "load_registry",
    "registry_from_rows",
    "select_team",
    "snapshot_team_entry",
    "validate_registry",
]

DEFAULT_REGISTRY_PATH = Path("config") / "teams.json"
#: The ``registry_version`` of a registry built from SQL; each team carries its own version.
DB_REGISTRY_VERSION = "db"
SCHEMA_PATH = files("alerts_bi_operations").joinpath("resources", "teams.schema.json")


class RegistryError(Exception):
    """Raised for any registry problem, before alerts are queried."""

    def __init__(self, message: str, details: list[str] | None = None) -> None:
        self.details = details or []
        if self.details:
            message = message + "\n  - " + "\n  - ".join(self.details)
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class PanelVariable:
    name: str
    type: str
    value: str | None = None
    values: list[str] | None = None
    multi: bool = False
    all_selected: bool = False

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> PanelVariable:
        return PanelVariable(
            name=raw["name"],
            type=raw["type"],
            value=raw.get("value"),
            values=list(raw["values"]) if isinstance(raw.get("values"), list) else None,
            multi=bool(raw.get("multi", False)),
            all_selected=bool(raw.get("all_selected", False)),
        )


@dataclass(frozen=True, slots=True)
class Panel:
    panel_id: str
    schema: str
    sql: str
    variables: tuple[PanelVariable, ...] = ()

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> Panel:
        return Panel(
            panel_id=raw["panel_id"],
            schema=raw["schema"],
            sql=raw["sql"],
            variables=tuple(PanelVariable.from_dict(v) for v in raw.get("variables", [])),
        )


@dataclass(frozen=True, slots=True)
class TeamEntry:
    team_id: str
    display_name: str
    v1_operators: tuple[str, ...]
    #: Usually one. The file holds at most one; only SQL rows carry more.
    v2_operators: tuple[str, ...]
    panels: tuple[Panel, ...] = ()
    #: Enrolled in the automatic weekly review (design section 7.11).
    weekly_review: bool = False
    #: Optional planning override: working days to rebuild one v1 alert rule in v2, used by
    #: the time-to-v2 estimate (team summary spec section 7.2). None means the default.
    v1_rule_effort_days: float | None = None
    #: The entry exactly as it appeared in the registry document, preserved so the stored
    #: snapshot is the supplied text rather than a re-serialization of our own model.
    raw: dict[str, Any] | None = None
    #: Edit counter of a team read from SQL; None for a team read from the file.
    version: int | None = None
    #: When the team was created in SQL (UTC); None for a team imported from the file.
    created_at: datetime | None = None

    @property
    def v2_operator(self) -> str | None:
        """The first v2 operator: what the snapshot readers and the file format know."""
        return self.v2_operators[0] if self.v2_operators else None

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> TeamEntry:
        v2_operators = raw.get("v2_operators") or (
            [] if raw["v2_operator"] is None else [raw["v2_operator"]]
        )
        return TeamEntry(
            team_id=raw["team_id"],
            display_name=raw["display_name"],
            v1_operators=tuple(raw["v1_operators"]),
            v2_operators=tuple(v2_operators),
            panels=tuple(Panel.from_dict(p) for p in raw.get("panels", [])),
            weekly_review=bool((raw.get("weekly_review") or {}).get("enabled", False)),
            v1_rule_effort_days=(raw.get("planning") or {}).get("v1_rule_effort_days"),
            raw=raw,
        )

    def panels_for(self, schema: str) -> list[Panel]:
        """Panels that can describe rows of one schema.

        A v2 panel cannot exclude a v1 row, so suppression is always evaluated within a
        schema.
        """
        return [panel for panel in self.panels if panel.schema == schema]


@dataclass(frozen=True, slots=True)
class LoadedRegistry:
    registry: dict[str, Any]
    registry_version: str
    #: SHA-256 of the complete registry document as read, covering entries for teams this
    #: run did not select.
    file_sha256: str
    #: None when the registry was built from SQL rows.
    file_path: Path | None
    teams: tuple[TeamEntry, ...]

    def entry_sha256(self, team_id: str) -> str:
        """Hash of one team's entry alone, so editing another team changes nothing here."""
        text = json.dumps(
            entry_document(select_team(self, team_id)),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return sha256_text(text)

    def version_of(self, team_id: str) -> str:
        """The team's own version when SQL gave it one, else the file's registry version."""
        team = select_team(self, team_id)
        return self.registry_version if team.version is None else str(team.version)


def validate_registry(
    document: Any, schema_path: Traversable = SCHEMA_PATH, *, require_operator: bool = True
) -> tuple[TeamEntry, ...]:
    """Validate against the checked-in JSON Schema plus the cross-entry rules.

    Team IDs must be unique and every entry needs a source operator (unless
    ``require_operator`` is off, for rows in SQL where a new team has none yet). Operator
    values may repeat within an entry and across teams; each run selects one team's mapping.
    """
    schema = json.loads(schema_path.read_bytes().decode("utf-8"))
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(document), key=lambda e: list(e.absolute_path))
    if errors:
        details = [
            f"{'/' + '/'.join(str(p) for p in e.absolute_path) if e.absolute_path else '/'} "
            f"{e.message}"
            for e in errors
        ]
        raise RegistryError(f"registry does not match {schema_path}", details)

    problems: list[str] = []
    seen_team_ids: set[str] = set()
    entries: list[TeamEntry] = []

    for raw_team in document["teams"]:
        team = TeamEntry.from_dict(raw_team)
        entries.append(team)

        if team.team_id != team.team_id.strip():
            problems.append(f'team_id "{team.team_id}" must not have surrounding whitespace')
        if any(unicodedata.category(char) in ("Cc", "Cs") for char in team.team_id):
            problems.append("team_id must not contain control characters or Unicode surrogates")
        elif len(team.team_id.encode("utf-16-le")) // 2 > 128:
            problems.append("team_id exceeds SQL storage limit of 128 UTF-16 code units")

        if team.team_id in seen_team_ids:
            problems.append(f'duplicate team_id "{team.team_id}"')
        seen_team_ids.add(team.team_id)

        # "At least one source operator must exist": an entry with neither cannot be
        # queried at all, and silently returning zero alerts would read as a clean team.
        if require_operator and not team.v1_operators and team.v2_operator is None:
            problems.append(
                f'team "{team.team_id}" has no source operator: '
                "v1_operators is empty and v2_operator is null"
            )

        panel_ids: set[str] = set()
        for panel in team.panels:
            if panel.panel_id in panel_ids:
                problems.append(f'team "{team.team_id}" has duplicate panel_id "{panel.panel_id}"')
            panel_ids.add(panel.panel_id)

            variable_names: set[str] = set()
            for variable in panel.variables:
                if variable.name in variable_names:
                    problems.append(
                        f'panel "{panel.panel_id}" of team "{team.team_id}" defines '
                        f'variable "{variable.name}" twice'
                    )
                variable_names.add(variable.name)
                if variable.type in ("constant", "interval") and variable.value is None:
                    problems.append(
                        f'panel "{panel.panel_id}" variable "{variable.name}" is '
                        f'{variable.type} but has no "value"'
                    )
                if variable.type == "custom" and variable.values is None:
                    problems.append(
                        f'panel "{panel.panel_id}" variable "{variable.name}" is custom '
                        'but has no "values"'
                    )

    if problems:
        raise RegistryError("registry validation failed", problems)
    return tuple(entries)


def load_registry(
    file_path: Path | str = DEFAULT_REGISTRY_PATH,
    schema_path: Traversable = SCHEMA_PATH,
) -> LoadedRegistry:
    """Read, hash and validate the registry document.

    The hash covers the complete file BYTES rather than the parsed object, so a run can
    prove exactly which document it used - including the entries for teams it did not
    select. Bytes are decoded explicitly rather than read through universal-newline
    translation, which would silently change the hash on a CRLF checkout.
    """
    path = Path(file_path)
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise RegistryError(f"cannot read registry at {path.as_posix()}: {exc}") from exc

    raw_text = raw_bytes.decode("utf-8")
    try:
        document = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RegistryError(f"registry at {path.as_posix()} is not valid JSON: {exc}") from exc

    teams = validate_registry(document, schema_path)
    return LoadedRegistry(
        registry=document,
        registry_version=document["registry_version"],
        file_sha256=sha256_text(raw_text),
        file_path=path,
        teams=teams,
    )


def registry_from_rows(
    teams: Sequence[Mapping[str, Any]],
    operators: Sequence[Mapping[str, Any]],
    folders: Sequence[Mapping[str, Any]],
) -> LoadedRegistry:
    """The registry the SQL tables hold, shaped exactly like the file's.

    Each team's ``raw`` is the entry the file would hold, so its hash and snapshot do not
    change when a team moves from file to SQL. A team without an operator is left out (it
    cannot be queried), though it is still validated. ``folders`` belong to no field of the
    file's entry and are not carried.

    The columns hold only some spellings. Weekly review off is a missing ``weekly_review``
    (the file's usual spelling, and the schema's "absent means false"), so an explicit
    ``{"enabled": false}`` is not rebuilt. ``panels`` is the JSON text of the file's array;
    ``[]`` is an empty list, and JSON ``null`` (the column is NOT NULL) or None is a missing
    key. A NULL effort is a missing ``planning``. The import checks, before it writes, that
    every team rebuilds equal to its file entry.

    The pinned file schema has no ``v2_operators``, so the schema check runs on the
    file-shaped entries and the entries themselves keep the list.
    """
    operator_lists: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for row in operators:
        operator_lists[(row["team_id"], row["schema"])].append((row["position"], row["operator"]))

    entries: list[dict[str, Any]] = []
    for row in teams:
        v1, v2 = (
            [name for _, name in sorted(operator_lists[(row["team_id"], schema)])]
            for schema in ("v1", "v2")
        )
        entry: dict[str, Any] = {"team_id": row["team_id"]}
        if row["weekly_enabled"]:
            entry["weekly_review"] = {"enabled": True}
        entry |= {
            "display_name": row["display_name"],
            "v1_operators": v1,
            "v2_operator": v2[0] if v2 else None,
        }
        if len(v2) > 1:
            entry["v2_operators"] = v2
        panels = None if row["panels"] is None else json.loads(row["panels"])
        if panels is not None:
            entry["panels"] = panels
        days = row["v1_rule_effort_days"]
        if days is not None:
            # FLOAT reads back 3.0 for a file's 3; whole numbers keep the file's spelling.
            entry["planning"] = {
                "v1_rule_effort_days": int(days) if float(days).is_integer() else days
            }
        entries.append(entry)

    document: dict[str, Any] = {"registry_version": DB_REGISTRY_VERSION, "teams": []}
    # The schema check below sees only the first v2 operator; hold the rest to its minLength.
    if empty := [
        f"/teams/{e['team_id']}/v2_operators/{i} must not be empty"
        for e in entries
        for i, name in enumerate(e.get("v2_operators", ()))
        if not name
    ]:
        raise RegistryError("registry validation failed", empty)
    if entries:
        validate_registry(
            {
                **document,
                "teams": [{k: v for k, v in e.items() if k != "v2_operators"} for e in entries],
            },
            require_operator=False,
        )
    kept = [
        replace(
            TeamEntry.from_dict(entry),
            version=row["version"],
            # DATETIME2 comes back naive and holds UTC; say so, so no reader guesses local time.
            created_at=None if row["created_at"] is None else row["created_at"].replace(tzinfo=UTC),
        )
        for entry, row in zip(entries, teams, strict=True)
        if entry["v1_operators"] or entry["v2_operator"] is not None
    ]
    document["teams"] = [team.raw for team in kept]
    return LoadedRegistry(
        registry=document,
        registry_version=DB_REGISTRY_VERSION,
        file_sha256=sha256_text(
            json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        ),
        file_path=None,
        teams=tuple(kept),
    )


def select_team(loaded: LoadedRegistry, team_id: str) -> TeamEntry:
    """Select exactly one team. A run never defaults to all teams (design section 6)."""
    for team in loaded.teams:
        if team.team_id == team_id:
            return team
    known = ", ".join(sorted(t.team_id for t in loaded.teams))
    raise RegistryError(f'team "{team_id}" is not in the registry. Known teams: {known}')


def snapshot_team_entry(team: TeamEntry) -> str:
    """Immutable snapshot of the selected entry, stored with the run.

    Serialized compactly and without ASCII escaping so the stored text is byte-identical
    to what the superseded JavaScript implementation stored, which keeps run records
    comparable across the port.
    """
    return json.dumps(entry_document(team), separators=(",", ":"), ensure_ascii=False)


def entry_document(team: TeamEntry) -> dict[str, Any]:
    """The entry as the registry document holds it: the supplied text's fields, else rebuilt."""
    return team.raw if team.raw is not None else _entry_to_dict(team)


def _entry_to_dict(team: TeamEntry) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "team_id": team.team_id,
        "display_name": team.display_name,
        "v1_operators": list(team.v1_operators),
        "v2_operator": team.v2_operator,
    }
    if len(team.v2_operators) > 1:
        entry["v2_operators"] = list(team.v2_operators)
    if team.panels:
        entry["panels"] = [
            {"panel_id": p.panel_id, "schema": p.schema, "sql": p.sql} for p in team.panels
        ]
    return entry
