"""A chat's frozen system prompt (ADR-099): built on its first run, then sent as the same bytes on every later run.

The system prompt sits near the start of every request, so a change to it makes the provider re-read the whole chat
at full price (ADR-053). Memories, skills, project files and an agent's instructions can all change while a chat is
open; none of them rebuilds the prompt. Only what already changes the request near its start does: a compaction
(the messages are rewritten), a model switch (another model has no cache of it) or a change of the tools the prompt
lists (the tool list, which comes first, changed too). `prompt_key` names exactly those.
"""

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from pydantic import BaseModel

from agentspace.agent.events import ContextFileNote
from agentspace.agent.messages import AgentMessage, CompactionSummaryMessage

log = logging.getLogger(__name__)


class FrozenPrompt(BaseModel):
    """A system prompt as a chat's runs send it, and what it was built for."""

    key: str
    """`prompt_key` of the run that built it."""
    text: str
    context_files: list[ContextFileNote] = []
    """The project files in `text`, so a run that reuses it tells the UI what the agent follows."""


# TS: like an interface — any class with these two methods fits, no "implements" needed.
class PromptStore(Protocol):
    """Where one chat keeps its frozen prompt."""

    async def load(self) -> FrozenPrompt | None:
        """The chat's frozen prompt, or None before its first run."""
        ...

    async def save(self, prompt: FrozenPrompt) -> None:
        """Keep `prompt` as the chat's frozen prompt, replacing any earlier one."""
        ...


def prompt_key(model: str, tool_names: Sequence[str], messages: Sequence[AgentMessage]) -> str:
    """What a run's prompt is built for: the model, the tools it lists, and the latest compaction in `messages`."""
    # TS: `next(gen, None)` is like `arr.findLast(...) ?? null`.
    summary = next((m for m in reversed(messages) if isinstance(m, CompactionSummaryMessage)), None)
    parts = [model, list(tool_names), summary.timestamp if summary else None]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


# What `frozen_prompt` calls to build a new prompt: its text and the context files in it.
type BuildPrompt = Callable[[], Awaitable[tuple[str, list[ContextFileNote]]]]


async def frozen_prompt(store: PromptStore | None, key: str, build: BuildPrompt) -> FrozenPrompt:
    """The chat's frozen prompt if it was built for `key`; else a new one from `build`, saved for the next runs.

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
            return saved
    text, context_files = await build()
    prompt = FrozenPrompt(key=key, text=text, context_files=context_files)
    if store is not None:
        try:
            await store.save(prompt)
        except Exception:
            log.exception("Saving the frozen system prompt failed; the next run builds it again")
    return prompt
