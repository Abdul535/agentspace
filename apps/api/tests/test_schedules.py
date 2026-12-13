"""Scheduled runs (ADR-046): schedules fire once per due time, through the run queue, and stop when they keep failing.

Most tests use an API with no worker inside, so nothing ticks on its own: the test calls `Scheduler.tick` itself
and moves a schedule's `next_fire_at` into the past to make it due.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg import db_rows, mark_done, mark_running
from sqlmodel.ext.asyncio.session import AsyncSession
from test_runs import GatedProvider, make_client, portal, wait_for

from agentspace.ai.provider import Provider
from agentspace.ai.providers import MissingApiKeyError
from agentspace.schedules.scheduler import Scheduler
from agentspace.services import ProviderLookup, ProviderSource, Services

HOURLY = {"type": "interval", "minutes": 60}


@pytest.fixture
def provider() -> GatedProvider:
    return GatedProvider()


@pytest.fixture
def api(tmp_path: Path, provider: GatedProvider) -> Iterator[TestClient]:
    """An API with no worker inside: runs stay queued and schedules fire only when the test ticks."""
    with make_client(tmp_path, provider, embedded_worker=False) as client:
        yield client


def services_of(client: TestClient) -> Services:
    """The app's shared services."""
    return cast(FastAPI, client.app).state.services


def scheduler(client: TestClient) -> Scheduler:
    """A scheduler on the app's database, runs and providers, as a worker's would be."""
    return Scheduler.from_services(services_of(client))


def tick(client: TestClient, s: Scheduler | None = None) -> int:
    """One tick of a scheduler, on the app's event loop; how many schedules it fired."""
    return portal(client).call((s or scheduler(client)).tick)


def make_session(client: TestClient) -> str:
    return client.post("/sessions", json={}).json()["id"]


