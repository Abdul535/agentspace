"""Background runs (ADR-007) across servers (ADR-029): runs outlive their request, late clients catch up, and runs
can be stopped, from any server."""

import asyncio
import contextlib
import json
import os
import random
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast

import fastapi.routing
import pg
import pytest
import redis
from anyio.from_thread import BlockingPortal
from fakes import use_fakes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.types import Message, Receive, Scope, Send
from transcript import transcript

import agentspace.run_log
import agentspace.runs
import agentspace.stream_hub
from agentspace.agent.events import (
    AgentEndEvent,
    AgentEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    RunQueuedEvent,
    TurnStartEvent,
)
from agentspace.agent.loop import Emit
from agentspace.agent.messages import AgentMessage
from agentspace.ai.messages import AssistantMessage, TextContent, ThinkingContent, ToolCall, UserMessage
from agentspace.ai.provider import (
    AssistantEvent,
    Context,
    DoneEvent,
    StartEvent,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallEndEvent,
)
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.run_log import ENTRY_ID, Entry, RunLog
from agentspace.runs import ActiveRun, MessageQueue, RunManager
from agentspace.session.db import session_factory
from agentspace.session.models import LOCAL_USER_ID, RunPriority, SessionRow
from agentspace.session.store import SessionStore


class GatedProvider:
    """Streams "Hel", then holds the reply until `gate` is set, then finishes with "lo"."""

    name = "gated"

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.waiting = threading.Event()
        """Set (for the test thread) once the stream is parked at the gate."""

    async def stream(self, model: str, context: Context) -> AsyncIterator[AssistantEvent]:
        """One text reply, paused halfway."""
        yield StartEvent()
        yield TextDeltaEvent(delta="Hel")
        self.waiting.set()
        await self.gate.wait()
        yield TextDeltaEvent(delta="lo")
        yield DoneEvent(message=AssistantMessage(provider=self.name, model=model, content=[TextContent(text="Hello")]))


@pytest.fixture
def provider() -> GatedProvider:
    return GatedProvider()


def make_client(tmp_path: Path, provider: GatedProvider, **settings: object) -> TestClient:
    """An API server on this test's database and Redis; two of them share every run."""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, **settings))  # ty: ignore[invalid-argument-type]
    use_fakes(app, provider=provider)
    return TestClient(app)


@pytest.fixture
def client(tmp_path: Path, provider: GatedProvider) -> Iterator[TestClient]:
    with make_client(tmp_path, provider) as client:
        yield client


@pytest.fixture
def bare(tmp_path: Path, provider: GatedProvider) -> Iterator[TestClient]:
    """An API server with no worker inside: queued runs wait until the test takes them."""
    with make_client(tmp_path, provider, embedded_worker=False) as client:
        yield client


async def queue_and_take(runs: RunManager, session_id: str) -> tuple[ActiveRun, str]:
    """Queue a run of the session and take it as a worker would, minus the recipe; and where its stream starts."""
    async with runs.db_factory() as db:
        session = await db.get(SessionRow, session_id)
        assert session is not None
        queued = await runs.enqueue(session, SessionStore(db, session.user_id), "continue", priority=RunPriority.PERSON)
    active = await runs.take()
    assert active is not None and active.run_id == queued.run_id
    return active, queued.start_id


@pytest.fixture
def servers(tmp_path: Path, provider: GatedProvider) -> Iterator[tuple[TestClient, TestClient]]:
    """Two API servers, A and B, as two tasks behind a load balancer would be."""
    # TS: ExitStack enters several `with` blocks and exits them all, like a list of disposables.
    with ExitStack() as stack:
        yield (
            stack.enter_context(make_client(tmp_path, provider)),
            stack.enter_context(make_client(tmp_path, provider)),
        )


def sse_events(text: str) -> list[dict]:
    """Parse an SSE body into the JSON object of each event's `data` field."""
    return [json.loads(line.removeprefix("data: ")) for line in text.splitlines() if line.startswith("data: ")]


def sse_ids(text: str) -> list[str]:
    """The `id` field of each SSE event that has one, in order."""
    return [line.removeprefix("id: ") for line in text.splitlines() if line.startswith("id: ")]


def in_background(fn: Callable[[], object]) -> dict:
    """Run a blocking request on a thread; the dict gets its result. TestClient buffers a stream until it ends."""
    out: dict = {}
    thread = threading.Thread(target=lambda: out.setdefault("result", fn()))
    thread.start()
    out["thread"] = thread
    return out


def portal(client: TestClient) -> BlockingPortal:
    """The client's portal into the app's event loop; it exists while the client is open (`with TestClient(...)`)."""
    assert client.portal is not None  # narrows `BlockingPortal | None` for the type checker
    return client.portal


def runs_of(client: TestClient) -> RunManager:
    """The app's run manager."""
    # TS: cast() is `as FastAPI`: TestClient types `app` as any ASGI app, ours is a FastAPI one.
    return cast(FastAPI, client.app).state.runs


def stop_background(client: TestClient, name: str) -> None:
    """Cancel the run manager's background task called `name`, and wait until it has stopped."""
    runs = runs_of(client)

    async def stop() -> None:
        for task in runs.background:
            if task.get_name() == name:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    portal(client).call(stop)


def stop_checking_in(client: TestClient) -> None:
    """The app's server stops checking in for its runs in Postgres, as one cut off from the database would."""
    stop_background(client, "runs:heartbeat")


def stop_saying_alive(client: TestClient) -> None:
    """The app's server stops saying in Redis that it lives (ADR-079), and its last word goes, as if it had expired."""
    stop_background(client, "runs:alive")
    runs = runs_of(client)
    portal(client).call(runs.log.mark_gone, runs.owner)


def silence(client: TestClient) -> None:
    """The app's server goes silent, as one that froze or lost its network would: no check-ins, no word in Redis."""
    stop_checking_in(client)
    stop_saying_alive(client)


def user_texts(messages: list[AgentMessage]) -> list[str]:
    """The text of each message, all of which must be user messages."""
    assert all(isinstance(m, UserMessage) for m in messages)
    return [m.text() for m in messages if isinstance(m, UserMessage)]


