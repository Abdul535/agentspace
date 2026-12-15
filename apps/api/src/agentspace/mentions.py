"""`@` mentions (ADR-064): check what a prompt mentions and resolve each into the text the model reads.

A prompt can mention a workspace **file** (its contents are attached, capped, or only named when binary or too
big), a **skill** (its instructions are loaded for the turn) or one of the user's custom **agents** (the turn is
handed to it through the `subagent` tool). Everything is checked and read when the prompt is sent, before the run
is queued, so a bad mention is a clear 4xx and the transcript holds exactly what the model read.

The checks: no path outside the workspace, only skills and hand-offs the chat's own agent allows (ADR-059), and a
named error for a file, skill or agent that is missing or was deleted.
"""

import posixpath
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Literal
from xml.sax.saxutils import quoteattr

from asyncer import asyncify
from pydantic import BaseModel, Field

from agentspace.agent.prompt_templates import expand_skill
from agentspace.agent.skills import Skill, read_skill_body
from agentspace.agents.models import AgentRow
from agentspace.ai.messages import MentionContent
from agentspace.session.models import SessionRow
from agentspace.tools.subagent import SUBAGENT
from agentspace.workspace.browse import Away, FilesError, SessionFiles

MAX_MENTIONS = 10
"""Most mentions one prompt can carry."""

MAX_FILE_CHARS = 50_000
"""Most characters of one mentioned file the model reads (about 12k tokens); the rest is cut, and the cut noted."""

MAX_TOTAL_CHARS = 120_000
"""Most characters all of a prompt's mentioned files attach together; later files are named instead of attached."""

MAX_READ_BYTES = 1024 * 1024
"""A file bigger than this is named, not read: reading 2 GB to keep the first 50k characters would be waste."""

MAX_SKILL_CHARS = 60_000
"""A skill's instructions over this are refused: they would crowd out the conversation."""


# TS: a discriminated union of zod objects, told apart by `kind`.
class FileMention(BaseModel):
    """A workspace file, by its path from the workspace root."""

    kind: Literal["file"] = "file"
    path: str = Field(min_length=1, max_length=1024)


class SkillMention(BaseModel):
    """A skill on the shelf, by name (ADR-016)."""

    kind: Literal["skill"] = "skill"
    name: str = Field(min_length=1, max_length=64)


class AgentMention(BaseModel):
    """One of the user's custom agents, by id (ADR-059)."""

    kind: Literal["agent"] = "agent"
    id: str = Field(min_length=1, max_length=64)


type Mention = Annotated[FileMention | SkillMention | AgentMention, Field(discriminator="kind")]


# Why a mention can't be used, each mapped to its own HTTP status by the route.
type MentionErrorKind = Literal["bad_path", "missing", "not_allowed", "asleep", "too_big", "failed"]


