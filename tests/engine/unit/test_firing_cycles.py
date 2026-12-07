"""Cycles and active time: a count and a duration beside R6, never inside it.

A cycle starts at a firing row while none is open, firing rows inside it start no new
cycle, and a clear (v1) or resolved (v2) row ends it. Its active time runs from its first to
its last firing row. A cycle still open at the window's end counts, and its time runs to its
last firing row.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from alerts_bi_shared.window import build_run_window
from scripts.generate_mock_alerts import NOW
from src.engine.domain.normalize import AlertRecord, select_representative
from src.engine.rules.engine import evaluate_rows
from src.engine.rules.firing import FiringFacts, firing_facts
from src.engine.rules.firing_stream import FiringAccumulator
from src.engine.run.orchestrator import _build_finding_row
from src.engine.run.streaming import SchemaAccumulator

from tests.engine.helpers.rows import v1_row, v2_row

T0 = datetime(2026, 8, 18, 0, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
WINDOW = build_run_window(NOW)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _row(at: datetime, clear: bool = False, **kw: Any) -> AlertRecord:
    return v1_row(**{"@timestamp": _iso(at), "severity": 1 if clear else 5, **kw})


def _seq(pattern: str, step: timedelta = HOUR) -> list[AlertRecord]:
    """``F`` is a firing row and ``C`` a clear row, ``step`` apart from T0."""
    return [_row(T0 + i * step, clear=c == "C") for i, c in enumerate(pattern)]


def _reference(rows: list[AlertRecord]) -> FiringFacts:
    return firing_facts("v1", rows, select_representative(rows).provider)


def _stream(pages: list[list[AlertRecord]], provider: str | None = "grafana") -> FiringFacts:
    stream = FiringAccumulator()
    for page in pages:
        for row in page:
            stream.add(row)
    return stream.finish(provider)


def _both(rows: list[AlertRecord]) -> FiringFacts:
    """The reference's facts, after checking the stream gives the same."""
    reference = _reference(rows)
    assert _stream([rows], rows[0].provider) == reference
    return reference


def test_a_single_firing_message_is_one_cycle_with_no_active_time() -> None:
    facts = _both(_seq("F"))
    assert (facts.cycles, facts.active_seconds) == (1, 0)


def test_fire_fire_clear_fire_is_two_cycles() -> None:
    facts = _both(_seq("FFCF"))
    # The first cycle spans its two firing rows; the second is a single row.
    assert (facts.cycles, facts.active_seconds) == (2, 3600)


def test_no_clear_at_all_is_one_cycle_to_the_last_firing_row() -> None:
    facts = _both(_seq("FFFF"))
    assert (facts.cycles, facts.active_seconds) == (1, 3 * 3600)


def test_a_clear_ends_a_cycle_at_its_last_firing_row_not_at_the_clear() -> None:
    facts = _both(_seq("FFCCCF"))
    assert (facts.cycles, facts.active_seconds) == (2, 3600)


def test_clears_with_no_cycle_open_start_nothing() -> None:
    facts = _both(_seq("CCFC"))
    assert (facts.cycles, facts.active_seconds) == (1, 0)


def test_a_clear_at_the_instant_of_a_firing_row_follows_it() -> None:
    # F@0h, then a clear and a firing row both at 1h. The stream already sorts the firing
    # row first, so the 1h row joins the open cycle and the clear closes it: one cycle.
    first, at = T0, T0 + HOUR
    for arrival in ([_row(at, clear=True), _row(at)], [_row(at), _row(at, clear=True)]):
        rows = [_row(first), *arrival]
        facts = _both(rows)
        assert (facts.cycles, facts.active_seconds) == (1, 3600)
    # A later firing row then opens the second cycle.
    facts = _both([_row(first), _row(at, clear=True), _row(at), _row(at + HOUR)])
    assert (facts.cycles, facts.active_seconds) == (2, 3600)


def test_a_clear_and_a_firing_row_alone_at_one_instant_are_one_cycle_of_zero_time() -> None:
    facts = _both([_row(T0, clear=True), _row(T0)])
    assert (facts.cycles, facts.active_seconds) == (1, 0)


def test_a_page_border_inside_a_cycle_changes_nothing() -> None:
    rows = _seq("FFFCFFF")
    for border in range(1, len(rows)):
        facts = _stream([rows[:border], rows[border:]])
        assert (facts.cycles, facts.active_seconds) == (2, 2 * 3600 + 2 * 3600)
        assert facts == _reference(rows)


def test_a_page_border_inside_one_instant_still_puts_the_firing_row_first() -> None:
    at = T0 + HOUR
    rows = [_row(T0), _row(at, clear=True), _row(at), _row(at + HOUR)]
    facts = _stream([rows[:2], rows[2:]])
    assert (facts.cycles, facts.active_seconds) == (2, 3600)
    assert facts == _reference(rows)