def wait_for(condition: Callable[[], bool]) -> None:
    """Poll until the condition holds, failing after 5 s."""
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def stream_entries(session_id: str) -> list[tuple[str, dict[str, str]]]:
    """The session's Redis Stream as a client of Redis sees it: entry ids and their fields."""
    client = redis.Redis.from_url(os.environ["AGENTSPACE_REDIS_URL"], decode_responses=True)
    key = f"{os.environ['AGENTSPACE_REDIS_PREFIX']}session:{session_id}:events"
    return cast(list[tuple[str, dict[str, str]]], client.xrange(key))


def run_statuses(session_id: str) -> list[str]:
    """The status of each of the session's `runs` rows, oldest first."""
    return [status for (status,) in pg.db_rows("SELECT status FROM runs WHERE session_id = $1", session_id)]


def run_priorities(session_id: str) -> list[int]:
    """The priority of each of the session's `runs` rows, oldest first: 0 a person's, 1 background (ADR-084)."""
    rows = pg.db_rows("SELECT priority FROM runs WHERE session_id = $1 ORDER BY queued_at, id", session_id)
    return [priority for (priority,) in rows]


def open_gate_soon(provider: GatedProvider) -> Callable[[], object]:
    """A task for the app's loop that lets the reply finish shortly, while the test blocks on a stream."""

    async def later() -> None:
        await asyncio.sleep(0.2)
        provider.gate.set()

    return later


def open_gate_when_sent(
    text: bytes, provider: GatedProvider, monkeypatch: pytest.MonkeyPatch, *, by: TestClient, runs_on: TestClient
) -> None:
    """Let the reply finish once the server `by` has sent `text`, however slow the machine; `runs_on` drives the run."""
    loop = portal(runs_on).call(asyncio.get_running_loop)
    app = cast(FastAPI, by.app)
    stack = app.middleware_stack
    assert stack is not None

    async def watched(scope: Scope, receive: Receive, send: Send) -> None:
        """The app, with an eye on what it sends."""

        async def sent(message: Message) -> None:
            """Pass the message on, then open the gate if it is the one."""
            await send(message)
            if text in message.get("body", b""):
                # The two servers have a loop each, and the gate may only be touched from the run's.
                loop.call_soon_threadsafe(provider.gate.set)

        await stack(scope, receive, sent)

    monkeypatch.setattr(app, "middleware_stack", watched)
    # If it is never sent, the test must fail on its own assertion instead of hanging.
    loop.call_soon_threadsafe(loop.call_later, 10, provider.gate.set)


