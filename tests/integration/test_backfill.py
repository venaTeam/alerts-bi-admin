"""The run job queue on real SQL Server: backfill admission, single runs queued while another
runs, queue order, removal, published weeks and the console flow (docs/backfill.md and design
"New runs queue while another run is in progress")."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from alerts_bi_operations.review.publication import publish_run
from alerts_bi_shared import logging_setup
from alerts_bi_shared.db.connection import Database, connect
from alerts_bi_shared.logging_setup import configure_logging
from fastapi import HTTPException
from fastapi.testclient import TestClient
from src.app import build_admin
from src.config import AdminConfig, AdminSettings
from src.engine.api import backfill, jobs
from src.engine.api.schemas import RunRequest
from src.engine.config import ApiSettings, load_config
from src.engine.db.migrate import reset_test_database
from src.engine.db.repositories import PersistencePayload, persist_run
from src.engine.weekly import runner
from src.engine.weekly.plan import latest_week_end
from src.runs import delete_run

from tests.helpers.sql import sample_run
from tests.helpers.teams import import_teams

pytestmark = pytest.mark.integration
CONFIG = load_config()
DB = CONFIG.sql.test_database
TEAM = "checkout-api"
NOW = datetime(2026, 10, 14, 10, 42, tzinfo=UTC)
WEEK = timedelta(days=7)


def at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=UTC)


def naive(value: datetime) -> datetime:
    """Queued jobs carry SQL's naive UTC run_at into the worker's request."""
    return value if value.tzinfo is None else value.astimezone(UTC).replace(tzinfo=None)


@pytest.fixture
def settings(tmp_path_factory: pytest.TempPathFactory) -> AdminSettings:
    try:
        with connect(CONFIG.sql, "master") as db:
            db.query("SELECT 1 AS ok")
    except Exception as exc:
        pytest.skip(f"Local SQL Server unavailable: {exc}")
    reset_test_database(CONFIG.sql, DB)
    import_teams(CONFIG.sql, DB)
    return AdminSettings(AdminConfig(CONFIG.sql), DB, "b" * 40)


@pytest.fixture
def api(settings: AdminSettings) -> ApiSettings:
    return ApiSettings(CONFIG, database=DB)


@pytest.fixture
def client(settings: AdminSettings) -> Iterator[TestClient]:
    with TestClient(
        build_admin(settings),
        follow_redirects=False,
    ) as value:
        yield value


def persist_week(
    calls: list[tuple[str, datetime]], db: Any, body: RunRequest, expected_run_id: str | None
) -> None:
    """Record an executed week and persist a completed run instead of reading alerts."""
    assert body.run_at is not None and expected_run_id is not None
    end = naive(body.run_at)
    calls.append((body.team, end))
    now = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=1)
    persist_run(
        db,
        PersistencePayload(
            run=sample_run(
                run_id=expected_run_id,
                run_at=end,
                window_start=end - WEEK,
                window_end=end,
                started_at=now,
                completed_at=now,
            )
        ),
    )


@pytest.fixture
def executed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, datetime]]:
    calls: list[tuple[str, datetime]] = []

    def fake(
        settings: ApiSettings, db: Any, body: RunRequest, expected_run_id: str | None = None
    ) -> None:
        persist_week(calls, db, body, expected_run_id)

    monkeypatch.setattr(jobs, "execute_request", fake)
    return calls


@pytest.fixture
def worker_log(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Callable[[], str]:
    """The console log records written since the last call (design "Console log format")."""
    monkeypatch.setattr(logging_setup, "_settings", None)
    configure_logging("worker", level="info", fmt="console", color=False, capture_libraries=False)
    return lambda: "".join(capsys.readouterr())


def queued_weeks(api: ApiSettings, backfill_id: str) -> list[dict[str, Any]]:
    with connect(CONFIG.sql, DB) as db:
        return backfill.backfill_jobs(db, backfill_id)


def test_admission_queues_weeks_oldest_first_without_reserving_the_slot(api: ApiSettings) -> None:
    weeks = [at("2026-08-24"), at("2026-08-10"), at("2026-08-17")]
    row = backfill.submit_backfill(api, TEAM, weeks, "fake", "first", now=NOW)
    assert row["week_count"] == 3 and row["llm_mode"] == "fake"
    stored = queued_weeks(api, row["backfill_id"])
    assert [job["run_at"] for job in stored] == [
        datetime(2026, 8, 10),
        datetime(2026, 8, 17),
        datetime(2026, 8, 24),
    ]
    assert {job["status"] for job in stored} == {"queued"}
    assert {job["active_slot"] for job in stored} == {None}
    assert len({job["run_id"] for job in stored}) == 3
    # Retrying the same form returns the same backfill; other options are refused.
    again = backfill.submit_backfill(api, TEAM, weeks, "fake", "first", now=NOW)
    assert again["backfill_id"] == row["backfill_id"]
    with pytest.raises(HTTPException) as changed:
        backfill.submit_backfill(api, TEAM, weeks[:1], "fake", "first", now=NOW)
    assert changed.value.status_code == 409
    with pytest.raises(HTTPException) as second:
        backfill.submit_backfill(api, TEAM, [at("2026-09-07")], "fake", "second", now=NOW)
    assert second.value.status_code == 409 and "already in progress" in second.value.detail
    # Queued weeks reserve nothing: CLI, report and weekly writers still get the shared lock.
    with runner.schedule_lock(CONFIG, DB):
        pass


def test_admission_refuses_locked_and_unretained_weeks_storing_nothing(
    api: ApiSettings,
) -> None:
    with connect(CONFIG.sql, DB) as db:
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id="c" * 64,
                    run_at=datetime(2026, 8, 17),
                    window_start=datetime(2026, 8, 10),
                    window_end=datetime(2026, 8, 17),
                )
            ),
        )
        publish_run(db, "c" * 64, allow_gap=True)
    manual = jobs.submit_job(
        api, RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake"), "manual"
    )
    assert manual["status"] == "pending"
    for weeks, status, message in (
        ([at("2026-08-17")], 409, "Published weeks are locked"),
        ([at("2026-08-24"), at("2026-08-10")], 409, "Already queued or running"),
        ([at("2026-07-27")], 400, "retention"),
        ([at("2026-10-19")], 400, "has not finished"),
        ([], 400, "at least one week"),
    ):
        with pytest.raises(HTTPException) as refused:
            backfill.submit_backfill(
                api, TEAM, weeks, "fake", f"refused-{status}-{len(weeks)}", now=NOW
            )
        assert refused.value.status_code == status and message in refused.value.detail
    with pytest.raises(HTTPException) as unknown:
        backfill.submit_backfill(api, "no-such-team", [at("2026-08-10")], "fake", "team", now=NOW)
    assert unknown.value.status_code == 400
    with connect(CONFIG.sql, DB) as db:
        assert db.query_one("SELECT COUNT(*) AS n FROM run_backfills") == {"n": 0}


def test_worker_runs_manual_work_before_the_next_week_then_oldest_first(
    api: ApiSettings, executed: list[tuple[str, datetime]], monkeypatch: pytest.MonkeyPatch
) -> None:
    row = backfill.submit_backfill(
        api,
        TEAM,
        [at("2026-08-10"), at("2026-08-17"), at("2026-08-24")],
        "fake",
        "order",
        now=NOW,
    )
    manual: dict[str, Any] = {}

    def submit_during_week(
        settings: ApiSettings, db: Any, body: RunRequest, expected_run_id: str | None = None
    ) -> None:
        persist_week(executed, db, body, expected_run_id)
        if body.run_at and naive(body.run_at) == datetime(2026, 8, 17) and not manual:
            # The worker holds the execution lock for this week: a New run queues ahead.
            request = RunRequest(team=TEAM, run_at=at("2026-08-03"), llm="fake")
            manual.update(jobs.submit_job(api, request, "during-week"))

    monkeypatch.setattr(jobs, "execute_request", submit_during_week)
    while jobs.work_once(api):
        pass
    assert manual["status"] == "queued" and manual["active_slot"] is None
    assert [end for _, end in executed] == [
        datetime(2026, 8, 10),
        datetime(2026, 8, 17),
        datetime(2026, 8, 3),
        datetime(2026, 8, 24),
    ]
    with connect(CONFIG.sql, DB) as db:
        assert {job["status"] for job in backfill.backfill_jobs(db, row["backfill_id"])} == {
            "completed"
        }
        assert jobs.get_job(db, manual["job_id"])["status"] == "completed"
        assert db.query_one("SELECT job_id FROM run_jobs WHERE active_slot=1") is None


def test_manual_submission_without_backfill_queues_while_busy(
    api: ApiSettings, executed: list[tuple[str, datetime]]
) -> None:
    """Since 2026-10-26 a busy submission queues instead of being refused (docs/backfill.md)."""
    first = jobs.submit_job(api, RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake"), "one")
    assert first["status"] == "pending"
    other_team = jobs.submit_job(
        api, RunRequest(team="payments-core", run_at=at("2026-08-24"), llm="fake"), "two"
    )
    other_week = jobs.submit_job(
        api, RunRequest(team=TEAM, run_at=at("2026-08-17"), llm="off"), "three"
    )
    assert other_team["status"] == other_week["status"] == "queued"
    assert other_team["active_slot"] is None and other_week["active_slot"] is None
    # The same team and week again would rerun it and replace the first result.
    for key, request in (
        ("four", RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake")),
        ("five", RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="off")),
    ):
        with pytest.raises(HTTPException) as duplicate:
            jobs.submit_job(api, request, key)
        assert duplicate.value.status_code == 409
        assert "Already queued or running for this team" in duplicate.value.detail
        # The pending job cannot be removed, so the advice is only to wait.
        assert duplicate.value.detail.endswith("Wait for it to finish.")
    with pytest.raises(HTTPException) as queued_duplicate:
        jobs.submit_job(api, RunRequest(team=TEAM, run_at=at("2026-08-17"), llm="fake"), "six")
    assert queued_duplicate.value.status_code == 409
    assert queued_duplicate.value.detail.endswith("or remove it from the queue.")
    while jobs.work_once(api):
        pass
    assert executed == [
        (TEAM, datetime(2026, 8, 24)),
        ("payments-core", datetime(2026, 8, 24)),
        (TEAM, datetime(2026, 8, 17)),
    ]
    # Once the week has run, it can be submitted again.
    again = jobs.submit_job(
        api, RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake"), "seven"
    )
    assert again["status"] == "pending"


def test_manual_submission_queues_behind_a_run_without_a_job(
    api: ApiSettings, executed: list[tuple[str, datetime]]
) -> None:
    """A CLI run, report, weekly run or deletion holds the shared lock without a job record."""
    with runner.schedule_lock(CONFIG, DB):
        held = jobs.submit_job(
            api, RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake"), "behind-lock"
        )
        assert held["status"] == "queued" and held["active_slot"] is None
        assert jobs.work_once(api) is False
    assert jobs.work_once(api) is True
    assert executed == [(TEAM, datetime(2026, 8, 24))]
    with connect(CONFIG.sql, DB) as db:
        assert jobs.get_job(db, held["job_id"])["status"] == "completed"


def test_a_submission_waits_behind_runs_already_queued(
    api: ApiSettings, executed: list[tuple[str, datetime]]
) -> None:
    """Between the lock's release and the worker's next poll, a newer run cannot go first."""
    with runner.schedule_lock(CONFIG, DB):
        older = jobs.submit_job(
            api, RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake"), "older"
        )
    # The lock and the slot are free, but the older run has not been claimed yet.
    newer = jobs.submit_job(
        api, RunRequest(team="payments-core", run_at=at("2026-08-24"), llm="fake"), "newer"
    )
    assert older["status"] == newer["status"] == "queued"
    while jobs.work_once(api):
        pass
    assert executed == [(TEAM, datetime(2026, 8, 24)), ("payments-core", datetime(2026, 8, 24))]


def test_a_week_published_while_queued_is_skipped_without_reading_alerts(
    api: ApiSettings, executed: list[tuple[str, datetime]], worker_log: Callable[[], str]
) -> None:
    with runner.schedule_lock(CONFIG, DB):
        job = jobs.submit_job(
            api, RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake"), "published-later"
        )
    assert job["status"] == "queued"
    # Meanwhile the weekly schedule stores and publishes the same run.
    with connect(CONFIG.sql, DB) as db:
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id=str(job["run_id"]),
                    run_at=datetime(2026, 8, 24),
                    window_start=datetime(2026, 8, 17),
                    window_end=datetime(2026, 8, 24),
                )
            ),
        )
        publish_run(db, str(job["run_id"]), allow_gap=True)
    assert jobs.work_once(api) is True
    assert executed == []
    with connect(CONFIG.sql, DB) as db:
        skipped = jobs.get_job(db, job["job_id"])
        assert db.query_one("SELECT job_id FROM run_jobs WHERE active_slot=1") is None
    assert skipped["status"] == "failed" and skipped["active_slot"] is None
    assert skipped["error_summary"] == jobs.PUBLISHED_WHILE_WAITING
    log = worker_log()
    assert "run.job_skipped" in log and "run.job_started" not in log


def test_retrying_a_backfill_whose_only_failed_week_is_published_is_refused(
    api: ApiSettings,
) -> None:
    row = backfill.submit_backfill(api, TEAM, [at("2026-08-17")], "fake", "only", now=NOW)
    (week,) = queued_weeks(api, row["backfill_id"])
    with connect(CONFIG.sql, DB) as db:
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id=str(week["run_id"]),
                    run_at=datetime(2026, 8, 17),
                    window_start=datetime(2026, 8, 10),
                    window_end=datetime(2026, 8, 17),
                )
            ),
        )
        publish_run(db, str(week["run_id"]), allow_gap=True)
    assert jobs.work_once(api) is True
    with pytest.raises(HTTPException) as refused:
        backfill.retry_backfill(api, row["backfill_id"], now=NOW)
    assert refused.value.status_code == 409
    assert refused.value.detail == (
        "Every failed week is published now. Withdraw a week to run it again."
    )


def test_retrying_failed_weeks_leaves_out_a_week_published_while_queued(
    client: TestClient, api: ApiSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = backfill.submit_backfill(
        api, TEAM, [at("2026-08-10"), at("2026-08-17")], "fake", "mixed", now=NOW
    )
    older, newer = queued_weeks(api, row["backfill_id"])
    # The weekly schedule publishes the newer week's run before the worker reaches it.
    with connect(CONFIG.sql, DB) as db:
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id=str(newer["run_id"]),
                    run_at=datetime(2026, 8, 17),
                    window_start=datetime(2026, 8, 10),
                    window_end=datetime(2026, 8, 17),
                )
            ),
        )
        publish_run(db, str(newer["run_id"]), allow_gap=True)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Test failure")

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "execute_request", fail)
        assert jobs.work_once(api) and jobs.work_once(api)
    failed = {str(job["job_id"]): job for job in queued_weeks(api, row["backfill_id"])}
    assert failed[str(newer["job_id"])]["error_summary"] == jobs.PUBLISHED_WHILE_WAITING
    assert failed[str(older["job_id"])]["status"] == "failed"
    # The panel offers retry by the same rule: only for the week that is not published.
    page = client.get(f"/teams/{TEAM}").text
    assert f'action="/run-jobs/{older["job_id"]}/retry"' in page
    assert f'action="/run-jobs/{newer["job_id"]}/retry"' not in page
    assert "Retry failed week<" in page
    with pytest.raises(HTTPException) as locked:
        backfill.retry_backfill(api, row["backfill_id"], str(newer["job_id"]), now=NOW)
    assert locked.value.status_code == 409 and "Published weeks are locked" in locked.value.detail
    # Retrying every failed week retries the other one instead of refusing both.
    _, count = backfill.retry_backfill(api, row["backfill_id"], now=NOW)
    assert count == 1
    with connect(CONFIG.sql, DB) as db:
        latest = backfill.week_rows(backfill.backfill_jobs(db, row["backfill_id"]))
    assert [(week["run_at"], week["status"]) for week in latest] == [
        (datetime(2026, 8, 10), "queued"),
        (datetime(2026, 8, 17), "failed"),
    ]


def test_a_retry_with_the_same_key_gets_its_own_job_not_a_duplicate_refusal(
    api: ApiSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake")
    first = jobs.submit_job(api, request, "same-key")
    actual = jobs._existing_submission
    lookups = 0

    def committed_after_two_lookups(*args: Any) -> dict[str, Any] | None:
        # The first lookup and the recheck under the lock ran before the first commit.
        nonlocal lookups
        lookups += 1
        return None if lookups <= 2 else actual(*args)

    monkeypatch.setattr(jobs, "_existing_submission", committed_after_two_lookups)
    again = jobs.submit_job(api, request, "same-key")
    assert again["job_id"] == first["job_id"] and lookups == 3


def test_manual_submission_is_refused_for_a_week_a_backfill_queued(api: ApiSettings) -> None:
    backfill.submit_backfill(api, TEAM, [at("2026-08-17")], "fake", "queued-week", now=NOW)
    with pytest.raises(HTTPException) as refused:
        jobs.submit_job(api, RunRequest(team=TEAM, run_at=at("2026-08-17"), llm="off"), "same")
    assert refused.value.status_code == 409
    assert "Already queued or running for this team" in refused.value.detail
    other = jobs.submit_job(
        api, RunRequest(team="payments-core", run_at=at("2026-08-17"), llm="fake"), "other"
    )
    assert other["status"] == "pending"


def test_console_removes_a_queued_run_but_not_one_that_started(
    client: TestClient,
    api: ApiSettings,
    executed: list[tuple[str, datetime]],
    worker_log: Callable[[], str],
) -> None:
    first = jobs.submit_job(api, RunRequest(team=TEAM, run_at=at("2026-08-24"), llm="fake"), "a")
    queued = jobs.submit_job(api, RunRequest(team=TEAM, run_at=at("2026-08-17"), llm="fake"), "b")
    assert queued["status"] == "queued"
    page = client.get(f"/teams/{TEAM}?job_id={queued['job_id']}").text
    assert "is queued" in page and f'action="/run-jobs/{queued["job_id"]}/cancel"' in page
    removed = post(client, f"/run-jobs/{queued['job_id']}/cancel")
    assert removed.status_code == 303
    assert "done=Run+removed+from+the+queue" in removed.headers["location"]
    refused = post(client, f"/run-jobs/{first['job_id']}/cancel")
    assert "error=Only+a+queued+run+can+be+removed" in refused.headers["location"]
    again = post(client, f"/run-jobs/{queued['job_id']}/cancel")
    assert "error=" in again.headers["location"]
    assert client.post(f"/run-jobs/{queued['job_id']}/cancel", data={}).status_code == 403
    with connect(CONFIG.sql, DB) as db:
        cancelled = jobs.get_job(db, queued["job_id"])
        assert cancelled["status"] == "cancelled" and cancelled["active_slot"] is None
        assert jobs.get_job(db, first["job_id"])["status"] == "pending"
    assert "run.job_cancelled" in worker_log()
    while jobs.work_once(api):
        pass
    assert executed == [(TEAM, datetime(2026, 8, 24))]
    finished = post(client, f"/run-jobs/{first['job_id']}/cancel")
    assert "error=Only+a+queued+run+can+be+removed" in finished.headers["location"]
    # A cancelled week no longer counts as queued, so it can be submitted again.
    resubmitted = jobs.submit_job(
        api, RunRequest(team=TEAM, run_at=at("2026-08-17"), llm="fake"), "c"
    )
    assert resubmitted["status"] == "pending"


def hold_applock(resource: str) -> ExitStack:
    stack = ExitStack()
    db = stack.enter_context(connect(CONFIG.sql, DB, autocommit=True))
    result = db.query_one(
        "SET NOCOUNT ON; DECLARE @result INT; EXEC @result = sp_getapplock @Resource=:resource, "
        "@LockMode='Exclusive', @LockOwner='Session', @LockTimeout=0; SELECT @result AS result",
        {"resource": resource},
    )
    assert result is not None and int(result["result"]) >= 0
    return stack


def applock_free(resource: str) -> bool:
    with connect(CONFIG.sql, DB, autocommit=True) as db:
        row = db.query_one(
            "SELECT APPLOCK_TEST('public', :resource, 'Exclusive', 'Session') AS free",
            {"resource": resource},
        )
    return row is not None and int(row["free"]) == 1


def test_waiting_weekly_invocation_keeps_the_worker_off_backfill_weeks(
    api: ApiSettings, executed: list[tuple[str, datetime]], monkeypatch: pytest.MonkeyPatch
) -> None:
    backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "yield", now=NOW)
    held = hold_applock(runner.BACKFILL_YIELD_RESOURCE)
    with monkeypatch.context() as patch:

        def unexpected(*args: Any, **kwargs: Any) -> Any:
            pytest.fail("A yielded backfill must not contend for the execution lock")

        patch.setattr(jobs, "execution_lock", unexpected)
        assert jobs.work_once(api) is False
    held.close()
    assert executed == []
    assert jobs.work_once(api) is True
    assert executed == [(TEAM, datetime(2026, 8, 10))]


def test_weekly_lock_waits_for_the_running_week_only_during_a_backfill(api: ApiSettings) -> None:
    row = backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "wait", now=NOW)
    busy = ExitStack()
    busy.enter_context(runner.schedule_lock(CONFIG, DB))
    sleeps: list[float] = []

    def finish_week(seconds: float) -> None:
        sleeps.append(seconds)
        assert not applock_free(runner.BACKFILL_YIELD_RESOURCE)
        busy.close()

    with runner.weekly_lock(CONFIG, DB, poll_seconds=0.5, sleep=finish_week):
        assert sleeps == [0.5]
    assert applock_free(runner.BACKFILL_YIELD_RESOURCE)
    # Without a backfill in progress a busy lock still refuses at once.
    with connect(CONFIG.sql, DB) as db:
        backfill.cancel_backfill(db, row["backfill_id"])
    with runner.schedule_lock(CONFIG, DB):

        def never(seconds: float) -> None:
            pytest.fail("No backfill is in progress, so the weekly run must not wait")

        with pytest.raises(runner.WeeklyBusy), runner.weekly_lock(CONFIG, DB, sleep=never):
            pass


def test_weekly_lock_gives_up_after_the_wait(api: ApiSettings) -> None:
    backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "give-up", now=NOW)
    clock = iter([0.0, 10.0, 7300.0, 7300.0])
    with (
        runner.schedule_lock(CONFIG, DB),
        pytest.raises(runner.WeeklyBusy),
        runner.weekly_lock(
            CONFIG,
            DB,
            wait=timedelta(hours=2),
            sleep=lambda seconds: None,
            clock=lambda: next(clock),
        ),
    ):
        pass
    assert applock_free(runner.BACKFILL_YIELD_RESOURCE)


def post(client: TestClient, path: str, data: dict[str, Any] | None = None) -> Any:
    token = client.get("/csrf").json()["token"]
    return client.post(path, data={"csrf": token, **(data or {})})


def test_console_backfill_flow_from_dialog_to_dismissal(
    client: TestClient,
    api: ApiSettings,
    executed: list[tuple[str, datetime]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest = latest_week_end(datetime.now(UTC))
    first, second, third = latest - 3 * WEEK, latest - 2 * WEEK, latest - WEEK
    page = client.get(f"/teams/{TEAM}")
    assert page.status_code == 200
    assert 'id="new-runs"' in page.text and f'value="{third:%Y-%m-%d}"' in page.text
    weeks = [f"{day:%Y-%m-%d}" for day in (third, first, second)]
    # Several weeks picked in the New runs dialog are accepted as one backfill.
    form = {"week": weeks, "llm": "fake", "submission_key": "form-1", "weeks_form": "1"}
    accepted = post(client, f"/teams/{TEAM}/trigger", form)
    assert accepted.status_code == 303, accepted.text
    assert "3+runs+accepted" in accepted.headers["location"]
    again = post(client, f"/teams/{TEAM}/trigger", form)
    assert "done=" in again.headers["location"]
    page = client.get(f"/teams/{TEAM}").text
    assert "Running 3 weeks" in page and "data-backfill-url" in page
    assert "data-backfill-active" in page and "Several weeks are already running" in page
    with connect(CONFIG.sql, DB) as db:
        stored = db.query_one("SELECT backfill_id FROM run_backfills")
    assert stored is not None
    backfill_id = str(stored["backfill_id"])
    status = client.get(f"/backfills/{backfill_id}").json()
    assert status["active"] is True and status["llm_mode"] == "fake"
    assert [week["status"] for week in status["weeks"]] == ["queued"] * 3
    assert status["weeks"][0]["week_end"] == f"{first:%Y-%m-%d}T00:00:00.000Z"
    assert "requested_by" not in status
    oldest_job = status["weeks"][0]["job_id"]
    removed = post(client, f"/run-jobs/{oldest_job}/cancel")
    assert "Week+removed" in removed.headers["location"]

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Test failure")

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "execute_request", fail)
        assert jobs.work_once(api) is True
    assert jobs.work_once(api) is True
    assert executed == [(TEAM, third.replace(tzinfo=None))]
    weeks_now = client.get(f"/backfills/{backfill_id}").json()["weeks"]
    assert [week["status"] for week in weeks_now] == ["cancelled", "failed", "completed"]
    assert "retry this week" in weeks_now[1]["error_summary"]
    assert weeks_now[2]["result_url"].endswith("#selected-run")
    page = client.get(f"/teams/{TEAM}").text
    assert "Finished with 1 failed" in page and "Retry failed week" in page
    assert "Multi-week run" in page
    retried = post(client, f"/backfills/{backfill_id}/retry")
    assert "Retry+queued+for+1+failed+week" in retried.headers["location"]
    weeks_now = client.get(f"/backfills/{backfill_id}").json()["weeks"]
    assert weeks_now[1]["status"] == "queued" and weeks_now[1]["attempts"] == 2
    refused = post(client, f"/backfills/{backfill_id}/dismiss")
    assert "error=" in refused.headers["location"]
    cancelled = post(client, f"/backfills/{backfill_id}/cancel")
    assert "1+queued+week+cancelled" in cancelled.headers["location"]
    dismissed = post(client, f"/backfills/{backfill_id}/dismiss")
    assert "done=Dismissed" in dismissed.headers["location"]
    page = client.get(f"/teams/{TEAM}").text
    assert "data-backfill-url" not in page and "3 weeks" not in page
    assert client.post(f"/backfills/{backfill_id}/cancel", data={}).status_code == 403
    assert client.get("/backfills/" + "0" * 32).status_code == 404


def test_queued_manual_runs_keep_submission_order(
    api: ApiSettings, executed: list[tuple[str, datetime]]
) -> None:
    backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "manual-order", now=NOW)
    with connect(CONFIG.sql, DB) as db:
        week = jobs.claim_queued(db, datetime.now(UTC).replace(tzinfo=None))
    assert week is not None
    # Submitted first for the newer week, then for an older one: submission order wins.
    first = jobs.submit_job(
        api, RunRequest(team=TEAM, run_at=at("2026-10-12"), llm="fake"), "first-manual"
    )
    second = jobs.submit_job(
        api, RunRequest(team=TEAM, run_at=at("2026-08-03"), llm="fake"), "second-manual"
    )
    assert first["status"] == second["status"] == "queued"
    with connect(CONFIG.sql, DB) as db:
        jobs.finish_job(db, str(week["job_id"]), "completed")
    while jobs.work_once(api):
        pass
    assert [end for _, end in executed] == [datetime(2026, 10, 12), datetime(2026, 8, 3)]


class PausedDeletion(Database):
    """Stops a deletion after its checks, before it removes any row."""

    def __init__(self, db: Database, paused: Event, release: Event) -> None:
        super().__init__(db.connection)
        self.paused, self.release = paused, release

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        if sql.startswith("DELETE a FROM llm_review_attempts") and not self.paused.is_set():
            self.paused.set()
            assert self.release.wait(30), "The test must release the paused deletion"
        super().execute(sql, params)


@pytest.mark.parametrize("admission", ["backfill", "manual"])
def test_deletion_cannot_remove_a_week_queued_while_it_runs(
    api: ApiSettings, admission: str
) -> None:
    # Seed a run for the week ending 10 August with the identity a new admission computes.
    seed = backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "seed", now=NOW)
    target = queued_weeks(api, seed["backfill_id"])[0]
    with connect(CONFIG.sql, DB) as db:
        backfill.cancel_backfill(db, seed["backfill_id"])
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id=target["run_id"],
                    run_at=datetime(2026, 8, 10),
                    window_start=datetime(2026, 8, 3),
                    window_end=datetime(2026, 8, 10),
                )
            ),
        )
    paused, release = Event(), Event()

    def delete() -> str:
        # The console holds the shared lock around deletion, which makes manual admission
        # fall back to queueing without the execution lock.
        with (
            runner.schedule_lock(CONFIG, DB, allow_manual_job=True),
            connect(CONFIG.sql, DB) as db,
        ):
            return delete_run(PausedDeletion(db, paused, release), str(target["run_id"]))

    def admit() -> dict[str, Any]:
        if admission == "backfill":
            row = backfill.submit_backfill(
                api, TEAM, [at("2026-08-10")], "fake", "during-delete", now=NOW
            )
            return queued_weeks(api, row["backfill_id"])[0]
        request = RunRequest(team=TEAM, run_at=at("2026-08-10"), llm="fake")
        return jobs.submit_job(api, request, "during-delete")

    with ThreadPoolExecutor(max_workers=2) as pool:
        deletion = pool.submit(delete)
        try:
            assert paused.wait(30)
            accepted = pool.submit(admit)
            time.sleep(1.5)
            assert not accepted.done(), "Admission must wait for the deletion to finish"
        finally:
            release.set()
        assert deletion.result(timeout=60) == TEAM
        job = accepted.result(timeout=60)
    assert job["status"] == "queued" and job["run_id"] == target["run_id"]
    with connect(CONFIG.sql, DB) as db:
        assert jobs.get_job(db, str(job["job_id"]))["status"] == "queued"
        assert (
            db.query_one("SELECT run_id FROM runs WHERE run_id=:id", {"id": target["run_id"]})
            is None
        )


def test_retried_backfill_stays_visible_after_dismissal_or_a_newer_backfill(
    client: TestClient,
    api: ApiSettings,
    executed: list[tuple[str, datetime]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest = latest_week_end(datetime.now(UTC))
    older = backfill.submit_backfill(api, TEAM, [latest - 3 * WEEK], "fake", "older")
    panel = f'data-backfill-url="/backfills/{older["backfill_id"]}"'

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Test failure")

    def run_failing_week() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(jobs, "execute_request", fail)
            assert jobs.work_once(api)

    run_failing_week()
    # One tab dismisses the failed backfill; another still holds its Retry form.
    dismissed = post(client, f"/backfills/{older['backfill_id']}/dismiss")
    assert "done=Dismissed" in dismissed.headers["location"]
    assert 'id="backfill"' not in client.get(f"/teams/{TEAM}").text
    retried = post(client, f"/backfills/{older['backfill_id']}/retry")
    assert "Retry+queued" in retried.headers["location"]
    page = client.get(f"/teams/{TEAM}").text
    assert panel in page and "data-backfill-active" in page
    with connect(CONFIG.sql, DB) as db:
        assert backfill.get_backfill(db, older["backfill_id"])["dismissed_at"] is None
    # A newer backfill finishes after the older one fails again; retrying the older one
    # must still show its progress ahead of the newer finished panel.
    run_failing_week()
    backfill.submit_backfill(api, TEAM, [latest - 2 * WEEK], "fake", "newer")
    assert jobs.work_once(api)
    assert executed == [(TEAM, (latest - 2 * WEEK).replace(tzinfo=None))]
    assert panel not in client.get(f"/teams/{TEAM}").text
    post(client, f"/backfills/{older['backfill_id']}/retry")
    assert panel in client.get(f"/teams/{TEAM}").text


def test_retry_still_queues_after_an_earlier_attempts_run_is_deleted(
    settings: AdminSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "teams.json"
    registry.write_bytes(Path("config/teams.json").read_bytes())
    api = ApiSettings(CONFIG, database=DB, registry_path=str(registry))

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Test failure")

    monkeypatch.setattr(jobs, "execute_request", fail)
    row = backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "retry", now=NOW)
    first = queued_weeks(api, row["backfill_id"])[0]
    with connect(CONFIG.sql, DB) as db:
        # The week already had an unpublished run with the first attempt's identity.
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id=first["run_id"],
                    run_at=datetime(2026, 8, 10),
                    window_start=datetime(2026, 8, 3),
                    window_end=datetime(2026, 8, 10),
                )
            ),
        )
    assert jobs.work_once(api)
    # A change to the team's entry gives the second attempt a different run identity.
    document = json.loads(registry.read_bytes())
    next(t for t in document["teams"] if t["team_id"] == TEAM)["display_name"] += " (edited)"
    registry.write_text(json.dumps(document), encoding="utf-8")
    backfill.retry_backfill(api, row["backfill_id"], now=NOW)
    assert jobs.work_once(api)
    attempts = queued_weeks(api, row["backfill_id"])
    assert [job["status"] for job in attempts] == ["failed", "failed"]
    assert attempts[0]["run_id"] != attempts[1]["run_id"]
    with connect(CONFIG.sql, DB) as db:
        # Deleting the first run also removes the first attempt's job record.
        assert delete_run(db, str(first["run_id"])) == TEAM
    backfill.retry_backfill(api, row["backfill_id"], now=NOW)
    remaining = queued_weeks(api, row["backfill_id"])
    assert [job["status"] for job in remaining] == ["failed", "queued"]
    assert len({job["idempotency_key"] for job in remaining}) == 2


def test_queued_week_blocks_deleting_the_run_it_would_recreate(
    client: TestClient, api: ApiSettings
) -> None:
    row = backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "delete", now=NOW)
    job = queued_weeks(api, row["backfill_id"])[0]
    with connect(CONFIG.sql, DB) as db:
        persist_run(
            db,
            PersistencePayload(
                run=sample_run(
                    run_id=job["run_id"],
                    run_at=datetime(2026, 8, 10),
                    window_start=datetime(2026, 8, 3),
                    window_end=datetime(2026, 8, 10),
                )
            ),
        )
    refused = post(client, f"/runs/{job['run_id']}/delete", {"confirm_delete": "1"})
    assert "queued+run+would+recreate" in refused.headers["location"]
    with connect(CONFIG.sql, DB) as db:
        assert db.query_one("SELECT run_id FROM runs") == {"run_id": job["run_id"]}


def test_queued_manual_status_is_public_and_shown_in_the_workspace(
    client: TestClient, api: ApiSettings
) -> None:
    backfill.submit_backfill(api, TEAM, [at("2026-08-10")], "fake", "status", now=NOW)
    with connect(CONFIG.sql, DB) as db:
        claimed = jobs.claim_queued(db, datetime.now(UTC).replace(tzinfo=None))
    assert claimed is not None and claimed["status"] == "running"
    token = client.get("/csrf").json()["token"]
    response = client.post(
        "/run-jobs",
        json={"team": TEAM, "run_at": "2026-08-24T00:00:00Z", "llm": "fake"},
        headers={"X-CSRF-Token": token, "Idempotency-Key": "queued-json"},
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    page = client.get(f"/teams/{TEAM}").text
    assert "Queued. It starts when the runs ahead of it finish." in page


def test_interrupted_week_fails_and_asks_to_retry_the_week(api: ApiSettings) -> None:
    row = backfill.submit_backfill(api, TEAM, [at("2026-08-17")], "fake", "lost", now=NOW)
    with connect(CONFIG.sql, DB) as db:
        # A worker claimed the week, then died before committing any analysis.
        claimed = jobs.claim_queued(db, datetime.now(UTC).replace(tzinfo=None))
    assert claimed is not None and claimed["backfill_id"] == row["backfill_id"]
    assert jobs.work_once(api) is False
    (week,) = queued_weeks(api, row["backfill_id"])
    assert week["status"] == "failed" and week["active_slot"] is None
    assert week["error_summary"] == "Worker interrupted. Retry this week."
