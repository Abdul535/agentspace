"""Long chats (ADR-077, scaling to-do #5): the transcript a page at a time, runs that read only what they need, image
bytes stored apart from messages, and stored JSON sent as it is."""

import base64
import json
import random
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from alembic import command
from alembic.config import Config
from fakes import use_fakes
from fastapi.testclient import TestClient
from pg import db_rows
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_images import png
from test_runs import portal, runs_of, sse_events
from transcript import transcript

import agentspace.session.store as store_module
from agentspace.agent.compaction import build_context
from agentspace.agent.loop import can_continue
from agentspace.agent.messages import AgentMessage
from agentspace.ai.messages import ImageContent, ToolResultMessage, UserMessage
from agentspace.ai.providers.fake import FakeProvider, text_reply
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.runs import ActiveRun
from agentspace.session.migrate import API_ROOT
from agentspace.session.models import LOCAL_USER_ID, RunPriority
from agentspace.session.store import SessionStore, message_adapter


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    """The app in local mode, its runs answered by `fake`."""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def idle(tmp_path: Path) -> Iterator[TestClient]:
    """The app in local mode with no worker inside: a queued run waits until the test takes it."""
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, embedded_worker=False))) as client:
        yield client


@pytest.fixture
def signed_in(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    """The app with sign-in on, its runs answered by `fake`; each request says who it is."""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL))
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text, "timestamp": 1}


def reply(text: str = "ok", **fields: Any) -> dict[str, Any]:
    """A finished assistant reply."""
    content = [{"type": "text", "text": text}]
    return {"role": "assistant", "content": content, "provider": "openrouter", "model": "m", "timestamp": 1} | fields


def call(name: str, call_id: str) -> dict[str, Any]:
    """A reply calling one tool."""
    content = [{"type": "tool_call", "id": call_id, "name": name, "arguments": {}}]
    return reply() | {"content": content, "stop_reason": "tool_use"}


def result(name: str, call_id: str, details: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
    content = [{"type": "text", "text": "done"}]
    return {"role": "tool_result", "tool_call_id": call_id, "tool_name": name, "content": content} | {
        "details": details,
        "timestamp": 1,
        **fields,
    }


def summary(kept: int) -> dict[str, Any]:
    return {"role": "compaction_summary", "summary": "Earlier.", "kept": kept, "tokens_before": 9000, "timestamp": 1}


def seed(session_id: str, messages: list[dict[str, Any]]) -> None:
    """Append the messages to the chat's transcript straight in the database: faster than runs for thousands."""
    db_rows(
        "INSERT INTO messages (id, session_id, seq, role, data, created_at)"
        " SELECT md5(random()::text), $1::varchar, coalesce((SELECT max(seq) + 1 FROM messages"
        " WHERE session_id = $1::varchar), 0)"
        " + i - 1, m ->> 'role', m, now() FROM jsonb_array_elements($2::jsonb) WITH ORDINALITY AS t(m, i)",
        session_id,
        json.dumps(messages),
    )


def new_chat(
    client: TestClient, messages: list[dict[str, Any]] | None = None, *, headers: dict[str, str] | None = None
) -> str:
    """A chat with these messages; its id."""
    session_id = client.post("/sessions", json={}, headers=headers).json()["id"]
    if messages:
        seed(session_id, messages)
    return session_id


def page(client: TestClient, session_id: str, **params: Any) -> list[dict[str, Any]]:
    response = client.get(f"/sessions/{session_id}/messages", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def snapshot(client: TestClient, session_id: str, **params: Any) -> dict[str, Any]:
    """The stream's snapshot of a chat with no run going: its only event."""
    [only] = sse_events(client.get(f"/sessions/{session_id}/events", params=params).text)
    return only


def numbered(count: int) -> list[dict[str, Any]]:
    """`count` prompts and replies, each saying its position."""
    return [user(str(i)) if i % 2 == 0 else reply(str(i)) for i in range(count)]


def text_of(message: dict[str, Any]) -> str:
    content = message["content"]
    return content if isinstance(content, str) else content[0]["text"]


def test_the_transcript_comes_a_page_at_a_time_newest_first_and_as_it_was_saved(client: TestClient) -> None:
    session_id = new_chat(client, numbered(7))

    newest = page(client, session_id, limit=3)
    assert [(entry["seq"], text_of(entry["message"])) for entry in newest] == [(6, "6"), (5, "5"), (4, "4")]
    assert [entry["seq"] for entry in page(client, session_id, limit=3, before=4)] == [3, 2, 1]
    assert [entry["seq"] for entry in page(client, session_id, limit=3, before=1)] == [0]
    assert page(client, session_id, before=0) == []
    # The JSON the database holds, defaults it never had left out: nothing was parsed and written again.
    assert newest[0]["message"] == numbered(7)[6]
    assert len(page(client, session_id)) == 7
    url = f"/sessions/{session_id}/messages"
    assert client.get(url, params={"limit": 101}).status_code == 422
    assert client.get(url, params={"before": -1}).status_code == 422
    assert client.get("/sessions/nope/messages").status_code == 404


def test_opening_a_chat_sends_its_length_but_none_of_its_messages(client: TestClient) -> None:
    session_id = new_chat(client, numbered(8))

    detail = client.get(f"/sessions/{session_id}").json()

    assert "messages" not in detail
    assert detail["length"] == 8 and detail["can_continue"] is False


def test_the_stream_snapshot_sends_only_what_the_browser_lacks(client: TestClient) -> None:
    session_id = new_chat(client, numbered(260))

    caught_up = snapshot(client, session_id, after=257)
    assert caught_up["start"] == 258 and [text_of(m) for m in caught_up["messages"]] == ["258", "259"]
    assert snapshot(client, session_id, after=259)["messages"] == []
    # A browser with nothing, or one too far behind to catch up, gets the newest page and where it starts.
    for params in ({}, {"after": 3}):
        newest = snapshot(client, session_id, **params)
        assert newest["start"] == 210 and len(newest["messages"]) == 50


def test_a_message_saved_by_a_run_says_where_it_is_in_the_transcript(client: TestClient, fake: FakeProvider) -> None:
    fake.replies = [text_reply("hello")]
    session_id = new_chat(client, numbered(4))

    events = sse_events(client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}).text)

    ended = [(e["message"]["role"], e["seq"]) for e in events if e["type"] == "message_end"]
    assert ended == [("user", 4), ("assistant", 5)]


