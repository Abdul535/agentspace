"""Tool approval (ADR-039): risky calls wait for the user's answer; the rest of the reply waits with them."""

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from test_runs import in_background, make_client, sse_events, wait_for
from test_worker import snapshot
from transcript import transcript

from agentspace.agent.approval import Answer, ApprovalGate
from agentspace.agent.events import (
    AgentEvent,
    ToolApprovalEndEvent,
    ToolApprovalRequestEvent,
    ToolExecutionEndEvent,
)
from agentspace.agent.hooks import LoopConfig
from agentspace.agent.loop import run_loop
from agentspace.agent.tool import Tool, ToolContext, ToolResult
from agentspace.ai.messages import ToolCall, ToolResultMessage, UserMessage, joined_text
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.mcp.tools import McpTool
from agentspace.tools import build_tools
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio


class Args(BaseModel):
    """What the test tools take."""

    what: str = ""


class Recorder(Tool[Args]):
    """A tool that only records that it ran."""

    description = "test tool"
    snippet = "test tool"
    params = Args

    def __init__(self, name: str, ran: list[str]) -> None:
        self.name = name
        self.ran = ran

    async def execute(self, args: Args, ctx: ToolContext) -> ToolResult:
        """Record the call and succeed."""
        self.ran.append(self.name)
        return ToolResult.text(f"{self.name} ran")


class Risky(Recorder):
    """A tool that asks first, as bash does."""

    needs_approval = True


class Run:
    """One run of the loop through a gate, with what it emitted and what it saved as always allowed."""

    def __init__(self, tmp_path: Path, replies: list, allowed: tuple[str, ...] = (), timeout: float = 5) -> None:
        self.ran: list[str] = []
        self.events: list[AgentEvent] = []
        self.saved: list[str] = []
        self.asked = asyncio.Event()
        self.tools = [Risky("risky", self.ran), Risky("other_risky", self.ran), Recorder("safe", self.ran)]
        self.provider = FakeProvider(replies)
        self.workspace = tmp_path

        async def emit(event: AgentEvent) -> None:
            self.events.append(event)
            if isinstance(event, ToolApprovalRequestEvent):
                self.asked.set()

        async def allow_tool(name: str) -> None:
            self.saved.append(name)

        self.emit = emit
        self.gate = ApprovalGate(self.tools, allowed, emit=emit, allow_tool=allow_tool, timeout_seconds=timeout)

    async def go(self) -> None:
        """Run the loop to the end."""
        await run_loop(
            provider=self.provider,
            model="m",
            system_prompt="sys",
            tools=self.tools,
            history=[],
            prompt=UserMessage(content="go"),
            ctx=ToolContext(workspace=LocalWorkspace(self.workspace)),
            max_turns=5,
            config=LoopConfig(before_tool_call=self.gate.before_tool_call),
            emit=self.emit,
        )

    async def answer_next(self, answer: Answer) -> None:
        """Wait for the next question, then answer it."""
        await self.asked.wait()
        self.asked.clear()
        waiting = self.gate.waiting
        assert waiting is not None
        assert self.gate.answer(waiting, answer)

    def results(self) -> dict[str, ToolResultMessage]:
        """Each call's result, by call id."""
        return {e.result.tool_call_id: e.result for e in self.events if isinstance(e, ToolExecutionEndEvent)}

    def of_type[E](self, kind: type[E]) -> list[E]:
        """The events of one type, in order."""
        return [e for e in self.events if isinstance(e, kind)]


def call(name: str, id: str) -> ToolCall:
    return ToolCall(id=id, name=name, arguments={"what": id})


def reply_with(*calls: ToolCall) -> list:
    """One reply calling these tools, then a final answer."""
    return [tool_reply(*calls), text_reply("done")]


async def test_a_risky_call_waits_and_its_siblings_wait_with_it(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("safe", "a"), call("risky", "b"), call("safe", "c")))
    task = asyncio.create_task(run.go())
    await run.asked.wait()

    # Nothing runs while the question is open, not even the calls that need no approval.
    assert run.ran == []
    request = run.of_type(ToolApprovalRequestEvent)[0]
    assert (request.tool_call_id, request.tool_name, request.arguments) == ("b", "risky", {"what": "b"})

    assert run.gate.answer("b", Answer(decision="once"))
    await task
    assert sorted(run.ran) == ["risky", "safe", "safe"]
    assert run.of_type(ToolApprovalEndEvent)[0].outcome == "once"
    assert run.saved == []