def test_a_late_client_gets_a_snapshot_with_the_partial_reply_then_live_events(
    client: TestClient, provider: GatedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    assert client.get(f"/sessions/{session_id}").json()["running"] is True

    # The GET below blocks until the run ends, so the gate opens from the app's event loop.
    open_gate_when_sent(b"run_snapshot", provider, monkeypatch, by=client, runs_on=client)
    events = sse_events(client.get(f"/sessions/{session_id}/events").text)
    post["thread"].join(5)

    snapshot = events[0]
    assert snapshot["type"] == "run_snapshot" and snapshot["running"] is True
    assert [m["role"] for m in snapshot["messages"]] == ["user"]
    assert snapshot["streaming"]["content"] == [{"type": "text", "text": "Hel"}]
    # Snapshot + live events add up to the whole reply: nothing missed, nothing twice.
    deltas = [e["event"]["delta"] for e in events if e["type"] == "message_update"]
    assert deltas == ["lo"] and events[-1]["type"] == "agent_end"

    # The POST client saw the whole run too, and the transcript was saved.
    assert sse_events(post["result"].text)[-1]["reason"] == "done"
    detail = client.get(f"/sessions/{session_id}").json()
    assert [m["role"] for m in transcript(client, session_id)] == ["user", "assistant"] and detail["running"] is False
    assert run_statuses(session_id) == ["done"]


def test_watching_an_idle_session_returns_one_snapshot_of_the_transcript(client: TestClient) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    events = sse_events(client.get(f"/sessions/{session_id}/events").text)
    empty = {
        "type": "run_snapshot",
        "running": False,
        "start": 0,
        "messages": [],
        "streaming": None,
        "pending_tools": [],
        "queued": False,
        "approval": None,
        "retry": None,
        "tool_progress": {},
        "speaking": None,
    }
    assert events == [empty]


def test_abort_stops_the_run_keeps_finished_messages_and_frees_the_slot(
    client: TestClient, provider: GatedProvider
) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    assert client.post(f"/sessions/{session_id}/abort").status_code == 409

    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    assert client.post(f"/sessions/{session_id}/abort").status_code == 204
    post["thread"].join(5)

    end = sse_events(post["result"].text)[-1]
    assert end["type"] == "agent_end" and end["reason"] == "aborted"
    # The prompt was saved when the run was queued (ADR-037), so the run itself added nothing.
    assert end["new_messages"] == []
    detail = client.get(f"/sessions/{session_id}").json()
    assert [m["role"] for m in transcript(client, session_id)] == ["user"] and detail["running"] is False
    assert run_statuses(session_id) == ["aborted"]


def test_closing_a_stream_does_not_stop_the_run(bare: TestClient) -> None:
    client = bare
    session_id = client.post("/sessions", json={}).json()["id"]
    runs = runs_of(client)

    async def scenario() -> None:
        active, start_id = await queue_and_take(runs, session_id)
        gate = asyncio.Event()
        prompt = UserMessage(content="hi")
        reply = AssistantMessage(provider="test", model="test", content=[TextContent(text="Hi.")])

        async def loop(emit: Emit) -> None:
            await emit(MessageStartEvent(message=prompt))
            await emit(MessageEndEvent(message=prompt))
            await gate.wait()
            await emit(MessageStartEvent(message=reply))
            await emit(MessageEndEvent(message=reply))
            await emit(AgentEndEvent(reason="done", new_messages=[prompt, reply]))

        runs.start(active, loop)
        events = runs.follow(session_id, active.run_id, start_id)
        # Queued first: the run's opening entry says so until the worker takes it.
        assert (await anext(events)).event == RunQueuedEvent()
        first = await anext(events)
        assert first.event is not None and first.event.type == "message_start"
        await events.aclose()  # the client went away

        gate.set()
        await active.done.wait()

    portal(client).call(scenario)
    detail = client.get(f"/sessions/{session_id}").json()
    assert [m["role"] for m in transcript(client, session_id)] == ["user", "assistant"] and detail["running"] is False


def test_a_crashed_loop_ends_its_streams_with_an_error_and_frees_the_slot(bare: TestClient) -> None:
    client = bare
    session_id = client.post("/sessions", json={}).json()["id"]
    runs = runs_of(client)

    async def scenario() -> list:
        active, start_id = await queue_and_take(runs, session_id)

        async def loop(emit: Emit) -> None:
            await emit(TurnStartEvent(turn=1))
            raise RuntimeError("boom")

        runs.start(active, loop)
        events = [entry.event async for entry in runs.follow(session_id, active.run_id, start_id)]
        await active.done.wait()
        return events

    events = portal(client).call(scenario)
    assert [e.type for e in events] == ["run_queued", "turn_start", "agent_end"] and events[-1].reason == "error"
    assert not runs.owns(session_id)
    assert run_statuses(session_id) == ["error"]


def test_a_message_steered_in_mid_run_gets_its_own_reply(client: TestClient, provider: GatedProvider) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    assert client.post(f"/sessions/{session_id}/steer", json={"content": "x"}).status_code == 409  # nothing running

    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    assert client.post(f"/sessions/{session_id}/steer", json={"content": "shorter please"}).status_code == 202
    portal(client).call(provider.gate.set)
    post["thread"].join(5)

    events = sse_events(post["result"].text)
    assert events[-1]["reason"] == "done"
    saved = transcript(client, session_id)
    assert [(m["role"], m["content"] if m["role"] == "user" else "…") for m in saved] == [
        ("user", "hi"),
        ("assistant", "…"),
        ("user", "shorter please"),
        ("assistant", "…"),
    ]


def test_queues_hand_over_one_message_or_all_of_them() -> None:
    one, everything = MessageQueue(), MessageQueue("all")
    for queue in (one, everything):
        queue.messages = [UserMessage(content="a"), UserMessage(content="b")]

    assert user_texts(one.drain()) == ["a"] and user_texts(one.drain()) == ["b"]
    assert user_texts(everything.drain()) == ["a", "b"] and everything.drain() == []


def test_after_the_last_empty_follow_up_poll_the_run_refuses_new_messages() -> None:
    run = ActiveRun(session_id="s", messages=[], history_size=0)
    assert run.queue("follow_up", UserMessage(content="a"))
    assert asyncio.run(run.take_follow_ups()) != []
    assert run.accepting  # the run goes on with "a"

    assert asyncio.run(run.take_follow_ups()) == []
    # The loop is about to end, so a message queued now would never be sent: the run drops it,
    # and the client gets it back when the run ends.
    assert not run.queue("steer", UserMessage(content="too late"))


def test_continue_after_a_stop_answers_the_prompt_without_adding_one(
    client: TestClient, provider: GatedProvider
) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    url = f"/sessions/{session_id}"
    assert client.post(f"{url}/continue").status_code == 422  # empty: nothing to answer
    assert client.get(url).json()["can_continue"] is False

    # Stopped mid-reply: the transcript ends with the prompt, still waiting for an answer.
    post = in_background(lambda: client.post(f"{url}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    assert client.post(f"{url}/continue").status_code == 409  # a run is going
    assert client.post(f"{url}/abort").status_code == 204
    post["thread"].join(5)
    assert client.get(url).json()["can_continue"] is True

    provider.waiting.clear()
    cont = in_background(lambda: client.post(f"{url}/continue"))
    assert provider.waiting.wait(5)
    portal(client).call(provider.gate.set)
    cont["thread"].join(5)

    events = sse_events(cont["result"].text)
    assert events[-1]["reason"] == "done"
    assert [m["role"] for m in events[-1]["new_messages"]] == ["assistant"]  # no second "hi"
    detail = client.get(url).json()
    assert [m["role"] for m in transcript(client, session_id)] == ["user", "assistant"]
    # Answered now: continuing again would have the model reply to itself.
    assert detail["can_continue"] is False
    assert client.post(f"{url}/continue").status_code == 422
    assert client.get(url).json()["running"] is False  # the refused claim gave its slot back
    # The refused claim left no row behind; the stopped and the continued run did.
    assert run_statuses(session_id) == ["aborted", "done"]


def test_a_streaming_run_holds_no_database_connection_while_the_model_works(
    client: TestClient, provider: GatedProvider
) -> None:
    # Postgres connections are few (ADR-027): a stream that kept one for the whole run would starve other requests.
    app = cast(FastAPI, client.app)
    # Titled already, so the prompt commits no title before the stream starts.
    session_id = client.post("/sessions", json={"title": "Named"}).json()["id"]
    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    hub = app.state.services.hub

    def listeners() -> int:
        """Readers waiting for live entries: the open streams and this server's control reader."""
        return portal(client).call(lambda: hub.listeners)

    before = listeners()
    watch = in_background(lambda: client.get(f"/sessions/{session_id}/events"))
    # The watcher is waiting too, for the run's next event.
    wait_for(lambda: listeners() > before)

    assert app.state.db_factory.kw["bind"].pool.checkedout() == 0
    portal(client).call(provider.gate.set)
    post["thread"].join(5)
    watch["thread"].join(5)


def test_a_request_holding_the_only_connection_can_queue_steer_and_stop_a_run(
    bare: TestClient, database_url: str, redis_prefix: str
) -> None:
    # Requests that each hold a connection and wait for a second one take the whole pool and all fail after its
    # timeout (scaling to-do #1), so the run work of a request runs on the request's own connection (ADR-074).
    session_id = bare.post("/sessions", json={}).json()["id"]

    async def scenario() -> str | None:
        """Queue, steer and stop on a pool of exactly one connection, which the request holds."""
        engine = create_async_engine(database_url, pool_size=1, max_overflow=0, pool_timeout=1)
        log = runs_of(bare).log
        runs = RunManager(session_factory(engine), log.redis, hub=log.hub, reader=log.reader, prefix=redis_prefix)
        try:
            async with runs.db_factory() as db:
                store = SessionStore(db, LOCAL_USER_ID)
                session = await store.get(session_id)
                assert session is not None
                await runs.enqueue(
                    session, store, "continue", priority=RunPriority.PERSON, prompt=UserMessage(content="hi")
                )
                # No worker took it, so the message joins the queued run's transcript.
                assert await runs.send(session, store, "steer", "shorter please")
            return await runs.abort(session_id)
        finally:
            await engine.dispose()

    assert portal(bare).call(scenario) == "stopped"
    saved = transcript(bare, session_id)
    assert [m["content"] for m in saved] == ["hi", "shorter please"]
    assert run_statuses(session_id) == ["aborted"]


def test_a_queueing_that_fails_partway_saves_neither_the_prompt_nor_the_run(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One transaction (ADR-037 §3): a prompt saved without its run would wait in the chat for a reply that never
    # comes, and sending it again would show it twice.
    session_id = bare.post("/sessions", json={}).json()["id"]
    real_append = RunLog.append

    async def append(log: RunLog, session_id: str, run_id: str, event: AgentEvent, **fields: Any) -> str:
        """Redis fails on the queueing's last write."""
        if isinstance(event, RunQueuedEvent):
            raise RuntimeError("Redis went away")
        return await real_append(log, session_id, run_id, event, **fields)

    monkeypatch.setattr(RunLog, "append", append)
    with pytest.raises(RuntimeError, match="Redis went away"):
        bare.post(f"/sessions/{session_id}/messages", json={"content": "hi"})

    assert transcript(bare, session_id) == []
    assert run_statuses(session_id) == []


def test_a_stop_waiting_for_another_server_holds_no_database_connection(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stop waits up to `ABORT_WAIT_SECONDS` for the run's server to confirm; a few stops each holding a connection
    # that long would starve every other request (ADR-074).
    monkeypatch.setattr(agentspace.runs, "ABORT_WAIT_SECONDS", 1.0)
    session_id = bare.post("/sessions", json={}).json()["id"]
    pg.mark_running(session_id)  # driven by a server that never confirms
    control = redis.Redis.from_url(os.environ["AGENTSPACE_REDIS_URL"])
    control_key = runs_of(bare).log.control_key("elsewhere")

    stop = in_background(lambda: bare.post(f"/sessions/{session_id}/abort"))
    # The stop request is on its way to that server: the route now waits for the run's stream to end.
    wait_for(lambda: control.xlen(control_key) > 0)

    assert cast(FastAPI, bare.app).state.db_factory.kw["bind"].pool.checkedout() == 0
    stop["thread"].join(5)
    assert stop["result"].status_code == 202  # still stopping: that server never answered


def test_every_event_of_a_run_has_a_later_stream_id(client: TestClient, provider: GatedProvider) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    portal(client).call(provider.gate.set)
    body = client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}).text

    ids = sse_ids(body)
    assert len(ids) == len(sse_events(body))
    assert all(ENTRY_ID.fullmatch(i) for i in ids)
    # Stream ids order by time, then counter: each is later than the one before.
    keys = [tuple(int(part) for part in i.split("-")) for i in ids]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)


def test_reconnecting_with_last_event_id_sends_only_the_missed_events(
    client: TestClient, provider: GatedProvider
) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    # The client saw up to the "Hel" delta, then lost its connection.
    updates = [entry_id for entry_id, fields in stream_entries(session_id) if "message_update" in str(fields)]
    seen = updates[0]

    portal(client).start_task_soon(open_gate_soon(provider))
    response = client.get(f"/sessions/{session_id}/events", headers={"Last-Event-ID": seen})
    post["thread"].join(5)

    events = sse_events(response.text)
    # No snapshot: the client keeps what it has and adds the rest, so "Hel" isn't shown twice.
    assert events[0]["type"] != "run_snapshot"
    assert [e["event"]["delta"] for e in events if e["type"] == "message_update"] == ["lo"]
    assert events[-1]["type"] == "agent_end"
    # Together with what the client saw, the ids cover the run once each.
    full = sse_ids(post["result"].text)
    assert full[: full.index(seen) + 1] + sse_ids(response.text) == full


@pytest.mark.parametrize("last_id", ["oldrun.7", "garbage", "1-0"])
def test_an_id_from_another_run_or_before_the_deploy_gets_a_snapshot_instead(
    client: TestClient, provider: GatedProvider, last_id: str
) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    portal(client).start_task_soon(open_gate_soon(provider))
    events = sse_events(client.get(f"/sessions/{session_id}/events", headers={"Last-Event-ID": last_id}).text)
    post["thread"].join(5)
    assert events[0]["type"] == "run_snapshot"


def test_an_id_resumes_only_while_its_entry_is_kept(client: TestClient) -> None:
    runs = runs_of(client)

    async def scenario() -> None:
        log: RunLog = runs.log
        start = await log.begin("s", "run1", saved=0)
        ids = [await log.append("s", "run1", TurnStartEvent(turn=turn)) for turn in range(1, 5)]
        assert await log.run_of("s", start) == "run1" and await log.run_of("s", ids[0]) == "run1"
        assert await log.run_of("s", "run1.3") is None  # an id from before Redis (ADR-028)
        assert await log.run_of("s", "garbage") is None
        await log.redis.xtrim(log.events_key("s"), maxlen=2, approximate=False)
        assert await log.run_of("s", ids[1]) is None  # trimmed: the events after it may be gone too
        assert await log.run_of("s", ids[2]) == "run1"

    portal(client).call(scenario)


def test_streams_end_when_their_runs_ended_without_telling_redis(tmp_path: Path, provider: GatedProvider) -> None:
    # Checks in every 50 ms, so the beats that find the runs over come soon.
    with make_client(tmp_path, provider, embedded_worker=False, run_heartbeat_seconds=0.05) as client:
        sessions = [client.post("/sessions", json={}).json()["id"] for _ in range(3)]
        runs = runs_of(client)
        taken = [portal(client).call(queue_and_take, runs, session_id) for session_id in sessions]
        # Their rows ended, but no end marker reached the Streams (as if Redis lost them in a failover).
        for active, _ in taken:
            pg.db_rows("UPDATE runs SET status = 'done' WHERE id = $1", active.run_id)

        async def watch() -> list[list[Entry]]:
            """Two streams of each run, open at once: one check per beat covers them all."""

            async def one(session_id: str, active: ActiveRun, start_id: str) -> list[Entry]:
                """Everything one stream of the run gets, until it ends."""
                return [entry async for entry in runs.follow(session_id, active.run_id, start_id)]

            # TS: zip pairs two lists up, like `a.map((x, i) => [x, b[i]])`; `* 2` repeats the list.
            pairs = list(zip(sessions, taken, strict=True)) * 2
            async with asyncio.timeout(5):
                return await asyncio.gather(*(one(session_id, active, start) for session_id, (active, start) in pairs))

        streams = portal(client).call(watch)
        assert [[entry.event for entry in entries] for entries in streams] == [[RunQueuedEvent()]] * 6


def test_hundreds_of_open_streams_leave_redis_free_to_start_and_stop_runs(bare: TestClient) -> None:
    # Each open stream used to hold a Redis connection while it waited: past the client's 100, streams were cut and
    # prompts and Stop failed with "Too many connections" (scaling to-do #2). They share one reader now (ADR-075).
    client = bare
    watched, other = (client.post("/sessions", json={}).json()["id"] for _ in range(2))
    runs = runs_of(client)

    async def open_streams() -> list[asyncio.Task[list[str]]]:
        """Queue a run no worker takes, and open 150 streams on it that wait for its next event."""
        async with runs.db_factory() as db:
            session = await db.get(SessionRow, watched)
            assert session is not None
            queued = await runs.enqueue(
                session, SessionStore(db, LOCAL_USER_ID), "continue", priority=RunPriority.PERSON
            )

        async def watch() -> list[str]:
            """The types of the events one stream gets, until its run ends."""
            events = runs.follow(watched, queued.run_id, queued.start_id)
            return [entry.event.type async for entry in events if entry.event is not None]

        watchers = [asyncio.create_task(watch()) for _ in range(150)]
        await asyncio.sleep(0.5)  # every stream is parked on Redis by now
        return watchers

    watchers = portal(client).call(open_streams)
    # Meanwhile someone else sends a prompt and presses Stop.
    post = in_background(lambda: client.post(f"/sessions/{other}/messages", json={"content": "hi"}))
    wait_for(lambda: run_statuses(other) == ["queued"])
    assert client.post(f"/sessions/{other}/abort").status_code == 204
    post["thread"].join(5)
    assert sse_events(post["result"].text)[-1]["reason"] == "aborted"

    # Every one of the 150 streams sees its own run end.
    assert client.post(f"/sessions/{watched}/abort").status_code == 204

    async def results() -> list[list[str]]:
        """What each stream got, once all have ended."""
        async with asyncio.timeout(10):
            return await asyncio.gather(*watchers)

    assert portal(client).call(results) == [["run_queued", "agent_end"]] * 150


def test_a_stream_that_falls_behind_ends_early_and_resumes_from_its_last_event(
    client: TestClient, provider: GatedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A client too slow to keep up is cut (ADR-075). Its stream just ends, as a dropped connection does, and the
    # browser follows again with `Last-Event-ID`. Here no live event fits at all: the first one cuts it.
    monkeypatch.setattr(agentspace.stream_hub, "QUEUE_SIZE", 0)
    session_id = client.post("/sessions", json={}).json()["id"]
    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)
    post["thread"].join(5)
    cut = post["result"]
    assert cut.status_code == 200 and sse_events(cut.text)[-1]["type"] != "agent_end"

    monkeypatch.setattr(agentspace.stream_hub, "QUEUE_SIZE", 1_000)
    portal(client).start_task_soon(open_gate_soon(provider))
    resumed = client.get(f"/sessions/{session_id}/events", headers={"Last-Event-ID": sse_ids(cut.text)[-1]}).text
    assert sse_events(resumed)[-1]["type"] == "agent_end"
    # Together, every event of the run, once each and in order.
    events = [entry_id for entry_id, fields in stream_entries(session_id) if "event" in fields]
    assert sse_ids(cut.text) + sse_ids(resumed) == events


def test_redis_waits_longer_than_a_blocking_read(client: TestClient) -> None:
    # The hub's read blocks up to `BLOCK_MS`, a worker's doorbell wait up to `worker_poll_seconds`: a shorter socket
    # timeout on their client would fail every quiet wait.
    timeout = runs_of(client).log.reader.connection_pool.connection_kwargs["socket_timeout"]
    assert timeout > agentspace.stream_hub.BLOCK_MS / 1000
    assert timeout > cast(FastAPI, client.app).state.settings.worker_poll_seconds


def test_a_quiet_stream_gets_a_heartbeat_comment(
    client: TestClient, provider: GatedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # FastAPI sends `: ping` after 15 s of silence; shortened here so the test is quick.
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.05)
    session_id = client.post("/sessions", json={}).json()["id"]
    open_gate_when_sent(b": ping", provider, monkeypatch, by=client, runs_on=client)
    body = client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}).text
    assert ": ping" in body.splitlines()
    assert sse_events(body)[-1]["reason"] == "done"


