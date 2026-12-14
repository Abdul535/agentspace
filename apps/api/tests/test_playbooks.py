"""Playbooks (ADR-057): saved per user, run one step at a time, stopped by a failure or Stop, resumed on demand."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_runs import in_background, run_statuses, sse_events, wait_for
from test_subagents import HoldingProvider, tool_names

from agentspace.ai.messages import AssistantMessage, ToolCall, UserMessage
from agentspace.ai.provider import Context, ErrorEvent
from agentspace.ai.providers.fake import Reply, text_reply, tool_reply
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))

THREE_STEPS = [
    {"kind": "prompt", "title": "Read", "prompt": "Read the notes about {{topic}}."},
    {"kind": "prompt", "title": "Summarize", "prompt": "Summarize them."},
    {"kind": "prompt", "title": "Title", "prompt": "Give it a title."},
]


def server(
    tmp_path: Path, replies: list[Reply], hold: frozenset[int] = frozenset(), **settings: object
) -> tuple[TestClient, HoldingProvider]:
    """A signed-in app with a worker inside and a scripted provider; requests say who they are with ALICE or BOB."""
    provider = HoldingProvider(replies, hold=hold)
    config = Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL, **settings)  # ty: ignore[invalid-argument-type]
    app = create_app(config)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    use_fakes(app, provider=provider)
    return TestClient(app), provider


@pytest.fixture
def crud(tmp_path: Path) -> Iterator[TestClient]:
    client, _ = server(tmp_path, [])
    with client:
        yield client


def create(client: TestClient, who: dict[str, str] = ALICE, name: str = "notes", **extra: object):
    body = {"name": name, "inputs": [{"name": "topic"}], "steps": THREE_STEPS, **extra}
    return client.post("/playbooks", json=body, headers=who)


def start(client: TestClient, playbook_id: str, inputs: dict[str, str] | None = None) -> tuple[str, list[dict]]:
    """A new session of Alice's that runs the playbook to the end; its id and the run's events."""
    session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
    body = {"playbook_id": playbook_id, "inputs": inputs if inputs is not None else {"topic": "owls"}}
    response = client.post(f"/sessions/{session_id}/playbook", json=body, headers=ALICE)
    assert response.status_code == 200, response.text
    return session_id, sse_events(response.text)


def steps_in(client: TestClient, session_id: str) -> list[tuple[int, str]]:
    """The playbook steps saved in the transcript: (index, title)."""
    messages = client.get(f"/sessions/{session_id}", headers=ALICE).json()["messages"]
    return [(m["index"], m["title"]) for m in messages if m["role"] == "playbook_step"]


def last_user_text(context: Context) -> str:
    """What the model read last as the user's message."""
    return next(str(m.content) for m in reversed(context.messages) if isinstance(m, UserMessage))


# --- Saving (§1, §5) ---


def test_a_saved_playbook_is_listed_with_version_one(crud: TestClient) -> None:
    saved = create(crud)
    assert saved.status_code == 201, saved.text
    [listed] = crud.get("/playbooks", headers=ALICE).json()
    assert listed["name"] == "notes" and listed["version"] == 1 and len(listed["steps"]) == 3


def test_a_duplicate_name_is_a_409(crud: TestClient) -> None:
    create(crud)
    response = create(crud)
    assert response.status_code == 409 and "notes" in response.json()["detail"]


def test_a_placeholder_naming_no_input_is_refused_on_save(crud: TestClient) -> None:
    response = create(crud, inputs=[])
    assert response.status_code == 422 and "topic" in response.json()["detail"]


def test_an_edit_from_a_stale_version_is_a_409_and_a_fresh_one_bumps_the_version(crud: TestClient) -> None:
    saved = create(crud).json()
    first = crud.patch(f"/playbooks/{saved['id']}", json={"version": 1, "description": "A"}, headers=ALICE)
    assert first.status_code == 200 and first.json()["version"] == 2
    stale = crud.patch(f"/playbooks/{saved['id']}", json={"version": 1, "description": "B"}, headers=ALICE)
    assert stale.status_code == 409 and "reload" in stale.json()["detail"].lower()


