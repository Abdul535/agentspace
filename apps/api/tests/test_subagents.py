"""Subagents (ADR-052): a `subagent` call runs a child session on the parent's worker and returns only its answer.

Each test scripts one fake model for parent and child alike: a subagent is foreground, so their requests never
interleave. Call 1 is the parent delegating, the next calls are the child's, and the last one is the parent again.
"""

import asyncio
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import pg
from fastapi.testclient import TestClient
from test_runs import (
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
from test_schedules import make_due, make_schedule
from test_worker import snapshot
from transcript import transcript

from agentspace.ai.messages import AssistantMessage, Cost, ToolCall, Usage
from agentspace.ai.provider import AssistantEvent, Context
from agentspace.ai.providers.fake import FakeProvider, Reply, text_reply, tool_reply
from agentspace.session.models import RunPriority


class HoldingProvider(FakeProvider):
    """A scripted provider that parks the calls numbered in `hold` (from 1) until `gate` is set."""

    def __init__(self, replies: list[Reply], hold: frozenset[int] = frozenset()) -> None:
        super().__init__(replies)
        self.hold = hold
        self.calls = 0
        self.models: list[str] = []
        """The model each call asked for, in order."""
        self.gate = asyncio.Event()
        self.waiting = threading.Event()
        """Set (for the test thread) once a held call is parked."""

    async def stream(self, model: str, context: Context) -> AsyncIterator[AssistantEvent]:
        """Park a held call before it takes its reply, then reply as scripted."""
        self.calls += 1
        self.models.append(model)
        if self.calls in self.hold:
            self.waiting.set()
            await self.gate.wait()
        async for event in super().stream(model, context):
            yield event


def delegate(task: str = "Name three primes.", call_id: str = "call-1", **extra: object) -> AssistantMessage:
    """The parent's reply that hands `task` to a subagent."""
    arguments = {"description": "Find primes", "task": task, **extra}
    return tool_reply(ToolCall(id=call_id, name="subagent", arguments=arguments))


def server(tmp_path: Path, provider: FakeProvider, **settings: object) -> TestClient:
    """An API server with a worker inside, on this test's database and Redis.

    No rate limits: on a slow machine, `wait_for` asks more often than a person's budget allows.
    """
    return make_client(tmp_path, provider, enable_rate_limits=False, **settings)  # ty: ignore[invalid-argument-type]


def results(events: list[dict]) -> dict[str, dict]:
    """Each tool call's result in a run's events, by call id."""
    return {e["result"]["tool_call_id"]: e["result"] for e in events if e["type"] == "tool_execution_end"}


def tool_names(context: Context) -> list[str]:
    """The tools one model request offered."""
    return [tool.name for tool in context.tools]


def children(session_id: str) -> list[str]:
    """The ids of the session's child sessions."""
    return [id for (id,) in pg.db_rows("SELECT id FROM sessions WHERE parent_session_id = $1", session_id)]


def start(client: TestClient, content: str = "go") -> tuple[str, dict]:
    """A new session and its prompt, sent in the background; the stream is in `["result"]` once the run ends."""
    session_id = client.post("/sessions", json={}).json()["id"]
    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": content}))
    return session_id, post


def run_to_end(client: TestClient, content: str = "go") -> tuple[str, list[dict]]:
    """A new session and every event of its prompt's run."""
    session_id = client.post("/sessions", json={}).json()["id"]
    return session_id, sse_events(client.post(f"/sessions/{session_id}/messages", json={"content": content}).text)


def test_a_subagent_answers_in_its_own_hidden_session_and_the_parent_gets_only_the_answer(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(), text_reply("2, 3 and 5."), text_reply("It said 2, 3 and 5.")])
    with server(tmp_path, provider) as client:
        session_id, events = run_to_end(client)

        result = results(events)["call-1"]
        assert not result["is_error"]
        assert result["content"][0]["text"] == "2, 3 and 5."
        child_id = result["details"]["session_id"]
        assert result["details"]["status"] == "done"
        assert events[-1]["reason"] == "done"

        # A real session, linked to its parent, left out of the sidebar, with the task and the answer.
        assert children(session_id) == [child_id]
        assert [s["id"] for s in client.get("/sessions").json()] == [session_id]
        child = client.get(f"/sessions/{child_id}").json()
        assert (child["parent_session_id"], child["title"]) == (session_id, "Find primes")
        messages = transcript(client, child_id)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert "Name three primes." in str(messages[0]["content"])
        assert run_statuses(child_id) == ["done"]

        # The parent's next request reads the answer, never the child's transcript.
        assert [m.role for m in provider.contexts[2].messages] == ["user", "assistant", "tool_result"]
        # The card heard how the child was doing, with the id to open its chat.
        updates = [e for e in events if e["type"] == "tool_execution_update"]
        assert updates and all(u["partial"]["details"]["session_id"] == child_id for u in updates)


