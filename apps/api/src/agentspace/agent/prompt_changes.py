"""Telling an open chat what changed since its system prompt was frozen (ADR-100), after Hermes' `memory_delta.py`.

A chat's system prompt is built once and sent as the same bytes (ADR-099), so a memory edited on the Memory page, a
skill saved, an agent's instructions edited or an AGENTS.md changed would never reach it. Instead the next message
carries a note listing only what changed. The note is a transcript message, so later requests send it as the same
bytes too, and what the agent knows is worked out from the transcript each time: the frozen prompt's `PromptState`,
then the notes and the agent's own `memory` writes after it. An undone note is gone from the transcript, so the next
message tells it again.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass

from agentspace.agent.context_files import ContextFile, file_block
from agentspace.agent.messages import (
    AgentMessage,
    PromptChange,
    PromptChangeMessage,
    PromptState,
    RecalledMemory,
)
from agentspace.agent.skills import Skill, format_skill_entry
from agentspace.ai.messages import ToolResultMessage
from agentspace.memory.recall import LAYER_LABELS, escape

HEAD = (
    "(From the app, not a request.) Some of what your system prompt says changed after this chat began. "
    "Each line below is how it reads now, and replaces what the prompt says about it. "
    # Seen live: told of a memory the user edited, the model saved it again "to confirm", rewording the user's text.
    "These changes are already saved: don't save, merge or reword them with a tool, just work from them."
)
"""How a note starts; the user's message, if any, comes before it in the same message."""


@dataclass(frozen=True)
class PromptInputs:
    """What a system prompt is built from that can change while a chat is open, as the prompt shows it."""

    instructions: str
    memories: Sequence[RecalledMemory]
    skills: Sequence[Skill]
    """The skills the prompt lists: none when the model has no tool to read them with."""
    context_files: Sequence[ContextFile]


def fingerprint(text: str) -> str:
    """A short hash of `text`: what a `PromptState` keeps instead of whole skills and files."""
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def state_of(inputs: PromptInputs) -> PromptState:
    """What the agent knows after reading a prompt built from `inputs`."""
    return PromptState(
        instructions=fingerprint(inputs.instructions),
        # Memories whole, so a note about a forgotten one can still say which it was.
        memories={m.id: m.content for m in inputs.memories},
        skills={s.name: fingerprint(format_skill_entry(s)) for s in inputs.skills},
        context_files={f.path: fingerprint(f.text) for f in inputs.context_files if f.status != "skipped"},
    )


def known_state(base: PromptState, prompt_id: str, later: Sequence[AgentMessage]) -> PromptState:
    """What the agent knows now: `base` (its frozen prompt's), then the messages that came `later` than the prompt.

    A note for this prompt replaces the state; the agent's own successful `memory` writes update it, since the
    tool's result already told the agent, so no note repeats them.
    """
    known = base.model_copy(deep=True)
    for message in later:
        if isinstance(message, PromptChangeMessage) and message.prompt_id == prompt_id:
            known = message.state.model_copy(deep=True)
        elif isinstance(message, ToolResultMessage) and message.tool_name == "memory" and not message.is_error:
            apply_own_write(known, message.details)
    return known


def apply_own_write(known: PromptState, details: object) -> None:
    """Fold one `memory` tool result into `known`, in place; a write to a memory the prompt doesn't show is skipped."""
    change = details.get("memory") if isinstance(details, dict) else None
    if not isinstance(change, dict) or not isinstance(change.get("id"), str):
        return
    memory_id, content = change["id"], change.get("content")
    if change.get("action") == "forgot":
        known.memories.pop(memory_id, None)
    elif isinstance(content, str) and (change.get("scope") == "chat" or memory_id in known.memories):
        # A chat memory is always shown in its chat; a user or project one only when it was picked.
        known.memories[memory_id] = content


def prompt_change_note(prompt_id: str, known: PromptState, now: PromptInputs) -> PromptChangeMessage | None:
    """The note telling the agent what differs between what it `known`s and `now`; None when nothing does."""
    changes: list[PromptChange] = []
    lines: list[str] = []

    def note(change: PromptChange, line: str) -> None:
        changes.append(change)
        lines.append(line)

    current = {m.id: m for m in now.memories}
    for memory in now.memories:
        layer = LAYER_LABELS[memory.scope]
        said = f"({layer}) {escape(memory.content)} [id: {memory.id}]"
        if memory.id not in known.memories:
            note(PromptChange(kind="memory", action="added", label=memory.content), f"- Memory added: {said}")
        elif known.memories[memory.id] != memory.content:
            note(PromptChange(kind="memory", action="changed", label=memory.content), f"- Memory changed: {said}")
    for memory_id, content in known.memories.items():
        if memory_id not in current:
            line = f"- Memory removed, no longer true or saved: {escape(content)} [id: {memory_id}]"
            note(PromptChange(kind="memory", action="removed", label=content), line)

    skills = {s.name: s for s in now.skills}
    for skill in now.skills:
        entry = format_skill_entry(skill)
        before = known.skills.get(skill.name)
        if before is None:
            note(PromptChange(kind="skill", action="added", label=skill.name), f"- Skill added:\n{entry}")
        elif before != fingerprint(entry):
            note(PromptChange(kind="skill", action="changed", label=skill.name), f"- Skill changed:\n{entry}")
    for name in known.skills:
        if name not in skills:
            line = f"- Skill removed, it can no longer be loaded: {escape(name)}"
            note(PromptChange(kind="skill", action="removed", label=name), line)

    shown = [f for f in now.context_files if f.status != "skipped"]
    for file in shown:
        before = known.context_files.get(file.path)
        if before is None:
            line = f"- Project file added; follow it as the prompt's project instructions:\n{file_block(file)}"
            note(PromptChange(kind="context_file", action="added", label=file.path), line)
        elif before != fingerprint(file.text):
            line = f"- Project file changed; it now reads:\n{file_block(file)}"
            note(PromptChange(kind="context_file", action="changed", label=file.path), line)
    for path in known.context_files:
        if path not in {f.path for f in shown}:
            line = f"- Project file removed; stop following it: {escape(path)}"
            note(PromptChange(kind="context_file", action="removed", label=path), line)

    if known.instructions != fingerprint(now.instructions):
        instructions = f"<instructions>\n{defused(now.instructions)}\n</instructions>"
        line = f"- Your instructions changed; they now read:\n{instructions}"
        note(PromptChange(kind="instructions", action="changed", label="Instructions"), line)

    if not changes:
        return None
    return PromptChangeMessage(
        prompt_id=prompt_id, changes=changes, state=state_of(now), text="\n".join([HEAD, *lines])
    )


def defused(text: str) -> str:
    """`text` with `</instructions>` written as `<\\/instructions>`, so it can't end its element."""
    return re.sub(r"</(\s*instructions\s*)>", r"<\\/\1>", text, flags=re.IGNORECASE)