def test_another_users_playbook_is_a_404_everywhere(crud: TestClient) -> None:
    saved = create(crud, who=BOB).json()
    assert crud.get(f"/playbooks/{saved['id']}", headers=ALICE).status_code == 404
    assert crud.patch(f"/playbooks/{saved['id']}", json={"version": 1}, headers=ALICE).status_code == 404
    assert crud.delete(f"/playbooks/{saved['id']}", headers=ALICE).status_code == 404
    assert crud.get("/playbooks", headers=ALICE).json() == []
    # Not as an embed target either: Bob's id names nothing Alice has.
    embed = [{"kind": "playbook", "playbook_id": saved["id"]}]
    assert create(crud, name="mine", inputs=[], steps=embed).status_code == 422
    # Nor started in Alice's session.
    session_id = crud.post("/sessions", json={}, headers=ALICE).json()["id"]
    body = {"playbook_id": saved["id"], "inputs": {"topic": "x"}}
    assert crud.post(f"/sessions/{session_id}/playbook", json=body, headers=ALICE).status_code == 404


def test_an_embed_that_closes_a_loop_is_refused_on_save(crud: TestClient) -> None:
    a = create(crud, name="a").json()
    b = create(crud, name="b", inputs=[], steps=[{"kind": "playbook", "playbook_id": a["id"]}]).json()
    loop = [*THREE_STEPS, {"kind": "playbook", "playbook_id": b["id"]}]
    response = crud.patch(f"/playbooks/{a['id']}", json={"version": 1, "steps": loop}, headers=ALICE)
    assert response.status_code == 422 and "a → b → a" in response.json()["detail"]


def test_a_playbook_another_embeds_cannot_be_deleted(crud: TestClient) -> None:
    a = create(crud, name="a").json()
    create(crud, name="b", inputs=[{"name": "topic"}], steps=[{"kind": "playbook", "playbook_id": a["id"]}])
    response = crud.delete(f"/playbooks/{a['id']}", headers=ALICE)
    assert response.status_code == 409 and "b" in response.json()["detail"]


# --- Running (§2, §3) ---


def test_a_run_sends_each_step_after_the_previous_answer(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [text_reply("Read."), text_reply("Short."), text_reply("Owls")])
    with client:
        playbook = create(client).json()
        session_id, events = start(client, playbook["id"])
        assert steps_in(client, session_id) == [(0, "Read"), (1, "Summarize"), (2, "Title")]

    assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "done"
    # Each model call read only the steps sent so far, the latest one last, with its place in the playbook.
    asked = [last_user_text(c) for c in provider.contexts]
    assert len(asked) == 3
    assert 'Playbook "notes", step 1 of 3: Read' in asked[0] and "about owls" in asked[0]
    assert "step 2 of 3: Summarize" in asked[1]
    assert "step 3 of 3: Title" in asked[2]
    assert run_statuses(session_id) == ["done"]


def test_a_step_limited_to_some_tools_is_offered_only_those(tmp_path: Path) -> None:
    steps = [
        {"kind": "prompt", "title": "Look", "prompt": "Look around.", "tools": ["ls"]},
        {"kind": "prompt", "title": "Any", "prompt": "Now anything."},
    ]
    sneaky = tool_reply(ToolCall(id="c1", name="read", arguments={"path": "x.txt"}))
    client, provider = server(tmp_path, [sneaky, text_reply("ok"), text_reply("done")])
    with client:
        playbook = create(client, inputs=[], steps=steps).json()
        _, events = start(client, playbook["id"], {})

    assert tool_names(provider.contexts[0]) == ["ls"]
    assert "read" in tool_names(provider.contexts[2])
    # A call to a tool the step didn't allow is refused, with a reason the model reads.
    [refused] = [e["result"] for e in events if e["type"] == "tool_execution_end"]
    assert refused["is_error"] and "step" in refused["content"][0]["text"]


def failure() -> ErrorEvent:
    """A failure that is not worth retrying, so the step fails at once."""
    return ErrorEvent(
        message=AssistantMessage(provider="fake", model="fake", stop_reason="error", error_message="Bad request.")
    )


