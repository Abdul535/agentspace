"""Branching (ADR-054), through the HTTP API: a new chat from any message, with the files of that point.

The model is scripted (`FakeProvider`); a worker inside the app drives each run, as in dev.
"""

import json
from collections.abc import Iterator
from functools import partial
from pathlib import Path

import pg
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from test_compaction import BIG, FakeCatalog, used
from test_schedules import no_key
from test_undo import app_client, bash, new_session, snapshots, turn, undo, write
from transcript import transcript

import agentspace.agent.run_recipe
from agentspace.ai.providers.fake import FakeProvider, text_reply
from agentspace.branching.plan import NOT_SAVED, files_at
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.undo.models import TurnSnapshotRow
from agentspace.workspace.snapshots import SnapshotLimits, WorkspaceSnapshots


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    with app_client(tmp_path, fake, enable_bash=True) as client:
        yield client


def chat(client: TestClient, fake: FakeProvider, session_id: str, prompt: str, reply: str) -> None:
    """One prompt answered with plain text."""
    fake.replies = [text_reply(reply)]
    response = client.post(f"/sessions/{session_id}/messages", json={"content": prompt})
    assert response.status_code == 200, response.text


def detail(client: TestClient, session_id: str) -> dict:
    """The session, with its transcript read a page at a time as `messages`."""
    response = client.get(f"/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return {**response.json(), "messages": transcript(client, session_id)}


def branch(client: TestClient, session_id: str, keep: int, **body: object) -> dict:
    """Branch the session after `keep` messages and return the new session."""
    response = client.post(f"/sessions/{session_id}/branches", json={"keep": keep, **body})
    assert response.status_code == 201, response.text
    return response.json()


def texts(session: dict) -> list[str]:
    """Each message's role and text, for comparing transcripts."""
    out = []
    for m in session["messages"]:
        content = m.get("content") or m.get("text") or ""
        if isinstance(content, list):
            content = "".join(c.get("text", "") for c in content)
        out.append(f"{m['role']}:{content}")
    return out


def three_turns(client: TestClient, fake: FakeProvider) -> str:
    """A chat of three prompts and replies: six messages."""
    session_id = new_session(client)
    for n in (1, 2, 3):
        chat(client, fake, session_id, f"q{n}", f"a{n}")
    return session_id


def test_branching_from_a_middle_message_copies_the_messages_up_to_it(client: TestClient, fake: FakeProvider) -> None:
    source_id = three_turns(client, fake)
    source = detail(client, source_id)

    made = branch(client, source_id, 4)

    assert made["id"] != source_id
    assert made["branched_from_session_id"] == source_id and made["branched_at"] == 4
    new = detail(client, made["id"])
    assert texts(new) == ["user:q1", "assistant:a1", "user:q2", "assistant:a2"]
    assert new["can_continue"] is False
    assert new["branched_from_title"] == source["title"] and new["branch_has_files"] is False
    # The source is untouched, and lists the branch at the message it came from.
    again = detail(client, source_id)
    assert texts(again) == texts(source)
    assert [(b["id"], b["at"]) for b in again["branches"]] == [(made["id"], 4)]
    # The branch is a chat of its own in the sidebar, and it runs on its own.
    assert made["id"] in [s["id"] for s in client.get("/sessions").json()]
    chat(client, fake, made["id"], "q3 again", "other a3")
    assert texts(detail(client, made["id"]))[-2:] == ["user:q3 again", "assistant:other a3"]
    assert len(transcript(client, source_id)) == 6


def test_branching_from_the_first_and_the_last_message(client: TestClient, fake: FakeProvider) -> None:
    source_id = three_turns(client, fake)

    first = detail(client, branch(client, source_id, 1)["id"])
    last = detail(client, branch(client, source_id, 6)["id"])

    assert texts(first) == ["user:q1"]
    # A branch that ends on a prompt is owed a reply: the chat offers Continue.
    assert first["can_continue"] is True
    assert len(last["messages"]) == 6 and last["can_continue"] is False


def test_keep_out_of_range_is_refused(client: TestClient, fake: FakeProvider) -> None:
    source_id = three_turns(client, fake)
    for keep in (0, 7, -1):
        response = client.post(f"/sessions/{source_id}/branches", json={"keep": keep})
        assert response.status_code == 422, (keep, response.text)


def test_another_users_session_or_an_unknown_one_is_not_found(client: TestClient, fake: FakeProvider) -> None:
    source_id = three_turns(client, fake)
    pg.db_rows("INSERT INTO users (id, created_at) VALUES ('someone', now())")
    pg.db_rows("UPDATE sessions SET user_id = 'someone' WHERE id = $1", source_id)

    assert client.post(f"/sessions/{source_id}/branches", json={"keep": 1}).status_code == 404
    assert client.post("/sessions/nope/branches", json={"keep": 1}).status_code == 404


def test_branching_is_refused_while_a_run_is_going(client: TestClient, fake: FakeProvider) -> None:
    source_id = three_turns(client, fake)
    run_id = pg.mark_running(source_id)

    refused = client.post(f"/sessions/{source_id}/branches", json={"keep": 2})

    assert refused.status_code == 409 and "Wait for the agent to finish" in refused.json()["detail"]
    pg.db_rows("UPDATE runs SET status = 'done' WHERE id = $1", run_id)
    branch(client, source_id, 2)


def test_a_branch_refused_at_the_run_cap_leaves_no_chat_behind(fake: FakeProvider, tmp_path: Path) -> None:
    with app_client(tmp_path, fake, max_runs_per_user=1) as client:
        source_id = three_turns(client, fake)
        pg.mark_running(new_session(client))  # another chat takes the user's only run
        before = {s["id"] for s in client.get("/sessions").json()}

        refused = client.post(f"/sessions/{source_id}/branches", json={"keep": 2, "prompt": {"content": "q2, edited"}})

        assert refused.status_code == 429 and refused.json()["detail"]["code"] == "too_many_runs"
        # The refused queueing rolled back the request's transaction, yet the half-made branch was found and deleted.
        assert {s["id"] for s in client.get("/sessions").json()} == before


def test_files_are_left_alone_when_nothing_had_written(client: TestClient, fake: FakeProvider, tmp_path: Path) -> None:
    source_id = new_session(client)
    turn(client, fake, source_id, write("a.txt", "a"))
    made = branch(client, source_id, 1)

    assert made["running"] is False
    assert not (tmp_path / "workspaces" / made["id"] / "a.txt").exists()


def settle(client: TestClient, session_id: str) -> list[dict]:
    """Wait for the session's run to end (watching its events) and return them."""
    response = client.get(f"/sessions/{session_id}/events")
    assert response.status_code == 200, response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def notices(session: dict) -> list[str]:
    """The notices in a transcript."""
    return [m["text"] for m in session["messages"] if m["role"] == "notice"]


def test_a_branch_gets_the_files_of_the_message_it_came_from(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    source_id = new_session(client)
    turn(client, fake, source_id, write("a.txt", "one"), write("b.txt", "b", call_id="c2"))
    after_first = len(transcript(client, source_id))
    turn(client, fake, source_id, write("a.txt", "two"), bash("rm b.txt", call_id="c2"))
    source_files = tmp_path / "workspaces" / source_id

    made = branch(client, source_id, after_first)
    assert made["running"] is True  # the copy runs in the new chat
    events = settle(client, made["id"])

    assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "done"
    files = tmp_path / "workspaces" / made["id"]
    assert (files / "a.txt").read_text() == "one" and (files / "b.txt").read_text() == "b"
    # The source keeps its own files: the branch has a copy, not a share.
    assert (source_files / "a.txt").read_text() == "two" and not (source_files / "b.txt").exists()
    new = detail(client, made["id"])
    assert notices(new) == ["Copied 2 files from the chat this branched from."]
    assert new["running"] is False and new["can_continue"] is False and new["branch_has_files"] is True
    # Writing in the branch leaves the source alone.
    turn(client, fake, made["id"], write("a.txt", "branch"))
    assert (source_files / "a.txt").read_text() == "two"


def test_a_branch_from_a_tool_call_keeps_its_result_and_the_files_of_that_turn(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    source_id = new_session(client)
    # One turn: prompt, call 1, result 1, call 2, result 2, "Done.".
    turn(client, fake, source_id, write("a.txt", "a"), write("b.txt", "b", call_id="c2"))
    roles = [m["role"] for m in transcript(client, source_id)]
    assert roles == ["user", "assistant", "tool_result", "assistant", "tool_result", "assistant"]

    made = branch(client, source_id, 2)  # from the first tool call
    settle(client, made["id"])

    new = detail(client, made["id"])
    assert made["branched_at"] == 3
    assert [m["role"] for m in new["messages"]] == ["user", "assistant", "tool_result", "notice"]
    # No snapshot exists between tool calls: the branch gets the files as that turn ended.
    files = tmp_path / "workspaces" / made["id"]
    assert (files / "a.txt").exists() and (files / "b.txt").exists()
    # The model is owed a reply after the tool result: Continue picks up from there.
    assert new["can_continue"] is True


def test_a_branch_after_an_undo_gets_the_files_the_undo_put_back(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    source_id = new_session(client)
    turn(client, fake, source_id, write("a.txt", "one"))
    turn(client, fake, source_id, write("a.txt", "two"))
    second = snapshots(client, source_id)[1]
    undo(client, source_id, second["id"])
    chat(client, fake, source_id, "and now?", "ok")
    messages = transcript(client, source_id)
    undo_at = [m["role"] for m in messages].index("file_undo")

    before_undo = branch(client, source_id, undo_at)
    after_undo = branch(client, source_id, undo_at + 1)
    settle(client, before_undo["id"])
    settle(client, after_undo["id"])

    assert (tmp_path / "workspaces" / before_undo["id"] / "a.txt").read_text() == "two"
    assert (tmp_path / "workspaces" / after_undo["id"] / "a.txt").read_text() == "one"


def test_a_turn_without_a_snapshot_leaves_the_branch_empty_and_says_why(
    client: TestClient, fake: FakeProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tiny = partial(WorkspaceSnapshots, limits=SnapshotLimits(max_files=0))
    monkeypatch.setattr(agentspace.agent.run_recipe, "WorkspaceSnapshots", tiny)
    source_id = new_session(client)
    turn(client, fake, source_id, write("a.txt", "a"))

    made = branch(client, source_id, len(transcript(client, source_id)))

    assert made["running"] is False
    assert notices(detail(client, made["id"])) == [f"This branch starts with no files. {NOT_SAVED}"]
    assert not (tmp_path / "workspaces" / made["id"] / "a.txt").exists()


def test_a_deleted_source_leaves_the_branch_whole(client: TestClient, fake: FakeProvider, tmp_path: Path) -> None:
    source_id = new_session(client)
    turn(client, fake, source_id, write("a.txt", "a"))
    made = branch(client, source_id, len(transcript(client, source_id)))
    settle(client, made["id"])
    second = branch(client, source_id, 1)  # nothing to copy
    pg.db_rows("DELETE FROM sessions WHERE id = $1", source_id)

    new = detail(client, made["id"])
    assert new["branched_from_session_id"] is None and new["branched_at"] == len(new["messages"]) - 1
    assert new["branched_from_title"] is None
    assert (tmp_path / "workspaces" / made["id"] / "a.txt").exists()
    chat(client, fake, made["id"], "still here?", "yes")
    assert detail(client, second["id"])["messages"][0]["role"] == "user"


def test_a_copy_whose_source_was_deleted_says_so(fake: FakeProvider, tmp_path: Path) -> None:
    with app_client(tmp_path, fake) as client:
        source_id = new_session(client)
        turn(client, fake, source_id, write("a.txt", "a"))
        keep = len(transcript(client, source_id))
    # An API with no worker queues the copy; the source is gone before any worker takes it.
    with app_client(tmp_path, fake, embedded_worker=False) as api:
        made_id = branch(api, source_id, keep)["id"]
    pg.db_rows("DELETE FROM sessions WHERE id = $1", source_id)
    with app_client(tmp_path, fake) as client:
        events = settle(client, made_id)
        assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "error"
        assert notices(detail(client, made_id)) == [
            "Couldn't copy the files: the chat this branched from was deleted. This branch starts with no files."
        ]


def test_edit_and_resend_branches_before_the_message_and_answers_the_new_one(
    client: TestClient, fake: FakeProvider
) -> None:
    source_id = three_turns(client, fake)

    fake.replies = [text_reply("a2, edited")]
    made = branch(client, source_id, 2, prompt={"content": "q2, edited"})
    settle(client, made["id"])

    assert texts(detail(client, made["id"])) == ["user:q1", "assistant:a1", "user:q2, edited", "assistant:a2, edited"]
    assert made["branched_at"] == 2
    # Editing the first message branches with nothing copied.
    fake.replies = [text_reply("fresh")]
    first = branch(client, source_id, 0, prompt={"content": "q1, edited"})
    settle(client, first["id"])
    assert texts(detail(client, first["id"])) == ["user:q1, edited", "assistant:fresh"]


def test_edit_and_resend_needs_an_api_key_and_saves_nothing_without_one(client: TestClient, fake: FakeProvider) -> None:
    source_id = three_turns(client, fake)
    before = {s["id"] for s in client.get("/sessions").json()}
    use_fakes(client, providers=no_key())

    refused = client.post(f"/sessions/{source_id}/branches", json={"keep": 2, "prompt": {"content": "x"}})

    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "no_api_key"
    assert {s["id"] for s in client.get("/sessions").json()} == before


def test_branching_across_a_compaction(fake: FakeProvider, tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        default_model="m",
        compaction_reserve_tokens=200,
        compaction_keep_recent_tokens=150,
    )
    app = create_app(settings)
    use_fakes(app, provider=fake)
    use_fakes(app, catalog=FakeCatalog(window=1000))
    with TestClient(app) as client:
        source_id = client.post("/sessions", json={}).json()["id"]
        fake.replies = [used(100), used(100)]
        client.post(f"/sessions/{source_id}/messages", json={"content": BIG})
        client.post(f"/sessions/{source_id}/messages", json={"content": BIG})
        fake.replies = [text_reply("S")]
        client.post(f"/sessions/{source_id}/compact")
        roles = [m["role"] for m in transcript(client, source_id)]
        assert roles == ["user", "assistant", "user", "assistant", "compaction_summary"]

        before = branch(client, source_id, 4)
        after = branch(client, source_id, 5)

        # Before the summary: the full messages, and the branch's model reads them all.
        fake.replies = [text_reply("ok")]
        chat(client, fake, before["id"], "next", "ok")
        assert [m.role for m in fake.contexts[-1].messages] == ["user", "assistant", "user", "assistant", "user"]
        # After it: the summary comes along and keeps its meaning, so the model reads the summary first.
        chat(client, fake, after["id"], "next", "ok")
        sent = fake.contexts[-1].messages
        assert "<summary>" in str(sent[0].content) and sent[-1].content == "next"
        assert len(sent) < 6


def snapshot_row(
    start: int, end: int | None, before: str | None, after: str | None, **fields: object
) -> TurnSnapshotRow:
    """A saved turn snapshot, as `files_at` reads it."""
    return TurnSnapshotRow.model_validate(
        {
            "session_id": "s",
            "user_id": "u",
            "run_id": f"r{start}",
            "start_index": start,
            "end_index": end,
            "before_tree": before,
            "after_tree": after,
            "status": "ready" if after else "recording",
            **fields,
        }
    )


def test_files_at_each_point_of_the_transcript() -> None:
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    # Turn 1 (positions 1-4) writes a -> b; turn 2 (positions 5-8) writes b -> c.
    rows = [snapshot_row(1, 4, a, b), snapshot_row(5, 8, b, c)]

    assert files_at(rows, 0).tree is None and files_at(rows, 0).reason is None
    assert files_at(rows, 1).tree == a
    assert files_at(rows, 2).tree == b  # inside turn 1: as it ended
    assert files_at(rows, 4).tree == b and files_at(rows, 5).tree == b
    assert files_at(rows, 8).tree == c and files_at(rows, 20).tree == c


def test_files_after_a_turn_whose_worker_died_are_unknown() -> None:
    rows = [snapshot_row(1, None, "a" * 40, None)]

    assert files_at(rows, 1).tree == "a" * 40
    unknown = files_at(rows, 3)
    assert unknown.tree is None and unknown.reason == NOT_SAVED
