"""Custom agents (ADR-059): saved per user, picked per chat, and held to their allow-lists inside the run."""

from collections.abc import Iterator
from pathlib import Path

import pg
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_runs import in_background, run_statuses, sse_events, wait_for
from test_subagents import HoldingProvider, tool_names

from agentspace.ai.messages import AssistantMessage, TextContent, ToolCall
from agentspace.ai.providers.fake import Reply, text_reply, tool_reply
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))

READER = {
    "name": "Reader",
    "description": "Reads files and answers questions about them.",
    "instructions": "You only read files. Never change anything.",
    "model": "fake/reader-model",
    "tools": ["read"],
}


def server(tmp_path: Path, replies: list[Reply], **settings: object) -> tuple[TestClient, HoldingProvider]:
    """A signed-in app with a scripted provider; requests say who they are with ALICE or BOB."""
    provider = HoldingProvider(replies)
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


def create(client: TestClient, who: dict[str, str] = ALICE, **changes: object) -> dict:
    """Save an agent (the read-only Reader, with `changes`) and return it."""
    response = client.post("/agents", json=READER | changes, headers=who)
    assert response.status_code == 201, response.text
    return response.json()


def chat(client: TestClient, agent_id: str | None, who: dict[str, str] = ALICE) -> dict:
    """A new chat that runs as the agent."""
    response = client.post("/sessions", json={"agent_id": agent_id}, headers=who)
    assert response.status_code == 201, response.text
    return response.json()


def send(client: TestClient, session_id: str, content: str = "go") -> list[dict]:
    """Prompt the chat and return every event of its run."""
    response = client.post(f"/sessions/{session_id}/messages", json={"content": content}, headers=ALICE)
    assert response.status_code == 200, response.text
    return sse_events(response.text)


def call(name: str, call_id: str = "c1", **arguments: object) -> AssistantMessage:
    """A reply that calls one tool."""
    return tool_reply(ToolCall(id=call_id, name=name, arguments=arguments))


def tool_results(events: list[dict]) -> list[dict]:
    """The tool results of a run, in order."""
    return [e["result"] for e in events if e["type"] == "tool_execution_end"]


# --- Saving (§1, §5) ---


def test_a_saved_agent_is_listed_with_version_one_and_no_chats(crud: TestClient) -> None:
    saved = create(crud)
    [listed] = crud.get("/agents", headers=ALICE).json()
    assert listed["id"] == saved["id"] and listed["version"] == 1 and listed["chats"] == 0
    assert listed["tools"] == ["read"] and listed["skills"] == [] and listed["mcp_servers"] == []


def test_an_unknown_tool_skill_or_server_is_refused_by_name(crud: TestClient) -> None:
    for field, value in (("tools", ["read", "teleport"]), ("skills", ["ghost"]), ("mcp_servers", ["nope"])):
        response = crud.post("/agents", json=READER | {field: value}, headers=ALICE)
        assert response.status_code == 422, (field, response.text)
        assert value[-1] in response.json()["detail"]


def test_the_helpers_task_and_tool_search_cannot_be_granted_on_their_own(crud: TestClient) -> None:
    response = crud.post("/agents", json=READER | {"tools": ["task", "tool_search"]}, headers=ALICE)
    assert response.status_code == 422


def test_a_blank_name_or_instructions_are_refused(crud: TestClient) -> None:
    assert crud.post("/agents", json=READER | {"name": "   "}, headers=ALICE).status_code == 422
    assert crud.post("/agents", json=READER | {"instructions": ""}, headers=ALICE).status_code == 422


def test_two_agents_of_one_user_cannot_share_a_name(crud: TestClient) -> None:
    create(crud)
    response = crud.post("/agents", json=READER, headers=ALICE)
    assert response.status_code == 409 and "Reader" in response.json()["detail"]
    # Another user's agent of the same name is no clash.
    create(crud, who=BOB)