def _window_stream(rows: list[AlertRecord]) -> dict[str, Any]:
    stream = SchemaAccumulator("v1", WINDOW, ())
    for row in sorted(rows, key=lambda r: r.timestamp):
        stream.add(row)
    stream.finish()
    (identity,) = stream.identities.values()
    return _build_finding_row("r", identity, None, None)


def test_window_borders_cut_nothing_and_an_open_cycle_counts() -> None:
    start, end = WINDOW.window_start, WINDOW.window_end
    last = end - timedelta(milliseconds=1)
    rows = [
        _row(start),  # the first instant the window holds
        _row(start + HOUR),
        _row(start + 2 * HOUR, clear=True),
        _row(end - HOUR),  # a cycle still open when the window ends
        _row(last),
    ]
    stored = _window_stream(rows)
    # First cycle: 1h. Open cycle: to its last firing row, 1h less 1ms, not to the window's end.
    assert stored["cycles"] == 2
    assert stored["active_seconds"] == 3600 + 3599
    (identity,) = evaluate_rows(rows, end).identities.values()
    reference = _build_finding_row("r", identity, None, None)
    assert (reference["cycles"], reference["active_seconds"]) == (2, 3600 + 3599)
    assert type(stored["cycles"]) is int and type(stored["active_seconds"]) is int


def test_a_cycle_that_began_before_the_window_starts_at_its_first_row_in_it() -> None:
    stored = _window_stream([_row(WINDOW.window_start), _row(WINDOW.window_start + HOUR)])
    assert (stored["cycles"], stored["active_seconds"]) == (1, 3600)


def _v2_seq(pattern: str, start: datetime) -> list[AlertRecord]:
    return [
        v2_row(
            **{"@timestamp": _iso(start + i * HOUR), "status": "resolved" if c == "C" else "firing"}
        )
        for i, c in enumerate(pattern)
    ]


def test_v2_resolved_ends_a_cycle() -> None:
    rows = _v2_seq("FFCF", T0)
    facts = firing_facts("v2", rows, "grafana")
    assert (facts.cycles, facts.active_seconds) == (2, 3600)


def test_the_cycle_facts_do_not_touch_r6() -> None:
    # Seven rows 12h apart that never clear: stuck exactly as before.
    rows = _seq("FFFFFFF", step=timedelta(hours=12))
    facts = _both(rows)
    assert facts.pattern == "stuck"
    assert facts.open_span == timedelta(hours=72)
    assert (facts.cycles, facts.active_seconds) == (1, 72 * 3600)


def test_stream_matches_reference_on_random_rows() -> None:
    rng = random.Random(7)
    for _ in range(500):
        size = rng.randrange(1, 40)
        rows = [
            _row(
                T0 + timedelta(milliseconds=rng.randrange(0, 20) * rng.choice([1, 500, 3_600_000])),
                clear=rng.random() < 0.4,
            )
            for _ in range(size)
        ]
        rows.sort(key=lambda r: r.timestamp)
        provider = rng.choice(["grafana", "api"])
        cut = rng.randrange(0, size + 1)
        stream = _stream([rows[:cut], rows[cut:]], provider)
        reference = firing_facts("v1", rows, provider)
        assert (stream.cycles, stream.active_seconds) == (
            reference.cycles,
            reference.active_seconds,
        )
        assert stream == reference


def test_cycle_keys_reach_the_finding_row_but_not_the_table() -> None:
    from src.engine.db.repositories import _FINDING_COLUMNS

    assert "cycles" not in _FINDING_COLUMNS
    assert "active_seconds" not in _FINDING_COLUMNS
    stored = _window_stream([_row(WINDOW.window_start)])
    assert {"cycles", "active_seconds"} <= stored.keys()


@pytest.mark.parametrize("schema", ["v1", "v2"])
def test_a_checkpoint_round_trip_keeps_the_cycle_facts(schema: str) -> None:
    from alerts_bi_operations.registry import load_registry, select_team
    from src.engine.run.checkpoint import decode, encode

    other = "v2" if schema == "v1" else "v1"
    start = WINDOW.window_start
    rows = (
        [_row(start + i * HOUR, clear=c == "C") for i, c in enumerate("FFCFF")]
        if schema == "v1"
        else _v2_seq("FFCFF", start)
    )
    analysis = SchemaAccumulator(schema, WINDOW, ())
    for row in rows:
        analysis.add(row)
    analysis.finish()
    empty = SchemaAccumulator(other, WINDOW, ())
    empty.finish()
    team = select_team(load_registry(), "checkout-api")
    restored = decode(encode({schema: analysis, other: empty}), team, WINDOW)[schema]
    (identity,) = restored.identities.values()
    stored = _build_finding_row("r", identity, None, None)
    assert (stored["cycles"], stored["active_seconds"]) == (2, 3600 + 3600)
