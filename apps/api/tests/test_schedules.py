"""Scheduled runs (ADR-046): schedules fire once per due time, through the run queue, and stop when they keep failing.

Most tests use an API with no worker inside, so nothing ticks on its own: the test calls `Scheduler.tick` itself
and moves a schedule's `next_fire_at` into the past to make it due.
"""

import asyncio
import json
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg import db_rows, mark_done, mark_running
from sqlmodel.ext.asyncio.session import AsyncSession
from test_runs import GatedProvider, in_background, make_client, portal, run_priorities, run_statuses, wait_for
from transcript import transcript

from agentspace.ai.provider import Provider
from agentspace.ai.providers import MissingApiKeyError
from agentspace.schedules.scheduler import BATCH, FIRE_AT_ONCE, Claim, Result, Scheduler
from agentspace.schedules.timing import SPREAD, offset_seconds
from agentspace.services import ProviderLookup, ProviderSource, Services
from agentspace.session.models import RunPriority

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


def due_schedules(client: TestClient, count: int) -> list[str]:
    """`count` hourly schedules due a moment ago, each on a chat of its own, written straight to the tables; their ids.

    With no offset (the column's default), so all of them are due at the same moment: the most a tick ever meets.
    """
    template = make_session(client)
    copies = db_rows(
        "INSERT INTO sessions (id, provider, model, system_prompt, tools, thinking_level, user_id, allowed_tools,"
        " approval_mode, created_at, updated_at)"
        " SELECT md5(random()::text || n), provider, model, system_prompt, tools, thinking_level, user_id,"
        " allowed_tools, approval_mode, now(), now() FROM sessions, generate_series(1, $2) AS n WHERE id = $1"
        " RETURNING id",
        template,
        count,
    )
    rows = db_rows(
        "INSERT INTO schedules (id, user_id, session_id, name, prompt, frequency, timezone, status, next_fire_at,"
        " counting_from, created_at, updated_at)"
        " SELECT md5(id || ':schedule'), user_id, id, 'Morning check', 'check X', $2::jsonb, 'UTC', 'active',"
        " now() - interval '1 second', now(), now(), now() FROM sessions WHERE id = ANY($1::text[]) RETURNING id",
        [session_id for (session_id,) in copies],
        json.dumps(HOURLY),
    )
    return [schedule_id for (schedule_id,) in rows]


def fire_counts() -> dict[str, int]:
    """How many fires each schedule has recorded."""
    return dict(db_rows("SELECT schedule_id, count(*)::int FROM schedule_fires GROUP BY schedule_id"))


def moment(text: str) -> datetime:
    """A time the API returned."""
    return datetime.fromisoformat(text)


def yesterday_at_nine() -> datetime:
    """09:00 UTC yesterday, by the database's clock: a daily schedule's time that has passed."""
    [(nine,)] = db_rows("SELECT date_trunc('day', now(), 'UTC') - interval '15 hours'")
    return nine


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
    assert created["status"] == "active" and created["next_due_at"].endswith(("09:00:00Z", "09:00:00+00:00"))
    # It starts at its own moment in the minutes after 09:00 (ADR-084).
    assert timedelta(0) <= moment(created["next_fire_at"]) - moment(created["next_due_at"]) < SPREAD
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
    paused = api.patch(f"/schedules/{schedule['id']}", json={"status": "paused"}).json()
    assert paused["status"] == "paused" and paused["next_due_at"] is None and paused["next_fire_at"] is None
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


# ---- Spread over the minutes after their time (ADR-084) ----


def test_each_schedule_starts_at_its_own_moment_after_its_time_and_keeps_it(api: TestClient) -> None:
    created = make_schedule(api, make_session(api), frequency={"type": "cron", "expression": "0 9 * * *"})
    offset = timedelta(seconds=offset_seconds(created["id"]))
    assert timedelta(0) <= offset < SPREAD
    assert db_rows("SELECT offset_seconds FROM schedules WHERE id = $1", created["id"]) == [(offset.seconds,)]

    def start_after_time() -> timedelta:
        """How long after its next time the schedule's next run starts, as the list says."""
        [listed] = api.get("/schedules").json()
        return moment(listed["next_fire_at"]) - moment(listed["next_due_at"])

    assert start_after_time() == offset
    # Yesterday's 09:00 came while the servers were down: it fires once, under its own time, and moves on to the
    # next 09:00 at the same moment after it.
    db_rows(
        "UPDATE schedules SET next_fire_at = $2::timestamptz + offset_seconds * interval '1 second' WHERE id = $1",
        created["id"],
        yesterday_at_nine(),
    )
    assert tick(api) == 1
    [listed] = api.get("/schedules").json()
    assert moment(listed["last_fire"]["due_at"]) == yesterday_at_nine()
    assert listed["next_due_at"].endswith(("09:00:00Z", "09:00:00+00:00")) and start_after_time() == offset
    # Paused and resumed, the same again.
    api.patch(f"/schedules/{created['id']}", json={"status": "paused"})
    api.patch(f"/schedules/{created['id']}", json={"status": "active"})
    assert start_after_time() == offset


