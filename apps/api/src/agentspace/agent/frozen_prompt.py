"""A chat's frozen system prompt (ADR-099): built on its first run, then sent as the same bytes on every later run.

The system prompt sits near the start of every request, so a change to it makes the provider re-read the whole chat
at full price (ADR-053). Memories, skills, project files and an agent's instructions can all change while a chat is
open; none of them rebuilds the prompt. Only what already changes the request near its start does: a compaction
(the messages are rewritten), a model switch (another model has no cache of it) or a change of the tools the prompt
lists (the tool list, which comes first, changed too). `prompt_key` names exactly those. What changed meanwhile
reaches the chat as a note on its next message instead (`prompt_changes`, ADR-100).
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from pydantic import BaseModel, Field

from agentspace.agent.events import ContextFileNote
from agentspace.agent.messages import AgentMessage, CompactionSummaryMessage, PromptState

log = logging.getLogger(__name__)


class FrozenPrompt(BaseModel):
    """A system prompt as a chat's runs send it, and what it was built for."""

    # TS: `Field(default_factory=...)` is a default computed per instance, like `id = crypto.randomUUID()`.
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    """Names this build: prompt-change notes say which prompt they update (ADR-100)."""
    key: str
    """`prompt_key` of the run that built it."""
    text: str
    context_files: list[ContextFileNote] = []
    """The project files in `text`, so a run that reuses it tells the UI what the agent follows."""
    state: PromptState = PromptState()
    """What the agent knows after reading `text`, for working out what changed since (ADR-100)."""
    at: int = 0
    """The transcript position the prompt was built at: messages from here on came after it."""


# TS: like an interface — any class with these two methods fits, no "implements" needed.
class PromptStore(Protocol):
    """Where one chat keeps its frozen prompt."""

    async def load(self) -> FrozenPrompt | None:
        """The chat's frozen prompt, or None before its first run."""
        ...

    async def save(self, prompt: FrozenPrompt) -> None:
        """Keep `prompt` as the chat's frozen prompt, replacing any earlier one."""
        ...


FORMAT = 2
"""Bumped when what a saved prompt holds changes, so prompts saved in the old shape are built again once."""


def prompt_key(model: str, tool_names: Sequence[str], messages: Sequence[AgentMessage]) -> str:
    """What a run's prompt is built for: the model, the tools it lists, and the latest compaction in `messages`."""
    # TS: `next(gen, None)` is like `arr.findLast(...) ?? null`.
    summary = next((m for m in reversed(messages) if isinstance(m, CompactionSummaryMessage)), None)
    parts = [FORMAT, model, list(tool_names), summary.timestamp if summary else None]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


# What `frozen_prompt` calls to build a new prompt: its text, the context files in it and what the agent learns.
type BuildPrompt = Callable[[], Awaitable[tuple[str, list[ContextFileNote], PromptState]]]


async def frozen_prompt(
    store: PromptStore | None, key: str, build: BuildPrompt, *, at: int = 0
) -> tuple[FrozenPrompt, bool]:
    """The chat's frozen prompt if it was built for `key`; else a new one from `build`, saved for the next runs, as
    built at transcript position `at`. The flag says whether it was built just now.

    Without a store every run builds its own. A store that fails to load or save never fails the run: the run builds
    or keeps its prompt as usual and only the prompt cache misses.
    """
    if store is not None:
        try:
            saved = await store.load()
        except Exception:
            log.exception("Loading the frozen system prompt failed; building a new one")
            saved = None
        if saved is not None and saved.key == key:
            return saved, False
    text, context_files, state = await build()
    prompt = FrozenPrompt(key=key, text=text, context_files=context_files, state=state, at=at)
    if store is not None:
        try:
            await store.save(prompt)
        except Exception:
            log.exception("Saving the frozen system prompt failed; the next run builds it again")
    return prompt, True
