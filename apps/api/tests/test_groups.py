"""Group chats (ADR-110): several agents in one chat, each answering in its own hidden chat, one at a time.

Each agent here uses a model of its own name, and `Cast` scripts what each says: whoever has no line left passes.
"""

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pg
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from sqlmodel.ext.asyncio.session import AsyncSession
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_runs import in_background, make_client, portal, run_statuses, runs_of, silence, sse_events, wait_for
from transcript import transcript

from agentspace.agent.messages import MemberTurnMessage
from agentspace.ai.messages import AssistantMessage, Cost, ToolCall, Usage, UserMessage
from agentspace.ai.provider import AssistantEvent, Context
from agentspace.ai.providers import MissingApiKeyError
from agentspace.ai.providers.fake import FakeProvider, Reply, failed_reply, text_reply, tool_reply
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.groups import discussion
from agentspace.groups.discussion import Discussions
from agentspace.main import create_app
from agentspace.services import ProviderLookup
from agentspace.subagents import Subagents


class Cast(FakeProvider):
    """Plays every agent: each has its own script, by its model's name, and passes once that has run out."""

    def __init__(self, hold: tuple[str, ...] = (), **scripts: list[Reply]) -> None:
        super().__init__([])
        self.scripts = scripts
        self.hold = set(hold)
        """The agents whose calls park until `gate` is set."""
        self.gate = asyncio.Event()
        self.waiting = threading.Event()
        """Set (for the test thread) once a held call is parked."""
        self.heard: list[tuple[str, Context]] = []
        """Who was asked to speak and what it was sent, in order."""

    async def stream(self, model: str, context: Context) -> AsyncIterator[AssistantEvent]:
        """The next line of the agent whose model this is."""
        self.heard.append((model, context.model_copy(deep=True)))
        if model in self.hold:
            self.waiting.set()
            await self.gate.wait()
        script = self.scripts.get(model)
        line = script.pop(0) if script else text_reply("(pass)")
        async for event in FakeProvider([line]).stream(model, context):
            yield event

    def called(self) -> list[str]:
        """Who was asked to speak, in order."""
        return [name for name, _ in self.heard]

    def prompts(self, name: str) -> list[str]:
        """The last thing the agent was sent, for each of its calls."""
        return [str(getattr(context.messages[-1], "content", "")) for who, context in self.heard if who == name]


def says(*lines: str) -> list[Reply]:
    """A script of plain replies."""
    return [text_reply(line) for line in lines]


def server(tmp_path: Path, cast_: Cast, **settings: object) -> TestClient:
    """An API server with a worker inside and group chats on; no rate limits, as `wait_for` asks often."""
    options = {"enable_rate_limits": False, **settings}
    return make_client(tmp_path, cast_, **options)  # ty: ignore[invalid-argument-type]