class Parses:
    """Counts the messages the store parses; stands in for its `message_adapter`."""

    def __init__(self) -> None:
        self.count = 0

    def validate_json(self, data: Any) -> AgentMessage:
        self.count += 1
        return message_adapter.validate_json(data)

    def validate_python(self, data: Any) -> AgentMessage:
        self.count += 1
        return message_adapter.validate_python(data)


def queue(client: TestClient, session_id: str, text: str) -> None:
    """Queue a run on a new prompt, as `POST .../messages` does, with no worker to take it."""
    runs = runs_of(client)

    async def go() -> None:
        async with runs.db_factory() as db:
            store = SessionStore(db, LOCAL_USER_ID)
            session = await store.get(session_id)
            assert session is not None
            await runs.enqueue(
                session, store, "continue", priority=RunPriority.PERSON, prompt=UserMessage(content=text)
            )

    portal(client).call(go)


def take(client: TestClient) -> ActiveRun:
    """Take the queued run as a worker does, then end it: what it would have read."""
    runs = runs_of(client)
    run = portal(client).call(runs.take)
    assert run is not None
    portal(client).call(runs.fail, run)
    return run


def test_sending_a_prompt_parses_none_of_the_transcript(idle: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    session_id = new_chat(idle, numbered(500))
    parses = Parses()
    monkeypatch.setattr(store_module, "message_adapter", parses)

    queue(idle, session_id, "one more")

    assert parses.count == 0
    assert idle.get(f"/sessions/{session_id}").json()["length"] == 501


def test_a_run_reads_from_where_the_models_context_starts(idle: TestClient) -> None:
    loaded = {"loaded": ["mcp__docs__search"]}
    session_id = new_chat(
        idle,
        [user("find docs"), call("tool_search", "c1"), result("tool_search", "c1", loaded), reply("loaded")]
        + numbered(16)  # positions 4 to 19
        + [summary(kept=4), user("next"), reply("sure")],
    )
    queue(idle, session_id, "go on")

    run = take(idle)

    # The summary keeps the 4 messages before it: the model reads from position 16.
    assert run.start == 16 and run.history_size == len(run.messages) == 8
    assert [getattr(m, "role", None) for m in run.messages][4:] == ["compaction_summary", "user", "assistant", "user"]
    # What `tool_search` loaded before the summary is still offered (ADR-048).
    [earlier] = run.earlier
    assert isinstance(earlier, ToolResultMessage) and earlier.details == loaded


def random_transcript(rng: random.Random) -> list[dict[str, Any]]:
    """Prompts, replies (some failed), tool calls with or without results, notices and summaries, at random."""
    messages: list[dict[str, Any]] = []
    for _ in range(rng.randint(0, 45)):
        kind = rng.choice(["user", "reply", "error", "aborted", "call", "results", "notice", "summary"])
        if kind == "user":
            messages.append(user("q"))
        elif kind in ("reply", "error", "aborted"):
            messages.append(reply(stop_reason="stop" if kind == "reply" else kind))
        elif kind == "call":
            call_id = f"c{len(messages)}"
            messages.append(call("read", call_id))
            if rng.random() < 0.7:
                messages.append(result("read", call_id))
        elif kind == "results":
            # A long round of results, more than the newest messages read at first.
            messages += [result("read", f"x{i}") for i in range(rng.choice([2, 25]))]
        elif kind == "notice":
            messages.append({"role": "notice", "text": "switched", "timestamp": 1})
        else:
            messages.append(summary(kept=rng.randint(0, 6)))
    return messages


def test_continue_is_judged_from_the_newest_messages_as_on_the_whole_context(client: TestClient) -> None:
    rng = random.Random(5)
    for _ in range(60):
        messages = random_transcript(rng)
        session_id = new_chat(client, messages)
        whole = can_continue(build_context([message_adapter.validate_python(m) for m in messages]))
        assert client.get(f"/sessions/{session_id}").json()["can_continue"] is whole, messages


def test_the_chat_cost_is_summed_without_reading_the_transcript(client: TestClient) -> None:
    cost = {"total": 0.01, "from_provider": True, "cache_saved": 0.001}
    session_id = new_chat(
        client,
        [
            user("q"),
            reply(usage={"cache_read": 100, "cache_write": 10, "cost": cost}),
            reply(retried=True, usage={"cost": {"total": 0.002, "from_provider": True}}),
            result("subagent", "c1", {"cost": {"total": 0.05, "estimated": False}}),
            reply(usage={"cost": {"total": 0.003}}),  # a list-price estimate
        ],
    )

    usage = client.get(f"/sessions/{session_id}").json()["usage"]

    assert usage == {
        "through": 5,
        "total": pytest.approx(0.065),
        "replies": 2,
        "retried": 1,
        "subagents": 1,
        "estimated": True,
        "cache_read": 100,
        "cache_write": 10,
        "cache_saved": pytest.approx(0.001),
        "inherited": 0,
    }
    # A branch counts the replies it copied apart: they were paid for in this chat.
    branch = client.post(f"/sessions/{session_id}/branches", json={"keep": 2}).json()
    copied = client.get(f"/sessions/{branch['id']}").json()["usage"]
    assert (copied["inherited"], copied["replies"], copied["total"]) == (1, 0, 0)


def test_the_latest_todo_list_and_the_playbook_going_on_come_with_the_chat(client: TestClient) -> None:
    todos = {"todos": [{"content": "Plan", "status": "in_progress"}]}
    step = {"role": "playbook_step", "run": "r1", "playbook_id": "p", "playbook": "Launch", "version": 1}
    step |= {"total": 2, "title": "One", "prompt": "Do one.", "source": "Launch", "timestamp": 1}
    first = step | {"index": 0, "plan": [{"title": "One", "source": "Launch"}, {"title": "Two", "source": "Launch"}]}
    session_id = new_chat(
        client,
        [first, call("todo", "t1"), result("todo", "t1", todos), call("todo", "t2")]
        + [result("todo", "t2", None, is_error=True), step | {"index": 1, "title": "Two"}]
        + numbered(120)[1::2],  # replies only: the user hasn't moved on from the playbook
    )

    anchors = client.get(f"/sessions/{session_id}").json()["anchors"]

    assert [entry["seq"] for entry in anchors] == [0, 2, 4, 5]
    assert anchors[1]["message"]["details"] == todos and anchors[2]["message"]["is_error"] is True
    # Once the user writes after the last step, the playbook is over: only the to-do lists stay.
    seed(session_id, [user("something else")])
    assert [entry["seq"] for entry in client.get(f"/sessions/{session_id}").json()["anchors"]] == [2, 4]


def image_of(message: dict[str, Any]) -> dict[str, Any]:
    return next(block for block in message["content"] if block["type"] == "image")


def test_a_pasted_image_is_stored_apart_and_only_its_owner_can_read_it(
    signed_in: TestClient, fake: FakeProvider
) -> None:
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    fake.replies = [text_reply("A red square."), text_reply("Still red.")]
    picture = png()
    session_id = new_chat(signed_in, headers=alice)
    body = {"content": "what is it?", "images": [{"data": base64.b64encode(picture).decode()}]}

    assert signed_in.post(f"/sessions/{session_id}/messages", json=body, headers=alice).status_code == 200

    stored = image_of(transcript(signed_in, session_id, headers=alice)[0])
    assert stored["data"] == "" and stored["mime_type"] == "image/png" and stored["id"]
    sql = "SELECT data -> 'content' -> 1 ->> 'data' FROM messages WHERE session_id = $1 AND seq = 0"
    [[saved]] = db_rows(sql, session_id)
    assert saved == ""  # the row holds the id, not the bytes
    sent = fake.contexts[0].messages[0]
    assert isinstance(sent, UserMessage) and not isinstance(sent.content, str)
    assert base64.b64decode(cast(ImageContent, sent.content[1]).data) == picture  # the model still gets the bytes

    response = signed_in.get(f"/images/{stored['id']}", headers=alice)
    assert response.status_code == 200 and response.content == picture
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert response.headers["vary"] == "Authorization" and response.headers["x-content-type-options"] == "nosniff"
    assert signed_in.get(f"/images/{stored['id']}", headers=bob).status_code == 404
    assert signed_in.get("/images/nope", headers=alice).status_code == 404

    # Edited and sent again, it goes by its id: no second upload, and the model gets the bytes once more.
    again = {"content": "and now?", "images": [{"id": stored["id"]}]}
    assert signed_in.post(f"/sessions/{session_id}/messages", json=again, headers=alice).status_code == 200
    assert image_of(transcript(signed_in, session_id, headers=alice)[2])["id"] == stored["id"]
    resent = fake.contexts[1].messages[-1]
    assert isinstance(resent, UserMessage) and not isinstance(resent.content, str)
    assert base64.b64decode(cast(ImageContent, resent.content[1]).data) == picture
    # Someone else's image can't be sent by its id.
    bobs = new_chat(signed_in, headers=bob)
    assert signed_in.post(f"/sessions/{bobs}/messages", json=again, headers=bob).status_code == 422


def test_an_image_saved_inline_before_still_shows_and_reaches_the_model(client: TestClient, fake: FakeProvider) -> None:
    fake.replies = [text_reply("A red square.")]
    inline = {"type": "image", "data": base64.b64encode(png()).decode(), "mime_type": "image/png"}
    session_id = new_chat(client, [{"role": "user", "content": [{"type": "text", "text": "look"}, inline]}])

    assert image_of(transcript(client, session_id)[0]) == inline
    assert client.post(f"/sessions/{session_id}/continue").status_code == 200

    sent = fake.contexts[0].messages[0]
    assert isinstance(sent, UserMessage) and not isinstance(sent.content, str)
    assert cast(ImageContent, sent.content[1]).data == inline["data"]


def test_downgrading_puts_each_stored_image_back_into_its_messages(
    client: TestClient, fake: FakeProvider, database_url: str
) -> None:
    fake.replies = [text_reply("Red."), text_reply("Blue.")]
    red, blue = png(color="red"), png(color="blue")
    session_id = new_chat(client)
    for picture in (red, blue):
        body = {"content": "what is it?", "images": [{"data": base64.b64encode(picture).decode()}]}
        assert client.post(f"/sessions/{session_id}/messages", json=body).status_code == 200
    blue_id = image_of(transcript(client, session_id)[2])["id"]
    db_rows("DELETE FROM images WHERE id = $1", blue_id)  # its copy lost before the rollback

    # Alembic, pointed at this test's database.
    config = Config(API_ROOT / "alembic.ini")
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url)
    config.attributes["configure_logger"] = False
    command.downgrade(config, "3a5c75e85aeb")  # the revision before images had a table

    # TS: like `rows.map(([data]) => JSON.parse(data))`: each row is a one-item tuple, unpacked in place.
    saved = [
        json.loads(data) for (data,) in db_rows("SELECT data::text FROM messages WHERE role = 'user' ORDER BY seq")
    ]
    # The code before reads the bytes inline again (ADR-015), with no id it doesn't know.
    assert saved[0]["content"][1] == {
        "type": "image",
        "data": base64.b64encode(red).decode(),
        "mime_type": "image/png",
    }
    # One whose copy is gone becomes a note, so the code before never sends an empty image.
    assert saved[1]["content"][1] == {"type": "text", "text": "[Image not shown: its saved copy is gone.]"}
    assert db_rows("SELECT to_regclass('images')") == [(None,)]
