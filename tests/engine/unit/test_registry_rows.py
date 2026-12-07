"""The registry built from SQL rows is the registry the file holds.

``registry_from_rows`` is pure: it never imports SQL, so these tests pass rows as plain
dicts. The operations package has no tests directory of its own; its registry tests live
beside ``test_registry.py``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from alerts_bi_operations.registry import (
    LoadedRegistry,
    RegistryError,
    registry_from_rows,
    select_team,
    snapshot_team_entry,
    validate_registry,
)

NOW = datetime(2026, 12, 2, 9, 0, 0)


def team_row(team_id: str = "team-a", **overrides: Any) -> dict[str, Any]:
    return {
        "team_id": team_id,
        "display_name": team_id.title(),
        "name_key": team_id,
        "weekly_enabled": False,
        "v1_rule_effort_days": None,
        "panels": "null",
        "version": 1,
        "created_at": None,
        "updated_at": NOW,
        "updated_by": "import",
        **overrides,
    }


def operator_row(team_id: str, schema: str, position: int, operator: str) -> dict[str, Any]:
    return {"team_id": team_id, "schema": schema, "position": position, "operator": operator}


def one(**overrides: Any) -> LoadedRegistry:
    return registry_from_rows(
        [team_row(**overrides)],
        [operator_row("team-a", "v1", 0, "op-a")],
        [],
    )


def test_a_team_without_operators_is_left_out() -> None:
    loaded = registry_from_rows(
        [team_row("team-a"), team_row("team-b")],
        [operator_row("team-b", "v2", 0, "op-b")],
        [],
    )
    assert [t.team_id for t in loaded.teams] == ["team-b"]
    assert [t["team_id"] for t in loaded.registry["teams"]] == ["team-b"]
    with pytest.raises(RegistryError, match="team-a"):
        select_team(loaded, "team-a")


def test_empty_tables_are_valid() -> None:
    loaded = registry_from_rows([], [], [])
    assert loaded.teams == ()
    assert loaded.registry_version == "db"
    assert loaded.file_path is None


def test_a_team_with_no_operator_is_left_out_but_still_checked() -> None:
    panel = {"panel_id": "p", "schema": "v1", "sql": "SELECT 1"}
    with pytest.raises(RegistryError, match="duplicate panel_id"):
        registry_from_rows([team_row(panels=json.dumps([panel, panel]))], [], [])


def test_one_operator_raw_has_no_v2_operators_key() -> None:
    loaded = registry_from_rows(
        [team_row()],
        [operator_row("team-a", "v1", 0, "op-a"), operator_row("team-a", "v2", 0, "V")],
        [],
    )
    team = loaded.teams[0]
    assert team.raw == {
        "team_id": "team-a",
        "display_name": "Team-A",
        "v1_operators": ["op-a"],
        "v2_operator": "V",
    }
    assert team.v2_operators == ("V",) and team.v2_operator == "V"


def test_two_operators_raw_has_both_keys() -> None:
    loaded = registry_from_rows(
        [team_row()],
        [
            operator_row("team-a", "v2", 1, "second"),
            operator_row("team-a", "v2", 0, "first"),
            operator_row("team-a", "v1", 0, "op-a"),
        ],
        [],
    )
    team = loaded.teams[0]
    assert team.raw is not None
    assert team.raw["v2_operator"] == "first"
    assert team.raw["v2_operators"] == ["first", "second"]
    assert team.v2_operators == ("first", "second") and team.v2_operator == "first"


@pytest.mark.parametrize("position", [0, 1, 2])
def test_every_v2_operator_must_not_be_empty(position: int) -> None:
    # The file schema checks only v2_operator, the first; the rest are held to its minLength here.
    names = ["a", "b", "c"]
    names[position] = ""
    rows = [operator_row("team-a", "v2", i, name) for i, name in enumerate(names)]
    with pytest.raises(RegistryError, match=f"team-a/v2_operators/{position} must not be empty"):
        registry_from_rows([team_row()], rows, [])


def test_the_import_refuses_an_empty_second_v2_operator_and_writes_nothing() -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from alerts_bi_operations.registry import TeamEntry
    from src.engine.db.teams import import_registry

    team = TeamEntry.from_dict(
        {
            "team_id": "team-a",
            "display_name": "Team A",
            "v1_operators": [],
            "v2_operator": "a",
            "v2_operators": ["a", ""],
        }
    )
    loaded = LoadedRegistry({"teams": []}, "x", "0" * 64, None, (team,))
    writes: list[str] = []
    db = SimpleNamespace(
        transaction=nullcontext,
        query_one=lambda _sql: {"n": 0},
        execute_many=lambda sql, _rows: writes.append(sql),
    )

    with pytest.raises(RegistryError, match="v2_operators/1 must not be empty"):
        import_registry(db, loaded, actor="import")  # type: ignore[arg-type]
    assert not writes


def test_no_v2_operator_reads_as_null_and_none() -> None:
    team = one().teams[0]
    assert team.raw is not None and team.raw["v2_operator"] is None
    assert team.v2_operators == () and team.v2_operator is None


def test_operators_keep_case_order_and_duplicates() -> None:
    rows = [
        operator_row("team-a", "v1", position, name)
        for position, name in enumerate(["Kafka-A", "kafka-a", "Kafka-A"])
    ]
    loaded = registry_from_rows([team_row()], list(reversed(rows)), [])
    assert loaded.teams[0].v1_operators == ("Kafka-A", "kafka-a", "Kafka-A")


def test_the_row_columns_become_the_files_fields() -> None:
    panel = {"panel_id": "p", "schema": "v1", "sql": "SELECT 1", "variables": []}
    loaded = registry_from_rows(
        [
            team_row(
                weekly_enabled=True,
                v1_rule_effort_days=3.0,
                panels=json.dumps([panel]),
                version=4,
                created_at=NOW,
            )
        ],
        [operator_row("team-a", "v1", 0, "op-a")],
        [],
    )
    team = loaded.teams[0]
    assert team.raw == {
        "team_id": "team-a",
        "weekly_review": {"enabled": True},
        "display_name": "Team-A",
        "v1_operators": ["op-a"],
        "v2_operator": None,
        "panels": [panel],
        # FLOAT reads back 3.0; the file says 3, and json.dumps tells them apart.
        "planning": {"v1_rule_effort_days": 3},
    }
    assert json.dumps(team.raw["planning"]) == '{"v1_rule_effort_days": 3}'
    assert team.weekly_review and team.v1_rule_effort_days == 3
    # DATETIME2 comes back naive and holds UTC; the team says so.
    assert team.version == 4 and team.created_at == NOW.replace(tzinfo=UTC)
    assert team.panels[0].panel_id == "p"


def test_entry_sha256_hashes_the_sorted_compact_entry() -> None:
    loaded = one()
    expected = hashlib.sha256(
        b'{"display_name":"Team-A","team_id":"team-a","v1_operators":["op-a"],"v2_operator":null}'
    ).hexdigest()
    assert loaded.entry_sha256("team-a") == expected
    with pytest.raises(RegistryError):
        loaded.entry_sha256("unknown")


def test_entry_sha256_does_not_depend_on_key_order_or_whitespace() -> None:
    document = {
        "registry_version": "x",
        "teams": [
            {"v2_operator": None, "v1_operators": ["a"], "display_name": "A", "team_id": "a"}
        ],
    }
    teams = validate_registry(document)
    loaded = LoadedRegistry(document, "x", "0" * 64, None, teams)
    assert (
        loaded.entry_sha256("a")
        == hashlib.sha256(
            b'{"display_name":"A","team_id":"a","v1_operators":["a"],"v2_operator":null}'
        ).hexdigest()
    )


def test_version_of_is_the_row_version_or_else_the_registry_version() -> None:
    assert one(version=7).version_of("team-a") == "7"
    document = {
        "registry_version": "2026-10-01.1",
        "teams": [
            {"team_id": "a", "display_name": "A", "v1_operators": ["a"], "v2_operator": None}
        ],
    }
    from_file = LoadedRegistry(
        document, "2026-10-01.1", "0" * 64, None, validate_registry(document)
    )
    assert from_file.version_of("a") == "2026-10-01.1"


def test_the_snapshot_of_a_one_operator_team_is_the_files_text() -> None:
    team = one().teams[0]
    assert snapshot_team_entry(team) == (
        '{"team_id":"team-a","display_name":"Team-A","v1_operators":["op-a"],"v2_operator":null}'
    )


def test_panels_null_or_none_is_a_missing_key_and_an_empty_list_is_kept() -> None:
    def panels_of(value: str | None) -> dict[str, Any]:
        raw = one(panels=value).teams[0].raw
        assert raw is not None
        return raw

    assert "panels" not in panels_of("null") and "panels" not in panels_of(None)
    assert panels_of("[]")["panels"] == []