def test_a_cron_start_an_older_server_set_without_its_offset_fires_once_under_its_own_time(api: TestClient) -> None:
    created = make_schedule(api, make_session(api), frequency={"type": "cron", "expression": "0 9 * * *"})
    # How the code before ADR-084 leaves a schedule mid-deploy: the next start is the time itself, no offset.
    db_rows(
        "UPDATE schedules SET next_fire_at = $2, offset_seconds = 200 WHERE id = $1", created["id"], yesterday_at_nine()
    )
    [listed] = api.get("/schedules").json()
    assert moment(listed["next_due_at"]) == yesterday_at_nine()
    assert tick(api) == 1 and tick(api) == 0
    [listed] = api.get("/schedules").json()
    assert moment(listed["last_fire"]["due_at"]) == yesterday_at_nine()
    # Back to its own moment from the next time on.
    assert moment(listed["next_fire_at"]) - moment(listed["next_due_at"]) == timedelta(seconds=200)


def test_schedules_set_for_the_same_time_start_one_by_one_over_the_minutes_after_it(api: TestClient) -> None:
    ids = [make_schedule(api, make_session(api))["id"] for _ in range(20)]
    # Two and a half minutes after the time they share: the ones whose own moment has come fire, the rest wait.
    # Half a second more, so a tick a moment after this still finds the same ones due.
    db_rows("UPDATE schedules SET next_fire_at = now() - interval '150.5 seconds' + offset_seconds * interval '1 s'")
    started = {schedule_id for schedule_id in ids if offset_seconds(schedule_id) <= 150}
    assert 0 < len(started) < len(ids)  # their ids are random, but 20 of them all on one side is next to impossible
    assert tick(api) == len(started)
    assert set(fire_counts()) == started
    # Each fire is recorded under the time they share, not the moment it started.
    assert len(db_rows("SELECT DISTINCT due_at FROM schedule_fires")) == 1


def test_a_run_that_starts_at_its_schedules_moment_is_on_time_not_late(api: TestClient) -> None:
    schedule = make_schedule(api, make_session(api))
    # Four minutes after its time, near the most a schedule's own moment can be.
    db_rows(
        "UPDATE schedules SET offset_seconds = 240, next_fire_at = now() - interval '1 second' WHERE id = $1",
        schedule["id"],
    )
    tick(api)
    fire = api.get("/schedules").json()[0]["last_fire"]
    assert moment(fire["fired_at"]) - moment(fire["due_at"]) > timedelta(minutes=4) and fire["late"] is False


# ---- Firing ----