async def test_once_asks_again_on_the_next_call(tmp_path: Path) -> None:
    run = Run(tmp_path, [tool_reply(call("risky", "a")), *reply_with(call("risky", "b"))])
    task = asyncio.create_task(run.go())
    await run.answer_next(Answer(decision="once"))
    await run.answer_next(Answer(decision="once"))
    await task
    assert [e.tool_call_id for e in run.of_type(ToolApprovalRequestEvent)] == ["a", "b"]


async def test_always_allows_the_tool_for_the_rest_of_the_session_and_saves_it(tmp_path: Path) -> None:
    run = Run(tmp_path, [tool_reply(call("risky", "a"), call("risky", "b")), *reply_with(call("risky", "c"))])
    task = asyncio.create_task(run.go())
    await run.answer_next(Answer(decision="always"))
    await task

    # Asked once: the sibling and the next reply's call ran without asking.
    assert [e.tool_call_id for e in run.of_type(ToolApprovalRequestEvent)] == ["a"]
    assert run.ran == ["risky", "risky", "risky"]
    assert run.saved == ["risky"]


async def test_a_tool_the_session_allows_never_asks(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("risky", "a")), allowed=("risky",))
    await run.go()
    assert run.of_type(ToolApprovalRequestEvent) == []
    assert run.ran == ["risky"]


async def test_full_access_runs_risky_calls_without_asking(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("risky", "a"), call("other_risky", "b")))
    run.gate = ApprovalGate(
        run.tools, (), emit=run.emit, allow_tool=lambda _: asyncio.sleep(0), timeout_seconds=5, mode="full"
    )
    await run.go()
    assert run.of_type(ToolApprovalRequestEvent) == []
    assert run.ran == ["risky", "other_risky"]


async def test_deny_skips_the_call_tells_the_model_the_note_and_denies_its_risky_siblings(tmp_path: Path) -> None:
    calls = (call("risky", "a"), call("other_risky", "b"), call("safe", "c"))
    run = Run(tmp_path, reply_with(*calls))
    task = asyncio.create_task(run.go())
    await run.answer_next(Answer(decision="deny", note="  don't touch prod  "))
    await task

    # Asked once; the other risky call of the same reply was denied without asking, the safe one still ran.
    assert [e.tool_call_id for e in run.of_type(ToolApprovalRequestEvent)] == ["a"]
    assert run.ran == ["safe"]
    results = run.results()
    for id in ("a", "b"):
        assert results[id].is_error
        assert "denied" in joined_text(results[id].content) and "don't touch prod" in joined_text(results[id].content)
    end = run.of_type(ToolApprovalEndEvent)[0]
    assert (end.outcome, end.note) == ("deny", "don't touch prod")
    # The model read the denial in its next request.
    sent = run.provider.contexts[-1].messages
    assert any(isinstance(m, ToolResultMessage) and "don't touch prod" in joined_text(m.content) for m in sent)


async def test_a_denial_only_covers_its_own_reply(tmp_path: Path) -> None:
    run = Run(tmp_path, [tool_reply(call("risky", "a")), *reply_with(call("risky", "b"))])
    task = asyncio.create_task(run.go())
    await run.answer_next(Answer(decision="deny"))
    await run.answer_next(Answer(decision="once"))
    await task
    assert run.ran == ["risky"]


async def test_no_answer_in_time_denies_the_call_and_the_run_goes_on(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("risky", "a")), timeout=0.05)
    await run.go()
    assert run.ran == []
    assert run.of_type(ToolApprovalEndEvent)[0].outcome == "timeout"
    assert "didn't answer" in joined_text(run.results()["a"].content)
    assert run.gate.waiting is None


async def test_an_answer_for_a_call_that_isnt_waiting_is_refused(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("risky", "a")))
    assert not run.gate.answer("a", Answer(decision="once"))  # nothing asked yet
    task = asyncio.create_task(run.go())
    await run.asked.wait()
    assert not run.gate.answer("other", Answer(decision="once"))
    assert run.gate.answer("a", Answer(decision="deny"))
    # The first answer wins: a second one (another tab) changes nothing.
    assert not run.gate.answer("a", Answer(decision="once"))
    await task
    assert run.ran == []


async def test_stopping_the_run_while_it_waits_closes_the_question(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("risky", "a")))
    task = asyncio.create_task(run.go())
    await run.asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert run.gate.waiting is None
    assert run.ran == []


async def test_saving_always_can_fail_without_stopping_the_call(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("risky", "a"), call("risky", "b")))

    async def broken(name: str) -> None:
        raise RuntimeError("database down")

    run.gate.allow_tool = broken
    task = asyncio.create_task(run.go())
    await run.answer_next(Answer(decision="always"))
    await task
    assert run.ran == ["risky", "risky"]