def make_agent(client: TestClient, name: str, **changes: object) -> str:
    """A new agent whose model is its own name in lower case; its id."""
    body = {"name": name, "description": f"{name}'s job", "instructions": f"You are {name}.", "model": name.lower()}
    response = client.post("/agents", json=body | changes)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def make_group(client: TestClient, *names: str, **changes: object) -> dict[str, Any]:
    """A new group of new agents with these names."""
    body = {"agent_ids": [make_agent(client, name) for name in names], **changes}
    response = client.post("/groups", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def send(client: TestClient, group: dict[str, Any], text: str) -> list[dict]:
    """Write to the group and wait for the discussion to end; its events."""
    response = client.post(f"/sessions/{group['id']}/messages", json={"content": text})
    assert response.status_code == 200, response.text
    return sse_events(response.text)


def send_soon(client: TestClient, group: dict[str, Any], text: str) -> dict:
    """Write to the group without waiting; join `["thread"]` for the end."""
    return in_background(lambda: send(client, group, text))


def go_on(client: TestClient, group: dict[str, Any]) -> list[dict]:
    """Press Continue and wait for the discussion to end."""
    response = client.post(f"/sessions/{group['id']}/continue")
    assert response.status_code == 200, response.text
    return sse_events(response.text)


def talk(client: TestClient, group: dict[str, Any]) -> list[str]:
    """The group's transcript in short: `you: …`, `ada: …`, `ada passed`, `paused`."""
    lines = []
    for message in transcript(client, group["id"]):
        match message["role"]:
            case "user":
                lines.append(f"you: {message['content']}")
            case "member_turn" if message["outcome"] == "said":
                lines.append(f"{message['handle']}: {message['text']}")
            case "member_turn":
                lines.append(f"{message['handle']} {message['outcome']}")
            case "group_event":
                lines.append(f"{message['handle'] or ''} {message['event']}".strip())
            case other:
                lines.append(other)
    return lines


def detail(client: TestClient, group: dict[str, Any]) -> dict[str, Any]:
    """The group's page."""
    return client.get(f"/sessions/{group['id']}").json()


def chat_of(group: dict[str, Any], handle: str) -> str:
    """The member's own chat."""
    return next(m["session_id"] for m in group["members"] if m["handle"] == handle)


# --- Talking ------------------------------------------------------------------------------------------------------


def test_everyone_answers_in_turn_and_each_reads_what_was_said_before_it(tmp_path: Path) -> None:
    actors = Cast(ada=says("Draft is in plan.md."), linus=says("Two fixes."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus", "Grace")
        events = send(client, group, "Plan the launch.")

        assert talk(client, group) == [
            "you: Plan the launch.",
            "ada: Draft is in plan.md.",
            "linus: Two fixes.",
            "grace passed",
        ]
        assert actors.called() == ["ada", "linus", "grace"]
        assert "Draft is in plan.md." not in actors.prompts("ada")[0]
        assert "Draft is in plan.md." in actors.prompts("linus")[0]
        assert "Two fixes." in actors.prompts("grace")[0]
        # Each runs as its own agent, told who else is there.
        systems = {name: context.system_prompt for name, context in actors.heard}
        assert "You are Ada." in systems["ada"] and "You are Linus." in systems["linus"]
        assert "@linus" in actors.prompts("ada")[0] and "Linus's job" in actors.prompts("ada")[0]

        # What the page follows live: who speaks, who is next, and the end.
        starts = [e["turn"] for e in events if e["type"] == "member_turn_start"]
        assert [(t["handle"], t["next"]) for t in starts] == [
            ("ada", ["Linus", "Grace"]),
            ("linus", ["Grace"]),
            ("grace", []),
        ]
        assert [e["outcome"] for e in events if e["type"] == "member_turn_end"] == ["said", "said", "passed"]
        assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "done"

        page = detail(client, group)
        assert (page["kind"], page["can_continue"], page["running"]) == ("group", False, False)
        assert page["title"] == "Plan the launch."  # no name given: like a chat, named by its first message
        # Only the group is listed, marked as one; the members' chats open from it and hold their own work.
        assert [(c["id"], c["kind"]) for c in client.get("/sessions").json()] == [(group["id"], "group")]
        own = client.get(f"/sessions/{chat_of(group, 'ada')}").json()
        assert (own["kind"], own["parent_session_id"]) == ("member", group["id"])
        assert [m["role"] for m in transcript(client, own["id"])] == ["user", "assistant"]
        assert run_statuses(group["id"]) == run_statuses(own["id"]) == ["done"]


def test_only_the_agent_you_name_answers_and_a_later_turn_brings_it_only_the_news(tmp_path: Path) -> None:
    actors = Cast(ada=says("One."), linus=says("Two.", "Four."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        send(client, group, "@linus first question")
        assert talk(client, group) == ["you: @linus first question", "linus: Two."]
        send(client, group, "second question")
        assert actors.called() == ["linus", "ada", "linus"]
        # Ada missed the first exchange, so she reads all of it; Linus only what is new to him.
        assert "first question" in actors.prompts("ada")[0] and "Two." in actors.prompts("ada")[0]
        news = actors.prompts("linus")[1]
        assert "second question" in news and "One." in news
        assert "first question" not in news and "Two." not in news


def test_an_agent_hands_over_to_a_teammate_by_its_handle(tmp_path: Path) -> None:
    actors = Cast(ada=says("Draft done, @linus please check."), linus=says("Checked."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus", "Grace")
        send(client, group, "@ada write it")
        assert talk(client, group)[1:] == ["ada: Draft done, @linus please check.", "linus: Checked."]


def test_two_agents_calling_each_other_for_ever_are_paused_and_continue_goes_on(tmp_path: Path) -> None:
    actors = Cast(ada=says(*["@linus you?"] * 20), linus=says(*["@ada you?"] * 20))
    with server(tmp_path, actors, group_max_rounds=3, group_max_replies=10) as client:
        group = make_group(client, "Ada", "Linus")
        events = send(client, group, "@ada start")
        assert talk(client, group)[1:] == ["ada: @linus you?", "linus: @ada you?", "ada: @linus you?", "paused"]
        paused = transcript(client, group["id"])[-1]
        assert (paused["reason"], paused["waiting"]) == ("rounds", ["Linus"])
        assert events[-1]["reason"] == "done" and detail(client, group)["can_continue"]

        # Someone joining meanwhile doesn't use the Continue up.
        assert client.post(f"/groups/{group['id']}/members", json={"agent_id": make_agent(client, "Grace")}).is_success
        go_on(client, group)
        added = talk(client, group)[5:]
        assert added == [
            "grace joined",
            "continued",
            "linus: @ada you?",
            "ada: @linus you?",
            "linus: @ada you?",
            "paused",
        ]


def test_a_member_that_always_fails_blocks_nobody_and_says_why(tmp_path: Path) -> None:
    broken: list[Reply] = [failed_reply("The model is gone.", retryable=False) for _ in range(5)]
    actors = Cast(ada=broken, linus=says("I'm here."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        events = send(client, group, "hi")
        assert talk(client, group)[1:] == ["ada failed", "linus: I'm here."]
        assert "The model is gone." in transcript(client, group["id"])[1]["reason"]
        assert events[-1]["reason"] == "done"


def test_a_member_past_its_time_is_stopped_and_the_next_one_speaks(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",), linus=says("I'm here."))
    with server(tmp_path, actors, group_turn_timeout_seconds=0.3) as client:
        group = make_group(client, "Ada", "Linus")
        send(client, group, "hi")
        assert talk(client, group)[1:] == ["ada failed", "linus: I'm here."]
        assert "time" in transcript(client, group["id"])[1]["reason"]
        assert run_statuses(chat_of(group, "ada")) == ["aborted"]


# --- The user steps in --------------------------------------------------------------------------------------------


def test_a_message_sent_while_they_talk_starts_a_fresh_round_after_the_speaker(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",), ada=says("Old answer."), grace=says("New answer."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus", "Grace")
        post = send_soon(client, group, "first")
        assert actors.waiting.wait(5)
        assert client.post(f"/sessions/{group['id']}/follow-up", json={"content": "@grace instead"}).status_code == 202
        portal(client).call(actors.gate.set)
        post["thread"].join(10)
        # Linus never got to the first question: the second replaced it.
        assert talk(client, group) == ["you: first", "ada: Old answer.", "you: @grace instead", "grace: New answer."]
        assert actors.called() == ["ada", "grace"]


def test_stop_ends_the_speaker_and_the_discussion_and_continue_picks_it_up(tmp_path: Path) -> None:
    actors = Cast(hold=("linus",), ada=says("One."), linus=says("Two."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        assert client.post(f"/sessions/{group['id']}/abort").status_code == 204
        post["thread"].join(10)
        assert post["result"][-1]["reason"] == "aborted"
        assert talk(client, group)[1:] == ["ada: One.", "linus stopped"]
        assert run_statuses(group["id"]) == run_statuses(chat_of(group, "linus")) == ["aborted"]
        assert not runs_of(client).runs
        assert detail(client, group)["can_continue"]

        portal(client).call(actors.gate.set)
        go_on(client, group)
        assert talk(client, group)[-1] == "linus: Two."
        assert "cut off" in actors.prompts("linus")[-1]
        assert actors.called() == ["ada", "linus", "linus"]  # Ada had answered already


def test_a_message_sent_as_the_discussion_ends_is_still_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actors = Cast(ada=says("One.", "Three."), linus=says("Two.", "(pass)"))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        look = discussion.talk_of

        async def late(db: Any, group_id: str) -> Any:
            """Enter pressed (a steer) after the queue was emptied, once nobody is left to speak."""
            talk = await look(db, group_id)
            if len([e for e in talk if isinstance(e.message, MemberTurnMessage)]) == 2:
                assert runs_of(client).runs[group_id].queue("steer", UserMessage(content="@ada and now?"))
            return talk

        monkeypatch.setattr(discussion, "talk_of", late)
        send(client, group, "hi")
        assert talk(client, group) == ["you: hi", "ada: One.", "linus: Two.", "you: @ada and now?", "ada: Three."]


def test_pressing_stop_twice_still_says_the_speaker_was_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actors = Cast(hold=("ada",), ada=says("One."))
    stopping, go, stop = threading.Event(), asyncio.Event(), Subagents.stop

    async def slow(run: Any, reason: Any) -> None:
        """A speaker that takes a while to end, so the second Stop lands meanwhile."""
        stopping.set()
        await go.wait()
        await stop(run, reason)

    monkeypatch.setattr(Subagents, "stop", staticmethod(slow))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        first = in_background(lambda: client.post(f"/sessions/{group['id']}/abort"))
        assert stopping.wait(5)
        second = in_background(lambda: client.post(f"/sessions/{group['id']}/abort"))
        task = runs_of(client).runs[group["id"]].task
        assert task is not None
        wait_for(lambda: task.cancelling() == 2)
        portal(client).call(go.set)
        for thread in (post, first, second):
            thread["thread"].join(10)
        assert talk(client, group) == ["you: hi", "ada stopped"]


def test_two_continue_clicks_at_once_answer_once(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",), ada=says("One."), linus=says("Two."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        client.post(f"/sessions/{group['id']}/abort")
        post["thread"].join(10)
        portal(client).call(actors.gate.set)
        clicks = [in_background(lambda: client.post(f"/sessions/{group['id']}/continue").status_code) for _ in range(2)]
        for click in clicks:
            click["thread"].join(10)
        # The second finds a run going (409), or nothing left to say when the first has ended already (422).
        assert sorted(click["result"] for click in clicks) in ([200, 409], [200, 422])
        assert talk(client, group) == ["you: hi", "ada stopped", "ada: One.", "linus: Two."]


def test_a_member_change_and_a_message_at_once_never_mix(tmp_path: Path) -> None:
    with server(tmp_path, Cast()) as client:
        grace = make_agent(client, "Grace")
        group = make_group(client, "Ada", "Linus")
        for _ in range(5):
            adding = in_background(lambda: client.post(f"/groups/{group['id']}/members", json={"agent_id": grace}))
            sending = send_soon(client, group, "hi")
            for thread in (adding, sending):
                thread["thread"].join(10)
            asked = [e["turn"]["handle"] for e in sending["result"] if e["type"] == "member_turn_start"]
            added = adding["result"]
            # Either she was in before the message and answers it, or she was turned away or came after it.
            events = [m.get("event") or m["role"] for m in transcript(client, group["id"])]
            last_user = len(events) - 1 - events[::-1].index("user")
            before = added.status_code == 201 and "joined" not in events[last_user:]
            assert added.status_code in (201, 409)
            assert asked == (["ada", "linus", "grace"] if before else ["ada", "linus"])
            if added.status_code == 201:
                assert client.delete(f"/groups/{group['id']}/members/{added.json()['id']}").status_code == 204


def test_two_groups_at_once_fit_a_cap_of_two_runs(tmp_path: Path) -> None:
    actors = Cast(hold=("ada", "grace"), ada=says("A."), linus=says("L."), grace=says("G."), bob=says("B."))
    with server(tmp_path, actors, max_runs_per_user=2) as client:
        one, two = make_group(client, "Ada", "Linus"), make_group(client, "Grace", "Bob")
        posts = [send_soon(client, one, "hi")]
        assert actors.waiting.wait(5)  # the first is well under way when the second is sent
        posts.append(send_soon(client, two, "hi"))
        # Both speakers work at once: neither group's own run took the place its member needed.
        wait_for(lambda: sorted(actors.called()) == ["ada", "grace"])
        other = client.post("/sessions", json={}).json()["id"]
        assert client.post(f"/sessions/{other}/messages", json={"content": "hi"}).status_code == 429
        portal(client).call(actors.gate.set)
        for post in posts:
            post["thread"].join(10)
        assert talk(client, one)[1:] == ["ada: A.", "linus: L."]
        assert talk(client, two)[1:] == ["grace: G.", "bob: B."]


def test_a_worker_of_one_slot_can_run_a_group_and_a_group_takes_one_slot(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",), ada=says("A."), solo=says("Me too."))
    with server(tmp_path, actors, worker_concurrency=1) as client:
        assert send(client, make_group(client, "Linus", "Grace"), "hi")[-1]["reason"] == "done"
    with server(tmp_path, actors, worker_concurrency=2) as client:
        post = send_soon(client, make_group(client, "Ada", "Bob"), "hi")
        assert actors.waiting.wait(5)
        # The group and its speaker are two runs, but one slot: the other is free for a chat.
        chat = client.post("/sessions", json={"model": "solo"}).json()["id"]
        reply = sse_events(client.post(f"/sessions/{chat}/messages", json={"content": "hi"}).text)
        assert reply[-1]["reason"] == "done"
        portal(client).call(actors.gate.set)
        post["thread"].join(10)


def test_a_members_risky_call_is_asked_and_answered_in_the_group(tmp_path: Path) -> None:
    bash = tool_reply(ToolCall(id="b1", name="bash", arguments={"command": "echo hi"}))
    actors = Cast(ada=[bash, text_reply("Ran it.")])
    with server(tmp_path, actors, enable_bash=True) as client:
        ids = [make_agent(client, "Ada", tools=["bash"]), make_agent(client, "Linus")]
        group = client.post("/groups", json={"agent_ids": ids}).json()
        post = send_soon(client, group, "@ada run it")
        wait_for(lambda: client.get("/sessions/status").json()["awaiting_approval"] == [group["id"]])
        assert client.post(f"/sessions/{group['id']}/approvals/b1", json={"decision": "once"}).status_code == 202
        post["thread"].join(10)
        assert talk(client, group)[1:] == ["ada: Ran it."]
        turn = transcript(client, group["id"])[-1]
        assert turn["tools"] == ["bash"]
        updates = [e["turn"] for e in post["result"] if e["type"] == "member_turn_update"]
        assert "awaiting_approval" in {u["status"] for u in updates} and "bash" in {u["tool"] for u in updates}
        assert detail(client, group)["awaiting_approval"] is False


def test_what_a_member_may_always_do_is_listed_in_the_group_and_can_be_taken_back(tmp_path: Path) -> None:
    runs_echo = [tool_reply(ToolCall(id=f"b{n}", name="bash", arguments={"command": "echo hi"})) for n in (1, 2)]
    actors = Cast(ada=[runs_echo[0], text_reply("Ran it."), runs_echo[1], text_reply("Again.")])
    with server(tmp_path, actors, enable_bash=True) as client:
        ids = [make_agent(client, "Ada", tools=["bash"]), make_agent(client, "Linus")]
        group = client.post("/groups", json={"agent_ids": ids}).json()

        def asked_then(decision: str) -> None:
            """Have Ada run her command, which asks, and answer it."""
            before = len(transcript(client, group["id"]))
            post = send_soon(client, group, "@ada run it")
            wait_for(lambda: client.get("/sessions/status").json()["awaiting_approval"] == [group["id"]])
            call = f"b{1 if before == 0 else 2}"
            answer = client.post(f"/sessions/{group['id']}/approvals/{call}", json={"decision": decision})
            assert answer.status_code == 202
            post["thread"].join(10)

        def allowed() -> dict[str, list[str]]:
            """What each member may do without asking, as the group's page says it."""
            return {m["handle"]: m["allowed_tools"] for m in detail(client, group)["members"]}

        assert allowed() == {"ada": [], "linus": []}
        asked_then("always")
        assert allowed() == {"ada": ["bash"], "linus": []}
        taken_back = client.patch(f"/sessions/{chat_of(group, 'ada')}", json={"allowed_tools": []})
        assert taken_back.status_code == 200
        assert allowed() == {"ada": [], "linus": []}
        asked_then("once")  # she asks again, else this waits for a question in vain
        assert talk(client, group)[-1] == "ada: Again."


def test_full_access_for_the_group_reaches_its_members(tmp_path: Path) -> None:
    bash = tool_reply(ToolCall(id="b1", name="bash", arguments={"command": "echo hi"}))
    with server(tmp_path, Cast(ada=[bash, text_reply("Ran it.")]), enable_bash=True) as client:
        ids = [make_agent(client, "Ada", tools=["bash"]), make_agent(client, "Linus")]
        group = client.post("/groups", json={"agent_ids": ids}).json()
        assert client.patch(f"/sessions/{group['id']}", json={"approval_mode": "full"}).status_code == 200
        send(client, group, "@ada run it")  # would wait for an answer that never comes
        assert talk(client, group)[-1] == "ada: Ran it."


def test_members_share_one_folder_and_keep_their_own_tools(tmp_path: Path) -> None:
    write = tool_reply(ToolCall(id="w1", name="write", arguments={"path": "plan.md", "content": "the plan"}))
    read = tool_reply(ToolCall(id="r1", name="read", arguments={"path": "plan.md"}))
    actors = Cast(ada=[write, text_reply("Written, @linus.")], linus=[read, text_reply("Read it.")])
    with server(tmp_path, actors) as client:
        ids = [make_agent(client, "Ada", tools=["write"]), make_agent(client, "Linus", tools=["read"])]
        group = client.post("/groups", json={"agent_ids": ids}).json()
        send(client, group, "@ada write the plan")
        assert talk(client, group)[-1] == "linus: Read it."
        result = transcript(client, chat_of(group, "linus"))[2]
        assert result["role"] == "tool_result" and "the plan" in str(result["content"])
        offered = {name: {tool.name for tool in context.tools} for name, context in actors.heard}
        assert "write" in offered["ada"] and "write" not in offered["linus"]


# --- Crashes ------------------------------------------------------------------------------------------------------


@pytest.fixture
def two_workers(tmp_path: Path) -> Iterator[Callable[..., tuple[TestClient, TestClient]]]:
    """An API-only server, and a function that starts worker A for it; B is started by the test once A is silent."""
    with_exit: list[TestClient] = []

    def start(actors: Cast, **settings: object) -> tuple[TestClient, TestClient]:
        """The API without a worker, and worker A."""
        api = server(tmp_path, actors, embedded_worker=False, **settings).__enter__()
        with_exit.append(api)
        a = server(tmp_path, actors, **settings).__enter__()
        with_exit.append(a)
        return api, a

    yield start
    for client in reversed(with_exit):
        client.__exit__(None, None, None)


QUICK = {"run_heartbeat_seconds": 0.05, "run_stale_seconds": 2.0}
"""A worker that notices a silent one within seconds, but doesn't take its own pause on a busy machine for silence."""


def test_a_worker_that_dies_mid_turn_leaves_the_turn_owed(tmp_path: Path, two_workers: Callable) -> None:
    actors = Cast(hold=("ada",), ada=says("Lost.", "Answer."), linus=says("Seen."))
    api, a = two_workers(actors)
    group = make_group(api, "Ada", "Linus")
    post = send_soon(api, group, "hi")
    assert actors.waiting.wait(5)
    silence(a)
    with server(tmp_path, actors, **QUICK) as b:
        post["thread"].join(10)
        assert post["result"][-1]["reason"] == "interrupted"
        wait_for(lambda: run_statuses(chat_of(group, "ada")) == ["interrupted"])
        assert detail(b, group)["can_continue"]
        actors.hold.clear()
        actors.scripts["ada"].pop(0)
        go_on(b, group)
        said = ["you: hi", "ada interrupted", "ada: Answer.", "linus: Seen."]
        assert talk(b, group) == said
        # A wakes up and finishes the turn it lost: nothing of it may reach the group.
        portal(a).call(actors.gate.set)
        wait_for(lambda: not runs_of(a).runs)
        assert talk(b, group) == said


def test_a_question_is_answered_from_a_server_that_does_not_run_the_group(
    tmp_path: Path, two_workers: Callable
) -> None:
    bash = tool_reply(ToolCall(id="b1", name="bash", arguments={"command": "echo hi"}))
    api, _ = two_workers(Cast(ada=[bash, text_reply("I didn't.")]), enable_bash=True)
    ids = [make_agent(api, "Ada", tools=["bash"]), make_agent(api, "Linus")]
    group = api.post("/groups", json={"agent_ids": ids}).json()
    post = send_soon(api, group, "@ada run it")
    wait_for(lambda: api.get("/sessions/status").json()["awaiting_approval"] == [group["id"]])
    url = f"/sessions/{group['id']}/approvals"
    assert api.post(f"{url}/other", json={"decision": "once"}).status_code == 409
    assert api.post(f"{url}/b1", json={"decision": "deny"}).status_code == 202
    post["thread"].join(10)
    assert talk(api, group) == ["you: @ada run it", "ada: I didn't."]


def test_a_reply_saved_just_before_the_worker_died_is_posted_once(
    tmp_path: Path, two_workers: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    actors = Cast(ada=says("Answer."), linus=says("Seen."))
    api, a = two_workers(actors)
    group = make_group(api, "Ada", "Linus")
    parked, wake = threading.Event(), asyncio.Event()
    save = Discussions.save

    async def stuck(emit: Any, message: Any) -> None:
        """Freeze worker A between Ada's reply in her chat and its post in the group."""
        if isinstance(message, MemberTurnMessage) and not parked.is_set():
            parked.set()
            await wake.wait()
        await save(emit, message)

    monkeypatch.setattr(Discussions, "save", staticmethod(stuck))
    post = send_soon(api, group, "hi")
    assert parked.wait(5)
    silence(a)
    with server(tmp_path, actors, **QUICK) as b:
        post["thread"].join(10)
        assert talk(b, group) == ["you: hi"]
        go_on(b, group)
        said = ["you: hi", "ada: Answer.", "linus: Seen."]
        assert talk(b, group) == said
        assert actors.called() == ["ada", "linus"]  # Ada wasn't asked again
        portal(a).call(wake.set)
        wait_for(lambda: not runs_of(a).runs)
        assert talk(b, group) == said


def test_a_new_message_after_a_crash_goes_first_and_the_lost_turn_is_marked(
    tmp_path: Path, two_workers: Callable
) -> None:
    actors = Cast(hold=("ada",), ada=says("Lost."), linus=says("Yes."))
    api, a = two_workers(actors)
    group = make_group(api, "Ada", "Linus")
    post = send_soon(api, group, "hi")
    assert actors.waiting.wait(5)
    silence(a)
    with server(tmp_path, actors, **QUICK) as b:
        post["thread"].join(10)
        send(b, group, "@linus are you there?")
        assert talk(b, group) == ["you: hi", "you: @linus are you there?", "ada interrupted", "linus: Yes."]
        portal(a).call(actors.gate.set)
        wait_for(lambda: not runs_of(a).runs)


def test_a_deploy_mid_discussion_marks_the_speaker_and_continue_starts_with_it(tmp_path: Path) -> None:
    actors = Cast(hold=("linus",), ada=says("One."), linus=says("Two."))
    with server(tmp_path, actors, embedded_worker=False) as api:
        group = make_group(api, "Ada", "Linus", "Grace")
        with server(tmp_path, actors):
            post = send_soon(api, group, "hi")
            assert actors.waiting.wait(5)
        # Leaving the block closed the worker, as a deploy's SIGTERM does.
        post["thread"].join(10)
        assert post["result"][-1]["reason"] == "interrupted"
        assert talk(api, group) == ["you: hi", "ada: One.", "linus interrupted"]
        assert run_statuses(chat_of(group, "linus")) == ["interrupted"]
        actors.hold.clear()
        with server(tmp_path, actors):
            go_on(api, group)
        assert talk(api, group)[3:] == ["linus: Two.", "grace passed"]


# --- Who is in it -------------------------------------------------------------------------------------------------


def test_agents_join_and_leave_between_discussions(tmp_path: Path) -> None:
    actors = Cast(ada=says("One."), grace=says("Hello."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        url = f"/groups/{group['id']}/members"
        grace = make_agent(client, "Grace")
        added = client.post(url, json={"agent_id": grace})
        assert added.status_code == 201 and added.json()["handle"] == "grace"
        again = client.post(url, json={"agent_id": grace})
        assert (again.status_code, again.json()["detail"]["code"]) == (409, "already_member")

        linus = next(m["id"] for m in group["members"] if m["handle"] == "linus")
        for _ in range(2):  # a double click takes it out once
            assert client.delete(f"{url}/{linus}").status_code == 204
        assert [m["handle"] for m in detail(client, group)["members"]] == ["ada", "grace"]
        send(client, group, "hi")
        assert talk(client, group) == ["grace joined", "linus left", "you: hi", "ada: One.", "grace: Hello."]
        assert "Linus (@linus) left the group" in actors.prompts("ada")[0]

        # It may come back, as a new member under the same handle.
        linus_agent = next(m["agent_id"] for m in group["members"] if m["handle"] == "linus")
        assert client.post(url, json={"agent_id": linus_agent}).json()["handle"] == "linus"


def test_a_group_holds_two_to_six_agents_each_once(tmp_path: Path) -> None:
    with server(tmp_path, Cast()) as client:
        ids = [make_agent(client, f"Agent {n}") for n in range(7)]
        for bad in ([], ids[:1], ids, [ids[0], ids[0]]):
            assert client.post("/groups", json={"agent_ids": bad}).status_code == 422
        assert client.post("/groups", json={"agent_ids": [ids[0], "nope"]}).status_code == 404
        full = client.post("/groups", json={"agent_ids": ids[:6], "name": "  All of us  "}).json()
        assert full["title"] == "All of us" and len({m["handle"] for m in full["members"]}) == 6
        over = client.post(f"/groups/{full['id']}/members", json={"agent_id": ids[6]})
        assert (over.status_code, over.json()["detail"]["code"]) == (409, "group_full")


def test_members_cannot_change_while_they_talk(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        grace = make_agent(client, "Grace")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        assert client.post(f"/groups/{group['id']}/members", json={"agent_id": grace}).status_code == 409
        assert client.delete(f"/groups/{group['id']}/members/{group['members'][0]['id']}").status_code == 409
        portal(client).call(actors.gate.set)
        post["thread"].join(10)


def test_an_agent_deleted_while_they_talk_gets_no_turn_and_one_agent_is_no_group(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",), ada=says("One."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        linus = group["members"][1]
        assert client.delete(f"/agents/{linus['agent_id']}").status_code == 204
        portal(client).call(actors.gate.set)
        post["thread"].join(10)
        assert talk(client, group) == ["you: hi", "ada: One."]

        # It stays by name, and the group can be read but not run until someone joins.
        gone = detail(client, group)["members"][1]
        assert (gone["name"], gone["agent_id"], gone["can_speak"]) == ("Linus", None, False)
        refused = client.post(f"/sessions/{group['id']}/messages", json={"content": "still there?"})
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "group_too_small")
        assert talk(client, group) == ["you: hi", "ada: One."]  # the refused message wasn't saved
        url = f"/groups/{group['id']}/members"
        assert client.post(url, json={"agent_id": make_agent(client, "Grace")}).status_code == 201
        assert client.delete(f"{url}/{gone['id']}").status_code == 204
        assert send(client, group, "hi again")[-1]["reason"] == "done"


def test_an_agent_deleted_while_it_speaks_is_no_crash(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",), ada=says("Last words."), linus=says("Bye."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        assert client.delete(f"/agents/{group['members'][0]['agent_id']}").status_code == 204
        portal(client).call(actors.gate.set)
        post["thread"].join(10)
        assert talk(client, group) == ["you: hi", "ada: Last words.", "linus: Bye."]


def test_a_renamed_agent_keeps_its_handle(tmp_path: Path) -> None:
    with server(tmp_path, Cast(ada=says("Hi."))) as client:
        group = make_group(client, "Ada", "Linus")
        ada = group["members"][0]
        assert client.patch(f"/agents/{ada['agent_id']}", json={"version": 1, "name": "Ada L."}).status_code == 200
        member = detail(client, group)["members"][0]
        assert (member["name"], member["handle"]) == ("Ada L.", "ada")
        assert client.get(f"/sessions/{ada['session_id']}").json()["title"] == "Ada L."
        send(client, group, "@ada hi")
        assert transcript(client, group["id"])[-1]["name"] == "Ada L."


# --- Refusals -----------------------------------------------------------------------------------------------------


def test_what_a_group_cannot_do_is_refused_with_a_reason(tmp_path: Path) -> None:
    with server(tmp_path, Cast(ada=says("Hi."))) as client:
        group = make_group(client, "Ada", "Linus")
        url = f"/sessions/{group['id']}"
        assert client.post(f"{url}/continue").status_code == 422  # nobody has said anything
        send(client, group, "hi")
        schedule = {
            "session_id": group["id"],
            "name": "Daily",
            "prompt": "go",
            "frequency": {"type": "cron", "expression": "0 9 * * *"},
        }
        refusals = [
            client.patch(url, json={"model": "other"}),
            client.patch(url, json={"thinking_level": "high"}),
            client.patch(url, json={"agent_id": group["members"][0]["agent_id"]}),
            client.patch(url, json={"allowed_tools": ["bash"]}),
            client.post(f"{url}/compact"),
            client.post(f"{url}/continue"),
            client.post(f"{url}/branches", json={"keep": 1}),
            client.post(f"{url}/messages", json={"content": "x", "images": [{"data": "aGk="}]}),
            client.post(f"{url}/messages", json={"content": "x", "mentions": [{"kind": "file", "path": "a.md"}]}),
            client.post(f"{url}/messages", json={"content": "  "}),
            client.post("/schedules", json=schedule),
        ]
        assert [(r.request.url.path, r.status_code) for r in refusals if r.status_code != 422] == []
        # A sentence for the person, not the validator's list of errors.
        assert all(isinstance(r.json()["detail"], str) for r in refusals), [r.json() for r in refusals]
        assert run_statuses(group["id"]) == ["done"]


def test_a_members_own_chat_only_runs_for_its_group(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",), ada=says("Hi."))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        url = f"/sessions/{chat_of(group, 'ada')}"
        refusals = [
            client.post(f"{url}/messages", json={"content": "psst"}),
            client.post(f"{url}/steer", json={"content": "psst"}),
            client.post(f"{url}/follow-up", json={"content": "psst"}),
            client.post(f"{url}/abort"),
            client.post(f"{url}/continue"),
            client.patch(url, json={"approval_mode": "full"}),
            client.patch(url, json={"model": "other"}),
        ]
        assert [r.status_code for r in refusals] == [422] * len(refusals)
        portal(client).call(actors.gate.set)
        post["thread"].join(10)
        assert talk(client, group) == ["you: hi", "ada: Hi.", "linus passed"]
        # What only this member does stays its own to change.
        assert client.patch(url, json={"thinking_level": "high"}).status_code == 200


def test_another_users_group_and_agents_are_404(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        supabase_url=SUPABASE_URL,
        enable_rate_limits=False,
    )
    app = create_app(settings)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    use_fakes(app, provider=Cast())
    with TestClient(app) as client:
        client.headers.update(auth(make_token(sub="alice")))
        group = make_group(client, "Ada", "Linus")
        client.headers.update(auth(make_token(sub="bob")))
        mine = make_agent(client, "Bob's")
        theirs = group["members"][0]
        attempts = [
            client.post("/groups", json={"agent_ids": [mine, theirs["agent_id"]]}),
            client.post(f"/groups/{group['id']}/members", json={"agent_id": mine}),
            client.delete(f"/groups/{group['id']}/members/{theirs['id']}"),
            client.get(f"/sessions/{group['id']}"),
            client.get(f"/sessions/{theirs['session_id']}"),
            client.post(f"/sessions/{group['id']}/messages", json={"content": "hi"}),
        ]
        assert [r.status_code for r in attempts] == [404] * len(attempts)
        # A member of another group of one's own is no way in either.
        other = client.post("/groups", json={"agent_ids": [mine, make_agent(client, "Eve")]}).json()
        assert client.delete(f"/groups/{other['id']}/members/{theirs['id']}").status_code == 404
        assert pg.db_rows("SELECT count(*) FROM group_members WHERE left_at IS NOT NULL") == [(0,)]


def test_a_missing_key_is_said_once_not_by_every_member(tmp_path: Path) -> None:
    with server(tmp_path, Cast(ada=says("Hi.")), embedded_worker=False) as api:
        group = make_group(api, "Ada", "Linus")
        post = send_soon(api, group, "hi")
        wait_for(lambda: run_statuses(group["id"]) == ["queued"])

        async def no_keys(db: AsyncSession, user_id: str) -> ProviderLookup:
            """As if the key was deleted between sending and the run starting."""

            def lookup(name: str) -> FakeProvider:
                raise MissingApiKeyError(name)

            return cast(ProviderLookup, lookup)

        app = create_app(Settings(_env_file=None, data_dir=tmp_path))
        use_fakes(app, providers=no_keys)
        with TestClient(app):
            post["thread"].join(5)
        assert post["result"][-1]["reason"] == "error"
        assert talk(api, group) == ["you: hi", "notice"]
        assert "API key" in transcript(api, group["id"])[-1]["text"]
        assert detail(api, group)["can_continue"]


# --- Reading it ---------------------------------------------------------------------------------------------------


def priced(text: str, dollars: float) -> AssistantMessage:
    """A reply that cost this much, as the provider reported it."""
    reply = text_reply(text)
    reply.usage = Usage(input=10, output=10, cost=Cost(total=dollars, from_provider=True))
    return reply


def test_the_group_shows_what_all_its_members_cost(tmp_path: Path) -> None:
    actors = Cast(ada=[priced("One.", 0.25)], linus=[priced("(pass)", 0.5)])
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        send(client, group, "hi")
        usage = detail(client, group)["usage"]
        # A pass costs money too, but it is no reply.
        assert (usage["total"], usage["replies"], usage["estimated"]) == (0.75, 1, False)


@pytest.mark.parametrize("format", ["markdown", "html"])
def test_an_export_holds_the_conversation(tmp_path: Path, format: str) -> None:
    actors = Cast(ada=says("Draft <b>done</b>."), linus=[failed_reply("Gone.", retryable=False)])
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus", "Grace", name="Launch")
        send(client, group, "hi")
        text = client.get(f"/sessions/{group['id']}/export", params={"format": format}).text
        assert "Launch" in text and "Ada (@ada)" in text and "Linus" in text and "Gone." in text and "Grace" in text
        assert ("Draft <b>done</b>." in text) == (format == "markdown")
        # A group has neither, so it doesn't show empty ones.
        assert "System prompt" not in text and "Model" not in text


def test_a_reload_mid_turn_shows_who_is_speaking(tmp_path: Path) -> None:
    actors = Cast(hold=("ada",))
    with server(tmp_path, actors) as client:
        group = make_group(client, "Ada", "Linus")
        post = send_soon(client, group, "hi")
        assert actors.waiting.wait(5)
        watch = in_background(lambda: client.get(f"/sessions/{group['id']}/events").text)
        wait_for(lambda: client.get(f"/sessions/{group['id']}").json()["running"])
        # The stream ends with the run, so let it, once the watcher had time to attach.
        portal(client).call(asyncio.sleep, 0.3)
        portal(client).call(actors.gate.set)
        post["thread"].join(10)
        watch["thread"].join(10)
        first = sse_events(watch["result"])[0]
        assert first["type"] == "run_snapshot" and first["running"]
        assert (first["speaking"]["name"], first["speaking"]["next"]) == ("Ada", ["Linus"])
