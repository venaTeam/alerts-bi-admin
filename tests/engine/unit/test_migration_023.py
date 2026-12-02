"""Revision 023 adds the team tables and closes every new object to the portal's role."""

from __future__ import annotations

import importlib.util
import re

import pytest
from src.engine.db.ledger import MIGRATIONS_DIR

SQL = MIGRATIONS_DIR / "023_teams.sql"
TABLES = ("teams", "team_operators", "team_folders", "team_changes")
VIEWS = ("icecream_team_operators",)


def test_023_refuses_downgrade() -> None:
    path = MIGRATIONS_DIR / "versions" / "023_teams.py"
    spec = importlib.util.spec_from_file_location("revision_023", path)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    assert revision.down_revision == "022_long_key_fields"
    with pytest.raises(NotImplementedError, match="teams"):
        revision.downgrade()


def test_every_new_object_is_denied_to_the_reader_role() -> None:
    sql = SQL.read_text("utf-8")
    for name in TABLES + VIEWS:
        assert f"DENY SELECT, INSERT, UPDATE, DELETE ON {name} TO alerts_bi_reader;" in sql, name


def test_an_empty_display_name_and_an_empty_operator_are_checked() -> None:
    # Registry validation is all-or-nothing: one such row would fail every team's run.
    sql = SQL.read_text("utf-8")
    assert "CONSTRAINT ck_teams_display_name CHECK (DATALENGTH(display_name) > 0)" in sql
    assert "CONSTRAINT ck_team_operators_operator CHECK (DATALENGTH(operator) > 0)" in sql


def test_no_new_object_is_named_like_a_portal_view() -> None:
    sql = SQL.read_text("utf-8")
    created = re.findall(r"^CREATE (?:TABLE|VIEW) (\w+)", sql, re.MULTILINE)
    assert sorted(created) == sorted(TABLES + VIEWS)
    assert not [name for name in created if name.startswith("portal_")]