def test_a_subagent_of_a_scheduled_run_is_background_work_like_its_parent(tmp_path: Path) -> None:
    # Two parents in turn, each delegating once: the scheduled one, then a person's.
    script = [delegate(), text_reply("2, 3 and 5."), text_reply("It said 2, 3 and 5.")]
    provider = HoldingProvider([*script, *script])
    with server(tmp_path, provider, scheduler_tick_seconds=0.1) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        make_due(make_schedule(client, session_id)["id"])
        wait_for(lambda: run_statuses(session_id) == ["done"])
        [child_id] = children(session_id)
        # So it counts toward the worker's share for background runs, as its parent does (ADR-084).
        assert run_priorities(session_id) == run_priorities(child_id) == [RunPriority.BACKGROUND]
        # A person's prompt, by contrast, gets a person's child.
        person_id, _ = run_to_end(client)
        assert run_priorities(children(person_id)[0]) == [RunPriority.PERSON]


def test_a_scheduled_runs_subagent_past_the_background_share_leaves_people_their_slots(tmp_path: Path) -> None:
    # Two slots, one of them background's: the scheduled run and its parked child hold both.
    replies: list[Reply] = [
        delegate(),
        text_reply("Hello."),
        text_reply("2, 3 and 5."),
        text_reply("It said 2, 3 and 5."),
    ]
    provider = HoldingProvider(replies, hold=frozenset({2}))
    with server(tmp_path, provider, worker_concurrency=2, scheduler_tick_seconds=0.1) as client:
        scheduled_id = client.post("/sessions", json={}).json()["id"]
        make_due(make_schedule(client, scheduled_id)["id"])
        assert provider.waiting.wait(5)
        [child_id] = children(scheduled_id)

        person_id, post = start(client, "hi")
        post["thread"].join(5)
        started = not post["thread"].is_alive()
        if not started:
            client.post(f"/sessions/{person_id}/abort")
        provider.gate.set()
        # The child is past the background share, so it doesn't count against people's slots (ADR-084).
        assert started, "the person's prompt waited for the scheduled run's subagent"
        assert sse_events(post["result"].text)[-1]["reason"] == "done"
        wait_for(lambda: run_statuses(scheduled_id) == run_statuses(child_id) == ["done"])


def test_the_child_is_never_offered_subagent_and_a_call_to_it_is_refused(tmp_path: Path) -> None:
    sneaky = tool_reply(ToolCall(id="deep", name="subagent", arguments={"description": "x", "task": "y"}))
    provider = HoldingProvider([delegate(), sneaky, text_reply("done alone"), text_reply("ok")])
    with server(tmp_path, provider) as client:
        session_id, events = run_to_end(client)
        assert "subagent" in tool_names(provider.contexts[0])
        assert "subagent" not in tool_names(provider.contexts[1])
        assert results(events)["call-1"]["content"][0]["text"] == "done alone"
        # One level deep: the child's own call failed and started nothing.
        child_id = children(session_id)[0]
        assert children(child_id) == []
        deep = next(m for m in transcript(client, child_id) if m["role"] == "tool_result")
        assert deep["is_error"]


def test_the_call_picks_the_childs_model_and_a_smaller_tool_set(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(model="other/model", tools=["read"]), text_reply("read it"), text_reply("ok")])
    with server(tmp_path, provider) as client:
        session_id, events = run_to_end(client)
        assert not results(events)["call-1"]["is_error"]
        child = client.get(f"/sessions/{children(session_id)[0]}").json()
        assert (child["model"], child["tools"]) == ("other/model", ["read"])
        assert provider.models[1] == "other/model"
        # `show_file` comes with every run (ADR-056), a child's too.
        assert tool_names(provider.contexts[1]) == ["read", "show_file"]