def test_another_server_can_watch_steer_and_report_a_run(
    servers: tuple[TestClient, TestClient], provider: GatedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = servers
    session_id = a.post("/sessions", json={}).json()["id"]
    post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)

    # B never saw this run, yet knows it is going and refuses a second one.
    assert b.get(f"/sessions/{session_id}").json()["running"] is True
    assert b.post(f"/sessions/{session_id}/messages", json={"content": "again"}).status_code == 409
    # B's steer reaches A through A's control Stream.
    assert b.post(f"/sessions/{session_id}/steer", json={"content": "shorter please"}).status_code == 202

    open_gate_when_sent(b"run_snapshot", provider, monkeypatch, by=b, runs_on=a)
    events = sse_events(b.get(f"/sessions/{session_id}/events").text)
    post["thread"].join(5)

    # B's snapshot has A's reply in progress, rebuilt from Postgres and the Stream alone.
    assert events[0]["type"] == "run_snapshot" and events[0]["streaming"]["content"][0]["text"] == "Hel"
    assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "done"
    saved = transcript(b, session_id)
    assert [m["content"] for m in saved if m["role"] == "user"] == ["hi", "shorter please"]
    assert b.get(f"/sessions/{session_id}").json()["running"] is False


def test_another_server_can_stop_a_run(servers: tuple[TestClient, TestClient], provider: GatedProvider) -> None:
    a, b = servers
    session_id = a.post("/sessions", json={}).json()["id"]
    post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
    assert provider.waiting.wait(5)

    # 204 only once A has stopped it and said so in the Stream.
    assert b.post(f"/sessions/{session_id}/abort").status_code == 204
    post["thread"].join(5)
    assert sse_events(post["result"].text)[-1]["reason"] == "aborted"
    assert run_statuses(session_id) == ["aborted"]
    assert not runs_of(a).owns(session_id)


