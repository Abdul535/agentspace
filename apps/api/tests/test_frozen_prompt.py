"""A chat's frozen system prompt (ADR-099): its later runs send the first run's bytes, until the key changes.

Run tests go through the API and its embedded worker with a scripted provider, as the memory tests do.
"""

from pathlib import Path

import pytest
from test_agents import ALICE, chat, create
from test_memory import FACT, add, app, new_chat, send, services_of

from agentspace.agent.events import ContextFileNote
from agentspace.agent.frozen_prompt import FrozenPrompt, frozen_prompt, prompt_key
from agentspace.agent.messages import CompactionSummaryMessage, PromptState
from agentspace.ai.messages import UserMessage
from agentspace.ai.providers.fake import text_reply


class MemoryStore:
    """A `PromptStore` in memory that counts its calls, and fails them when told to."""

    def __init__(self, saved: FrozenPrompt | None = None, *, broken: bool = False) -> None:
        self.saved, self.broken, self.saves = saved, broken, 0

    async def load(self) -> FrozenPrompt | None:
        if self.broken:
            raise ConnectionError("database blinked")
        return self.saved

    async def save(self, prompt: FrozenPrompt) -> None:
        if self.broken:
            raise ConnectionError("database blinked")
        self.saved, self.saves = prompt, self.saves + 1


class Builder:
    """A `BuildPrompt` that returns `text` and counts its calls."""

    def __init__(self, text: str) -> None:
        self.text, self.calls = text, 0

    async def __call__(self) -> tuple[str, list[ContextFileNote], PromptState]:
        self.calls += 1
        return self.text, [ContextFileNote(path="AGENTS.md", status="loaded")], PromptState(instructions="i")


# --- The key and the reuse rule ---


def test_the_key_changes_with_the_model_the_listed_tools_and_a_compaction_and_nothing_else() -> None:
    chat = [UserMessage(content="hi")]
    base = prompt_key("anthropic/claude-haiku-5.5", ["read", "bash"], chat)
    assert prompt_key("anthropic/claude-haiku-5.5", ["read", "bash"], [*chat, UserMessage(content="more")]) == base
    assert prompt_key("openai/gpt-5-mini", ["read", "bash"], chat) != base
    assert prompt_key("anthropic/claude-haiku-5.5", ["read", "bash", "ls"], chat) != base
    compacted = [CompactionSummaryMessage(summary="s", kept=0, tokens_before=9, timestamp=1), *chat]
    assert prompt_key("anthropic/claude-haiku-5.5", ["read", "bash"], compacted) != base
    again = [CompactionSummaryMessage(summary="t", kept=0, tokens_before=9, timestamp=2), *chat]
    assert prompt_key("anthropic/claude-haiku-5.5", ["read", "bash"], again) != prompt_key(
        "anthropic/claude-haiku-5.5", ["read", "bash"], compacted
    )


@pytest.mark.anyio
async def test_a_saved_prompt_for_the_same_key_is_reused_without_building() -> None:
    store = MemoryStore(FrozenPrompt(key="k", text="old"))
    build = Builder("new")
    prompt, built = await frozen_prompt(store, "k", build)
    assert prompt.text == "old" and not built
    assert build.calls == 0 and store.saves == 0


@pytest.mark.anyio
async def test_another_key_builds_and_saves_a_new_prompt() -> None:
    store = MemoryStore(FrozenPrompt(key="k", text="old"))
    prompt, built = await frozen_prompt(store, "k2", Builder("new"), at=7)
    assert built and prompt.text == "new" and store.saved == prompt and store.saves == 1
    assert prompt.at == 7 and prompt.state.instructions == "i"


@pytest.mark.anyio
async def test_a_store_that_fails_never_fails_the_run() -> None:
    prompt, _ = await frozen_prompt(MemoryStore(broken=True), "k", Builder("built"))
    assert prompt.text == "built" and prompt.context_files[0].path == "AGENTS.md"


# --- Through the app ---


def test_memories_and_project_files_changed_mid_chat_leave_the_prompt_as_it_was(tmp_path: Path) -> None:
    client, provider = app(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        picked = add(client)
        session_id = new_chat(client)
        send(client, session_id, "first")
        # Everything that used to rebuild the prompt between runs:
        add(client, "Added between the runs.")
        client.patch(f"/memories/{picked['id']}", json={"version": 1, "content": "Prefers Go."}, headers=ALICE)
        workspace = services_of(client).settings.workspaces_dir / session_id
        (workspace / "AGENTS.md").write_text("Always answer in French.")
        send(client, session_id, "second")
    first, second = (c.system_prompt for c in provider.contexts)
    assert first == second and FACT in second and "French" not in second


def test_a_new_chat_builds_its_own_prompt_from_what_is_saved_now(tmp_path: Path) -> None:
    client, provider = app(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        send(client, new_chat(client), "first")
        add(client)
        send(client, new_chat(client), "second")
    assert FACT not in provider.contexts[0].system_prompt and FACT in provider.contexts[1].system_prompt


def test_an_edit_to_the_agents_instructions_alone_keeps_the_chats_prompt(tmp_path: Path) -> None:
    client, provider = app(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        agent = create(client)
        session = chat(client, agent["id"])
        send(client, session["id"])
        edit = {"version": 1, "instructions": "Read and list."}
        assert client.patch(f"/agents/{agent['id']}", json=edit, headers=ALICE).status_code == 200
        send(client, session["id"], "again")
    first, second = (c.system_prompt for c in provider.contexts)
    assert first == second and second.startswith("You only read files.")


def test_switching_the_model_builds_a_new_prompt(tmp_path: Path) -> None:
    client, provider = app(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        session_id = new_chat(client)
        send(client, session_id, "first")
        add(client)
        patched = client.patch(f"/sessions/{session_id}", json={"model": "openai/gpt-5-mini"}, headers=ALICE)
        assert patched.status_code == 200, patched.text
        send(client, session_id, "second")
    first, second = (c.system_prompt for c in provider.contexts)
    assert "Model: openai/gpt-5-mini" in second and FACT in second and FACT not in first


def test_a_reused_prompt_still_tells_the_ui_which_project_files_the_agent_follows(tmp_path: Path) -> None:
    client, _ = app(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        session_id = new_chat(client)
        workspace = services_of(client).settings.workspaces_dir / session_id
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "AGENTS.md").write_text("Use uv.")
        send(client, session_id, "first")
        (workspace / "AGENTS.md").unlink()
        events = send(client, session_id, "second")
    [files] = [e["files"] for e in events if e["type"] == "context_files"]
    assert [f["path"] for f in files] == ["AGENTS.md"]


def test_a_branch_reuses_its_sources_frozen_prompt(tmp_path: Path) -> None:
    client, provider = app(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        session_id = new_chat(client)
        send(client, session_id, "first")
        add(client)
        branch = client.post(f"/sessions/{session_id}/branches", json={"keep": 2}, headers=ALICE)
        assert branch.status_code == 201, branch.text
        send(client, branch.json()["id"], "second")
    first, second = (c.system_prompt for c in provider.contexts)
    assert first == second and FACT not in second


def test_a_chat_whose_prompt_cannot_be_saved_still_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(self: object, prompt: object) -> None:
        raise ConnectionError("database blinked")

    monkeypatch.setattr("agentspace.session.prompts.SessionPrompts.save", broken)
    client, provider = app(tmp_path, [text_reply("One."), text_reply("Two.")])
    with client:
        session_id = new_chat(client)
        assert send(client, session_id, "first")[-1]["reason"] == "done"
        assert send(client, session_id, "second")[-1]["reason"] == "done"
    assert len(provider.contexts) == 2