def test_a_tool_the_parent_lacks_is_refused_before_any_child_starts(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(tools=["read", "teleport"]), text_reply("ok")])
    with server(tmp_path, provider) as client:
        session_id, events = run_to_end(client)
        result = results(events)["call-1"]
        assert result["is_error"] and "teleport" in result["content"][0]["text"]
        assert children(session_id) == []


def test_a_long_answer_is_cut_and_points_at_the_childs_chat(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(), text_reply("x" * 50_000), text_reply("ok")])
    with server(tmp_path, provider) as client:
        _, events = run_to_end(client)
        result = results(events)["call-1"]
        text = result["content"][0]["text"]
        assert len(text) < 21_000 and "subagent's chat" in text
        assert result["details"]["cut"] is True


def test_the_childs_cost_comes_back_with_its_answer(tmp_path: Path) -> None:
    billed = text_reply("2, 3 and 5.")
    billed.usage = Usage(input=10, output=5, total=15, cost=Cost(total=0.25, from_provider=True))
    provider = HoldingProvider([delegate(), billed, text_reply("ok")])
    with server(tmp_path, provider) as client:
        _, events = run_to_end(client)
        details = results(events)["call-1"]["details"]
        assert details["cost"] == {"total": 0.25, "estimated": False}
        assert details["turns"] == 1


def test_a_child_that_fails_returns_its_error_and_the_parent_goes_on(tmp_path: Path) -> None:
    failed = AssistantMessage(provider="fake", model="fake", stop_reason="error", error_message="The model melted.")
    provider = HoldingProvider([delegate(), failed, text_reply("I'll do it myself.")])
    with server(tmp_path, provider) as client:
        session_id, events = run_to_end(client)
        result = results(events)["call-1"]
        assert result["is_error"] and "The model melted." in result["content"][0]["text"]
        assert result["details"]["status"] == "failed"
        assert events[-1]["reason"] == "done"
        assert run_statuses(children(session_id)[0]) == ["error"]


def test_a_child_over_the_users_run_cap_is_refused_and_never_created(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(), text_reply("ok")])
    with server(tmp_path, provider, max_runs_per_user=1) as client:
        session_id, events = run_to_end(client)
        result = results(events)["call-1"]
        assert result["is_error"] and "1 run" in result["content"][0]["text"]
        assert result["details"]["status"] == "refused"
        assert children(session_id) == []
        assert events[-1]["reason"] == "done"


def test_stopping_the_parent_mid_child_stops_both(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(), text_reply("too late"), text_reply("too late")], hold=frozenset({2}))
    with server(tmp_path, provider) as client:
        session_id, post = start(client)
        assert provider.waiting.wait(5)
        (child_id,) = children(session_id)
        assert client.get(f"/sessions/{child_id}").json()["running"] is True
        # A reload of the parent shows the card's progress at once, with the child's chat to open.
        progress = snapshot(client, session_id).tool_progress["call-1"]
        assert progress.details is not None and progress.details["session_id"] == child_id

        assert client.post(f"/sessions/{session_id}/abort").status_code == 204
        post["thread"].join(10)
        assert sse_events(post["result"].text)[-1]["reason"] == "aborted"
        assert (run_statuses(session_id), run_statuses(child_id)) == (["aborted"], ["aborted"])
        assert client.get(f"/sessions/{child_id}").json()["running"] is False
        assert not runs_of(client).runs


def test_stopping_only_the_child_lets_the_parent_go_on(tmp_path: Path) -> None:
    provider = HoldingProvider(
        [delegate(), text_reply("too late"), text_reply("Fine, I'll stop.")], hold=frozenset({2})
    )
    with server(tmp_path, provider) as client:
        session_id, post = start(client)
        assert provider.waiting.wait(5)
        (child_id,) = children(session_id)
        assert client.post(f"/sessions/{child_id}/abort").status_code == 204
        post["thread"].join(10)

        events = sse_events(post["result"].text)
        result = results(events)["call-1"]
        assert result["is_error"] and "stopped" in result["content"][0]["text"]
        assert result["details"]["status"] == "stopped"
        assert events[-1]["reason"] == "done"
        assert run_statuses(child_id) == ["aborted"]


