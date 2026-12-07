"""Revision 024 adds the Icecream alert rows and views and closes them to the portal's role."""

from __future__ import annotations

import importlib.util
import re

import pytest
from src.engine.db.ledger import MIGRATIONS_DIR

SQL = MIGRATIONS_DIR / "024_icecream_alerts.sql"
TABLES = ("run_icecream_alerts",)
VIEWS = ("icecream_alerts", "icecream_weeks")


def test_024_refuses_downgrade() -> None:
    path = MIGRATIONS_DIR / "versions" / "024_icecream_alerts.py"
    spec = importlib.util.spec_from_file_location("revision_024", path)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    assert revision.down_revision == "023_teams"
    with pytest.raises(NotImplementedError, match="run_icecream_alerts"):
        revision.downgrade()


def test_every_new_object_is_denied_to_the_reader_role() -> None:
    sql = SQL.read_text("utf-8")
    for name in TABLES + VIEWS:
        assert f"DENY SELECT, INSERT, UPDATE, DELETE ON {name} TO alerts_bi_reader;" in sql, name


def test_no_new_object_is_named_like_a_portal_view() -> None:
    sql = SQL.read_text("utf-8")
    created = re.findall(r"^CREATE (?:TABLE|VIEW) (\w+)", sql, re.MULTILINE)
    assert sorted(created) == sorted(TABLES + VIEWS)
    assert not [name for name in created if name.startswith("portal_")]


def test_no_index_names_key_field() -> None:
    # tests/engine/integration/test_key_field_case.py pins the set of indexes on key_field.
    indexes = re.findall(r"^CREATE (?:UNIQUE )?INDEX[^;]*;", SQL.read_text("utf-8"), re.M | re.S)
    assert indexes and not [text for text in indexes if "key_field" in text]