def test_another_users_agent_is_a_404_everywhere(crud: TestClient) -> None:
    alices = create(crud)
    agent_id = alices["id"]
    assert crud.get(f"/agents/{agent_id}", headers=BOB).status_code == 404
    assert crud.patch(f"/agents/{agent_id}", json={"version": 1, "name": "Mine"}, headers=BOB).status_code == 404
    assert crud.delete(f"/agents/{agent_id}", headers=BOB).status_code == 404
    assert crud.get("/agents", headers=BOB).json() == []
    # Nor can Bob run a chat as it, from the start or by switching.
    assert crud.post("/sessions", json={"agent_id": agent_id}, headers=BOB).status_code == 404
    bobs = chat(crud, None, who=BOB)
    assert crud.patch(f"/sessions/{bobs['id']}", json={"agent_id": agent_id}, headers=BOB).status_code == 404
    assert crud.get(f"/agents/{agent_id}", headers=ALICE).json()["name"] == "Reader"


def test_an_edit_from_a_stale_version_is_refused(crud: TestClient) -> None:
    agent = create(crud)
    first = crud.patch(f"/agents/{agent['id']}", json={"version": 1, "description": "Tab one."}, headers=ALICE)
    second = crud.patch(f"/agents/{agent['id']}", json={"version": 1, "description": "Tab two."}, headers=ALICE)
    assert first.status_code == 200 and first.json()["version"] == 2
    assert second.status_code == 409 and "Reload" in second.json()["detail"]
    assert crud.get(f"/agents/{agent['id']}", headers=ALICE).json()["description"] == "Tab one."


def test_two_edits_racing_from_the_same_version_save_exactly_once(crud: TestClient) -> None:
    agent = create(crud)
    edits = [
        in_background(
            lambda text=text: crud.patch(
                f"/agents/{agent['id']}", json={"version": 1, "instructions": text}, headers=ALICE
            )
        )
        for text in ("Edit A.", "Edit B.")
    ]
    for edit in edits:
        edit["thread"].join(10)
    statuses = sorted(edit["result"].status_code for edit in edits)
    assert statuses == [200, 409]
    saved = crud.get(f"/agents/{agent['id']}", headers=ALICE).json()
    assert saved["version"] == 2 and saved["instructions"] in ("Edit A.", "Edit B.")


def test_renaming_an_agent_renames_it_in_its_chats(crud: TestClient) -> None:
    agent = create(crud)
    session = chat(crud, agent["id"])
    crud.patch(f"/agents/{agent['id']}", json={"version": 1, "name": "Librarian"}, headers=ALICE)
    assert crud.get(f"/sessions/{session['id']}", headers=ALICE).json()["agent_name"] == "Librarian"
    assert crud.get("/agents", headers=ALICE).json()[0]["chats"] == 1


def test_the_default_agent_is_described_and_can_be_copied(crud: TestClient) -> None:
    default = crud.get("/agents/default", headers=ALICE).json()
    assert default["name"] == "Default agent" and "read" in default["tools"]
    copy = create(crud, name="My default", **{k: default[k] for k in ("instructions", "model", "tools")})
    assert copy["tools"] == default["tools"]


# --- Picking (§2) ---


def test_a_chat_started_with_an_agent_takes_its_model_and_shows_its_name(crud: TestClient) -> None:
    agent = create(crud)
    session = chat(crud, agent["id"])
    assert session["agent_id"] == agent["id"] and session["agent_name"] == "Reader"
    assert session["model"] == "fake/reader-model" and session["agent_deleted"] is False


def test_an_empty_chat_can_switch_agent_but_a_started_one_cannot(tmp_path: Path) -> None:
    client, _ = server(tmp_path, [text_reply("Hi.")])
    with client:
        agent = create(client)
        session = chat(client, None)
        switched = client.patch(f"/sessions/{session['id']}", json={"agent_id": agent["id"]}, headers=ALICE)
        assert switched.status_code == 200, switched.text
        assert switched.json()["agent_name"] == "Reader" and switched.json()["model"] == "fake/reader-model"
        back = client.patch(f"/sessions/{session['id']}", json={"agent_id": None}, headers=ALICE)
        assert back.json()["agent_id"] is None and back.json()["agent_name"] is None
        client.patch(f"/sessions/{session['id']}", json={"agent_id": agent["id"]}, headers=ALICE)
        send(client, session["id"])
        late = client.patch(f"/sessions/{session['id']}", json={"agent_id": None}, headers=ALICE)
        assert late.status_code == 409 and "keeps its agent" in late.json()["detail"]
        assert client.get(f"/sessions/{session['id']}", headers=ALICE).json()["agent_name"] == "Reader"


