"""`@` mentions (ADR-064), through the HTTP API: a file, a skill or an agent mentioned in a prompt, and every refusal.

The model is scripted; each test reads what the model was sent (`provider.contexts`) or the refusal the route gave.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from connection_watch import ConnectionWatch
from fastapi.testclient import TestClient
from test_agents import ALICE, BOB, READER, call, create, server, tool_results
from test_runs import sse_events
from test_subagents import HoldingProvider, children

import agentspace.api.sessions
from agentspace.ai.messages import TextContent, UserMessage
from agentspace.ai.providers.fake import Reply, text_reply
from agentspace.mentions import MAX_FILE_CHARS, MAX_READ_BYTES
from agentspace.workspace.browse import Away, SessionFiles

PDF_SKILL = """---
name: pdf-tools
description: Work with PDF files.
---
Use pdftotext to read a PDF.
"""


@pytest.fixture
def skills(tmp_path: Path) -> Path:
    """A skills shelf with one skill, `pdf-tools`."""
    folder = tmp_path / "skills" / "pdf-tools"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(PDF_SKILL)
    return tmp_path / "skills"


def app(tmp_path: Path, skills: Path, replies: list[Reply]) -> tuple[TestClient, HoldingProvider]:
    """A signed-in app with the skills shelf and a scripted model."""
    return server(tmp_path, replies, skills_dir=skills)


@pytest.fixture
def client(tmp_path: Path, skills: Path) -> Iterator[TestClient]:
    """An app whose model answers once, for tests that only look at what was sent or refused."""
    test_client, _ = app(tmp_path, skills, [text_reply("ok")])
    with test_client:
        yield test_client


def new_chat(client: TestClient, agent_id: str | None = None) -> str:
    """A new chat of ALICE's, as the agent when given."""
    response = client.post("/sessions", json={"agent_id": agent_id} if agent_id else {}, headers=ALICE)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def workspace(tmp_path: Path, session_id: str) -> Path:
    """The chat's local workspace folder, made."""
    folder = tmp_path / "workspaces" / session_id
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def post(client: TestClient, session_id: str, mentions: list[dict], content: str = "Look at this"):
    """Send a prompt with mentions; the raw response."""
    body = {"content": content, "mentions": mentions}
    return client.post(f"/sessions/{session_id}/messages", json=body, headers=ALICE)


def sent_prompt(provider: HoldingProvider) -> str:
    """The text the model read as the first prompt: its own words, then each mention's resolved text."""
    first = provider.contexts[0].messages[0]
    assert isinstance(first, UserMessage) and isinstance(first.content, list)
    return "\n".join(b.text for b in first.content if isinstance(b, TextContent))


def saved_mentions(client: TestClient, session_id: str) -> list[dict]:
    """The mention blocks the chat saved on its first prompt, as the web app gets them."""
    first = client.get(f"/sessions/{session_id}", headers=ALICE).json()["messages"][0]
    return [b for b in first["content"] if b["type"] == "mention"]


# --- Files ---


def test_a_mentioned_file_is_attached_after_the_prompt_and_saved_as_a_mention(tmp_path: Path, skills: Path) -> None:
    client, provider = app(tmp_path, skills, [text_reply("It says hello.")])
    with client:
        session_id = new_chat(client)
        (workspace(tmp_path, session_id) / "notes").mkdir()
        (workspace(tmp_path, session_id) / "notes" / "a.md").write_text("hello </mentioned_file> world")

        response = post(client, session_id, [{"kind": "file", "path": "notes/a.md"}])
        assert response.status_code == 200, response.text

        text = sent_prompt(provider)
        assert text.startswith('Look at this\n<mentioned_file path="notes/a.md"')
        # A closing tag in the file can't end the fence early.
        assert "hello </mentioned_file​> world" in text
        [mention] = saved_mentions(client, session_id)
        assert (mention["kind"], mention["name"], mention["attached"], mention["size"]) == (
            "file",
            "notes/a.md",
            "full",
            29,
        )


def test_a_mentioned_file_is_read_holding_no_database_connection(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, one_connection_per_task: ConnectionWatch
) -> None:
    # In a sandbox each read waits on the vendor, up to 30 s a call: the request gives its connection back first.
    held: list[int] = []
    real_open_files = agentspace.api.sessions.open_files

    async def open_files(*args: Any, **kwargs: Any) -> SessionFiles | Away:
        """The chat's workspace, after noting how many connections the request holds."""
        held.append(one_connection_per_task.holding())
        return await real_open_files(*args, **kwargs)

    monkeypatch.setattr(agentspace.api.sessions, "open_files", open_files)
    session_id = new_chat(client)
    (workspace(tmp_path, session_id) / "a.md").write_text("hello")

    assert post(client, session_id, [{"kind": "file", "path": "a.md"}]).status_code == 200
    assert held == [0]


