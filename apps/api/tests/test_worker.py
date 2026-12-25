"""Workers (ADR-037): the API queues runs, workers take them, at most once, and the user sees what happens meanwhile.

Each test has an API server with no worker inside (`embedded_worker=False`) and, when a worker is needed, a
second app with one: the same code as the `agentspace-worker` process, on the same database and Redis.
"""

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import asyncpg
import pg
import pytest
import redis
from fakes import use_fakes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, update
from sqlmodel import col
from sqlmodel.ext.asyncio.session import AsyncSession
from test_runs import (
    GatedProvider,
    in_background,
    make_client,
    portal,
    run_priorities,
    run_statuses,
    runs_of,
    silence,
    sse_events,
    wait_for,
)
from transcript import transcript

import agentspace.scale_in
import agentspace.worker
from agentspace.ai.messages import UserMessage
from agentspace.ai.provider import AssistantEvent, Context
from agentspace.ai.providers import MissingApiKeyError
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.run_log import RunLog
from agentspace.runs import BACKGROUND_WAIT, ActiveRun, QueueStats, RunManager, RunSnapshot
from agentspace.services import ProviderLookup
from agentspace.session.models import RunPriority, RunRow, SessionRow
from agentspace.session.store import SessionStore
from agentspace.worker import background_slots, metric_record


class RecordingProvider(GatedProvider):
    """A gated provider that also keeps what each model call was sent."""

    def __init__(self) -> None:
        super().__init__()
        self.contexts: list[Context] = []

    async def stream(self, model: str, context: Context) -> AsyncIterator[AssistantEvent]:
        """Record the context, then reply like the gated provider."""
        self.contexts.append(context)
        async for event in super().stream(model, context):
            yield event


@pytest.fixture
def provider() -> RecordingProvider:
    return RecordingProvider()


@pytest.fixture
def api(tmp_path: Path, provider: RecordingProvider) -> Iterator[TestClient]:
    """An API server that only queues runs, as production's is once workers run apart (ADR-037 §11)."""
    with make_client(tmp_path, provider, embedded_worker=False) as client:
        yield client


@pytest.fixture
def quick_api(tmp_path: Path, provider: RecordingProvider) -> Iterator[TestClient]:
    """Like `api`, but checking in every 50 ms, so its open streams soon learn of a run ended behind Redis's back."""
    with make_client(tmp_path, provider, embedded_worker=False, run_heartbeat_seconds=0.05) as client:
        yield client


def worker(tmp_path: Path, provider: GatedProvider, **settings: object) -> TestClient:
    """A process with a worker in it, on the API's database and Redis; it starts taking runs when entered."""
    return make_client(tmp_path, provider, **settings)


def prompt(client: TestClient, session_id: str, content: str = "hi") -> dict:
    """Send a prompt in the background; its stream is in `["result"]` once the run ends."""
    return in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": content}))


def snapshot(client: TestClient, session_id: str) -> RunSnapshot:
    """The session's run as a client attaching now would see it first."""
    runs = runs_of(client)

    async def build() -> RunSnapshot:
        async with runs.db_factory() as db:
            row = await runs.active(db, session_id)
            assert row is not None
            store = SessionStore(db, row.user_id)
            built = await runs.snapshot(session_id, row.id, lambda end: store.since(session_id, None, end=end))
        assert built is not None
        return built[0]

    return portal(client).call(build)


