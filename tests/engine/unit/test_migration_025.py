"""Revision 025 adds the web session table and closes it to the portal's role."""

from __future__ import annotations

import importlib.util
import re

import pytest
from src.engine.db.ledger import MIGRATIONS_DIR

SQL = MIGRATIONS_DIR / "025_web_sessions.sql"
TABLES = ("web_sessions",)


def test_025_refuses_downgrade() -> None:
    path = MIGRATIONS_DIR / "versions" / "025_web_sessions.py"
    spec = importlib.util.spec_from_file_location("revision_025", path)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    assert revision.down_revision == "024_icecream_alerts"
    with pytest.raises(NotImplementedError, match="web_sessions"):
        revision.downgrade()


def test_every_new_object_is_denied_to_the_reader_role() -> None:
    sql = SQL.read_text("utf-8")
    for name in TABLES:
        assert f"DENY SELECT, INSERT, UPDATE, DELETE ON {name} TO alerts_bi_reader;" in sql, name


def test_no_new_object_is_named_like_a_portal_view() -> None:
    created = re.findall(r"^CREATE (?:TABLE|VIEW) (\w+)", SQL.read_text("utf-8"), re.MULTILINE)
    assert sorted(created) == sorted(TABLES)
    assert not [name for name in created if name.startswith("portal_")]