def test_bash_and_mcp_tools_ask_and_file_tools_dont() -> None:
    asking = {tool.name for tool in build_tools(["read", "write", "edit", "ls", "grep", "find", "bash"], bash=True)}
    asking = {t.name for t in build_tools(sorted(asking), bash=True) if t.needs_approval}
    assert asking == {"bash"}
    assert McpTool.needs_approval


# Across servers (ADR-029, ADR-037): the question survives a reload, and any server can answer it.


def bash_then_done(*ids: str) -> FakeProvider:
    """A model that calls `bash` once per id, one reply each, then answers "done"."""
    calls = [tool_reply(ToolCall(id=id, name="bash", arguments={"command": f"echo ran-{id}"})) for id in ids]
    return FakeProvider([*calls, text_reply("done")])


def server(tmp_path: Path, provider: FakeProvider, **settings: object) -> TestClient:
    """An API server with bash on, on this test's database and Redis."""
    return make_client(tmp_path, provider, enable_bash=True, **settings)  # ty: ignore[invalid-argument-type]


def waiting_call(client: TestClient, session_id: str) -> str:
    """Wait until the session's run asks, then return the waiting call's id from a fresh snapshot."""
    wait_for(lambda: client.get(f"/sessions/{session_id}").json()["awaiting_approval"])
    # Not through `GET .../events`: on a running session that stream stays open until the run ends.
    approval = snapshot(client, session_id).approval
    assert approval is not None
    return approval.tool_call_id


def results(events: list[dict]) -> dict[str, dict]:
    """Each tool call's result in a run's events, by call id."""
    return {e["result"]["tool_call_id"]: e["result"] for e in events if e["type"] == "tool_execution_end"}


def test_another_server_answers_and_a_reload_shows_the_open_question(tmp_path: Path) -> None:
    provider = bash_then_done("a")
    # A drives the run; B has no worker, as an API task behind the load balancer.
    with server(tmp_path, provider) as a, server(tmp_path, provider, embedded_worker=False) as b:
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "go"}))

        # B's sidebar and B's snapshot (a reload) both know a call waits, and which one.
        assert waiting_call(b, session_id) == "a"
        assert b.get("/sessions/status").json()["awaiting_approval"] == [session_id]

        assert b.post(f"/sessions/{session_id}/approvals/other", json={"decision": "once"}).status_code == 409
        assert b.post(f"/sessions/{session_id}/approvals/a", json={"decision": "once"}).status_code == 202
        post["thread"].join(10)

        events = sse_events(post["result"].text)
        assert "ran-a" in results(events)["a"]["content"][0]["text"]
        end = next(e for e in events if e["type"] == "tool_approval_end")
        assert (end["tool_call_id"], end["outcome"]) == ("a", "once")
        assert events[-1]["reason"] == "done"
        assert b.get(f"/sessions/{session_id}").json()["awaiting_approval"] is False
        # Answered: a late answer from another tab gets a 409.
        assert b.post(f"/sessions/{session_id}/approvals/a", json={"decision": "deny"}).status_code == 409


def test_always_is_saved_on_the_session_and_the_next_run_does_not_ask(tmp_path: Path) -> None:
    provider = bash_then_done("a")
    with server(tmp_path, provider) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "go"}))
        call_id = waiting_call(client, session_id)
        client.post(f"/sessions/{session_id}/approvals/{call_id}", json={"decision": "always"})
        post["thread"].join(10)
        assert client.get(f"/sessions/{session_id}").json()["allowed_tools"] == ["bash"]

        # The next run's bash call runs without a question.
        provider.replies = bash_then_done("b").replies
        events = sse_events(client.post(f"/sessions/{session_id}/messages", json={"content": "again"}).text)
        assert not any(e["type"] == "tool_approval_request" for e in events)
        assert "ran-b" in results(events)["b"]["content"][0]["text"]

        # Taken back in the session's settings: it asks again.
        assert client.patch(f"/sessions/{session_id}", json={"allowed_tools": []}).json()["allowed_tools"] == []


def test_a_denial_with_a_note_reaches_the_model(tmp_path: Path) -> None:
    provider = bash_then_done("a")
    with server(tmp_path, provider) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "go"}))
        call_id = waiting_call(client, session_id)
        body = {"decision": "deny", "note": "not on prod"}
        assert client.post(f"/sessions/{session_id}/approvals/{call_id}", json=body).status_code == 202
        post["thread"].join(10)
        result = results(sse_events(post["result"].text))["a"]
        assert result["is_error"] and "not on prod" in result["content"][0]["text"]
        assert "not on prod" in str(provider.contexts[-1].messages[-1])


