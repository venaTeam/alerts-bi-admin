"""Revision 026 adds the migration registry tables and closes them to the portal's role."""

from __future__ import annotations

import importlib.util
import re

import pytest
from src.engine.db.ledger import MIGRATIONS_DIR

SQL = MIGRATIONS_DIR / "026_rule_migrations.sql"
TABLES = ("rule_migrations", "rule_migration_seed_scans")


def test_026_refuses_downgrade() -> None:
    path = MIGRATIONS_DIR / "versions" / "026_rule_migrations.py"
    spec = importlib.util.spec_from_file_location("revision_026", path)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    assert revision.down_revision == "025_web_sessions"
    with pytest.raises(NotImplementedError, match="rule_migrations"):
        revision.downgrade()


def test_every_new_object_is_denied_to_the_reader_role() -> None:
    sql = SQL.read_text("utf-8")
    for name in TABLES:
        assert f"DENY SELECT, INSERT, UPDATE, DELETE ON {name} TO alerts_bi_reader;" in sql, name


def test_no_new_object_is_named_like_a_portal_view() -> None:
    created = re.findall(r"^CREATE (?:TABLE|VIEW) (\w+)", SQL.read_text("utf-8"), re.MULTILINE)
    assert sorted(created) == sorted(TABLES)
    assert not [name for name in created if name.startswith("portal_")]
