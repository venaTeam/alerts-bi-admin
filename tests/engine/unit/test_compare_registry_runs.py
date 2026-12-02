"""The comparator of a database run and a file run: what it reports, and where it refuses to run."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from alerts_bi_operations.registry import DEFAULT_REGISTRY_PATH
from scripts import compare_registry_runs
from scripts.compare_registry_runs import SHOWN, _differences, compare


def test_differences_name_the_row_and_column() -> None:
    file_rows = [{"run_id": "a", "x": 1, "y": 2}, {"run_id": "a", "x": 3, "y": 4}]
    sql_rows = [{"run_id": "b", "x": 1, "y": 9}, {"run_id": "b", "x": 5, "y": 4}]
    assert _differences("t", file_rows, sql_rows, ()) == [
        "t row 0 y: file 2, SQL 9",
        "t row 1 x: file 3, SQL 5",
    ]
    assert _differences("t", file_rows, sql_rows, ("x", "y")) == []
    assert _differences("t", file_rows, sql_rows[:1], ()) == ["t: 2 rows from the file, 1 from SQL"]
    many = [{"x": n} for n in range(SHOWN + 3)]
    assert len(_differences("t", many, [{"x": -1}] * len(many), ())) == SHOWN + 1


def test_a_column_in_one_run_only_is_reported() -> None:
    assert _differences("t.csv", [{"x": 1}], [{"x": 1, "z": 2}], ()) == [
        "t.csv row 0: columns ['z'] in one only"
    ]
    # An empty CSV has no rows to show its columns; the header is compared as a row.
    header = "t.csv header"
    assert _differences(header, [{"columns": ["x"]}], [{"columns": ["x", "z"]}], ()) == [
        "t.csv header row 0 columns: file ['x'], SQL ['x', 'z']"
    ]


@pytest.mark.parametrize("database", ["alerts_bi", "", "alerts_bi_test_2"])
def test_only_the_test_database_is_used(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def touched(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a refused comparison must not run or connect")

    monkeypatch.setattr(compare_registry_runs, "main", touched)
    monkeypatch.setattr(compare_registry_runs, "connect", touched)
    run_at = datetime(2026, 8, 24, tzinfo=UTC)
    with pytest.raises(ValueError, match="is not the test database"):
        compare("checkout-api", run_at, registry_path=DEFAULT_REGISTRY_PATH, database=database)
