"""The team registry in SQL: import the file once, read it back as the same entries.

Real SQL Server, ``alerts_bi_test``. Every test starts with empty team tables.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alerts_bi_operations.registry import load_registry, snapshot_team_entry, validate_registry
from alerts_bi_shared.db.connection import Database, connect
from sqlalchemy.exc import DBAPIError
from src.cli import main
from src.engine.config import load_config
from src.engine.db.migrate import reset_test_database
from src.engine.db.teams import (
    TeamNameClash,
    TeamNotStorable,
    TeamsAlreadyImported,
    import_registry,
    load_registry_from_db,
)
from src.summary import measurement_basis

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
ROOT = Path(__file__).resolve().parents[3]
FILES = [
    ROOT / "config" / "teams.json",
    ROOT / "test" / "fixtures" / "registry-javascript-mvp.json",
]
KAFKA = ["Kafka-A", "kafka-a", "Kafka-A"]


@pytest.fixture(scope="module")
def database() -> Iterator[str]:
    try:
        reset_test_database(CONFIG.sql, DB)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"SQL Server is not reachable: {exc}")
    yield DB


@pytest.fixture
def db(database: str) -> Iterator[Database]:
    with connect(CONFIG.sql, database) as connection:
        for table in ("team_operators", "team_folders", "teams", "team_changes"):
            connection.execute(f"DELETE FROM {table}")
        connection.commit()
        yield connection


def _file_with_kafka_teams(source: Path, target: Path) -> Path:
    """A registry file plus two teams that share one operator list, case variants and all."""
    document = json.loads(source.read_text(encoding="utf-8"))
    document["teams"] += [
        {
            "team_id": "kafka-one",
            "display_name": "Kafka One",
            "v1_operators": KAFKA,
            "v2_operator": None,
        },
        {
            "team_id": "kafka-two",
            "display_name": "Kafka Two",
            "v1_operators": ["Kafka-A"],
            "v2_operator": "Kafka-A",
            "planning": {"v1_rule_effort_days": 3},
        },
    ]
    target.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return target


def _file(target: Path, *teams: dict[str, Any]) -> Path:
    document = {"registry_version": "x", "teams": list(teams)}
    target.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return target


def _team(team_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "team_id": team_id,
        "display_name": f"Team {team_id}",
        "v1_operators": [team_id],
        "v2_operator": None,
        **fields,
    }


def _hash_of(entry: dict[str, Any]) -> str:
    text = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _count(db: Database, table: str) -> int:
    row = db.query_one(f"SELECT COUNT(*) AS n FROM {table}")
    assert row is not None
    return int(row["n"])


def _nothing_written(db: Database) -> None:
    assert [_count(db, t) for t in ("teams", "team_operators", "team_folders", "team_changes")] == [
        0,
        0,
        0,
        0,
    ]


@pytest.mark.parametrize("source", FILES, ids=lambda path: path.name)
def test_db_entry_equals_file_entry(db: Database, source: Path, tmp_path: Path) -> None:
    from_file = load_registry(_file_with_kafka_teams(source, tmp_path / "teams.json"))
    assert import_registry(db, from_file, actor="import") == len(from_file.teams)

    from_db = load_registry_from_db(db)

    assert from_db.registry_version == "db" and from_db.file_path is None
    assert {t.team_id for t in from_db.teams} == {t.team_id for t in from_file.teams}
    for team in from_file.teams:
        assert team.raw is not None
        loaded = next(t for t in from_db.teams if t.team_id == team.team_id)
        assert loaded.raw == team.raw
        assert from_db.entry_sha256(team.team_id) == _hash_of(team.raw)
        # The stored snapshot is text, and its key order is the file's.
        assert snapshot_team_entry(loaded) == snapshot_team_entry(team)
        assert loaded.v1_operators == team.v1_operators
        assert loaded.v2_operator == team.v2_operator
        assert loaded.weekly_review == team.weekly_review
        assert loaded.v1_rule_effort_days == team.v1_rule_effort_days
        assert from_db.version_of(team.team_id) == "1"
    kafka = next(t for t in from_db.teams if t.team_id == "kafka-one")
    assert kafka.v1_operators == tuple(KAFKA)
    assert next(t for t in from_db.teams if t.team_id == "kafka-two").v1_operators == ("Kafka-A",)


def test_the_import_writes_the_operators_in_the_tables_the_view_reads(
    db: Database, tmp_path: Path
) -> None:
    import_registry(
        db, load_registry(_file_with_kafka_teams(FILES[0], tmp_path / "t.json")), actor="import"
    )
    rows = db.query(
        "SELECT [schema], position, operator FROM icecream_team_operators "
        "WHERE team_id = N'kafka-one' ORDER BY [schema], position"
    )
    assert rows == [
        {"schema": "v1", "position": i, "operator": name} for i, name in enumerate(KAFKA)
    ]


def test_import_records_version_one_the_actor_and_the_first_change(
    db: Database, tmp_path: Path
) -> None:
    loaded = load_registry(_file_with_kafka_teams(FILES[0], tmp_path / "t.json"))
    import_registry(db, loaded, actor="import")

    teams = db.query("SELECT team_id, version, created_at, updated_by FROM teams")
    assert {(t["version"], t["created_at"], t["updated_by"]) for t in teams} == {
        (1, None, "import")
    }
    changes = db.query("SELECT team_id, changed_by, [before], after FROM team_changes")
    assert len(changes) == len(loaded.teams)
    for change, team in zip(
        sorted(changes, key=lambda c: c["team_id"]),
        sorted(loaded.teams, key=lambda t: t.team_id),
        strict=True,
    ):
        assert change["team_id"] == team.team_id
        assert change["changed_by"] == "import"
        assert change["before"] is None
        assert change["after"] == snapshot_team_entry(team)
    assert load_registry_from_db(db).teams[0].created_at is None


def test_import_refuses_second_import(db: Database, tmp_path: Path) -> None:
    loaded = load_registry(_file_with_kafka_teams(FILES[0], tmp_path / "t.json"))
    import_registry(db, loaded, actor="import")
    before = [_count(db, t) for t in ("teams", "team_operators", "team_changes")]

    with pytest.raises(TeamsAlreadyImported):
        import_registry(db, loaded, actor="import")

    assert [_count(db, t) for t in ("teams", "team_operators", "team_changes")] == before


def test_allow_existing_adds_teams_to_a_filled_table_and_the_default_still_refuses(
    db: Database, tmp_path: Path
) -> None:
    first = load_registry(_file(tmp_path / "a.json", _team("one")))
    second = load_registry(_file(tmp_path / "b.json", _team("two")))
    import_registry(db, first, actor="import")

    with pytest.raises(TeamsAlreadyImported):
        import_registry(db, second, actor="import")
    assert _count(db, "teams") == 1

    assert import_registry(db, second, actor="import", allow_existing=True) == 1
    assert {t.team_id for t in load_registry_from_db(db).teams} == {"one", "two"}


def test_allow_existing_still_refuses_a_taken_name(db: Database, tmp_path: Path) -> None:
    import_registry(db, load_registry(_file(tmp_path / "a.json", _team("one"))), actor="import")
    # A new team id with the first team's name, so only the name key can refuse it.
    same_name = load_registry(
        _file(tmp_path / "b.json", _team("three", display_name="  TEAM one "))
    )
    with pytest.raises(DBAPIError, match="uq_teams_name_key"):
        import_registry(db, same_name, actor="import", allow_existing=True)
    db.rollback()
    assert {t.team_id for t in load_registry_from_db(db).teams} == {"one"}


def test_import_refuses_name_clash(db: Database) -> None:
    document = {
        "registry_version": "x",
        "teams": [
            {
                "team_id": "a",
                "display_name": "Checkout",
                "v1_operators": ["a"],
                "v2_operator": None,
            },
            {
                "team_id": "b",
                "display_name": " checkout ",
                "v1_operators": ["b"],
                "v2_operator": None,
            },
            {"team_id": "c", "display_name": "Search", "v1_operators": ["c"], "v2_operator": None},
        ],
    }
    from alerts_bi_operations.registry import LoadedRegistry

    loaded = LoadedRegistry(document, "x", "0" * 64, None, validate_registry(document))

    with pytest.raises(TeamNameClash) as clash:
        import_registry(db, loaded, actor="import")

    assert clash.value.names == ("Checkout", " checkout ")
    assert "Checkout" in str(clash.value) and " checkout " in str(clash.value)
    assert "Search" not in str(clash.value)
    _nothing_written(db)


def test_a_failed_import_writes_nothing(db: Database) -> None:
    document = {
        "registry_version": "x",
        "teams": [
            {"team_id": "a", "display_name": "A", "v1_operators": ["a"], "v2_operator": None},
            # Longer than team_operators.operator (256): SQL Server refuses the row.
            {"team_id": "b", "display_name": "B", "v1_operators": ["b" * 300], "v2_operator": None},
        ],
    }
    from alerts_bi_operations.registry import LoadedRegistry

    loaded = LoadedRegistry(document, "x", "0" * 64, None, validate_registry(document))

    with pytest.raises(DBAPIError):
        import_registry(db, loaded, actor="import")

    _nothing_written(db)


def test_a_weekly_disabled_team_rebuilds_equal_and_stays_out_of_weekly(
    db: Database, tmp_path: Path
) -> None:
    from_file = load_registry(
        _file(tmp_path / "t.json", _team("off"), _team("on", weekly_review={"enabled": True}))
    )
    import_registry(db, from_file, actor="import")

    from_db = load_registry_from_db(db)

    for team in from_file.teams:
        assert from_db.entry_sha256(team.team_id) == from_file.entry_sha256(team.team_id)
        assert next(t for t in from_db.teams if t.team_id == team.team_id).raw == team.raw
    assert [t.team_id for t in from_db.teams if t.weekly_review] == ["on"]


def test_empty_panels_and_absent_panels_each_keep_their_measurement_basis(
    db: Database, tmp_path: Path
) -> None:
    panel = {
        "panel_id": "p",
        "schema": "v1",
        "sql": "SELECT 1",
        "variables": [{"name": "x", "type": "constant", "value": "1"}],
    }
    from_file = load_registry(
        _file(
            tmp_path / "t.json",
            _team("empty", panels=[]),
            _team("absent"),
            _team("some", panels=[panel]),
        )
    )
    import_registry(db, from_file, actor="import")

    from_db = load_registry_from_db(db)

    bases = {}
    for team in from_file.teams:
        back = next(t for t in from_db.teams if t.team_id == team.team_id)
        assert back.raw == team.raw
        assert from_db.entry_sha256(team.team_id) == from_file.entry_sha256(team.team_id)
        bases[team.team_id] = measurement_basis(snapshot_team_entry(back))
        assert bases[team.team_id] == measurement_basis(snapshot_team_entry(team))
    assert bases["empty"][1] == "[]" and bases["absent"][1] is None
    assert bases["some"][1] == json.dumps([panel], separators=(",", ":"))


@pytest.mark.parametrize(
    ("fields", "key"),
    [
        ({"planning": {}}, "planning"),
        ({"planning": {"v1_rule_effort_days": 3.0}}, "planning"),
        ({"weekly_review": {"enabled": False}}, "weekly_review"),
    ],
    ids=["empty planning", "effort written 3.0", "weekly review written off"],
)
def test_import_refuses_what_the_tables_would_read_back_changed(
    db: Database, tmp_path: Path, fields: dict[str, Any], key: str
) -> None:
    loaded = load_registry(_file(tmp_path / "t.json", _team("fine"), _team("odd", **fields)))

    with pytest.raises(TeamNotStorable) as refused:
        import_registry(db, loaded, actor="import")

    assert refused.value.problems == {"odd": (key,)}
    assert f'"odd" ({key})' in str(refused.value) and '"fine"' not in str(refused.value)
    _nothing_written(db)


def test_empty_tables_read_as_an_empty_registry(db: Database) -> None:
    assert load_registry_from_db(db).teams == ()


def test_cli_teams_import(
    database: str, db: Database, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _file_with_kafka_teams(FILES[0], tmp_path / "teams.json")
    expected = len(load_registry(path).teams)

    assert main(["teams", "import", "--registry", str(path), "--database", database]) == 0
    assert f"imported {expected} teams" in capsys.readouterr().out
    assert _count(db, "teams") == expected

    assert main(["teams", "import", "--registry", str(path), "--database", database]) == 1
    output = capsys.readouterr()
    assert "already" in output.err and not output.out
    assert _count(db, "teams") == expected


def test_cli_teams_import_names_the_team_it_cannot_store(
    database: str, db: Database, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _file(tmp_path / "teams.json", _team("odd", planning={}))

    assert main(["teams", "import", "--registry", str(path), "--database", database]) == 1

    output = capsys.readouterr()
    assert "not imported: " in output.err and '"odd" (planning)' in output.err
    assert not output.out
    _nothing_written(db)