def test_a_due_schedule_queues_its_prompt_on_the_session_once(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    make_due(schedule["id"])
    assert tick(api) == 1
    [(outcome, run_id)] = fires(schedule["id"])
    assert outcome == "queued" and runs_of_session(session_id) == [(run_id, "queued")]
    # Nobody is waiting on it, so it waits behind people's runs (ADR-084).
    assert run_priorities(session_id) == [RunPriority.BACKGROUND]
    # The prompt is saved to the session like one the user typed, so the reply lands under it.
    messages = transcript(api, session_id)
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
        [claim], _ = await s.claim()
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


# ---- Many due at once (ADR-084) ----


def test_a_tick_fires_everything_due_not_only_its_first_batch(api: TestClient) -> None:
    ids = due_schedules(api, 2 * BATCH + 10)
    assert tick(api) == len(ids)
    assert tick(api) == 0 and fire_counts() == dict.fromkeys(ids, 1)


def test_a_tick_fires_a_few_schedules_at_once_and_never_more(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    due_schedules(api, BATCH)
    s = scheduler(api)
    start = s.start
    going = 0
    most = 0

    async def counted(claim: Claim) -> Result:
        """Start the fire as usual, counting how many are under way at once."""
        nonlocal going, most
        going += 1
        most = max(most, going)
        try:
            # Long enough for every fire allowed to run beside this one to start meanwhile.
            await asyncio.sleep(0.05)
            return await start(claim)
        finally:
            going -= 1

    monkeypatch.setattr(s, "start", counted)
    assert tick(api, s) == BATCH
    # Each fire holds a database connection: a burst takes a few of the worker's, never all of them (ADR-081).
    assert most == FIRE_AT_ONCE


def test_two_schedulers_draining_at_once_fire_each_due_schedule_once(api: TestClient) -> None:
    ids = due_schedules(api, 3 * BATCH)
    first, second = scheduler(api), scheduler(api)

    async def both() -> list[int]:
        """Both schedulers' ticks at the same time, as two workers' would be."""
        return list(await asyncio.gather(first.tick(), second.tick()))

    assert sum(portal(api).call(both)) == len(ids)
    assert fire_counts() == dict.fromkeys(ids, 1)


def test_a_stopping_scheduler_fires_what_it_claimed_and_leaves_the_rest_due(api: TestClient) -> None:
    ids = due_schedules(api, BATCH + 5)
    s = scheduler(api)

    async def stop_during_the_first_batch() -> int:
        """Tick with the worker told to stop while its first batch is claimed."""
        stopping = asyncio.Event()

        async def claimed() -> None:
            """The test hook a claim calls once its rows are locked: the worker is told to stop right then."""
            stopping.set()

        s.claimed = claimed
        return await s.tick(stopping)

    assert portal(api).call(stop_during_the_first_batch) == BATCH
    # Nothing it claimed is left half-done, and the rest wait for the next worker's tick.
    assert db_rows("SELECT count(*) FROM schedule_fires WHERE outcome = 'firing'") == [(0,)]
    assert len(fire_counts()) == BATCH
    assert tick(api) == len(ids) - BATCH


def test_a_due_time_already_recorded_moves_the_schedule_on_without_a_second_run(api: TestClient) -> None:
    session_id = make_session(api)
    schedule = make_schedule(api, session_id)
    other = make_schedule(api, make_session(api))
    for schedule_id in (schedule["id"], other["id"]):
        make_due(schedule_id)
    # As a server on the code before ADR-084 could leave it mid-deploy: this due time already has its fire.
    db_rows(
        "INSERT INTO schedule_fires (id, schedule_id, user_id, due_at, fired_at, outcome)"
        " SELECT 'earlier', id, user_id, next_fire_at - offset_seconds * interval '1 second', now(), 'queued'"
        " FROM schedules WHERE id = $1",
        schedule["id"],
    )
    # The other schedule fires as usual: one schedule's history can't hold up the whole tick.
    assert tick(api) == 1
    assert [outcome for outcome, _ in fires(other["id"])] == ["queued"]
    assert runs_of_session(session_id) == [] and fire_counts()[schedule["id"]] == 1
    [(waiting,)] = db_rows("SELECT next_fire_at > now() FROM schedules WHERE id = $1", schedule["id"])
    assert waiting is True and tick(api) == 0


def test_a_fire_that_cant_be_recorded_leaves_the_rest_of_its_batch_firing(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = due_schedules(api, FIRE_AT_ONCE + 1)
    s = scheduler(api)
    settle = s.settle
    lost: list[str] = []

    async def fails_once(claim: Claim, result: Result) -> None:
        """Record the result as usual, except the first one's, which a database blip loses."""
        if not lost:
            lost.append(claim.schedule_id)
            raise ConnectionError("the database went away")
        await settle(claim, result)

    monkeypatch.setattr(s, "settle", fails_once)
    assert tick(api, s) == len(ids)
    still_firing = [
        schedule_id for (schedule_id,) in db_rows("SELECT schedule_id FROM schedule_fires WHERE outcome = 'firing'")
    ]
    # Left for a later tick to fail as stuck (ADR-046 §1); the others of its batch were still recorded.
    assert still_firing == lost and fire_counts() == dict.fromkeys(ids, 1)


def test_a_prompt_typed_while_500_schedules_fire_at_once_starts_within_seconds(
    tmp_path: Path, provider: GatedProvider
) -> None:
    # Room for all of one user's runs: this is about the queue, not the cap on a user's runs (ADR-026).
    settings = {"max_runs_per_user": 1000}
    with make_client(tmp_path, provider, embedded_worker=False, **settings) as api:
        person = make_session(api)
        # All due at the same moment, the most a scheduler meets (after downtime): the spread can't help here.
        ids = due_schedules(api, 500)
        assert tick(api) == len(ids)
        assert db_rows("SELECT count(*) FROM runs WHERE status = 'queued'") == [(500,)]

        def running() -> int:
            """How many runs a worker is driving."""
            return db_rows("SELECT count(*) FROM runs WHERE status = 'running'")[0][0]

        # A worker with 4 slots: the scheduled runs may hold only half of them (the default share).
        with make_client(tmp_path, provider, worker_concurrency=4, **settings) as worker:
            wait_for(lambda: running() >= 2)
            time.sleep(0.3)
            assert running() == 2
            sent = time.monotonic()
            post = in_background(lambda: api.post(f"/sessions/{person}/messages", json={"content": "hi"}))
            wait_for(lambda: run_statuses(person) == ["running"])
            assert time.monotonic() - sent < 3
            assert run_priorities(person) == [RunPriority.PERSON]
            # Done: drop the scheduled runs still waiting and let the ones going finish, so the worker can stop.
            db_rows("UPDATE runs SET status = 'aborted', ended_at = now() WHERE status = 'queued'")
            portal(worker).call(provider.gate.set)
            post["thread"].join(10)
        assert run_statuses(person) == ["done"]


def test_the_worker_inside_the_api_fires_due_schedules_on_its_own(tmp_path: Path, provider: GatedProvider) -> None:
    with make_client(tmp_path, provider, scheduler_tick_seconds=0.1) as api:
        session_id = make_session(api)
        schedule = make_schedule(api, session_id)
        make_due(schedule["id"])
        wait_for(lambda: len(fires(schedule["id"])) == 1)
        portal(api).call(provider.gate.set)
        wait_for(lambda: [s for _, s in runs_of_session(session_id)] == ["done"])
        replies = [m["role"] for m in transcript(api, session_id)]
        assert replies == ["user", "assistant"]