class MentionError(Exception):
    """A mention the prompt can't carry; the message is safe to show the user and names what was mentioned."""

    def __init__(self, kind: MentionErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# The ports the resolver reads through, so a test can pass fakes and the route passes the real thing.
# TS: type OpenFiles = () => Promise<SessionFiles | Away>
type OpenFiles = Callable[[], Awaitable[SessionFiles | Away]]
type LoadSkills = Callable[[], Awaitable[list[Skill]]]
type FindAgent = Callable[[str], Awaitable[AgentRow | None]]


@dataclass(frozen=True)
class MentionScope:
    """What a prompt's mentions are checked against: the chat, the agent it runs as, and where things are found."""

    session: SessionRow
    agent: AgentRow | None
    """The chat's own custom agent; None for the default agent."""
    open_files: OpenFiles
    """The chat's workspace for reading, never waking a sleeping sandbox (ADR-058)."""
    load_skills: LoadSkills
    """The shelf's skills, at the location the run's tools reach them (in a sandbox, its copy)."""
    find_agent: FindAgent
    """One of the caller's agents by id, or None when it is missing or someone else's."""


async def resolve_mentions(mentions: Sequence[Mention], scope: MentionScope) -> list[MentionContent]:
    """Each distinct mention as the block the prompt carries, in the order given; `MentionError` on the first bad one.

    Files share one `MAX_TOTAL_CHARS` budget, so ten big files can't fill the model's window.
    """
    if len(mentions) > MAX_MENTIONS:
        raise MentionError(
            "too_big", f"A message can mention at most {MAX_MENTIONS} things; this one has {len(mentions)}."
        )
    unique = list({key(m): m for m in mentions}.values())  # TS: dedupe by key, keeping the first one's order
    files: SessionFiles | None = None
    skills: list[Skill] | None = None
    budget = MAX_TOTAL_CHARS
    out: list[MentionContent] = []
    for mention in unique:
        # TS: `match` on classes is a switch over `instanceof` checks.
        match mention:
            case FileMention(path=path):
                files = files or await opened(scope)
                block = await file_block(files, path, budget)
                budget -= len(block.text)
            case SkillMention(name=name):
                skills = skills if skills is not None else await scope.load_skills()
                block = await skill_block(skills, name, scope.agent)
            case AgentMention(id=agent_id):
                block = await agent_block(agent_id, scope)
        out.append(block)
    return out


def key(mention: Mention) -> tuple[str, str]:
    """What makes two mentions the same: their kind and what they point at."""
    match mention:
        case FileMention(path=path):
            return ("file", path.strip("/"))
        case SkillMention(name=name):
            return ("skill", name)
        case AgentMention(id=agent_id):
            return ("agent", agent_id)


async def opened(scope: MentionScope) -> SessionFiles:
    """The chat's workspace, or why a file can't be attached now."""
    try:
        files = await scope.open_files()
    except FilesError as exc:
        raise MentionError("failed", f"Couldn't reach this chat's files: {exc}") from exc
    if isinstance(files, Away):
        if files.status == "asleep":
            raise MentionError("asleep", "This chat's computer is asleep. Wake it in Files, then send again.")
        raise MentionError("missing", "This chat has no files yet, so there is nothing to mention.")
    return files


# Closing tags in a file can't end the fence early and pose as the user or the app.
FENCE_END = re.compile(r"</\s*mentioned_file\s*>", re.IGNORECASE)


async def file_block(files: SessionFiles, path: str, budget: int) -> MentionContent:
    """The file's contents fenced for the model, cut at the cap; only named when binary, huge or over `budget`."""
    try:
        read = await files.read(path, max_bytes=MAX_READ_BYTES)
    except FilesError as exc:
        match exc.kind:
            case "bad_path":
                raise MentionError("bad_path", f"@{path} is outside this chat's workspace.") from exc
            case "not_found":
                raise MentionError("missing", f"@{path} isn't in this chat's workspace any more.") from exc
            case "wrong_kind":
                raise MentionError("missing", f"@{path} is a folder; mention a file in it instead.") from exc
            case "too_big":
                return reference(path, exc.size, f"it is {megabytes(exc.size)}, too big to attach")
            case "failed":
                raise MentionError("failed", f"Couldn't read @{path}: {exc}") from exc
    where = posixpath.normpath(path.strip("/"))
    size = len(read.data)
    if read.preview not in ("text", "svg", "html"):
        return reference(where, size, f"it is a binary file ({read.mime_type})")
    text = read.data.decode("utf-8", errors="replace")
    limit = min(MAX_FILE_CHARS, budget)
    if limit <= 0:
        return reference(where, size, "this message already attaches as much as fits")
    cut = len(text) > limit
    body = FENCE_END.sub("</mentioned_file​>", text[:limit])
    note = (
        f"\n[Cut: showing the first {limit:,} of {len(text):,} characters. Read the rest with your tools.]"
        if cut
        else ""
    )
    fenced = f"<mentioned_file path={quoteattr(where)} size={quoteattr(str(size))}>\n{body}{note}\n</mentioned_file>"
    return MentionContent(kind="file", name=where, text=fenced, size=size, attached="cut" if cut else "full")


def reference(path: str, size: int | None, why: str) -> MentionContent:
    """A file named but not attached, with why, so the model knows to look at it with its tools if it needs to."""
    text = (
        f"<mentioned_file path={quoteattr(path)}>\nNot attached: {why}. Use your tools to look at it if you need "
        "to.\n</mentioned_file>"
    )
    return MentionContent(kind="file", name=path, text=text, size=size, attached="reference")


def megabytes(size: int | None) -> str:
    """A size as `12.3 MB`, for messages."""
    return f"{(size or 0) / 1024 / 1024:.1f} MB"


async def skill_block(skills: list[Skill], name: str, agent: AgentRow | None) -> MentionContent:
    """The skill's instructions as the `/skill:` command loads them (ADR-044), if the chat's agent may use it."""
    skill = next((s for s in skills if s.name == name), None)
    if skill is None:
        raise MentionError("missing", f"There is no skill @{name} any more. Type @ to pick one that exists.")
    if agent is not None and name not in agent.skills:
        allowed = ", ".join(sorted(agent.skills)) or "none"
        raise MentionError(
            "not_allowed", f"This chat's agent ({agent.name}) can't use the skill @{name}. Its skills: {allowed}."
        )
    try:
        body = await asyncify(read_skill_body)(skill)
    except (OSError, UnicodeDecodeError) as exc:
        # Removed or broken between the scan and the read.
        raise MentionError("missing", f"Couldn't read the skill @{name}: {exc}") from exc
    text = expand_skill(skill, body, "")
    if len(text) > MAX_SKILL_CHARS:
        raise MentionError(
            "too_big", f"The skill @{name} is {len(text):,} characters, too long to load (at most {MAX_SKILL_CHARS:,})."
        )
    return MentionContent(kind="skill", name=name, text=text)


async def agent_block(agent_id: str, scope: MentionScope) -> MentionContent:
    """A note asking the model to hand the request to the agent as a subagent, if this chat can do that."""
    session = scope.session
    if session.parent_session_id is not None:
        raise MentionError("not_allowed", "A subagent's chat can't hand work to another agent.")
    mentioned = await scope.find_agent(agent_id)
    if mentioned is None:
        raise MentionError("missing", "That agent was deleted. Type @ to pick one of your agents.")
    if scope.agent is not None and mentioned.id == scope.agent.id:
        raise MentionError("not_allowed", f"This chat already runs as {mentioned.name}; just ask it directly.")
    # The hand-off is a `subagent` call, so the chat's own agent must be allowed to make one (ADR-059 §3).
    can_delegate = SUBAGENT in (scope.agent.tools if scope.agent is not None else session.tools)
    if not can_delegate:
        who = f"This chat's agent ({scope.agent.name})" if scope.agent is not None else "This chat"
        raise MentionError("not_allowed", f"{who} can't start subagents, so it can't hand work to {mentioned.name}.")
    description = f"\nWhat it does: {mentioned.description}" if mentioned.description else ""
    text = (
        f"<mentioned_agent name={quoteattr(mentioned.name)}>\n"
        f"The user handed this request to their agent {mentioned.name}.{description}\n"
        f'Call the subagent tool with agent="{mentioned.name}" and a task that holds everything it needs (it '
        "can't see this chat), then tell the user what it found.\n</mentioned_agent>"
    )
    return MentionContent(kind="agent", name=mentioned.name, text=text, agent_id=mentioned.id)