# --- Enforcement in the run (§3) ---


def test_the_model_sees_only_the_agents_tools_and_its_instructions(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [text_reply("Done.")])
    with client:
        session = chat(client, create(client)["id"])
        send(client, session["id"])

    [context] = provider.contexts
    assert tool_names(context) == ["read"]
    assert context.system_prompt.startswith("You only read files. Never change anything.")
    assert "- ls:" not in context.system_prompt and "- read:" in context.system_prompt
    assert provider.models == ["fake/reader-model"]


def test_a_call_to_a_tool_the_agent_does_not_have_fails_with_a_clear_error(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [call("write", path="x.txt", content="hacked"), text_reply("Sorry.")])
    with client:
        session = chat(client, create(client)["id"])
        events = send(client, session["id"])

    [refused] = tool_results(events)
    assert refused["is_error"] and refused["details"] == {"refused": "not_allowed", "agent": "Reader"}
    text = refused["content"][0]["text"]
    assert "This agent (Reader) can't use write" in text and "Its tools are: read" in text
    # Nothing was written, and the model read the refusal and answered.
    assert not any(tmp_path.rglob("x.txt"))
    assert events[-1]["type"] == "agent_end" and events[-1]["reason"] == "done"
    assert len(provider.contexts) == 2


def test_the_default_agent_still_gets_every_tool(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [text_reply("Hi.")])
    with client:
        send(client, chat(client, None)["id"])
    assert {"read", "write", "edit", "ls", "show_file"} <= set(tool_names(provider.contexts[0]))