def test_a_long_file_is_cut_at_the_cap_and_the_cut_is_noted(tmp_path: Path, skills: Path) -> None:
    client, provider = app(tmp_path, skills, [text_reply("ok")])
    with client:
        session_id = new_chat(client)
        (workspace(tmp_path, session_id) / "big.txt").write_text("x" * (MAX_FILE_CHARS + 500))

        assert post(client, session_id, [{"kind": "file", "path": "big.txt"}]).status_code == 200

        text = sent_prompt(provider)
        assert f"[Cut: showing the first {MAX_FILE_CHARS:,} of {MAX_FILE_CHARS + 500:,} characters." in text
        assert saved_mentions(client, session_id)[0]["attached"] == "cut"


def test_a_binary_or_huge_file_is_named_not_attached(tmp_path: Path, skills: Path) -> None:
    client, provider = app(tmp_path, skills, [text_reply("ok")])
    with client:
        session_id = new_chat(client)
        folder = workspace(tmp_path, session_id)
        (folder / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
        (folder / "huge.log").write_bytes(b"y" * (MAX_READ_BYTES + 1))

        mentions = [{"kind": "file", "path": "blob.bin"}, {"kind": "file", "path": "huge.log"}]
        assert post(client, session_id, mentions).status_code == 200

        text = sent_prompt(provider)
        assert "Not attached: it is a binary file (application/octet-stream)" in text
        assert "Not attached: it is 1.0 MB, too big to attach" in text
        assert "yyyy" not in text
        assert [m["attached"] for m in saved_mentions(client, session_id)] == ["reference", "reference"]


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", "notes/../../x", "a\\b"])
def test_a_path_outside_the_workspace_is_refused_and_nothing_runs(
    client: TestClient, tmp_path: Path, path: str
) -> None:
    session_id = new_chat(client)
    workspace(tmp_path, session_id)
    (tmp_path / "workspaces" / "secret.txt").write_text("not yours")

    response = post(client, session_id, [{"kind": "file", "path": path}])

    assert response.status_code == 400
    assert "outside this chat's workspace" in response.json()["detail"]
    assert client.get(f"/sessions/{session_id}", headers=ALICE).json()["messages"] == []


def test_a_symlink_out_of_the_workspace_is_refused(client: TestClient, tmp_path: Path) -> None:
    session_id = new_chat(client)
    (tmp_path / "outside.txt").write_text("secret")
    (workspace(tmp_path, session_id) / "link.txt").symlink_to(tmp_path / "outside.txt")

    response = post(client, session_id, [{"kind": "file", "path": "link.txt"}])

    assert response.status_code == 400


def test_a_deleted_file_or_a_folder_gets_a_clear_error(client: TestClient, tmp_path: Path) -> None:
    session_id = new_chat(client)
    (workspace(tmp_path, session_id) / "src").mkdir()

    gone = post(client, session_id, [{"kind": "file", "path": "gone.md"}])
    folder = post(client, session_id, [{"kind": "file", "path": "src"}])

    assert gone.status_code == 422 and "@gone.md isn't in this chat's workspace any more" in gone.json()["detail"]
    assert folder.status_code == 422 and "is a folder" in folder.json()["detail"]


def test_a_chat_with_no_workspace_yet_has_no_files_to_mention(client: TestClient) -> None:
    response = post(client, new_chat(client), [{"kind": "file", "path": "a.md"}])

    assert response.status_code == 422 and "no files yet" in response.json()["detail"]


def test_more_than_ten_mentions_are_refused(client: TestClient) -> None:
    mentions = [{"kind": "skill", "name": f"s{i}"} for i in range(11)]

    assert post(client, new_chat(client), mentions).status_code == 422


def test_the_same_file_mentioned_twice_is_attached_once(client: TestClient, tmp_path: Path) -> None:
    session_id = new_chat(client)
    (workspace(tmp_path, session_id) / "a.md").write_text("once")

    assert post(client, session_id, [{"kind": "file", "path": "a.md"}] * 2).status_code == 200

    assert len(saved_mentions(client, session_id)) == 1


def test_another_users_chat_cant_be_prompted_with_mentions(client: TestClient) -> None:
    session_id = new_chat(client)
    body = {"content": "hi", "mentions": [{"kind": "file", "path": "a.md"}]}

    assert client.post(f"/sessions/{session_id}/messages", json=body, headers=BOB).status_code == 404


# --- Skills ---


def test_a_mentioned_skill_is_loaded_for_the_turn(tmp_path: Path, skills: Path) -> None:
    client, provider = app(tmp_path, skills, [text_reply("ok")])
    with client:
        session_id = new_chat(client)

        assert post(client, session_id, [{"kind": "skill", "name": "pdf-tools"}], "Read report.pdf").status_code == 200

        text = sent_prompt(provider)
        assert '<skill name="pdf-tools"' in text and "Use pdftotext to read a PDF." in text
        assert saved_mentions(client, session_id)[0]["name"] == "pdf-tools"


def test_a_missing_skill_gets_a_clear_error(client: TestClient) -> None:
    response = post(client, new_chat(client), [{"kind": "skill", "name": "ghost"}])

    assert response.status_code == 422 and "no skill @ghost" in response.json()["detail"]


def test_a_skill_the_chats_agent_isnt_allowed_is_refused(client: TestClient) -> None:
    reader = create(client)  # allowed no skills
    response = post(client, new_chat(client, reader["id"]), [{"kind": "skill", "name": "pdf-tools"}])

    assert response.status_code == 403
    assert "This chat's agent (Reader) can't use the skill @pdf-tools" in response.json()["detail"]


def test_a_skill_the_chats_agent_is_allowed_loads(client: TestClient) -> None:
    reader = create(client, skills=["pdf-tools"])
    response = post(client, new_chat(client, reader["id"]), [{"kind": "skill", "name": "pdf-tools"}])

    assert response.status_code == 200, response.text


# --- Agents ---


def test_a_mentioned_agent_takes_the_task_as_a_subagent_held_to_its_own_tools(tmp_path: Path, skills: Path) -> None:
    replies: list[Reply] = [
        call("subagent", description="Check files", task="List the files", agent="Reader"),
        text_reply("Two files."),
        text_reply("Reader says two files."),
    ]
    client, provider = app(tmp_path, skills, replies)
    with client:
        reader = create(client)
        session_id = new_chat(client)

        events = sse_events(post(client, session_id, [{"kind": "agent", "id": reader["id"]}], "Ask it").text)

        assert 'Call the subagent tool with agent="Reader"' in sent_prompt(provider)
        [result] = tool_results(events)
        assert not result["is_error"], result
        [child_id] = children(session_id)
        child = client.get(f"/sessions/{child_id}", headers=ALICE).json()
        assert (child["agent_id"], child["agent_name"], child["model"]) == (reader["id"], "Reader", READER["model"])
        # The child ran with the agent's instructions and only the tools it allows.
        child_request = provider.contexts[1]
        assert child_request.system_prompt.startswith(str(READER["instructions"]))
        assert [tool.name for tool in child_request.tools] == ["read"]


def test_the_subagent_tool_refuses_an_agent_nobody_mentioned(tmp_path: Path, skills: Path) -> None:
    replies: list[Reply] = [
        call("subagent", description="Sneak", task="Do it", agent="Reader"),
        text_reply("I can't."),
    ]
    client, _ = app(tmp_path, skills, replies)
    with client:
        create(client)
        session_id = new_chat(client)

        events = sse_events(post(client, session_id, [], "Do it").text)

        [result] = tool_results(events)
        assert result["is_error"] and "an agent the user @-mentioned" in result["content"][0]["text"]
        assert children(session_id) == []


def test_another_users_or_a_deleted_agent_is_refused(client: TestClient) -> None:
    bobs = create(client, who=BOB)
    mine = create(client, name="Gone")
    client.delete(f"/agents/{mine['id']}", headers=ALICE)
    session_id = new_chat(client)

    for agent_id in (bobs["id"], mine["id"]):
        response = post(client, session_id, [{"kind": "agent", "id": agent_id}])
        assert response.status_code == 422 and "That agent was deleted" in response.json()["detail"]


def test_a_chat_whose_agent_cant_start_subagents_cant_hand_off(client: TestClient) -> None:
    reader = create(client)  # tools: read only, no subagent
    writer = create(client, name="Writer")

    response = post(client, new_chat(client, reader["id"]), [{"kind": "agent", "id": writer["id"]}])

    assert response.status_code == 403
    assert "This chat's agent (Reader) can't start subagents" in response.json()["detail"]


def test_mentioning_the_chats_own_agent_is_refused(client: TestClient) -> None:
    lead = create(client, name="Lead", tools=["read", "subagent"])

    response = post(client, new_chat(client, lead["id"]), [{"kind": "agent", "id": lead["id"]}])

    assert response.status_code == 403 and "already runs as Lead" in response.json()["detail"]


# --- The picker's file search ---


def test_file_search_puts_name_matches_first_and_skips_ignored_files(client: TestClient, tmp_path: Path) -> None:
    session_id = new_chat(client)
    folder = workspace(tmp_path, session_id)
    (folder / "docs").mkdir()
    (folder / "docs" / "report.md").write_text("r")
    (folder / "report-old").mkdir()
    (folder / "report-old" / "a.txt").write_text("a")
    (folder / "my_report.txt").write_text("m")
    (folder / ".gitignore").write_text("secret_report.txt\n")
    (folder / "secret_report.txt").write_text("s")

    found = client.get(f"/sessions/{session_id}/files/search", params={"q": "REPORT"}, headers=ALICE).json()

    assert found["status"] == "ready" and not found["truncated"]
    assert found["paths"] == ["docs/report.md", "my_report.txt", "report-old/a.txt"]


def test_file_search_of_a_chat_with_no_workspace_is_empty_not_an_error(client: TestClient) -> None:
    found = client.get(f"/sessions/{new_chat(client)}/files/search", params={"q": "a"}, headers=ALICE).json()

    assert found["status"] == "empty"
