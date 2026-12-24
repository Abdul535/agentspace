"""Context files (ADR-041): the workspace's AGENTS.md and CLAUDE.md, read through `Workspace` with a size cap."""

from pathlib import Path

import pytest

from agentspace.agent.context_files import ContextFile, load_context_files
from agentspace.agent.tool import ToolError
from agentspace.workspace import MAX_WHOLE_FILE_BYTES
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio


async def test_agents_md_at_the_workspace_root_is_loaded(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Use tabs.\n")
    assert await load_context_files(LocalWorkspace(tmp_path)) == [
        ContextFile(path="AGENTS.md", status="loaded", text="Use tabs.")
    ]


async def test_nothing_is_loaded_without_files_or_from_an_empty_file_or_a_folder(tmp_path: Path) -> None:
    assert await load_context_files(LocalWorkspace(tmp_path)) == []
    (tmp_path / "AGENTS.md").write_text("  \n\n")
    (tmp_path / "CLAUDE.md").mkdir()
    assert await load_context_files(LocalWorkspace(tmp_path)) == []


async def test_both_files_load_unless_claude_md_repeats_agents_md(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Use tabs.")
    (tmp_path / "CLAUDE.md").write_text("Talk like a pirate.")
    assert [f.text for f in await load_context_files(LocalWorkspace(tmp_path))] == ["Use tabs.", "Talk like a pirate."]

    (tmp_path / "CLAUDE.md").unlink()
    (tmp_path / "CLAUDE.md").symlink_to(tmp_path / "AGENTS.md")
    assert [f.path for f in await load_context_files(LocalWorkspace(tmp_path))] == ["AGENTS.md"]


@pytest.mark.parametrize(
    "data",
    [b"\x89PNG\r\n\x1a\n\x00\x00", b"caf\xe9 au lait", b"ok\x00ok"],
    ids=["binary", "latin-1", "nul-byte"],
)
async def test_a_file_that_is_not_utf8_text_is_skipped_with_a_reason(tmp_path: Path, data: bytes) -> None:
    (tmp_path / "AGENTS.md").write_bytes(data)
    (tmp_path / "CLAUDE.md").write_text("Still here.")
    agents, claude = await load_context_files(LocalWorkspace(tmp_path))
    assert agents == ContextFile(path="AGENTS.md", status="skipped", reason="not UTF-8 text")
    assert claude.text == "Still here."


async def test_a_leading_bom_is_dropped(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_bytes("﻿Use tabs.".encode())
    assert [f.text for f in await load_context_files(LocalWorkspace(tmp_path))] == ["Use tabs."]


async def test_a_huge_file_is_cut_on_a_character_with_a_note_and_the_next_file_is_skipped(tmp_path: Path) -> None:
    # "é" is two bytes, so a cut at an odd byte count would land inside a character.
    (tmp_path / "AGENTS.md").write_text("é" * 100_000)
    (tmp_path / "CLAUDE.md").write_text("Never read.")
    agents, claude = await load_context_files(LocalWorkspace(tmp_path), max_bytes=1001)

    assert (agents.status, agents.reason) == ("cut", "only the first 1 KB is used")
    kept, note = agents.text.split("\n\n")
    assert kept == "é" * 500
    assert note == "[AGENTS.md is 195 KB; only the first 1 KB is shown. Read the file for the rest.]"
    assert claude == ContextFile(path="CLAUDE.md", status="skipped", reason="over the 1 KB limit for context files")


async def test_two_files_share_one_budget(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("a" * 600)
    (tmp_path / "CLAUDE.md").write_text("b" * 600)
    agents, claude = await load_context_files(LocalWorkspace(tmp_path), max_bytes=1000)
    assert agents == ContextFile(path="AGENTS.md", status="loaded", text="a" * 600)
    assert claude.status == "cut" and claude.text.startswith("b" * 400 + "\n\n[CLAUDE.md is 1 KB;")


class BrokenWorkspace(LocalWorkspace):
    """A workspace whose reads fail, as a sandbox the vendor can't reach does."""

    async def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Fail like `SandboxWorkspace` does when the vendor call fails."""
        raise ToolError("The sandbox failed (download file): DaytonaError. Try again.")


async def test_a_file_that_cannot_be_read_is_skipped_and_the_run_goes_on(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Use tabs.")
    assert await load_context_files(BrokenWorkspace(tmp_path)) == [
        ContextFile(path="AGENTS.md", status="skipped", reason="couldn't be read")
    ]


class UnreachableWorkspace(LocalWorkspace):
    """A workspace that can't even be looked at, as a sandbox that won't start."""

    async def stat(self, path: str) -> None:
        """Fail like `SandboxWorkspace` does when the sandbox can't be opened."""
        raise ToolError("The sandbox failed (start sandbox): DaytonaError. Try again.")


async def test_an_unreachable_workspace_gives_no_context_files(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("Use tabs.")
    assert await load_context_files(UnreachableWorkspace(tmp_path)) == []


async def test_a_context_file_too_big_to_read_is_skipped_unread(tmp_path: Path) -> None:
    # Sparse: big on paper. Read whole, it would cost the server its size in memory on every run.
    with (tmp_path / "AGENTS.md").open("wb") as f:
        f.truncate(MAX_WHOLE_FILE_BYTES + 1)
    assert await load_context_files(LocalWorkspace(tmp_path)) == [
        ContextFile(path="AGENTS.md", status="skipped", reason="too big to read (10 MB)")
    ]
