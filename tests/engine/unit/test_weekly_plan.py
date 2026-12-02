"""Which weeks the schedule runs (design section 7.11), without a database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from src.engine.weekly.plan import (
    WEEK,
    first_week_end,
    is_week_boundary,
    latest_week_end,
    plan_weeks,
)
from src.engine.weekly.runner import next_due

MONDAY = datetime(2026, 8, 24, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 8, 24, 0, 0, tzinfo=UTC), MONDAY),
        (datetime(2026, 8, 24, 0, 0, 1, tzinfo=UTC), MONDAY),
        (datetime(2026, 8, 25, 18, 0, tzinfo=UTC), MONDAY),
        (datetime(2026, 8, 30, 23, 59, tzinfo=UTC), MONDAY),
        (datetime(2026, 8, 31, 0, 0, tzinfo=UTC), MONDAY + WEEK),
        (datetime(2026, 8, 23, 23, 59, 59, tzinfo=UTC), MONDAY - WEEK),
    ],
)
def test_the_latest_week_ends_on_the_last_monday_boundary(
    now: datetime, expected: datetime
) -> None:
    assert latest_week_end(now) == expected


def test_a_naive_instant_is_read_as_utc() -> None:
    assert latest_week_end(datetime(2026, 8, 25, 18, 0)) == MONDAY


def test_the_boundary_is_monday_midnight_utc_only() -> None:
    assert is_week_boundary(MONDAY)
    assert is_week_boundary(MONDAY.replace(tzinfo=None))
    assert not is_week_boundary(MONDAY + timedelta(hours=18))
    assert not is_week_boundary(MONDAY + timedelta(days=1))


def test_a_new_team_gets_only_the_latest_completed_week() -> None:
    plan = plan_weeks(None, datetime(2026, 8, 25, 18, 0, tzinfo=UTC))
    assert plan.due == (MONDAY,) and not plan.expired and plan.blocked is None


def test_nothing_is_due_when_the_latest_week_is_published() -> None:
    assert plan_weeks(MONDAY, MONDAY + timedelta(days=6)).due == ()


def test_missed_weeks_are_caught_up_oldest_first() -> None:
    plan = plan_weeks(MONDAY, MONDAY + 3 * WEEK + timedelta(hours=2))
    assert plan.due == (MONDAY + WEEK, MONDAY + 2 * WEEK, MONDAY + 3 * WEEK)


def test_weeks_past_retention_are_expired_not_run() -> None:
    now = MONDAY + 20 * WEEK + timedelta(hours=1)
    plan = plan_weeks(MONDAY, now)
    assert len(plan.expired) + len(plan.due) == 20
    assert all(end - WEEK >= now - timedelta(days=84) for end in plan.due)
    assert all(end - WEEK < now - timedelta(days=84) for end in plan.expired)
    assert plan.expired[-1] + WEEK == plan.due[0]


def test_history_not_on_a_monday_boundary_blocks_the_team() -> None:
    plan = plan_weeks(datetime(2026, 8, 25, 18, 0), MONDAY + 2 * WEEK)
    assert plan.due == () and plan.blocked and "Monday" in plan.blocked


# A team made on Wednesday 2026-12-02 starts with the week that ends Monday 2026-12-07.
CREATED = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
FIRST_END = datetime(2026, 12, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        (CREATED, FIRST_END),
        (datetime(2026, 12, 7, 0, 0, tzinfo=UTC), FIRST_END + WEEK),
        (datetime(2026, 12, 6, 23, 59, 59, tzinfo=UTC), FIRST_END),
        (datetime(2026, 12, 2, 10, 0), FIRST_END),
        (datetime(2026, 12, 6, 22, 0, tzinfo=timezone(timedelta(hours=-5))), FIRST_END + WEEK),
        (None, None),
    ],
)
def test_the_first_week_ends_on_the_monday_after_creation(
    created_at: datetime | None, expected: datetime | None
) -> None:
    assert first_week_end(created_at) == expected


def test_a_team_made_this_week_has_nothing_due_yet() -> None:
    now = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    plan = plan_weeks(None, now, first_week_end=FIRST_END)
    assert plan.due == () and not plan.expired and plan.blocked is None


def test_the_week_it_was_made_in_is_due_when_that_week_ends() -> None:
    plan = plan_weeks(None, FIRST_END, first_week_end=FIRST_END)
    assert plan.due == (FIRST_END,)


def test_weeks_before_the_team_existed_are_never_planned() -> None:
    plan = plan_weeks(None, FIRST_END + 2 * WEEK + timedelta(hours=3), first_week_end=FIRST_END)
    assert plan.due == (FIRST_END, FIRST_END + WEEK, FIRST_END + 2 * WEEK)


def test_no_first_week_keeps_the_latest_completed_week() -> None:
    now = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    assert plan_weeks(None, now, first_week_end=None) == plan_weeks(None, now)
    assert plan_weeks(None, now).due == (datetime(2026, 11, 30, tzinfo=UTC),)


def test_a_published_week_wins_over_the_first_week() -> None:
    plan = plan_weeks(MONDAY, MONDAY + 2 * WEEK + timedelta(hours=1), first_week_end=MONDAY + WEEK)
    assert plan.due == (MONDAY + WEEK, MONDAY + 2 * WEEK)
    late = plan_weeks(MONDAY, MONDAY + 2 * WEEK + timedelta(hours=1), first_week_end=FIRST_END)
    assert late.due == plan.due


def test_first_weeks_past_retention_are_expired_not_run() -> None:
    first = MONDAY + WEEK
    now = MONDAY + 20 * WEEK + timedelta(hours=1)
    plan = plan_weeks(None, now, first_week_end=first)
    assert len(plan.expired) + len(plan.due) == 20
    assert plan.expired[0] == first and plan.expired[-1] + WEEK == plan.due[0]
    assert all(end - WEEK >= now - timedelta(days=84) for end in plan.due)
    assert all(end - WEEK < now - timedelta(days=84) for end in plan.expired)


def test_the_status_command_says_a_new_team_waits_for_its_first_week() -> None:
    now = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    assert next_due(None, now, created_at=CREATED) == FIRST_END
    assert next_due(None, now) == datetime(2026, 11, 30, tzinfo=UTC)
    assert next_due(datetime(2026, 11, 30), now, created_at=CREATED) == FIRST_END