def test_a_queued_run_waits_for_a_worker_then_streams_its_reply(
    quick_api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    # Quick beats, so the server checks many times whether the open stream's run is still going while it is queued.
    api = quick_api
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    wait_for(lambda: run_statuses(session_id) == ["queued"])
    # Someone typed it, so a worker takes it ahead of background work (ADR-084).
    assert run_priorities(session_id) == [RunPriority.PERSON]
    asyncio.run(asyncio.sleep(0.3))

    # Before any worker: the session counts as running, the prompt is saved, and a watcher sees it waiting.
    assert api.get(f"/sessions/{session_id}").json()["running"] is True
    waiting = snapshot(api, session_id)
    assert waiting.queued is True and waiting.running is True
    assert [m.role for m in waiting.messages] == ["user"]

    with worker(tmp_path, provider) as w:
        assert provider.waiting.wait(5)
        assert run_statuses(session_id) == ["running"]
        assert snapshot(api, session_id).queued is False
        portal(w).call(provider.gate.set)
        post["thread"].join(5)

    types = [e["type"] for e in sse_events(post["result"].text)]
    assert types[:4] == ["message_start", "message_end", "run_queued", "agent_start"]
    assert types[-1] == "agent_end"
    detail = api.get(f"/sessions/{session_id}").json()
    assert [m["role"] for m in transcript(api, session_id)] == ["user", "assistant"] and detail["running"] is False
    assert run_statuses(session_id) == ["done"]


def queue_directly(session_id: str, queued_at: str, priority: RunPriority = RunPriority.PERSON) -> str:
    """A queued `runs` row for the session, put straight into the table; returns its id."""
    run_id = f"run-{session_id[:8]}"
    pg.db_rows(
        "INSERT INTO runs (id, session_id, user_id, status, heartbeat_at, queued_at, priority) "
        "SELECT $1, id, user_id, 'queued', now(), ($2::text)::timestamptz, $4 FROM sessions WHERE id = $3",
        run_id,
        queued_at,
        session_id,
        int(priority),
    )
    return run_id


def take_all(client: TestClient, *, people_only: bool = False) -> list[str]:
    """Every run this process can take, in the order it takes them, from the app's event loop."""
    runs = runs_of(client)

    async def go() -> list[str]:
        """Take until the queue is empty."""
        taken = []
        while (run := await runs.take(people_only=people_only)) is not None:
            taken.append(run.run_id)
        return taken

    return portal(client).call(go)


def test_a_take_skips_a_run_another_worker_is_taking(api: TestClient) -> None:
    older = queue_directly(api.post("/sessions", json={}).json()["id"], "2026-01-01T00:00:00Z")
    newer = queue_directly(api.post("/sessions", json={}).json()["id"], "2026-01-02T00:00:00Z")
    runs = runs_of(api)

    async def take_while_the_older_is_locked() -> str | None:
        """Lock the oldest run as another worker's take would, mid-statement, then take from this process."""
        url = os.environ["AGENTSPACE_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
        other = await asyncpg.connect(url)
        try:
            async with other.transaction():
                await other.execute("SELECT id FROM runs WHERE id = $1 FOR UPDATE", older)
                # Bounded: a take that waited for the lock instead of skipping it would hang here.
                async with asyncio.timeout(5):
                    run = await runs.take()
                return run.run_id if run else None
        finally:
            await other.close()

    # Never the locked one (the other worker gets it), and never nothing while a run is free.
    assert portal(api).call(take_while_the_older_is_locked) == newer
    assert pg.db_rows("SELECT id, status FROM runs ORDER BY queued_at") == [(older, "queued"), (newer, "running")]


def test_runs_are_taken_oldest_first(api: TestClient) -> None:
    # Queued out of order on purpose: the queue time decides, not the order rows were written.
    days = [3, 1, 2]
    ids = {
        day: queue_directly(api.post("/sessions", json={}).json()["id"], f"2026-01-0{day}T00:00:00Z") for day in days
    }
    assert take_all(api) == [ids[1], ids[2], ids[3]]


def test_peoples_runs_go_ahead_of_background_ones_until_those_have_waited_their_extra_while(api: TestClient) -> None:
    # A schedule's run at 09:00, then people's prompts around it; queued out of order on purpose.
    nine = datetime(2026, 1, 1, 9, tzinfo=UTC)
    after = {
        "soon": timedelta(minutes=1),
        "tie": BACKGROUND_WAIT,
        "long": BACKGROUND_WAIT + timedelta(minutes=1),
    }
    people = {
        name: queue_directly(api.post("/sessions", json={}).json()["id"], (nine + wait).isoformat())
        for name, wait in after.items()
    }
    background = queue_directly(api.post("/sessions", json={}).json()["id"], nine.isoformat(), RunPriority.BACKGROUND)

    # The background run counts as queued `BACKGROUND_WAIT` later: people who came sooner go first, a person on
    # that same moment too, and one who came after it waits behind it, so it can't be held back for ever.
    assert take_all(api) == [people["soon"], people["tie"], background, people["long"]]


def test_a_take_for_people_only_leaves_background_runs_queued(api: TestClient) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    queue_directly(session_id, "2026-01-01T09:00:00Z", RunPriority.BACKGROUND)
    person = queue_directly(api.post("/sessions", json={}).json()["id"], "2026-01-01T10:00:00Z")
    # What a worker whose background share is full asks for: the person's run, though it came an hour later.
    assert take_all(api, people_only=True) == [person]
    assert run_statuses(session_id) == ["queued"]


def test_two_workers_taking_at_once_share_the_queue_without_overlap(
    api: TestClient, tmp_path: Path, provider: GatedProvider
) -> None:
    for day in range(1, 31):
        queue_directly(api.post("/sessions", json={}).json()["id"], f"2026-01-{day:02d}T00:00:00Z")
    with (
        make_client(tmp_path, provider, embedded_worker=False) as a,
        make_client(tmp_path, provider, embedded_worker=False) as b,
    ):
        # TS: two threads, so the two processes' takes run at the same time against Postgres.
        first, second = in_background(lambda: take_all(a)), in_background(lambda: take_all(b))
        first["thread"].join(10)
        second["thread"].join(10)
        mine, theirs = first["result"], second["result"]
        assert not set(mine) & set(theirs)
        assert len(mine) + len(theirs) == 30


def test_a_worker_that_dies_mid_run_leaves_it_interrupted_never_run_again(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    with worker(tmp_path, provider) as a:
        assert provider.waiting.wait(5)
        owner = runs_of(a).owner
        # A goes silent, as a crashed or frozen worker would; its run stays parked at the gate.
        silence(a)

        # Another worker, checking often, notices the silence: the run ends, and nobody runs it again.
        with worker(tmp_path, provider, run_heartbeat_seconds=0.05, run_stale_seconds=0.3):
            post["thread"].join(5)
            assert sse_events(post["result"].text)[-1]["reason"] == "interrupted"
            assert pg.db_rows("SELECT status, owner FROM runs WHERE session_id = $1", session_id) == [
                ("interrupted", owner)
            ]
        assert len(provider.contexts) == 1
        portal(a).call(provider.gate.set)  # let A's parked loop end so its app can shut down
    assert api.get(f"/sessions/{session_id}").json()["running"] is False


def test_stopping_a_queued_run_ends_it_and_keeps_the_prompt(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    wait_for(lambda: run_statuses(session_id) == ["queued"])

    assert api.post(f"/sessions/{session_id}/abort").status_code == 204
    post["thread"].join(5)
    end = sse_events(post["result"].text)[-1]
    assert end["type"] == "agent_end" and end["reason"] == "aborted"
    assert run_statuses(session_id) == ["aborted"]

    # A worker that comes along later finds nothing to take; the saved prompt can be continued.
    with worker(tmp_path, provider, worker_poll_seconds=0.05):
        asyncio.run(asyncio.sleep(0.3))
        assert run_statuses(session_id) == ["aborted"] and provider.contexts == []
    detail = api.get(f"/sessions/{session_id}").json()
    assert [m["role"] for m in transcript(api, session_id)] == ["user"] and detail["can_continue"] is True


def test_a_message_sent_to_a_queued_run_is_read_in_its_first_turn(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    wait_for(lambda: run_statuses(session_id) == ["queued"])

    assert api.post(f"/sessions/{session_id}/steer", json={"content": "in French"}).status_code == 202
    with worker(tmp_path, provider) as w:
        assert provider.waiting.wait(5)
        portal(w).call(provider.gate.set)
        post["thread"].join(5)

    first_call = provider.contexts[0].messages
    assert [(m.role, m.text()) for m in first_call if m.role == "user"] == [("user", "hi"), ("user", "in French")]
    # Its `message_end` reached the open stream too, so the web app takes it off its queued list.
    users = [e["message"]["content"] for e in sse_events(post["result"].text) if e["type"] == "message_end"]
    assert users[:2] == ["hi", "in French"]
    assert [m["role"] for m in transcript(api, session_id)] == ["user", "user", "assistant"]


def test_a_message_for_a_queued_run_that_fails_to_stream_is_not_saved(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    wait_for(lambda: run_statuses(session_id) == ["queued"])

    async def append(*args: Any, **kwargs: Any) -> str:
        """Redis fails on the message's first entry."""
        raise RuntimeError("Redis went away")

    # TS: like a scoped mock: only what is patched inside the `with` is put back when it ends.
    with monkeypatch.context() as patched:
        patched.setattr(RunLog, "append", append)
        with pytest.raises(RuntimeError, match="Redis went away"):
            api.post(f"/sessions/{session_id}/steer", json={"content": "in French"})

    # Saved only with its entries, in one transaction: the user sends it again, and it shows once.
    assert [m["content"] for m in transcript(api, session_id)] == ["hi"]
    assert api.post(f"/sessions/{session_id}/abort").status_code == 204
    post["thread"].join(5)


def test_a_message_for_a_run_taken_as_it_was_sent_goes_to_the_worker_that_took_it(
    quick_api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Quick beats, so the prompt's stream soon finds the run ended at the end of the test.
    api = quick_api
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    wait_for(lambda: run_statuses(session_id) == ["queued"])
    runs = runs_of(api)
    real_add_to_queued = runs.add_to_queued

    async def add_to_queued(run_id: str, session: SessionRow, store: SessionStore, content: str) -> bool:
        """Another server's worker takes the run after the API saw it queued, before it locks the row."""
        taken = {"status": "running", "owner": "elsewhere", "started_at": func.now(), "heartbeat_at": func.now()}
        await store.db.exec(update(RunRow).where(col(RunRow.id) == run_id).values(**taken))
        await store.db.commit()
        return await real_add_to_queued(run_id, session, store, content)

    monkeypatch.setattr(runs, "add_to_queued", add_to_queued)
    assert api.post(f"/sessions/{session_id}/steer", json={"content": "in French"}).status_code == 202

    # The running path took it: the request waits in that worker's control Stream, nothing was saved here.
    control = redis.Redis.from_url(os.environ["AGENTSPACE_REDIS_URL"], decode_responses=True)
    entries = cast(list[tuple[str, dict[str, str]]], control.xrange(runs.log.control_key("elsewhere")))
    [(_, request)] = entries
    assert (request["kind"], request["content"]) == ("steer", "in French")
    assert [m["content"] for m in transcript(api, session_id)] == ["hi"]
    pg.db_rows("UPDATE runs SET status = 'done', ended_at = now() WHERE session_id = $1", session_id)
    post["thread"].join(10)


def test_a_full_worker_leaves_the_next_run_queued_and_a_closing_one_drains(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    first, second = (api.post("/sessions", json={}).json()["id"] for _ in range(2))
    first_post = prompt(api, first)
    with worker(tmp_path, provider, worker_concurrency=1, shutdown_grace_seconds=5) as w:
        assert provider.waiting.wait(5)
        second_post = prompt(api, second)
        wait_for(lambda: run_statuses(second) == ["queued"])
        # One slot, taken: the second run waits for another worker rather than squeezing in.
        asyncio.run(asyncio.sleep(0.3))
        assert run_statuses(second) == ["queued"]
        # The deploy's SIGTERM: leaving the block closes the app. Its run finishes within the grace period.
        threading.Timer(0.3, lambda: portal(w).call(provider.gate.set)).start()
    first_post["thread"].join(5)
    assert sse_events(first_post["result"].text)[-1]["reason"] == "done"
    assert run_statuses(first) == ["done"]
    # A closing worker takes nothing new: the second run is still there for the next worker.
    assert run_statuses(second) == ["queued"]

    provider.waiting.clear()
    provider.gate = asyncio.Event()
    with worker(tmp_path, provider) as w2:
        assert provider.waiting.wait(5)
        portal(w2).call(provider.gate.set)
        second_post["thread"].join(5)
    assert run_statuses(second) == ["done"]


def queue_background(client: TestClient, session_id: str) -> None:
    """Queue a background run on the session the way a schedule's fire does, ringing its doorbell (ADR-084)."""
    runs = runs_of(client)

    async def go() -> None:
        """Enqueue it on the app's loop, on a connection of its own."""
        async with runs.db_factory() as db:
            session = await db.get(SessionRow, session_id)
            assert session is not None
            store = SessionStore(db, session.user_id)
            prompt = UserMessage(content="the schedule's prompt")
            await runs.enqueue(session, store, "continue", priority=RunPriority.BACKGROUND, prompt=prompt)

    portal(client).call(go)


# Two slots, one of them for background runs (ADR-084), and a look at the queue only every 30 s (ADR-088).
ONE_BACKGROUND_SLOT = {"worker_concurrency": 2, "worker_background_share": 0.5, "worker_poll_seconds": 30}


def test_a_persons_run_is_taken_at_once_by_a_worker_between_its_looks(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    with worker(tmp_path, provider, worker_poll_seconds=30) as w:
        # Past its first look: it waits on the doorbell, and won't look again by itself for 30 s.
        asyncio.run(asyncio.sleep(0.5))
        sent = time.monotonic()
        post = prompt(api, session_id)
        assert provider.waiting.wait(5)
        # The prompt's ring woke it, long before its next look (loose: CI machines are busy).
        assert time.monotonic() - sent < 10
        portal(w).call(provider.gate.set)
        post["thread"].join(5)
    assert run_statuses(session_id) == ["done"]


def test_a_background_run_wakes_a_worker_that_can_take_it_not_one_whose_share_is_full(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    held, scheduled = (api.post("/sessions", json={}).json()["id"] for _ in range(2))
    queue_background(api, held)
    with worker(tmp_path, provider, **ONE_BACKGROUND_SLOT) as full:
        # It takes `held`, which stays at the gate: its background slot is full, so it waits for people's runs only.
        assert provider.waiting.wait(5)
        assert runs_of(full).owns(held)
        # It waits on Redis first, so with one doorbell for both kinds the next ring would go to it.
        asyncio.run(asyncio.sleep(0.3))
        with worker(tmp_path, provider, **ONE_BACKGROUND_SLOT) as free:
            asyncio.run(asyncio.sleep(0.3))
            sent = time.monotonic()
            queue_background(api, scheduled)
            # The worker with room heard it and took it, rather than finding it at its next look 30 s on.
            wait_for(lambda: run_statuses(scheduled) == ["running"])
            assert time.monotonic() - sent < 10
            assert runs_of(free).owns(scheduled)


def test_a_worker_whose_background_run_ends_takes_the_next_background_run_at_once(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    first, second = (api.post("/sessions", json={}).json()["id"] for _ in range(2))
    queue_background(api, first)
    with worker(tmp_path, provider, **ONE_BACKGROUND_SLOT) as w:
        assert provider.waiting.wait(5)
        queue_background(api, second)
        # Its one background slot is held: the next background run waits, though the worker has a free slot.
        asyncio.run(asyncio.sleep(0.3))
        assert run_statuses(second) == ["queued"]
        ended = time.monotonic()
        portal(w).call(provider.gate.set)
        # The first run's end made room, and the worker looked at once rather than at its next look 30 s on.
        wait_for(lambda: run_statuses(second) != ["queued"])
        assert time.monotonic() - ended < 10
        wait_for(lambda: run_statuses(first) == run_statuses(second) == ["done"])


def test_a_background_run_that_ends_during_a_take_still_makes_room_for_the_next(
    api: TestClient, provider: RecordingProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (api.post("/sessions", json={}).json()["id"] for _ in range(2))
    queue_background(api, first)
    with worker(tmp_path, provider, **ONE_BACKGROUND_SLOT) as w:
        assert provider.waiting.wait(5)
        runs = runs_of(w)
        real_take = runs.take
        ending = []

        async def take_while_the_first_ends(*, people_only: bool = False) -> ActiveRun | None:
            """Take as usual, but let the first run end meanwhile, after the worker decided what it has room for."""
            taken = await real_take(people_only=people_only)
            if people_only and not ending:
                ending.append(first)
                held = runs.runs[first]
                provider.gate.set()
                await held.done.wait()
            return taken

        monkeypatch.setattr(runs, "take", take_while_the_first_ends)
        # Rings the background doorbell, which a worker whose share is full doesn't hear.
        queue_background(api, second)
        asyncio.run(asyncio.sleep(0.3))
        assert run_statuses(second) == ["queued"]
        # A ring with no run behind it makes the worker take (people's runs only), and the first run ends then.
        ended = time.monotonic()
        portal(api).call(runs_of(api).log.ring, RunPriority.PERSON)
        # It saw the room the end made rather than waiting 30 s on people's doorbell alone.
        wait_for(lambda: run_statuses(second) != ["queued"])
        assert time.monotonic() - ended < 10
        wait_for(lambda: run_statuses(first) == run_statuses(second) == ["done"])


def test_a_closing_worker_stops_waiting_at_once_whatever_it_waits_for(
    api: TestClient, provider: RecordingProvider, tmp_path: Path
) -> None:
    # Idle with room for any run: it waits on both doorbells.
    with worker(tmp_path, provider, **ONE_BACKGROUND_SLOT):
        asyncio.run(asyncio.sleep(0.5))
        closing = time.monotonic()
    assert time.monotonic() - closing < 5

    # Its background slot held: it waits on people's doorbell and on that run's end.
    held = api.post("/sessions", json={}).json()["id"]
    queue_background(api, held)
    with worker(tmp_path, provider, **ONE_BACKGROUND_SLOT):
        assert provider.waiting.wait(5)
        asyncio.run(asyncio.sleep(0.5))
        closing = time.monotonic()
    assert time.monotonic() - closing < 5
    # Not given a grace period, so the run it held ends as interrupted (ADR-030 §3).
    assert run_statuses(held) == ["interrupted"]


def test_a_run_whose_key_went_missing_after_queueing_ends_with_a_message_saying_so(
    api: TestClient, tmp_path: Path
) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    wait_for(lambda: run_statuses(session_id) == ["queued"])

    async def no_keys(db: AsyncSession, user_id: str) -> ProviderLookup:
        """As if the user deleted their key between sending and the run starting."""

        def lookup(name: str) -> GatedProvider:
            raise MissingApiKeyError(name)

        return lookup

    app: FastAPI = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, providers=no_keys)
    with TestClient(app):
        post["thread"].join(5)

    events = sse_events(post["result"].text)
    assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "error"
    reply = events[-2]["message"]
    assert reply["role"] == "assistant" and "Add your OpenRouter API key" in reply["error_message"]
    assert [m["role"] for m in transcript(api, session_id)] == ["user", "assistant"]
    assert run_statuses(session_id) == ["error"]


def test_queue_stats_count_waiting_runs_and_the_oldest_wait(api: TestClient) -> None:
    runs: RunManager = runs_of(api)
    assert portal(api).call(runs.queue_stats) == QueueStats(queued=0, oldest_seconds=0, oldest_background_seconds=0)
    for _ in range(2):
        session_id = api.post("/sessions", json={}).json()["id"]
        prompt(api, session_id)
        wait_for(lambda session_id=session_id: run_statuses(session_id) == ["queued"])
    pg.db_rows("UPDATE runs SET queued_at = now() - interval '90 seconds' WHERE session_id = $1", session_id)
    # A schedule's run that has waited far longer: background work, so it isn't what people feel (ADR-084).
    background = api.post("/sessions", json={}).json()["id"]
    queue_directly(background, "2026-01-01T09:00:00Z", RunPriority.BACKGROUND)

    stats = portal(api).call(runs.queue_stats)
    assert stats.queued == 3 and 89 < stats.oldest_seconds < 120 and stats.oldest_background_seconds > 3600
    record = metric_record(stats, in_flight=3, slots=8, namespace="agentspace-staging")
    assert {k: record[k] for k in ("QueuedRuns", "RunsInFlight", "WorkerSlots")} == {
        "QueuedRuns": 3,
        "RunsInFlight": 3,
        "WorkerSlots": 8,
    }
    assert 89 < cast(float, record["OldestQueuedSeconds"]) < 120
    assert cast(float, record["OldestBackgroundSeconds"]) > 3600
    # The `_aws` block is what makes CloudWatch read the other fields as metrics.
    declared = cast(Any, record["_aws"])["CloudWatchMetrics"][0]["Metrics"]
    # Each environment reports to its own namespace, so staging's queue never scales production (ADR-040).
    assert cast(Any, record["_aws"])["CloudWatchMetrics"][0]["Namespace"] == "agentspace-staging"
    assert {m["Name"] for m in declared} == {
        "QueuedRuns",
        "OldestQueuedSeconds",
        "OldestBackgroundSeconds",
        "RunsInFlight",
        "WorkerSlots",
    }


def test_background_runs_get_their_share_of_a_workers_slots_and_always_at_least_one() -> None:
    # Half of each worker's slots by default; one even on the smallest worker, or its scheduled runs would never start.
    assert [background_slots(slots, 0.5) for slots in (1, 2, 3, 4, 8)] == [1, 1, 1, 2, 4]
    assert background_slots(8, 1) == 8


class RecordingAgent:
    """Stands in for the ECS agent: records each protection change the worker asks for."""

    calls: list[bool] = []

    def __init__(self, agent_uri: str) -> None:
        self.agent_uri = agent_uri

    async def set_protection(self, enabled: bool, minutes: int) -> None:
        """Record it."""
        RecordingAgent.calls.append(enabled)

    async def aclose(self) -> None:
        """Nothing to close."""


def test_a_worker_is_protected_from_scale_in_while_it_drives_a_run_and_not_once_idle(
    api: TestClient, provider: RecordingProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ECS_AGENT_URI", "http://169.254.170.2/api/task")
    monkeypatch.setattr(agentspace.scale_in, "EcsAgent", RecordingAgent)
    monkeypatch.setattr(agentspace.worker, "GUARD_SECONDS", 0.05)
    monkeypatch.setattr(RecordingAgent, "calls", [])
    session_id = api.post("/sessions", json={}).json()["id"]

    with worker(tmp_path, provider, worker_scale_in_protection=True) as w:
        # Idle at start: not protected, so scale-in may pick this worker.
        wait_for(lambda: RecordingAgent.calls == [False])
        post = prompt(api, session_id)
        assert provider.waiting.wait(5)
        # Driving a run: protected, so scale-in leaves it alone until the run ends.
        wait_for(lambda: RecordingAgent.calls == [False, True])
        portal(w).call(provider.gate.set)
        post["thread"].join(5)
        wait_for(lambda: RecordingAgent.calls == [False, True, False])
    assert run_statuses(session_id) == ["done"]


def test_the_worker_process_takes_runs_and_drains_on_sigterm(api: TestClient, tmp_path: Path) -> None:
    session_id = api.post("/sessions", json={}).json()["id"]
    post = prompt(api, session_id)
    wait_for(lambda: run_statuses(session_id) == ["queued"])

    # No saved key, even if this shell exports OPENROUTER_API_KEY and the API saved it: no model may be called.
    pg.db_rows("DELETE FROM provider_keys")
    # The real command, as ECS runs it; in an empty folder with no keys, so it reads no `.env` and calls no model.
    env = {
        **os.environ,
        "AGENTSPACE_DATA_DIR": str(tmp_path),
        "OPENROUTER_API_KEY": "",
        "LANGFUSE_PUBLIC_KEY": "",
        "LANGFUSE_SECRET_KEY": "",
        "AGENTSPACE_SUPABASE_URL": "",
    }
    worker = subprocess.Popen(
        [sys.executable, "-m", "agentspace.worker"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # It took the run: the local user has no key, so the run ends saying so (and the API's stream with it).
        post["thread"].join(15)
        reply = sse_events(post["result"].text)[-2]["message"]
        assert "Add your OpenRouter API key" in reply["error_message"]
        worker.send_signal(signal.SIGTERM)
        output, _ = worker.communicate(timeout=15)
    finally:
        worker.kill()
    assert worker.returncode == 0, output
    assert "taking runs" in output and "Stopping: no new runs" in output
    assert run_statuses(session_id) == ["error"]