def test_an_edit_to_the_agent_applies_from_the_chats_next_run(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        agent = create(client)
        session = chat(client, agent["id"])
        send(client, session["id"])
        edit = {"version": 1, "tools": ["read", "ls"], "instructions": "Read and list."}
        assert client.patch(f"/agents/{agent['id']}", json=edit, headers=ALICE).status_code == 200
        send(client, session["id"], "again")

    assert tool_names(provider.contexts[0]) == ["read"]
    assert tool_names(provider.contexts[1]) == ["read", "ls"]
    assert provider.contexts[1].system_prompt.startswith("Read and list.")


def test_only_the_agents_skills_are_listed(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    for name in ("pdf-tools", "secret-ops"):
        (skills / name).mkdir(parents=True)
        (skills / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Does {name} things.\n---\nBody.")
    client, provider = server(tmp_path, [text_reply("Hi.")], skills_dir=skills)
    with client:
        session = chat(client, create(client, skills=["pdf-tools"])["id"])
        send(client, session["id"])

    prompt = provider.contexts[0].system_prompt
    assert "<name>pdf-tools</name>" in prompt and "secret-ops" not in prompt


def test_a_subagent_of_an_agent_chat_runs_as_the_same_agent_with_no_more_tools(tmp_path: Path) -> None:
    delegate = call("subagent", description="Look", task="Read notes.txt.")
    client, provider = server(tmp_path, [delegate, text_reply("It says hi."), text_reply("Done.")])
    with client:
        agent = create(client, tools=["read", "subagent"])
        session = chat(client, agent["id"])
        send(client, session["id"])

    parent, child, _ = provider.contexts
    # `task` comes with `subagent`, to check on one sent to the background (ADR-055).
    assert tool_names(parent) == ["read", "subagent", "task"]
    assert tool_names(child) == ["read"]
    assert child.system_prompt.startswith("You only read files.")
    [(child_agent,)] = pg.db_rows("SELECT agent_id FROM sessions WHERE parent_session_id = $1", session["id"])
    assert child_agent == agent["id"]


# --- A deleted agent (§2) ---


def test_a_chat_whose_agent_was_deleted_mid_run_finishes_that_run_then_refuses_the_next(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [text_reply("Finished.")])
    provider.hold = frozenset({1})
    with client:
        agent = create(client)
        session = chat(client, agent["id"])
        post = in_background(
            lambda: client.post(f"/sessions/{session['id']}/messages", json={"content": "go"}, headers=ALICE)
        )
        assert provider.waiting.wait(5)
        assert client.delete(f"/agents/{agent['id']}", headers=ALICE).status_code == 204
        assert client.portal is not None
        client.portal.call(provider.gate.set)
        post["thread"].join(10)
        # The run that had started keeps what it read at its start.
        assert run_statuses(session["id"]) == ["done"]

        detail = client.get(f"/sessions/{session['id']}", headers=ALICE).json()
        assert detail["agent_deleted"] is True and detail["agent_name"] == "Reader" and detail["agent_id"] is None
        refused = client.post(f"/sessions/{session['id']}/messages", json={"content": "more"}, headers=ALICE)
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "agent_deleted"
        assert len(provider.contexts) == 1


def test_a_run_queued_before_its_agent_was_deleted_ends_saying_so(tmp_path: Path) -> None:
    api, provider = server(tmp_path, [text_reply("Never.")], embedded_worker=False)
    with api:
        agent = create(api)
        session = chat(api, agent["id"])
        post = in_background(
            lambda: api.post(f"/sessions/{session['id']}/messages", json={"content": "go"}, headers=ALICE)
        )
        wait_for(lambda: run_statuses(session["id"]) == ["queued"])
        assert api.delete(f"/agents/{agent['id']}", headers=ALICE).status_code == 204
        worker, _ = server(tmp_path, [])
        with worker:
            post["thread"].join(10)

    events = sse_events(post["result"].text)
    reply = events[-2]["message"]
    assert reply["role"] == "assistant" and "agent (Reader) was deleted" in reply["error_message"]
    assert provider.contexts == []


# --- Describe it (§4) ---


def draft_reply(**arguments: object) -> AssistantMessage:
    """The drafter's answer: one `draft_agent` call."""
    return tool_reply(ToolCall(id="d1", name="draft_agent", arguments=arguments))


def test_a_draft_keeps_only_picks_that_exist_and_saves_nothing(tmp_path: Path) -> None:
    drafted = draft_reply(
        name="  Release\nnotes  writer ",
        description="Writes release notes.",
        instructions="Read the changelog and write notes.",
        tools=["read", "teleport", "task", "read"],
        skills=["ghost"],
        mcp_servers=["someone-elses"],
    )
    client, provider = server(tmp_path, [drafted])
    with client:
        response = client.post(
            "/agents/draft", json={"description": "Write release notes from the changelog."}, headers=ALICE
        )
        assert response.status_code == 200, response.text
        assert client.get("/agents", headers=ALICE).json() == []

    draft = response.json()
    assert draft["name"] == "Release notes writer"
    assert draft["tools"] == ["read"] and draft["skills"] == [] and draft["mcp_servers"] == []
    # The model was shown what exists, and asked to pick only what the work needs.
    [context] = provider.contexts
    assert "- read: Read file contents" in context.messages[0].content
    assert "least privilege" in context.system_prompt


def test_a_model_that_answers_without_a_draft_is_a_502_that_says_what_to_do(tmp_path: Path) -> None:
    no_draft = AssistantMessage(provider="fake", model="fake", content=[TextContent(text="Sure! Here's an agent...")])
    client, _ = server(tmp_path, [no_draft])
    with client:
        response = client.post("/agents/draft", json={"description": "Something that reads files."}, headers=ALICE)
    assert response.status_code == 502 and "start blank" in response.json()["detail"]


def test_a_too_short_description_is_refused_before_any_model_call(tmp_path: Path) -> None:
    client, provider = server(tmp_path, [])
    with client:
        assert client.post("/agents/draft", json={"description": "hi"}, headers=ALICE).status_code == 422
    assert provider.contexts == []