def make_schedule(client: TestClient, session_id: str, **fields: object) -> dict:
    body = {"session_id": session_id, "name": "Morning check", "prompt": "check X", "frequency": HOURLY} | fields
    response = client.post("/schedules", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def make_due(schedule_id: str, ago: str = "1 second") -> None:
    """Move the schedule's next fire into the past, as if its time had come."""
    db_rows("UPDATE schedules SET next_fire_at = now() - $2::text::interval WHERE id = $1", schedule_id, ago)


def fires(schedule_id: str) -> list[tuple[str, str | None]]:
    """Each fire's outcome and run id, oldest first."""
    rows = db_rows("SELECT outcome, run_id FROM schedule_fires WHERE schedule_id = $1 ORDER BY due_at", schedule_id)
    return [(outcome, run_id) for outcome, run_id in rows]


def runs_of_session(session_id: str) -> list[tuple[str, str]]:
    return [(i, s) for i, s in db_rows("SELECT id, status FROM runs WHERE session_id = $1", session_id)]


def no_key() -> ProviderSource:
    """A provider source whose users saved no key."""

    async def source(db: AsyncSession, user_id: str) -> ProviderLookup:
        def lookup(name: str) -> Provider:
            raise MissingApiKeyError(name)

        return lookup

    return source


# ---- The API ----


def test_a_new_schedule_is_listed_with_its_next_run_and_no_result_yet(api: TestClient) -> None:
    session_id = make_session(api)
    created = make_schedule(api, session_id, frequency={"type": "cron", "expression": "0 9 * * *"}, timezone="UTC")
    assert created["status"] == "active" and created["next_fire_at"].endswith(("09:00:00Z", "09:00:00+00:00"))
    [listed] = api.get("/schedules").json()
    assert listed["id"] == created["id"] and listed["last_fire"] is None and listed["session_id"] == session_id


@pytest.mark.parametrize(
    ("frequency", "timezone", "words"),
    [
        ({"type": "interval", "minutes": 1}, "UTC", "at least 5 minutes"),
        ({"type": "cron", "expression": "* * * * *"}, "UTC", "every 5 minutes"),
        ({"type": "cron", "expression": "nonsense"}, "UTC", "five fields"),
        ({"type": "cron", "expression": "0 9 * * *"}, "Nowhere/Land", "time zone"),
    ],
)
def test_a_schedule_that_would_misfire_is_refused_with_why(
    api: TestClient, frequency: dict, timezone: str, words: str
) -> None:
    body = {"session_id": make_session(api), "name": "x", "prompt": "y", "frequency": frequency, "timezone": timezone}
    response = api.post("/schedules", json=body)
    assert response.status_code == 422 and words in response.json()["detail"]


def test_a_blank_name_or_prompt_is_refused(api: TestClient) -> None:
    session_id = make_session(api)
    for fields in ({"name": "   "}, {"prompt": " \n"}):
        body = {"session_id": session_id, "name": "n", "prompt": "p", "frequency": HOURLY} | fields
        assert api.post("/schedules", json=body).status_code == 422


def test_a_schedule_on_someone_elses_or_a_missing_session_is_a_404(api: TestClient) -> None:
    body = {"session_id": "0" * 32, "name": "n", "prompt": "p", "frequency": HOURLY}
    assert api.post("/schedules", json=body).status_code == 404


def test_a_user_can_have_only_so_many_schedules(tmp_path: Path, provider: GatedProvider) -> None:
    with make_client(tmp_path, provider, embedded_worker=False, max_schedules_per_user=2) as api:
        session_id = make_session(api)
        make_schedule(api, session_id)
        make_schedule(api, session_id)
        body = {"session_id": session_id, "name": "n", "prompt": "p", "frequency": HOURLY}
        refused = api.post("/schedules", json=body)
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == "too_many_schedules"


def test_pause_stops_firing_and_resume_skips_what_fell_due_meanwhile(api: TestClient) -> None:
    schedule = make_schedule(api, make_session(api))
    assert api.patch(f"/schedules/{schedule['id']}", json={"status": "paused"}).json()["status"] == "paused"
    make_due(schedule["id"], "3 hours")
    assert tick(api) == 0
    resumed = api.patch(f"/schedules/{schedule['id']}", json={"status": "active"}).json()
    # The next fire is in the future again: the three missed hours are not owed.
    assert resumed["status"] == "active" and resumed["next_fire_at"] > api.get("/schedules").json()[0]["created_at"]
    assert tick(api) == 0 and fires(schedule["id"]) == []


def test_delete_removes_the_schedule_and_its_fires(api: TestClient) -> None:
    schedule = make_schedule(api, make_session(api))
    make_due(schedule["id"])
    tick(api)
    assert api.delete(f"/schedules/{schedule['id']}").status_code == 204
    assert api.get("/schedules").json() == [] and fires(schedule["id"]) == []
    assert api.delete(f"/schedules/{schedule['id']}").status_code == 404


def test_past_runs_page_newest_first_with_the_run_status(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    for _ in range(3):
        make_due(schedule["id"])
        tick(api)
        db_rows("UPDATE runs SET status = 'done', ended_at = now() WHERE session_id = $1", session_id)
    page = api.get(f"/schedules/{schedule['id']}/fires", params={"limit": 2}).json()
    assert [f["run_status"] for f in page["fires"]] == ["done", "done"] and page["next_before"] is not None
    rest = api.get(f"/schedules/{schedule['id']}/fires", params={"before": page["next_before"]}).json()
    assert len(rest["fires"]) == 1 and rest["next_before"] is None
    assert rest["fires"][0]["due_at"] < page["fires"][-1]["due_at"]


# ---- Firing ----


def test_a_due_schedule_queues_its_prompt_on_the_session_once(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    make_due(schedule["id"])
    assert tick(api) == 1
    [(outcome, run_id)] = fires(schedule["id"])
    assert outcome == "queued" and runs_of_session(session_id) == [(run_id, "queued")]
    # The prompt is saved to the session like one the user typed, so the reply lands under it.
    messages = api.get(f"/sessions/{session_id}").json()["messages"]
    assert [(m["role"], m["content"]) for m in messages] == [("user", "check X")]
    # It is no longer due: a second tick fires nothing.
    assert tick(api) == 0
    listed = api.get("/schedules").json()[0]
    assert listed["last_fire"]["run_status"] == "queued" and listed["last_fire"]["late"] is False


def test_two_schedulers_ticking_at_once_fire_a_due_schedule_once(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    make_due(schedule["id"])
    first, second = scheduler(api), scheduler(api)
    holding = asyncio.Event()
    go_on = asyncio.Event()

    async def pause_after_claim() -> None:
        """Hold the first scheduler's claim open while the second one ticks."""
        holding.set()
        await go_on.wait()

    first.claimed = pause_after_claim

    async def race() -> tuple[int, int]:
        a = asyncio.create_task(first.tick())
        await holding.wait()
        # The row is locked by the first claim: the second skips it instead of waiting or firing it too.
        b = await asyncio.wait_for(second.tick(), 5)
        go_on.set()
        return await a, b

    assert portal(api).call(race) == (1, 0)
    assert len(fires(schedule["id"])) == 1 and len(runs_of_session(session_id)) == 1


def test_a_due_time_can_be_recorded_only_once(api: TestClient) -> None:
    schedule = make_schedule(api, make_session(api))
    make_due(schedule["id"])
    tick(api)
    [(due_at,)] = db_rows("SELECT due_at FROM schedule_fires WHERE schedule_id = $1", schedule["id"])
    with pytest.raises(Exception, match="schedule_fires_once"):
        db_rows(
            "INSERT INTO schedule_fires (id, schedule_id, user_id, due_at, fired_at, outcome)"
            " VALUES ('x', $1, 'local', $2, now(), 'firing')",
            schedule["id"],
            due_at,
        )


def test_after_downtime_a_schedule_catches_up_once_and_says_it_was_late(api: TestClient) -> None:
    schedule = make_schedule(api, make_session(api))
    make_due(schedule["id"], "3 days 10 minutes")
    assert tick(api) == 1
    assert tick(api) == 0
    assert len(fires(schedule["id"])) == 1
    listed = api.get("/schedules").json()[0]
    assert listed["last_fire"]["late"] is True
    # The next slot keeps the hourly phase and is in the future: ~50 minutes from now.
    [(minutes,)] = db_rows(
        "SELECT extract(epoch FROM next_fire_at - now()) / 60 FROM schedules WHERE id = $1", schedule["id"]
    )
    assert 45 < float(minutes) <= 50


def test_a_busy_session_skips_the_fire_without_counting_a_failure(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    run_id = mark_running(session_id)
    for _ in range(4):
        make_due(schedule["id"])
        tick(api)
    assert [outcome for outcome, _ in fires(schedule["id"])] == ["skipped"] * 4
    assert runs_of_session(session_id) == [(run_id, "running")]
    listed = api.get("/schedules").json()[0]
    assert listed["status"] == "active" and "still running" in listed["last_fire"]["detail"]
    mark_done(run_id)


def test_without_a_key_it_fails_and_pauses_after_three_failures_in_a_row(api: TestClient) -> None:
    services_of(api).providers = no_key()
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    for _ in range(3):
        make_due(schedule["id"])
        tick(api)
    assert [outcome for outcome, _ in fires(schedule["id"])] == ["failed"] * 3
    listed = api.get("/schedules").json()[0]
    assert listed["status"] == "paused" and "Paused after 3 failed runs" in listed["pause_reason"]
    assert "API key" in listed["pause_reason"] and runs_of_session(session_id) == []
    # Resuming starts the count again: one more failure doesn't pause it.
    api.patch(f"/schedules/{schedule['id']}", json={"status": "active"})
    make_due(schedule["id"])
    tick(api)
    assert api.get("/schedules").json()[0]["status"] == "active"


def test_runs_that_end_in_errors_pause_the_schedule_before_its_next_fire(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    for _ in range(3):
        make_due(schedule["id"])
        tick(api)
        db_rows("UPDATE runs SET status = 'error', ended_at = now() WHERE session_id = $1", session_id)
    make_due(schedule["id"])
    assert tick(api) == 0
    listed = api.get("/schedules").json()[0]
    assert listed["status"] == "paused" and "ended with an error" in listed["pause_reason"]
    assert len(fires(schedule["id"])) == 3


def test_a_successful_run_resets_the_failing_streak(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    for status in ("error", "done", "error", "error"):
        make_due(schedule["id"])
        tick(api)
        db_rows(
            "UPDATE runs SET status = $2, ended_at = now() WHERE session_id = $1 AND status = 'queued'",
            session_id,
            status,
        )
    make_due(schedule["id"])
    assert tick(api) == 1  # two errors in a row since the success: still active


def test_an_archived_session_pauses_its_schedules_at_once(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    api.post(f"/sessions/{session_id}/archive")
    make_due(schedule["id"])
    tick(api)
    listed = api.get("/schedules").json()[0]
    assert listed["status"] == "paused" and "archived" in listed["pause_reason"]
    assert runs_of_session(session_id) == []


def test_a_deleted_session_takes_its_schedules_with_it(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    make_due(schedule["id"])
    db_rows("DELETE FROM sessions WHERE id = $1", session_id)
    assert tick(api) == 0 and api.get("/schedules").json() == [] and fires(schedule["id"]) == []


def test_a_session_deleted_between_the_claim_and_the_run_starts_nothing(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    make_due(schedule["id"])
    s = scheduler(api)

    async def claim_delete_fire() -> None:
        """A tick's two steps, with the session deleted in between."""
        [claim] = await s.claim()
        await asyncio.to_thread(db_rows, "DELETE FROM sessions WHERE id = $1", session_id)
        await s.fire(claim)

    portal(api).call(claim_delete_fire)
    assert runs_of_session(session_id) == [] and api.get("/schedules").json() == []


def test_a_fire_left_half_done_by_a_crash_is_failed_not_fired_again(api: TestClient) -> None:
    schedule = make_schedule(api, make_session(api))
    db_rows(
        "INSERT INTO schedule_fires (id, schedule_id, user_id, due_at, fired_at, outcome)"
        " VALUES ('stuck', $1, 'local', now() - interval '1 hour', now() - interval '10 minutes', 'firing')",
        schedule["id"],
    )
    tick(api)
    assert db_rows("SELECT outcome, detail FROM schedule_fires WHERE id = 'stuck'")[0][0] == "failed"


def test_the_worker_inside_the_api_fires_due_schedules_on_its_own(tmp_path: Path, provider: GatedProvider) -> None:
    with make_client(tmp_path, provider, scheduler_tick_seconds=0.1) as api:
        session_id = make_session(api)
        schedule = make_schedule(api, session_id)
        make_due(schedule["id"])
        wait_for(lambda: len(fires(schedule["id"])) == 1)
        portal(api).call(provider.gate.set)
        wait_for(lambda: [s for _, s in runs_of_session(session_id)] == ["done"])
        replies = [m["role"] for m in api.get(f"/sessions/{session_id}").json()["messages"]]
        assert replies == ["user", "assistant"]