def test_the_cap_on_runs_counts_every_server(tmp_path: Path, provider: GatedProvider) -> None:
    with make_client(tmp_path, provider, max_runs_per_user=1) as a, make_client(tmp_path, provider) as b:
        first, second = (a.post("/sessions", json={}).json()["id"] for _ in range(2))
        post = in_background(lambda: b.post(f"/sessions/{first}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
        # The run is on B, but A counts it.
        response = a.post(f"/sessions/{second}/messages", json={"content": "hi"})
        assert response.status_code == 429 and response.json()["detail"]["code"] == "too_many_runs"
        portal(b).call(provider.gate.set)
        post["thread"].join(5)


def test_a_run_whose_server_went_silent_ends_as_interrupted(
    tmp_path: Path, provider: GatedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A checks in often, so its run looks alive until the test silences it; B gives up on a silent server
    # quickly (still 20 of A's beats), so the test doesn't wait 90 s.
    with (
        make_client(tmp_path, provider, run_heartbeat_seconds=0.05) as a,
        make_client(tmp_path, provider, run_heartbeat_seconds=0.05, run_stale_seconds=1) as b,
    ):
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
        # B's watcher attaches while the run is alive: its snapshot is sent and it follows the events after it.
        # Without this, a slow machine could open it after B had already ended the run, and get only the
        # final transcript (correct for a late client, but not what this test is about).
        following = threading.Event()
        real_follow = runs_of(b).follow

        def follow(session: str, run: str, after: str):
            following.set()
            return real_follow(session, run, after)

        monkeypatch.setattr(runs_of(b), "follow", follow)
        watch = in_background(lambda: b.get(f"/sessions/{session_id}/events"))
        assert following.wait(5)
        # A goes silent, as if it froze or lost its network; its run stays parked at the gate.
        silence(a)

        watch["thread"].join(10)
        events = sse_events(watch["result"].text)
        # Every open stream ends with a cue, A's own too, and the slot is free again.
        assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "interrupted"
        post["thread"].join(5)
        assert sse_events(post["result"].text)[-1]["reason"] == "interrupted"
        assert run_statuses(session_id) == ["interrupted"]
        assert b.get(f"/sessions/{session_id}").json()["running"] is False

        # When A checks in again, it finds the run ended elsewhere and stops driving it.
        portal(a).call(runs_of(a).beat)
        wait_for(lambda: not runs_of(a).owns(session_id))
        assert run_statuses(session_id) == ["interrupted"]


def test_a_server_that_shuts_down_lets_its_runs_finish_within_the_grace_period(
    tmp_path: Path, provider: GatedProvider
) -> None:
    with make_client(tmp_path, provider) as a:
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
        # The reply finishes while the server is shutting down, as one does during a deploy's drain.
        threading.Timer(0.2, lambda: portal(a).call(provider.gate.set)).start()
        portal(a).call(runs_of(a).shutdown, 5)
        post["thread"].join(5)
        assert sse_events(post["result"].text)[-1]["reason"] == "done"
        assert run_statuses(session_id) == ["done"]


def test_a_run_still_going_when_the_grace_period_ends_is_interrupted(tmp_path: Path, provider: GatedProvider) -> None:
    with make_client(tmp_path, provider) as a:
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
        portal(a).call(runs_of(a).shutdown, 0.2)
        post["thread"].join(5)
        assert run_statuses(session_id) == ["interrupted"]


def test_a_server_that_shuts_down_ends_its_runs_as_interrupted(tmp_path: Path, provider: GatedProvider) -> None:
    with make_client(tmp_path, provider) as a:
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
    # Leaving the `with` ran the app's shutdown, as a deploy's SIGTERM does; that also cut A's own stream.
    post["thread"].join(5)
    assert run_statuses(session_id) == ["interrupted"]
    *_, (_, closing), (_, end) = stream_entries(session_id)
    assert json.loads(closing["event"])["reason"] == "interrupted" and "end" in end

    # The client reconnects to another server from the last event it saw, and learns why the reply stopped.
    seen = next(entry_id for entry_id, fields in stream_entries(session_id) if "message_update" in str(fields))
    with make_client(tmp_path, provider) as b:
        events = sse_events(b.get(f"/sessions/{session_id}/events", headers={"Last-Event-ID": seen}).text)
        assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "interrupted"
        assert b.get(f"/sessions/{session_id}").json()["running"] is False


# Pieces written together (scaling to-do #6, ADR-078): a model sends a few characters every 10 to 30 ms, and each
# piece used to be its own Redis write, read again by every server that watched the chat.


def text(delta: str) -> MessageUpdateEvent:
    """A piece of reply text, as the loop emits it."""
    return MessageUpdateEvent(event=TextDeltaEvent(delta=delta))


def thinking(delta: str) -> MessageUpdateEvent:
    """A piece of the model's reasoning, as the loop emits it."""
    return MessageUpdateEvent(event=ThinkingDeltaEvent(delta=delta))


def updates(events: list[AgentEvent]) -> list[tuple[str, str]]:
    """The reply's streamed updates among the events: each one's kind, and its text (a tool call's id)."""
    found: list[tuple[str, str]] = []
    for event in events:
        if isinstance(event, MessageUpdateEvent):
            piece = event.event
            found.append((piece.type, piece.tool_call.id if isinstance(piece, ToolCallEndEvent) else piece.delta))
    return found


def joined(events: list[AgentEvent]) -> list[tuple[str, str]]:
    """Each event as (type, content), with pieces of one kind next to each other joined: what a reader that appends
    pieces (the web app, a snapshot) makes of them."""
    out: list[tuple[str, str]] = []
    for event in events:
        if isinstance(event, MessageUpdateEvent) and not isinstance(event.event, ToolCallEndEvent):
            kind, delta = event.event.type, event.event.delta
            if out and out[-1][0] == kind:
                out[-1] = (kind, out[-1][1] + delta)
                continue
            out.append((kind, delta))
        else:
            out.append((event.type, event.model_dump_json()))
    return out


def reply_of(*blocks: TextContent | ThinkingContent | ToolCall) -> AssistantMessage:
    """A finished reply of these blocks."""
    return AssistantMessage(provider="test", model="test", content=list(blocks))


async def streamed(runs: RunManager, session_id: str, loop: Callable[[Emit], Any]) -> list[AgentEvent]:
    """Queue a run of the session, drive it with `loop` as a worker would, and return the events its Stream got."""
    active, start_id = await queue_and_take(runs, session_id)
    runs.start(active, loop)
    async with asyncio.timeout(10):
        events = [entry.event async for entry in runs.follow(session_id, active.run_id, start_id) if entry.event]
        await active.done.wait()
    return events


def test_a_reply_streamed_in_small_pieces_reaches_its_stream_in_a_few_entries(bare: TestClient) -> None:
    client = bare
    session_id = client.post("/sessions", json={}).json()["id"]
    words = [f"word{i} " for i in range(200)]
    reply = reply_of(TextContent(text="".join(words)))

    async def loop(emit: Emit) -> None:
        """A model that streams 200 pieces with no pause between them."""
        await emit(MessageStartEvent(message=reply_of()))
        for word in words:
            await emit(text(word))
        await emit(MessageEndEvent(message=reply))
        await emit(AgentEndEvent(reason="done", new_messages=[reply]))

    events = portal(client).call(streamed, runs_of(client), session_id, loop)

    # The first piece at once, so the reply starts as soon as it did; the rest as one entry, with the event after it.
    assert updates(events) == [("text_delta", words[0]), ("text_delta", "".join(words[1:]))]
    assert [event.type for event in events] == [
        "run_queued",
        "message_start",
        "message_update",
        "message_update",
        "message_end",
        "agent_end",
    ]


def test_pieces_join_only_the_pieces_of_their_kind_right_before_them(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Held back until something else writes them, so what goes together doesn't depend on the machine's speed.
    monkeypatch.setattr(agentspace.run_log, "PIECE_SECONDS", 60)
    client = bare
    session_id = client.post("/sessions", json={}).json()["id"]
    call = ToolCall(id="call-1", name="ls", arguments={})
    pieces = [
        thinking("Let me"),
        thinking(" think."),
        text("Hel"),
        text("lo"),
        MessageUpdateEvent(event=ToolCallEndEvent(tool_call=call)),
        text("Done"),
        text("."),
    ]
    reply = reply_of(ThinkingContent(thinking="Let me think."), TextContent(text="Hello"), call, TextContent(text="."))

    async def loop(emit: Emit) -> None:
        """Reasoning, then text, a tool call and more text, all in one reply."""
        await emit(MessageStartEvent(message=reply_of()))
        for piece in pieces:
            await emit(piece)
        await emit(MessageEndEvent(message=reply))
        await emit(AgentEndEvent(reason="done", new_messages=[reply]))

    events = portal(client).call(streamed, runs_of(client), session_id, loop)

    assert updates(events) == [
        ("thinking_delta", "Let me"),  # at once: the reply's first piece
        ("thinking_delta", " think."),  # alone: the text after it starts another block
        ("text_delta", "Hello"),
        ("tool_call_end", "call-1"),  # never joined across
        ("text_delta", "Done."),
    ]

    def folded(updates: Sequence[AgentEvent]) -> list[ThinkingContent | TextContent | ToolCall]:
        """The blocks of the reply as far as these updates go, folded as a snapshot folds a Stream."""
        state = ActiveRun(session_id=session_id, messages=[], history_size=0)
        for event in [MessageStartEvent(message=reply_of()), *updates]:
            state.track(event)
        assert state.streaming is not None
        return state.streaming.content

    written = [event for event in events if isinstance(event, MessageUpdateEvent)]
    assert folded(written) == folded(pieces)


def test_pieces_held_back_reach_the_stream_while_the_model_pauses(bare: TestClient) -> None:
    client = bare
    session_id = client.post("/sessions", json={}).json()["id"]
    runs = runs_of(client)

    async def scenario() -> list[tuple[str, str]]:
        """Three pieces, then a model that thinks for a long while: the last two must not wait for it."""
        active, start_id = await queue_and_take(runs, session_id)
        gate = asyncio.Event()

        async def loop(emit: Emit) -> None:
            """Streams, pauses at the gate, then finishes."""
            await emit(MessageStartEvent(message=reply_of()))
            for piece in ("a", "b", "c"):
                await emit(text(piece))
            await gate.wait()
            await emit(AgentEndEvent(reason="done", new_messages=[]))

        runs.start(active, loop)
        seen: list[AgentEvent] = []
        async with asyncio.timeout(2):
            async for entry in runs.follow(session_id, active.run_id, start_id):
                assert entry.event is not None
                seen.append(entry.event)
                if len(updates(seen)) == 2:
                    break
        gate.set()
        await active.done.wait()
        return updates(seen)

    assert portal(client).call(scenario) == [("text_delta", "a"), ("text_delta", "bc")]


@pytest.mark.parametrize(("ending", "reason"), [("stop", "aborted"), ("crash", "error"), ("shutdown", "interrupted")])
def test_pieces_held_back_when_a_run_ends_early_come_before_its_end(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch, ending: str, reason: str
) -> None:
    monkeypatch.setattr(agentspace.run_log, "PIECE_SECONDS", 60)
    client = bare
    session_id = client.post("/sessions", json={}).json()["id"]
    runs = runs_of(client)

    async def scenario() -> list[AgentEvent]:
        """Stream three pieces, then stop, crash, or have the server shut down."""
        active, start_id = await queue_and_take(runs, session_id)
        parked = asyncio.Event()

        async def loop(emit: Emit) -> None:
            """The first piece goes out at once and the other two are held back when the run ends."""
            await emit(MessageStartEvent(message=reply_of()))
            for piece in ("a", "b", "c"):
                await emit(text(piece))
            if ending == "crash":
                raise RuntimeError("boom")
            parked.set()
            await asyncio.Event().wait()

        runs.start(active, loop)
        if ending != "crash":
            await parked.wait()
            await (runs.abort(session_id) if ending == "stop" else runs.shutdown(0))
        async with asyncio.timeout(5):
            return [entry.event async for entry in runs.follow(session_id, active.run_id, start_id) if entry.event]

    events = portal(client).call(scenario)
    assert updates(events) == [("text_delta", "a"), ("text_delta", "bc")]
    assert isinstance(events[-1], AgentEndEvent) and events[-1].reason == reason


def test_pieces_held_back_are_written_once_they_reach_the_size_limit(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agentspace.run_log, "PIECE_SECONDS", 60)
    monkeypatch.setattr(agentspace.run_log, "PIECE_BYTES", 12)
    client = bare
    session_id = client.post("/sessions", json={}).json()["id"]
    reply = reply_of(TextContent(text="ab€€€€cd"))

    async def loop(emit: Emit) -> None:
        """Pieces that reach the limit in bytes, not in characters: the euro sign is 3 bytes in UTF-8."""
        await emit(MessageStartEvent(message=reply_of()))
        for piece in ("ab", "€€", "€€", "cd"):
            await emit(text(piece))
        await emit(MessageEndEvent(message=reply))
        await emit(AgentEndEvent(reason="done", new_messages=[reply]))

    events = portal(client).call(streamed, runs_of(client), session_id, loop)
    assert updates(events) == [("text_delta", "ab"), ("text_delta", "€€€€"), ("text_delta", "cd")]


def test_a_run_writer_keeps_every_event_in_order_whatever_the_timing(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Timers fire while other writes wait their turn, and two tasks write at once (a reply's tool calls run side by
    # side): the Stream must still hold every event once, in the order they were written, only with pieces joined.
    monkeypatch.setattr(agentspace.run_log, "PIECE_SECONDS", 0.002)
    log = runs_of(bare).log
    # Its own seeded generator, so a failing order comes back on every run.
    rng = random.Random(78)

    def any_event(number: int) -> AgentEvent:
        """A text or thinking piece, or another event, at random."""
        roll = rng.random()
        if roll < 0.45:
            return text(f"t{number} ")
        return thinking(f"h{number} ") if roll < 0.75 else TurnStartEvent(turn=number)

    async def scenario() -> tuple[list[AgentEvent], list[AgentEvent]]:
        """Two writers of 300 events each, with short random pauses; what they wrote, and what the Stream got."""
        writer = log.writer("s", "run1")
        written: list[AgentEvent] = []

        async def write_some(first: int) -> None:
            """Write 300 events, now and then pausing for up to 4 ms."""
            for number in range(first, first + 300):
                event = any_event(number)
                written.append(event)  # in the order the writes are made
                await writer.write(event)
                if rng.random() < 0.3:
                    await asyncio.sleep(rng.uniform(0, 0.004))

        await asyncio.gather(write_some(0), write_some(1000))
        await writer.end()
        entries = cast(list[tuple[str, dict[str, str]]], await log.redis.xrange(log.events_key("s")))
        # TS: `(event := ...)` assigns and gives the value in one expression, like `(event = ...)` would in JS.
        return written, [event for entry_id, fields in entries if (event := Entry.parse(entry_id, fields).event)]

    written, stored = portal(bare).call(scenario)
    assert joined(stored) == joined(written)
    assert len(stored) < len(written)  # and pieces were joined


def test_a_write_that_fails_meanwhile_fails_the_runs_next_one(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agentspace.run_log, "PIECE_SECONDS", 0.01)
    log = runs_of(bare).log

    async def scenario() -> list[tuple[str, dict[str, str]]]:
        """A piece held back while the Stream can't be written to: nobody waits for its write, yet the run learns."""
        writer = log.writer("s", "run1")
        key = log.events_key("s")
        await writer.write(text("a"))
        await writer.write(text("b"))
        # A key of the wrong type makes Redis refuse the write that the timer starts for "b".
        await log.redis.delete(key)
        await log.redis.set(key, "not a stream")
        await asyncio.sleep(0.1)
        # Redis takes writes again, but "b" is lost: the next write fails the run rather than leave a gap behind.
        await log.redis.delete(key)
        with pytest.raises(redis.ResponseError, match="WRONGTYPE"):
            await writer.write(TurnStartEvent(turn=2))
        return cast(list[tuple[str, dict[str, str]]], await log.redis.xrange(key))

    assert portal(bare).call(scenario) == []


def test_a_write_under_way_when_the_run_is_stopped_still_lands_before_its_end(bare: TestClient) -> None:
    log = runs_of(bare).log

    async def scenario() -> list[tuple[str, str]]:
        """Stop the run while it waits for a piece's write: the write must not be cut off with it."""
        writer = log.writer("s", "run1")
        writing = asyncio.create_task(writer.write(text("a")))
        await asyncio.sleep(0)  # the run now waits for the write it queued, which hasn't started yet
        writing.cancel()
        # TS: like `try { await writing } catch (e) { if (!(e instanceof CancelledError)) throw e }`.
        with contextlib.suppress(asyncio.CancelledError):
            await writing
        await writer.end(AgentEndEvent(reason="aborted", new_messages=[]))
        entries = cast(list[tuple[str, dict[str, str]]], await log.redis.xrange(log.events_key("s")))
        return updates([event for entry_id, fields in entries if (event := Entry.parse(entry_id, fields).event)])

    assert portal(bare).call(scenario) == [("text_delta", "a")]


def test_a_run_ended_elsewhere_gets_nothing_more_from_its_writer(
    bare: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sweep ended the run and wrote its end marker (its server went silent): whatever this server still held back
    # must not land after that marker, where a newer run of the chat may already be writing.
    monkeypatch.setattr(agentspace.run_log, "PIECE_SECONDS", 60)
    log = runs_of(bare).log

    async def scenario() -> list[tuple[str, str]]:
        """Write a piece, hold one back, then drop the writer as `finish` does for a swept run."""
        writer = log.writer("s", "run1")
        await writer.write(text("a"))
        await writer.write(text("b"))
        await writer.abandon()
        with pytest.raises(RuntimeError, match="ended"):
            await writer.write(text("c"))
        entries = cast(list[tuple[str, dict[str, str]]], await log.redis.xrange(log.events_key("s")))
        return updates([event for entry_id, fields in entries if (event := Entry.parse(entry_id, fields).event)])

    assert portal(bare).call(scenario) == [("text_delta", "a")]