def test_a_child_past_its_time_limit_is_stopped_and_says_so(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(), text_reply("too late"), text_reply("ok")], hold=frozenset({2}))
    with server(tmp_path, provider, subagent_timeout_seconds=0.3) as client:
        session_id, events = run_to_end(client)
        result = results(events)["call-1"]
        assert result["is_error"] and result["details"]["status"] == "timed_out"
        assert "time" in result["content"][0]["text"]
        assert run_statuses(children(session_id)[0]) == ["aborted"]
        assert events[-1]["reason"] == "done"


def test_a_child_that_needs_approval_asks_in_its_own_session_and_flags_the_parent(tmp_path: Path) -> None:
    bash = tool_reply(ToolCall(id="b1", name="bash", arguments={"command": "echo hi"}))
    provider = HoldingProvider([delegate(), bash, text_reply("ran it"), text_reply("ok")])
    with server(tmp_path, provider, enable_bash=True) as client:
        session_id, post = start(client)
        wait_for(lambda: bool(children(session_id)))
        (child_id,) = children(session_id)
        wait_for(lambda: client.get(f"/sessions/{child_id}").json()["awaiting_approval"])
        # The sidebar shows the parent waiting for the user, since the child itself isn't listed. Its row is written
        # just after the child's, so it may lag a moment.
        wait_for(lambda: client.get("/sessions/status").json()["awaiting_approval"] == [session_id])

        assert client.post(f"/sessions/{child_id}/approvals/b1", json={"decision": "once"}).status_code == 202
        post["thread"].join(10)
        events = sse_events(post["result"].text)
        assert results(events)["call-1"]["content"][0]["text"] == "ran it"
        # The card carried the question, so it can be answered there too.
        asked = [e for e in events if e["type"] == "tool_execution_update" and e["partial"]["details"].get("approval")]
        assert asked and asked[0]["partial"]["details"]["approval"]["tool_call_id"] == "b1"
        assert client.get("/sessions/status").json()["awaiting_approval"] == []


def test_a_child_session_cannot_be_prompted_directly(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(), text_reply("2, 3 and 5."), text_reply("ok")])
    with server(tmp_path, provider) as client:
        session_id, _ = run_to_end(client)
        child_id = children(session_id)[0]
        response = client.post(f"/sessions/{child_id}/messages", json={"content": "and 7?"})
        assert response.status_code == 422 and "parent" in response.json()["detail"]
        assert client.post(f"/sessions/{child_id}/continue").status_code == 422


def test_a_worker_that_dies_mid_child_leaves_both_runs_interrupted(tmp_path: Path) -> None:
    provider = HoldingProvider([delegate(), text_reply("too late"), text_reply("too late")], hold=frozenset({2}))
    with server(tmp_path, provider, embedded_worker=False) as api:
        session_id, post = start(api)
        with server(tmp_path, provider) as a:
            assert provider.waiting.wait(5)
            (child_id,) = children(session_id)
            # A goes silent, as a crashed or frozen worker would; parent and child stay parked.
            silence(a)
            with server(tmp_path, provider, run_heartbeat_seconds=0.05, run_stale_seconds=0.3):
                post["thread"].join(10)
                assert sse_events(post["result"].text)[-1]["reason"] == "interrupted"
                assert run_statuses(session_id) == ["interrupted"]
                # The child checked in last when it started, a moment after its parent, so it goes stale a moment later.
                wait_for(lambda: run_statuses(child_id) == ["interrupted"])
            assert provider.calls == 2  # nobody ran either of them again
            portal(a).call(provider.gate.set)  # let A's parked child end so its app can shut down


def test_a_child_of_a_full_access_chat_runs_risky_tools_without_asking(tmp_path: Path) -> None:
    bash = tool_reply(ToolCall(id="b1", name="bash", arguments={"command": "echo hi"}))
    provider = HoldingProvider([delegate(), bash, text_reply("ran it"), text_reply("ok")])
    with server(tmp_path, provider, enable_bash=True) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        client.patch(f"/sessions/{session_id}", json={"approval_mode": "full"})
        events = sse_events(client.post(f"/sessions/{session_id}/messages", json={"content": "go"}).text)
        assert results(events)["call-1"]["content"][0]["text"] == "ran it"
        (child_id,) = children(session_id)
        assert client.get(f"/sessions/{child_id}").json()["approval_mode"] == "full"