def test_a_question_nobody_answers_times_out_and_the_run_finishes(tmp_path: Path) -> None:
    with server(tmp_path, bash_then_done("a"), approval_timeout_seconds=0.2) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        events = sse_events(client.post(f"/sessions/{session_id}/messages", json={"content": "go"}).text)
        assert next(e for e in events if e["type"] == "tool_approval_end")["outcome"] == "timeout"
        assert events[-1]["reason"] == "done"


def test_stop_while_waiting_ends_the_run_and_clears_the_question(tmp_path: Path) -> None:
    with server(tmp_path, bash_then_done("a")) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "go"}))
        waiting_call(client, session_id)
        assert client.post(f"/sessions/{session_id}/abort").status_code == 204
        post["thread"].join(10)
        assert sse_events(post["result"].text)[-1]["reason"] == "aborted"
        detail = client.get(f"/sessions/{session_id}").json()
        assert (detail["running"], detail["awaiting_approval"]) == (False, False)
        assert client.post(f"/sessions/{session_id}/approvals/a", json={"decision": "once"}).status_code == 409


def test_a_note_too_long_is_refused(tmp_path: Path) -> None:
    with server(tmp_path, bash_then_done()) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        body = {"decision": "deny", "note": "x" * 2001}
        assert client.post(f"/sessions/{session_id}/approvals/a", json=body).status_code == 422


async def test_a_skipped_call_says_why_in_its_saved_result_for_the_ui(tmp_path: Path) -> None:
    run = Run(tmp_path, reply_with(call("risky", "a"), call("other_risky", "b")))
    task = asyncio.create_task(run.go())
    await run.answer_next(Answer(decision="deny", note="no"))
    await task
    results = run.results()
    for id in ("a", "b"):
        assert results[id].details == {"approval": {"outcome": "deny", "note": "no"}}


# Full access (ADR-063): the chat's setting, saved, shown in the transcript, and read by the next run.


def test_full_access_is_saved_and_the_next_run_does_not_ask_until_it_is_turned_back(tmp_path: Path) -> None:
    provider = bash_then_done("a")
    with server(tmp_path, provider) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        assert client.get(f"/sessions/{session_id}").json()["approval_mode"] == "ask"

        assert client.patch(f"/sessions/{session_id}", json={"approval_mode": "full"}).json()["approval_mode"] == "full"
        events = sse_events(client.post(f"/sessions/{session_id}/messages", json={"content": "go"}).text)
        assert not any(e["type"] == "tool_approval_request" for e in events)
        assert "ran-a" in results(events)["a"]["content"][0]["text"]
        # The switch is in the transcript, so a later reader sees when the agent stopped asking.
        notices = [m["text"] for m in transcript(client, session_id) if m["role"] == "notice"]
        assert notices == ["Switched approvals from Ask first to Full access"]

        # Back to asking: the next bash call waits for the user again.
        client.patch(f"/sessions/{session_id}", json={"approval_mode": "ask"})
        provider.replies = bash_then_done("b").replies
        post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "again"}))
        assert waiting_call(client, session_id) == "b"
        # Mid-run the mode can't change: the run already read it.
        assert client.patch(f"/sessions/{session_id}", json={"approval_mode": "full"}).status_code == 409
        client.post(f"/sessions/{session_id}/approvals/b", json={"decision": "once"})
        post["thread"].join(10)


def test_a_chat_made_with_full_access_runs_its_first_message_without_asking_or_a_notice(tmp_path: Path) -> None:
    provider = bash_then_done("a")
    with server(tmp_path, provider) as client:
        # A chat made on its first message (ADR-097) takes the mode the user picked before sending.
        session = client.post("/sessions", json={"approval_mode": "full"}).json()
        assert session["approval_mode"] == "full"
        events = sse_events(client.post(f"/sessions/{session['id']}/messages", json={"content": "go"}).text)
        assert not any(e["type"] == "tool_approval_request" for e in events)
        # Nothing was switched, so the transcript holds no notice ahead of the first message.
        assert [m["role"] for m in transcript(client, session["id"])][0] == "user"
        assert client.post("/sessions", json={"approval_mode": "yolo"}).status_code == 422


def test_an_unknown_approval_mode_is_refused(tmp_path: Path) -> None:
    with server(tmp_path, bash_then_done()) as client:
        session_id = client.post("/sessions", json={}).json()["id"]
        assert client.patch(f"/sessions/{session_id}", json={"approval_mode": "yolo"}).status_code == 422
        # Sending the mode it already has changes nothing and leaves no notice.
        client.patch(f"/sessions/{session_id}", json={"approval_mode": "ask"})
        assert transcript(client, session_id) == []
