"""Migration 028 on a populated 027 database: teams gets team_level, and team_links,
team_link_applications and migration_requests are added with the shapes icecream-backend builds on.
No row changes, each constraint does what the migration says, and the tables stay closed to the
portal's role.

The tables are not cleaned between tests, so every test writes rows under its own team ids and
rule uids and asserts on those only."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from alembic import command
from alerts_bi_operations.review.publication import publish_run
from alerts_bi_shared.db.connection import Database, connect
from sqlalchemy.exc import IntegrityError
from src.engine.config import load_config
from src.engine.db import migrate as migrations
from src.engine.db.repositories import PersistencePayload, persist_run
from src.readiness import check_schema

from tests.engine.helpers.sql import sample_finding, sample_run

pytestmark = pytest.mark.integration

CONFIG = load_config()
DB = CONFIG.sql.test_database
PREVIOUS_HEAD = "027_rule_changes"
HEAD = "028_team_links_requests"
BINARY = "Latin1_General_100_BIN2"
NOW = datetime(2026, 12, 8, 9, 0, 0)
RUN = "1" * 64
OLD_TEAM = "checkout-api"
INSERT_OLD_TEAM = (
    "INSERT INTO teams (team_id, display_name, name_key, weekly_enabled, panels, version, "
    "updated_at, updated_by) VALUES (:team_id, N'Checkout API', N'checkout api', 0, N'[]', 1, "
    ":now, N'ana')"
)
INSERT_TEAM = (
    "INSERT INTO teams (team_id, display_name, name_key, weekly_enabled, panels, version, "
    "updated_at, updated_by, team_level) VALUES (:team_id, :name, :name, 0, N'[]', 1, "
    ":now, N'ana', :team_level)"
)
INSERT_LINK = "INSERT INTO team_links (l3_team_id, l2_team_id) VALUES (:l3, :l2)"
INSERT_APPLICATION = (
    "INSERT INTO team_link_applications (l3_team_id, l2_team_id, position, application, "
    "name_key) VALUES (:l3, :l2, :position, :application, :name_key)"
)
INSERT_REQUEST = (
    "INSERT INTO migration_requests (rule_uid, rule_title, folder_uid, from_team_id, to_team_id, "
    "state, asked, requested_by, requested_at) VALUES (:rule_uid, N'Disk full', N'folder-1', "
    ":from_team_id, :to_team_id, :state, N'{}', N'ana', :now)"
)


def _uid() -> str:
    return f"icecream-it-{secrets.token_hex(6)}"


def _reset_to(monkeypatch: pytest.MonkeyPatch, head: str) -> None:
    def to_head(sql: object, database: str) -> tuple[list[str], list[str]]:
        command.upgrade(migrations.alembic_config(CONFIG.sql, database), head)
        return [], []

    with monkeypatch.context() as patch:
        patch.setattr(migrations, "migrate", to_head)
        try:
            migrations.reset_test_database(CONFIG.sql, DB)
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"SQL Server is not reachable: {exc}")


def _counts(db: Database) -> dict[str, int]:
    return {
        table: db.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"]  # type: ignore[index]
        for table in (
            "runs",
            "alert_findings",
            "review_publications",
            "run_icecream_alerts",
            "teams",
        )
    }


def _team(db: Database, level: str | None = None, team_id: str | None = None) -> str:
    team_id = team_id or _uid()
    # name_key is unique and compares ignoring case, so a name is never shared between teams.
    name = f"{team_id}-{secrets.token_hex(3)}"
    db.execute(INSERT_TEAM, {"team_id": team_id, "name": name, "team_level": level, "now": NOW})
    return team_id


def _link(db: Database, l3: str, l2: str) -> None:
    db.execute(INSERT_LINK, {"l3": l3, "l2": l2})


def _application(db: Database, l3: str, l2: str, name: str, position: int = 0) -> None:
    db.execute(
        INSERT_APPLICATION,
        {
            "l3": l3,
            "l2": l2,
            "position": position,
            "application": name,
            "name_key": name.strip().lower(),
        },
    )


def _request(db: Database, rule_uid: str | None = None, state: str = "requested") -> str:
    row: dict[str, Any] = {
        "rule_uid": rule_uid or _uid(),
        "from_team_id": "ops",
        "to_team_id": "owner",
        "state": state,
        "now": NOW,
    }
    db.execute(INSERT_REQUEST, row)
    return str(row["rule_uid"])


def _applications(db: Database, l3: str) -> list[str]:
    rows = db.query(
        "SELECT application FROM team_link_applications WHERE l3_team_id = :l3 "
        "ORDER BY l2_team_id, position",
        {"l3": l3},
    )
    return [str(row["application"]) for row in rows]


def _states(db: Database, rule_uid: str) -> list[str]:
    rows = db.query(
        "SELECT state FROM migration_requests WHERE rule_uid = :uid ORDER BY id",
        {"uid": rule_uid},
    )
    return [str(row["state"]) for row in rows]


def _shapes(db: Database, table: str, only: tuple[str, ...] | None = None) -> dict[str, str]:
    rows = db.query(
        "SELECT COLUMN_NAME AS name, DATA_TYPE AS type, CHARACTER_MAXIMUM_LENGTH AS length, "
        "DATETIME_PRECISION AS precision, IS_NULLABLE AS nullable, COLLATION_NAME AS collation "
        "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = :table ORDER BY ORDINAL_POSITION",
        {"table": table},
    )
    shapes = {}
    for row in rows:
        size = row["length"] if row["length"] is not None else row["precision"]
        sized = row["type"] if size is None else f"{row['type']}({size})"
        shapes[str(row["name"])] = (
            f"{sized} {'null' if row['nullable'] == 'YES' else 'not null'}"
            f"{' bin2' if row['collation'] == BINARY else ''}"
        )
    return {name: shape for name, shape in shapes.items() if only is None or name in only}


@pytest.fixture(scope="module")
def upgraded() -> Iterator[Database]:
    with pytest.MonkeyPatch.context() as monkeypatch:
        _reset_to(monkeypatch, PREVIOUS_HEAD)
    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == PREVIOUS_HEAD
        persist_run(
            db,
            PersistencePayload(run=sample_run(run_id=RUN), findings=[sample_finding(run_id=RUN)]),
        )
        publish_run(db, RUN, allow_gap=True)
        db.execute(INSERT_OLD_TEAM, {"team_id": OLD_TEAM, "now": NOW})
        db.commit()
        before = _counts(db)
        assert before["teams"] >= 1
        assert {k: v for k, v in before.items() if k != "teams"} == {
            "runs": 1,
            "alert_findings": 1,
            "review_publications": 1,
            "run_icecream_alerts": 1,
        }
        with pytest.raises(ValueError, match=HEAD):
            check_schema(db)
        db.rollback()

    applied, _already = migrations.migrate(CONFIG.sql, DB)
    assert applied == [HEAD, "029_team_department_group", "030_deleted_rule_backups"]
    with connect(CONFIG.sql, DB) as db:
        assert migrations.current_revision(db) == "030_deleted_rule_backups"
        assert _counts(db) == before
        check_schema(db)
        yield db


def test_the_upgrade_writes_no_row(upgraded: Database) -> None:
    for table in ("team_links", "team_link_applications", "migration_requests"):
        assert upgraded.query_one(f"SELECT COUNT(*) AS n FROM {table}") == {"n": 0}
    # Every team that existed has no level.
    assert upgraded.query_one(
        "SELECT team_level FROM teams WHERE team_id = :team_id", {"team_id": OLD_TEAM}
    ) == {"team_level": None}
    assert upgraded.query_one("SELECT COUNT(*) AS n FROM teams WHERE team_level IS NOT NULL") == {
        "n": 0
    }


def test_the_new_tables_have_the_planned_columns(upgraded: Database) -> None:
    assert _shapes(upgraded, "teams", only=("team_level",)) == {"team_level": "nvarchar(2) null"}
    assert _shapes(upgraded, "team_links") == {
        "l3_team_id": "nvarchar(128) not null bin2",
        "l2_team_id": "nvarchar(128) not null bin2",
    }
    assert _shapes(upgraded, "team_link_applications") == {
        "l3_team_id": "nvarchar(128) not null bin2",
        "l2_team_id": "nvarchar(128) not null bin2",
        "position": "int not null",
        "application": "nvarchar(200) not null",
        "name_key": "nvarchar(200) not null bin2",
    }
    assert _shapes(upgraded, "migration_requests") == {
        "id": "bigint not null",
        "rule_uid": "nvarchar(64) not null bin2",
        "rule_title": "nvarchar(512) not null",
        "folder_uid": "nvarchar(64) not null bin2",
        "from_team_id": "nvarchar(128) not null bin2",
        "to_team_id": "nvarchar(128) not null bin2",
        "state": "nvarchar(16) not null",
        "asked": "nvarchar(-1) not null",
        "final": "nvarchar(-1) null",
        "note": "nvarchar(2000) null",
        "requested_by": "nvarchar(256) not null",
        "requested_at": "datetime2(3) not null",
        "decided_by": "nvarchar(256) null",
        "decided_at": "datetime2(3) null",
        "reason": "nvarchar(2000) null",
        "copy_uid": "nvarchar(64) null bin2",
    }


def _indexes(db: Database, table: str) -> dict[str, tuple[list[str], bool, bool]]:
    """Each index of the table: its key columns in order, whether unique, whether filtered."""
    indexes = db.query(
        "SELECT i.name AS name, c.name AS column_name, i.is_unique AS is_unique, "
        "i.has_filter AS has_filter FROM sys.indexes AS i "
        "JOIN sys.index_columns AS ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
        "JOIN sys.columns AS c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
        "WHERE i.object_id = OBJECT_ID(:table) AND i.name IS NOT NULL "
        "ORDER BY i.name, ic.key_ordinal",
        {"table": table},
    )
    found: dict[str, tuple[list[str], bool, bool]] = {}
    for row in indexes:
        found.setdefault(str(row["name"]), ([], bool(row["is_unique"]), bool(row["has_filter"])))[
            0
        ].append(str(row["column_name"]))
    return found


def test_team_links_is_indexed_by_either_side(upgraded: Database) -> None:
    assert _indexes(upgraded, "team_links") == {
        "pk_team_links": (["l3_team_id", "l2_team_id"], True, False),
        "ix_team_links_l2": (["l2_team_id"], False, False),
    }


def test_migration_requests_has_the_planned_indexes(upgraded: Database) -> None:
    assert _indexes(upgraded, "migration_requests") == {
        "pk_migration_requests": (["id"], True, False),
        "ux_migration_requests_open": (["rule_uid"], True, True),
        "ix_migration_requests_to": (["to_team_id", "state"], False, False),
        "ix_migration_requests_from": (["from_team_id", "state"], False, False),
    }


@pytest.mark.parametrize("level", ["L2", "L3", None])
def test_a_team_level_of_l2_l3_or_none_is_stored(upgraded: Database, level: str | None) -> None:
    team_id = _team(upgraded, level)
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT team_level FROM teams WHERE team_id = :team_id", {"team_id": team_id}
    ) == {"team_level": level}


@pytest.mark.parametrize("level", ["L4", "L1", "L", "XX"])
def test_a_team_level_outside_l2_and_l3_is_refused(upgraded: Database, level: str) -> None:
    with pytest.raises(IntegrityError):
        _team(upgraded, level)
    upgraded.rollback()


def test_a_link_is_one_row_for_each_pair(upgraded: Database) -> None:
    l3, ops_a, ops_b = _team(upgraded, "L3"), _team(upgraded, "L2"), _team(upgraded, "L2")
    _link(upgraded, l3, ops_a)
    _link(upgraded, l3, ops_b)
    upgraded.commit()
    with pytest.raises(IntegrityError):
        _link(upgraded, l3, ops_a)
    upgraded.rollback()
    assert upgraded.query_one(
        "SELECT COUNT(*) AS n FROM team_links WHERE l3_team_id = :l3", {"l3": l3}
    ) == {"n": 2}


@pytest.mark.parametrize("unknown", ["l3", "l2"])
def test_a_link_to_a_team_that_does_not_exist_is_refused(upgraded: Database, unknown: str) -> None:
    pair = {"l3": _team(upgraded, "L3"), "l2": _team(upgraded, "L2")}
    pair[unknown] = _uid()
    upgraded.commit()
    with pytest.raises(IntegrityError):
        _link(upgraded, pair["l3"], pair["l2"])
    upgraded.rollback()


def test_a_team_with_a_link_cannot_be_deleted(upgraded: Database) -> None:
    l3, l2 = _team(upgraded, "L3"), _team(upgraded, "L2")
    _link(upgraded, l3, l2)
    upgraded.commit()
    with pytest.raises(IntegrityError):
        upgraded.execute("DELETE FROM teams WHERE team_id = :team_id", {"team_id": l2})
    upgraded.rollback()


def test_team_ids_in_links_compare_exactly(upgraded: Database) -> None:
    suffix = secrets.token_hex(6)
    upper, lower = f"Checkout-{suffix}", f"checkout-{suffix}"
    for team_id in (upper, lower):
        _team(upgraded, "L3", team_id)
    l2 = _team(upgraded, "L2")
    _link(upgraded, upper, l2)
    _link(upgraded, lower, l2)
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT COUNT(*) AS n FROM team_links WHERE l3_team_id = :l3", {"l3": upper}
    ) == {"n": 1}


def test_an_application_cannot_go_to_two_l2_teams_of_one_l3_team(upgraded: Database) -> None:
    l3, ops_a, ops_b = _team(upgraded, "L3"), _team(upgraded, "L2"), _team(upgraded, "L2")
    _link(upgraded, l3, ops_a)
    _link(upgraded, l3, ops_b)
    _application(upgraded, l3, ops_a, "Kafka")
    upgraded.commit()
    # name_key is the lower-cased name, so a different spelling is the same application.
    with pytest.raises(IntegrityError):
        _application(upgraded, l3, ops_b, "  kafka ")
    upgraded.rollback()
    # Nor the same application twice under one link.
    with pytest.raises(IntegrityError):
        _application(upgraded, l3, ops_a, "KAFKA", position=1)
    upgraded.rollback()
    assert _applications(upgraded, l3) == ["Kafka"]


def test_name_keys_compare_exactly_not_by_a_case_insensitive_collation(
    upgraded: Database,
) -> None:
    # A case-insensitive collation equates "strasse" and "straße"; the binary one keeps them apart,
    # so the index compares what Icecream lower-cased and an insert cannot fail on a near twin.
    l3, ops_a, ops_b = _team(upgraded, "L3"), _team(upgraded, "L2"), _team(upgraded, "L2")
    _link(upgraded, l3, ops_a)
    _link(upgraded, l3, ops_b)
    _application(upgraded, l3, ops_a, "strasse")
    _application(upgraded, l3, ops_b, "straße")
    upgraded.commit()
    assert sorted(_applications(upgraded, l3)) == ["strasse", "straße"]
    # The same key twice is still refused, whoever holds it.
    with pytest.raises(IntegrityError):
        _application(upgraded, l3, ops_b, " STRASSE ", position=1)
    upgraded.rollback()


def test_the_same_application_can_go_to_another_l3_team(upgraded: Database) -> None:
    ops = _team(upgraded, "L2")
    first, second = _team(upgraded, "L3"), _team(upgraded, "L3")
    for l3 in (first, second):
        _link(upgraded, l3, ops)
        _application(upgraded, l3, ops, "Flink")
    upgraded.commit()
    assert _applications(upgraded, first) == _applications(upgraded, second) == ["Flink"]


def test_a_link_keeps_its_applications_in_order(upgraded: Database) -> None:
    l3, l2 = _team(upgraded, "L3"), _team(upgraded, "L2")
    _link(upgraded, l3, l2)
    for position, name in enumerate(["S3", "Kafka", "Flink"]):
        _application(upgraded, l3, l2, name, position)
    upgraded.commit()
    assert _applications(upgraded, l3) == ["S3", "Kafka", "Flink"]
    with pytest.raises(IntegrityError):
        _application(upgraded, l3, l2, "Spark", position=1)
    upgraded.rollback()


def test_an_application_needs_its_link(upgraded: Database) -> None:
    l3, l2 = _team(upgraded, "L3"), _team(upgraded, "L2")
    upgraded.commit()
    with pytest.raises(IntegrityError):
        _application(upgraded, l3, l2, "Kafka")
    upgraded.rollback()
    assert _applications(upgraded, l3) == []


def test_deleting_a_link_deletes_its_applications_and_frees_their_names(
    upgraded: Database,
) -> None:
    l3, ops_a, ops_b = _team(upgraded, "L3"), _team(upgraded, "L2"), _team(upgraded, "L2")
    _link(upgraded, l3, ops_a)
    _link(upgraded, l3, ops_b)
    _application(upgraded, l3, ops_a, "Kafka")
    _application(upgraded, l3, ops_b, "Flink")
    upgraded.commit()
    upgraded.execute(
        "DELETE FROM team_links WHERE l3_team_id = :l3 AND l2_team_id = :l2",
        {"l3": l3, "l2": ops_a},
    )
    upgraded.commit()
    # Only the removed link's application is gone, and its name can go to the other team.
    assert _applications(upgraded, l3) == ["Flink"]
    _application(upgraded, l3, ops_b, "Kafka", position=1)
    upgraded.commit()
    assert _applications(upgraded, l3) == ["Flink", "Kafka"]


def test_a_request_of_each_state_is_stored(upgraded: Database) -> None:
    for state in ("requested", "approved", "declined", "withdrawn"):
        uid = _request(upgraded, state=state)
        upgraded.commit()
        assert _states(upgraded, uid) == [state]


@pytest.mark.parametrize("state", ["open", "closed", "approve", ""])
def test_a_state_outside_the_four_is_refused(upgraded: Database, state: str) -> None:
    with pytest.raises(IntegrityError):
        _request(upgraded, state=state)
    upgraded.rollback()


def test_a_rule_has_at_most_one_open_request(upgraded: Database) -> None:
    uid = _request(upgraded)
    upgraded.commit()
    with pytest.raises(IntegrityError):
        _request(upgraded, uid)
    upgraded.rollback()
    assert _states(upgraded, uid) == ["requested"]
    # Another rule is not affected.
    _request(upgraded)
    upgraded.commit()


@pytest.mark.parametrize("closed", ["approved", "declined", "withdrawn"])
def test_a_closed_request_does_not_block_a_new_one(upgraded: Database, closed: str) -> None:
    uid = _request(upgraded, state=closed)
    _request(upgraded, uid, state=closed)
    _request(upgraded, uid)
    upgraded.commit()
    assert _states(upgraded, uid) == [closed, closed, "requested"]


def test_closing_the_open_request_lets_the_rule_be_requested_again(upgraded: Database) -> None:
    uid = _request(upgraded)
    upgraded.commit()
    upgraded.execute(
        "UPDATE migration_requests SET state = N'declined', decided_by = N'ben', "
        "decided_at = :now, reason = N'Not now' WHERE rule_uid = :uid AND state = N'requested'",
        {"uid": uid, "now": NOW},
    )
    _request(upgraded, uid)
    upgraded.commit()
    assert _states(upgraded, uid) == ["declined", "requested"]


def test_rule_uids_in_requests_compare_exactly(upgraded: Database) -> None:
    upper = _uid().upper()
    _request(upgraded, upper)
    _request(upgraded, upper.lower())
    upgraded.commit()
    assert _states(upgraded, upper) == ["requested"]


def test_a_request_outlives_its_teams(upgraded: Database) -> None:
    # No foreign key: the ids are history, and the teams may be deleted or never have existed.
    uid = _request(upgraded)
    upgraded.commit()
    assert upgraded.query_one(
        "SELECT from_team_id, to_team_id FROM migration_requests WHERE rule_uid = :uid",
        {"uid": uid},
    ) == {"from_team_id": "ops", "to_team_id": "owner"}


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT TOP 1 * FROM team_links",
        "SELECT TOP 1 * FROM team_link_applications",
        "SELECT TOP 1 * FROM migration_requests",
        "INSERT INTO migration_requests (rule_uid, rule_title, folder_uid, from_team_id, "
        "to_team_id, state, asked, requested_by, requested_at) VALUES (N'x', N'x', N'x', N'x', "
        "N'x', N'requested', N'{}', N'x', SYSUTCDATETIME())",
    ],
)
def test_the_reader_role_cannot_touch_the_new_tables(upgraded: Database, statement: str) -> None:
    upgraded.execute("IF USER_ID(N'links_reader') IS NULL CREATE USER links_reader WITHOUT LOGIN")
    upgraded.execute("ALTER ROLE alerts_bi_reader ADD MEMBER links_reader")
    # Without a DENY, db_datareader would let this user read the tables.
    upgraded.execute("ALTER ROLE db_datareader ADD MEMBER links_reader")
    upgraded.commit()
    upgraded.execute("EXECUTE AS USER = N'links_reader'")
    try:
        with pytest.raises(Exception, match="permission was denied"):
            upgraded.query(statement)
    finally:
        upgraded.execute("REVERT")
        upgraded.rollback()