def test_a_failed_step_stops_the_playbook_and_resume_asks_it_again(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [text_reply("Read."), failure(), text_reply("Short."), text_reply("Owls")])
    with client:
        playbook = create(client).json()
        session_id, events = start(client, playbook["id"])
        assert events[-1]["reason"] == "error"
        # Step 3 was never sent.
        assert steps_in(client, session_id) == [(0, "Read"), (1, "Summarize")]
        assert len(provider.contexts) == 2

        resumed = client.post(f"/sessions/{session_id}/playbook/resume", headers=ALICE)
        assert resumed.status_code == 200, resumed.text
        assert sse_events(resumed.text)[-1]["reason"] == "done"
        assert steps_in(client, session_id) == [(0, "Read"), (1, "Summarize"), (2, "Title")]
        # Step 2 was asked again, then step 3 followed.
        assert "step 2 of 3" in last_user_text(provider.contexts[2])
        assert "step 3 of 3" in last_user_text(provider.contexts[3])

        # Finished: nothing to resume.
        again = client.post(f"/sessions/{session_id}/playbook/resume", headers=ALICE)
        assert again.status_code == 422 and "finished" in again.json()["detail"]


def test_stop_mid_playbook_sends_no_more_steps_and_continue_does_not_advance_it(tmp_path: Path) -> None:
    client, provider = server(
        tmp_path, [text_reply("Read."), text_reply("Short."), text_reply("Short again.")], hold=frozenset({2})
    )
    with client:
        playbook = create(client).json()
        session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
        body = {"playbook_id": playbook["id"], "inputs": {"topic": "owls"}}
        post = in_background(lambda: client.post(f"/sessions/{session_id}/playbook", json=body, headers=ALICE))
        assert provider.waiting.wait(5)
        assert client.post(f"/sessions/{session_id}/abort", headers=ALICE).status_code == 204
        post["thread"].join(5)
        assert sse_events(post["result"].text)[-1]["reason"] == "aborted"
        provider.gate.set()

        # A plain Continue answers the stopped step, and only that: step 3 is never sent.
        cont = client.post(f"/sessions/{session_id}/continue", headers=ALICE)
        assert sse_events(cont.text)[-1]["reason"] == "done"
        assert steps_in(client, session_id) == [(0, "Read"), (1, "Summarize")]
        wait_for(lambda: run_statuses(session_id) == ["aborted", "done"])


def test_a_message_the_user_wrote_after_the_last_step_ends_the_chance_to_resume(tmp_path: Path) -> None:
    client, _ = server(tmp_path, [text_reply("Read."), failure(), text_reply("Hi.")])
    with client:
        playbook = create(client).json()
        session_id, _ = start(client, playbook["id"])
        client.post(f"/sessions/{session_id}/messages", json={"content": "never mind"}, headers=ALICE)
        response = client.post(f"/sessions/{session_id}/playbook/resume", headers=ALICE)
        assert response.status_code == 422 and "moved on" in response.json()["detail"]


def test_a_missing_input_refuses_the_start_and_queues_nothing(crud: TestClient) -> None:
    playbook = create(crud).json()
    session_id = crud.post("/sessions", json={}, headers=ALICE).json()["id"]
    body = {"playbook_id": playbook["id"], "inputs": {}}
    response = crud.post(f"/sessions/{session_id}/playbook", json=body, headers=ALICE)
    assert response.status_code == 422 and "topic" in response.json()["detail"]
    assert run_statuses(session_id) == []


def test_an_embedded_playbook_runs_in_place(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [text_reply("1"), text_reply("2"), text_reply("3"), text_reply("4")])
    with client:
        inner = create(client, name="inner").json()
        outer_steps = [
            {"kind": "prompt", "title": "First", "prompt": "Start on {{topic}}."},
            {"kind": "playbook", "playbook_id": inner["id"]},
        ]
        outer = create(client, name="outer", steps=outer_steps).json()
        session_id, events = start(client, outer["id"])
        assert steps_in(client, session_id) == [(0, "First"), (1, "Read"), (2, "Summarize"), (3, "Title")]

    assert events[-1]["reason"] == "done"
    assert "about owls" in last_user_text(provider.contexts[1])


def test_a_step_that_uses_all_its_turns_stops_the_playbook_with_a_notice(tmp_path: Path) -> None:
    looking = [tool_reply(ToolCall(id=f"c{i}", name="ls", arguments={})) for i in range(3)]
    client, provider = server(tmp_path, [*looking, text_reply("done")], max_turns=2)
    with client:
        playbook = create(client).json()
        session_id, events = start(client, playbook["id"])
        assert steps_in(client, session_id) == [(0, "Read")]
        messages = client.get(f"/sessions/{session_id}", headers=ALICE).json()["messages"]

    assert len(provider.contexts) == 2
    assert messages[-1]["role"] == "notice" and "used all 2 of its turns" in messages[-1]["text"]
