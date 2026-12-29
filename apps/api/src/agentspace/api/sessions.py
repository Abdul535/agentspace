"""HTTP routes for sessions: create, list, read, change, archive, prompt, continue, compact, watch, steer or stop."""

import base64
import binascii
from collections.abc import AsyncIterable, AsyncIterator, Sequence
from datetime import datetime
from typing import Annotated, Any, Self

from asyncer import asyncify
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field, model_validator
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.approval import Answer, ApprovalMode
from agentspace.agent.compaction import build_context, can_compact
from agentspace.agent.events import AgentEvent
from agentspace.agent.loop import can_continue
from agentspace.agent.messages import AgentMessage, NoticeMessage
from agentspace.agent.skills import Skill
from agentspace.agents.models import AgentRow
from agentspace.agents.policy import GRANTABLE_TOOLS
from agentspace.ai.images import MAX_INPUT_BYTES, ImageError, base64_size, process_image
from agentspace.ai.messages import (
    ImageContent,
    TextContent,
    ThinkingLevel,
    UserContent,
    UserMessage,
)
from agentspace.ai.providers import PROVIDERS
from agentspace.api.agents import owned as owned_agent
from agentspace.api.deps import (
    DBDep,
    RunnableSessionDep,
    RunsDep,
    SandboxesDep,
    SessionRowDep,
    SettingsDep,
    StoreDep,
    TasksDep,
    UserIdDep,
    queue_run,
    refusal,
    spends,
)
from agentspace.config import Settings
from agentspace.groups.models import GroupMemberRow
from agentspace.groups.store import GroupError, allowed_tools_of, check_ready, members_of
from agentspace.groups.store import can_continue as group_can_continue
from agentspace.mentions import MAX_MENTIONS, Mention, MentionError, MentionErrorKind, MentionScope, resolve_mentions
from agentspace.runs import MEMBER_REFUSAL, QueuedRun, QueueKind, RunManager, RunSnapshot
from agentspace.session.db import release
from agentspace.session.images import image_info
from agentspace.session.models import SessionKind, SessionRow
from agentspace.session.store import BadCursorError, SessionStore
from agentspace.skills.shelf import load_shelf
from agentspace.stream_hub import FeedCut
from agentspace.tools import TOOL_SETS, ToolSetName
from agentspace.workspace.browse import Away, SessionFiles, open_files
from agentspace.workspace.sandboxes import Sandboxes, sandbox_skill, skills_folder

router = APIRouter(prefix="/sessions", tags=["sessions"])  # TS: a sub-router, like `new Hono().basePath("/sessions")`


class SessionCreate(BaseModel):
    """Fields for a new session; anything left out uses the app's defaults."""

    provider: str | None = None
    model: str | None = None
    system_prompt: str | None = None
    """The prompt's preamble; the tool list, rules and workspace sections are added on every run."""
    tool_set: ToolSetName | None = None
    """Which preset of tools the session gets; stored as the list of tool names."""
    thinking_level: ThinkingLevel | None = None
    """How hard the model thinks; "off" (the model's own default) when left out."""
    title: str | None = None
    approval_mode: ApprovalMode | None = None
    """Whether risky tools ask first; "ask" when left out. Set here so a chat made on its first message (ADR-097)
    starts with what the user picked, with no PATCH and no switch notice before that message."""
    agent_id: str | None = None
    """One of the caller's agents to run as (ADR-059); its instructions and allow-lists replace `system_prompt` and
    `tool_set`, and its model is the default. None: the built-in default agent."""


class SessionPublic(BaseModel):
    """A session as the API returns it."""

    id: str
    title: str | None
    provider: str
    model: str
    system_prompt: str
    tools: list[str]
    thinking_level: ThinkingLevel
    created_at: datetime
    updated_at: datetime
    allowed_tools: list[str] = []
    """Tools the user said "always allow" for: their calls run without asking (ADR-039)."""
    approval_mode: ApprovalMode = "ask"
    """Whether risky tools ask first (`ask`) or every call runs without asking (`full`, ADR-063)."""
    running: bool = False
    """Whether a run is in progress; a client that just loaded can attach to it at `GET .../events`."""
    awaiting_approval: bool = False
    """Whether that run waits for the user to allow or deny a tool call (ADR-039)."""
    parent_session_id: str | None = None
    """The chat whose `subagent` call started this one (ADR-052), or the group a member's chat is for (ADR-110); None
    for a chat the user started."""
    kind: SessionKind = "chat"
    """`chat`, `group` (several agents talk in it, ADR-110), or `member` (one agent's own chat inside a group)."""
    branched_from_session_id: str | None = None
    """The chat this one was branched from (ADR-054); None if it isn't a branch, or that chat was deleted."""
    branched_at: int | None = None
    """How many messages were copied into this branch; its own messages start here. None if it isn't a branch."""
    agent_id: str | None = None
    """The custom agent this chat runs as (ADR-059); None for the default agent, or when it was deleted."""
    agent_name: str | None = None
    """That agent's name, for the header; None for the default agent."""
    agent_deleted: bool = False
    """Its agent was deleted: the chat can be read but not run."""


class SessionListItem(BaseModel):
    """A chat as the list shows it (ADR-076): enough to draw its row, none of its transcript, prompt or tools."""

    id: str
    title: str | None
    updated_at: datetime
    """Its latest activity; the list is ordered by it, the most recent first."""
    branched_at: int | None = None
    """Not None for a branch (ADR-054), which the list marks."""
    kind: SessionKind
    """`chat` or `group` (ADR-110), which the list marks too."""
    cursor: str
    """Opaque: send it as `cursor` to get the chats that come after this one."""


class SessionStatus(BaseModel):
    """What changes while runs go on, for a list's viewer to poll instead of the list (ADR-076)."""

    running: list[str]
    """The ids of the caller's chats with a run queued or going."""
    awaiting_approval: list[str]
    """Those of them whose run waits for the caller to allow or deny a tool call (ADR-039)."""
    list_version: str
    """Opaque. When it changes, the list's chats, names or order may have changed: fetch its first page again. A
    running chat's own messages don't change it; its run starting and ending do."""


class BranchPublic(BaseModel):
    """A chat branched from this one (ADR-054), as the source shows it on the message it came from."""

    id: str
    title: str | None
    at: int
    """How many of this chat's messages it copied: it branched from message `at - 1`."""


# TS: interface SessionDetail extends SessionPublic
class TranscriptEntry(BaseModel):
    """One message of a chat's transcript, with its position (`seq`, from 0) for paging (ADR-077)."""

    seq: int
    message: AgentMessage


class SessionUsage(BaseModel):
    """What the chat's replies cost so far (`SessionStore.usage`): the header's figure without loading every reply."""

    through: int
    """How many messages it sums: the transcript's length when read. Add the cost of messages from this position on."""
    total: float
    """Dollars, the subagents' included (ADR-052); in part a list-price estimate when `estimated`."""
    replies: int
    retried: int
    """Failed tries that were tried again (ADR-049)."""
    subagents: int
    estimated: bool
    cache_read: int
    cache_write: int
    cache_saved: float
    """Dollars the prompt cache saved (ADR-053); negative when writing it cost more than reading it saved."""
    inherited: int
    """Replies a branch copied from its source, paid for there (ADR-054): counted here, in none of the sums."""


class MemberPublic(BaseModel):
    """An agent in a group (ADR-110)."""

    id: str
    agent_id: str | None
    """None once the agent was deleted: it then gets no more turns."""
    name: str
    handle: str
    """What `@` calls it by; it stays the same when the agent is renamed."""
    session_id: str
    """Its own chat, with its tool calls: read it at `GET /sessions/{id}`."""
    can_speak: bool
    allowed_tools: list[str] = []
    """Tools it runs without asking ("Always allow"); change them with `PATCH /sessions/{session_id}`."""

    # TS: a static factory method, called as `MemberPublic.of(row)`.
    @classmethod
    def of(cls, row: GroupMemberRow, allowed_tools: Sequence[str] = ()) -> Self:
        """The API's view of a membership; a new member is allowed nothing yet."""
        out = cls.model_validate(row, from_attributes=True)
        out.allowed_tools = list(allowed_tools)
        return out


# TS: interface SessionDetail extends SessionPublic
class SessionDetail(SessionPublic):
    """A session and what its page needs besides the transcript, which comes a page at a time (ADR-077)."""

    length: int
    """How many messages the transcript holds; `GET .../messages` pages them, newest first."""
    anchors: list[TranscriptEntry] = []
    """Messages the page reads wherever they are in the transcript: the agent's latest to-do list and its latest
    accepted one, and the playbook being followed (its current step and the first, with the plan)."""
    usage: SessionUsage
    can_continue: bool
    """Whether `POST .../continue` can run: the transcript ends with the model still owing a reply."""
    branched_from_title: str | None = None
    """The title of the chat this one was branched from, when it still exists (archived or not)."""
    branches: list[BranchPublic] = []
    """The chats branched from this one and not archived, oldest first (ADR-054)."""
    branch_has_files: bool = False
    """Whether this branch got files to copy from its source; its first run copies them before anything else."""
    members: list[MemberPublic] = []
    """A group's agents in the order they speak, those since deleted included (ADR-110); empty for a chat."""


class SessionUpdate(BaseModel):
    """Fields to change on a session: the model (ADR-005) and how hard it thinks (ADR-012); unset ones stay."""

    model: str | None = Field(default=None, min_length=1)
    thinking_level: ThinkingLevel | None = None
    allowed_tools: list[str] | None = Field(default=None, max_length=200)
    """The whole list of tools to always allow; leave one out and it asks again (ADR-039)."""
    approval_mode: ApprovalMode | None = None
    """Ask before risky tools (`ask`), or run every call without asking (`full`, ADR-063)."""
    agent_id: str | None = None
    """Run as this agent (ADR-059), or as the default one when sent as null; only before the chat's first message.
    Its model replaces the chat's, unless `model` is sent too."""


def public(session: SessionRow, running: bool, awaiting_approval: bool = False) -> SessionPublic:
    """The session as the API returns it, with whether it is running right now (on any server)."""
    out = SessionPublic.model_validate(session, from_attributes=True)
    out.running = running
    out.awaiting_approval = awaiting_approval
    return out


async def is_running(runs: RunManager, store: SessionStore, session_id: str) -> bool:
    """Whether the session has a run queued or going, on whichever worker drives it (ADR-029, ADR-037)."""
    return await runs.active(store.db, session_id) is not None


class PromptCreate(BaseModel):
    """A text message for a run: steering or a follow-up."""

    content: str = Field(min_length=1)  # TS: z.string().min(1)


# Base64 of the largest image accepted, plus room for a `data:image/...;base64,` prefix.
MAX_IMAGE_BASE64 = base64_size(MAX_INPUT_BYTES) + 64


class ImageInput(BaseModel):
    """An image attached to a prompt: new bytes as base64, whose type is read from the bytes, not trusted from the
    client; or a stored image of the caller's, sent again by its id (ADR-077)."""

    data: str | None = Field(default=None, max_length=MAX_IMAGE_BASE64)
    """Base64 of the image file, with or without a `data:<type>;base64,` prefix."""
    id: str | None = Field(default=None, max_length=64)
    """A stored image's id (`ImageContent.id`), such as one from a prompt being edited and sent again."""

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        """Exactly one of the two."""
        if (self.data is None) == (self.id is None):
            raise ValueError("send an image's `data` or a stored image's `id`, not both")
        return self


class MessageCreate(BaseModel):
    """A new user message to run the agent on: text, images (ADR-015), `@` mentions (ADR-064), or any of them."""

    content: str = ""
    images: list[ImageInput] = Field(default=[], max_length=5)
    mentions: list[Mention] = Field(default=[], max_length=MAX_MENTIONS)
    """Files, skills and agents the user `@`-mentioned; each is checked and resolved when the prompt is sent."""


async def prompt_message(body: MessageCreate, store: SessionStore) -> UserMessage:
    """The body as the user message to save: text first, then each image shrunk to send. 422 if it is unusable."""
    if not body.content.strip() and not body.images and not body.mentions:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Send some text or an image.")
    if not body.images:
        return UserMessage(content=body.content)
    blocks: list[UserContent] = [TextContent(text=body.content)] if body.content else []
    for i, image in enumerate(body.images, start=1):
        if image.data is None:
            # Sent again by id: checked and shrunk when it was first sent, so only its type is looked up.
            stored = (await image_info(store.db, store.user_id, [image.id or ""])).get(image.id or "")
            if stored is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Image {i} no longer exists.")
            blocks.append(ImageContent(id=image.id, mime_type=stored.mime_type))
            continue
        # TS: str.partition is like split(",", 2) that always returns three parts; it drops a data-URL prefix.
        data = image.data.partition(",")[2] if image.data.startswith("data:") else image.data
        try:
            raw = base64.b64decode(data, validate=True)
            # Decoding and resizing are CPU work, so they run on a worker thread, off the event loop.
            blocks.append((await asyncify(process_image)(raw)).image)
        except (binascii.Error, ImageError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Image {i}: {exc}") from exc
    return UserMessage(content=blocks)


# TS: the decorator registers the handler, like router.post("/", handler). The parameter and return types
# become the validated request body and response schema (and the OpenAPI spec).
@router.post("", status_code=status.HTTP_201_CREATED)
async def create_session(body: SessionCreate, store: StoreDep, settings: SettingsDep) -> SessionPublic:
    """Create a session; the provider must be registered."""
    provider = body.provider or settings.default_provider
    if provider not in PROVIDERS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Unknown provider '{provider}'. Known: {', '.join(sorted(PROVIDERS))}.",
        )
    # TS: `x if c else y` is `c ? x : y`. Another user's agent is the same 404 as a missing one.
    agent = await owned_agent(store.db, store.user_id, body.agent_id) if body.agent_id else None
    session = await store.create(
        provider=provider,
        model=body.model or (agent.model if agent else settings.default_model),
        # Recorded for reference; a run reads the agent's current instructions (ADR-059 §2).
        system_prompt=agent.instructions if agent else body.system_prompt or settings.default_system_prompt,
        tools=agent_session_tools() if agent else list(TOOL_SETS[body.tool_set or settings.default_tool_set]),
        thinking_level=body.thinking_level or "off",
        approval_mode=body.approval_mode or "ask",
        title=body.title,
        agent=agent,
    )
    return public(session, running=False)


def agent_session_tools() -> list[str]:
    """What an agent chat stores as its tools: all of them, so the run's tools are the agent's own (ADR-059 §3)."""
    return list(GRANTABLE_TOOLS)


PAGE_SIZE = 50
"""Chats per page of the list when the caller doesn't say."""
MAX_PAGE_SIZE = 100


@router.get("")
async def list_sessions(
    store: StoreDep,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    search: Annotated[str, Query(max_length=200)] = "",
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = PAGE_SIZE,
) -> list[SessionListItem]:
    """A page of the caller's chats, the most recently active first; archived and subagents' chats are left out.

    `cursor`: the last chat's `cursor` from the page before. A page shorter than `limit` is the last one. `search`
    keeps the chats whose title holds it, in any case. Which chats run comes from `GET /sessions/status` (ADR-076).
    """
    try:
        chats = await store.list_page(cursor=cursor, limit=limit, search=search)
    except BadCursorError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "That place in your chat list isn't valid: reload the list."
        ) from exc
    # TS: chats.map((chat) => SessionListItem.parse(chat)); from_attributes reads the dataclass and its `cursor`.
    return [SessionListItem.model_validate(chat, from_attributes=True) for chat in chats]


# Before `/{session_id}`: routes match in the order they're declared.
@router.get("/status")
async def session_status(db: DBDep, user_id: UserIdDep) -> SessionStatus:
    """Which of the caller's chats run or wait for an answer, and the list's version: what the web app polls, every
    few seconds while something runs and slowly otherwise, instead of the list (ADR-076).

    One small indexed query and no user row read, whatever the number of chats.
    """
    return SessionStatus.model_validate(await SessionStore(db, user_id).list_status(), from_attributes=True)


@router.get("/{session_id}")
async def get_session(session: SessionRowDep, store: StoreDep, runs: RunsDep) -> SessionDetail:
    """One session, without its transcript (`GET .../messages` pages it); while it runs, `GET .../events` has the
    reply in progress. Its cost doesn't grow with the transcript's length (ADR-077)."""
    row = await runs.active(store.db, session.id)
    out = public(session, row is not None, row is not None and row.awaiting_approval)
    source = await store.get(session.branched_from_session_id) if session.branched_from_session_id else None
    branches = [BranchPublic(id=b.id, title=b.title, at=b.branched_at or 0) for b in await store.branches(session.id)]
    anchors = [TranscriptEntry(seq=seq, message=message) for seq, message in await store.anchors(session.id)]
    usage = await store.usage(session.id, copied=session.branched_at or 0)
    group = session.kind == "group"
    rows = await members_of(store.db, session.id) if group else []
    allowed = await allowed_tools_of(store.db, rows) if rows else {}
    members = [MemberPublic.of(member, allowed.get(member.session_id, [])) for member in rows]
    goes_on = await (group_can_continue(store.db, session.id) if group else store.can_continue(session.id))
    # TS: `**dict` spreads keyword arguments: new SessionDetail({ ...public, length, ... }).
    return SessionDetail(
        **out.model_dump(),
        length=usage.through,
        anchors=anchors,
        usage=SessionUsage.model_validate(usage, from_attributes=True),
        can_continue=goes_on,
        branched_from_title=source.title if source else None,
        branches=branches,
        branch_has_files=session.branch_files_tree is not None,
        members=members,
    )


MESSAGE_PAGE_SIZE = 50
"""Messages per page of a transcript when the caller doesn't say: about a screen or two of chat."""
MAX_MESSAGE_PAGE_SIZE = 100


@router.get("/{session_id}/messages", response_model=list[TranscriptEntry])
async def list_messages(
    session: SessionRowDep,
    store: StoreDep,
    before: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_MESSAGE_PAGE_SIZE)] = MESSAGE_PAGE_SIZE,
) -> Response:
    """A page of the chat's saved transcript, newest message first (ADR-077).

    `before`: the `seq` of the oldest message of the page before; left out, the newest page. A page shorter than
    `limit` reaches the first message. The messages go out as they were saved, unparsed: a stored image is its id,
    whose bytes `GET /images/{id}` serves.
    """
    rows = await store.page(session.id, before=before, limit=limit)
    # Spliced together, not parsed and serialized again: the JSON was checked when it was saved.
    body = ",".join(f'{{"seq":{seq},"message":{data}}}' for seq, data in rows)
    return Response(content=f"[{body}]", media_type="application/json")


@router.patch("/{session_id}")
async def update_session(
    body: SessionUpdate, session: SessionRowDep, store: StoreDep, runs: RunsDep, settings: SettingsDep
) -> SessionPublic:
    """Switch the session's model or thinking level; the next run uses them. 409 while a run is in progress.

    A real switch also leaves a notice in the transcript for the reader; the model never sees it (ADR-008).
    """
    if reason := cant_change(session, body):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)
    # A run reads these once when it starts, so a switch mid-run would look applied but wasn't.
    # It also keeps the notice from landing between a tool call and its result.
    if await is_running(runs, store, session.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Wait for the current run to finish before switching.")
    # Sent as null means "the default agent", left out means "no change" (ADR-059 §2).
    if "agent_id" in body.model_fields_set and body.agent_id != session.agent_id:
        await switch_agent(session, body.agent_id, store, settings)
    if body.model is not None and body.model != (previous := session.model):
        await store.set_model(session, body.model)
        await store.append(session, NoticeMessage(text=f"Switched model from {previous} to {body.model}"))
    if body.thinking_level is not None and body.thinking_level != (previous := session.thinking_level):
        await store.set_thinking_level(session, body.thinking_level)
        await store.append(session, NoticeMessage(text=f"Switched thinking from {previous} to {body.thinking_level}"))
    if body.allowed_tools is not None:
        # Deduped in order: the list is shown back to the user as is.
        await store.set_allowed_tools(session, list(dict.fromkeys(body.allowed_tools)))
    if body.approval_mode is not None and body.approval_mode != (previous := session.approval_mode):
        await store.set_approval_mode(session, body.approval_mode)
        # In the transcript too, so whoever reads the chat later sees when the agent stopped asking.
        names = {"ask": "Ask first", "full": "Full access"}
        await store.append(
            session, NoticeMessage(text=f"Switched approvals from {names[previous]} to {names[body.approval_mode]}")
        )
    return public(session, running=False)


def cant_change(session: SessionRow, body: SessionUpdate) -> str | None:
    """Why this change makes no sense on a group or a member's chat (ADR-110), or None if it does."""
    sent = body.model_fields_set
    if session.kind == "group" and sent - {"approval_mode"}:
        return "A group has no model, thinking level or tools of its own: change them on its agents."
    if session.kind == "member" and sent & {"model", "agent_id"}:
        return "This chat belongs to an agent in a group, so it uses the agent's own model. Change it on the agent."
    if session.kind == "member" and "approval_mode" in sent:
        return "Approvals are set for the whole group. Change them there."
    return None


async def switch_agent(session: SessionRow, agent_id: str | None, store: SessionStore, settings: Settings) -> None:
    """Point an empty chat at another agent (or the default), with that agent's model; 404 unknown, 409 started."""
    agent = await owned_agent(store.db, store.user_id, agent_id) if agent_id else None
    switched = await store.set_agent(
        session,
        agent,
        model=agent.model if agent else settings.default_model,
        system_prompt=agent.instructions if agent else settings.default_system_prompt,
        tools=agent_session_tools() if agent else list(TOOL_SETS[settings.default_tool_set]),
    )
    if not switched:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This chat has already started, so it keeps its agent. Start a new chat to use another one.",
        )


@router.post("/{session_id}/archive", status_code=status.HTTP_204_NO_CONTENT)
async def archive_session(session: SessionRowDep, store: StoreDep, runs: RunsDep) -> None:
    """Hide the session from the list; its transcript is kept. 409 while a run is in progress."""
    # A run hidden from the sidebar would keep working where nobody can see or stop it.
    if await is_running(runs, store, session.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Wait for the current run to finish before archiving.")
    await store.archive(session)


# The routes yield `ServerSentEvent`s (for their ids), which FastAPI leaves out of OpenAPI; this puts the
# event types back, so `pnpm gen:api` still gives the web app `AgentEvent` and `RunSnapshot`.
RUN_EVENTS: dict[int | str, dict[str, Any]] = {200: {"model": AgentEvent, "description": "The run's events, as SSE."}}
WATCH_EVENTS: dict[int | str, dict[str, Any]] = {
    200: {"model": RunSnapshot | AgentEvent, "description": "A snapshot, or the missed events, then live ones."}
}


def no_transform(response: Response) -> None:
    """Forbid proxies from compressing the event stream: gzip holds events back until the stream ends."""
    # The Next.js server gzips proxied responses unless Cache-Control has `no-transform`.
    # Set in a dependency because the route's body only runs once the headers are already sent.
    # It goes out next to FastAPI's own `no-cache`; HTTP reads repeated headers as one list.
    response.headers["Cache-Control"] = "no-cache, no-transform"


# The queueing happens in dependencies: a route's body only runs once the SSE headers are sent, too late for a 4xx.
async def queue_prompt(
    body: MessageCreate,
    session: RunnableSessionDep,
    store: StoreDep,
    runs: RunsDep,
    settings: SettingsDep,
    sandboxes: SandboxesDep,
) -> QueuedRun:
    """Queue a run on the new prompt, which is saved with it; the session takes its title from a first prompt.

    Its `@` mentions are resolved first (ADR-064), so a missing file or a skill the agent can't use is a 4xx and no
    run is queued.
    """
    if session.kind == "group":
        return await queue_group(body, session, store, runs)
    prompt = await prompt_message(body, store)
    if body.mentions:
        prompt = await with_mentions(prompt, body.mentions, session, store, settings, sandboxes)
    queued = await queue_run(runs, session, store, "continue", prompt=prompt)
    if session.title is None:
        await store.set_title(session, prompt.text()[:80] or "Image")
    return queued


async def queue_group(
    body: MessageCreate | None, session: SessionRow, store: SessionStore, runs: RunManager
) -> QueuedRun:
    """Queue a group's run (ADR-110) on a new message, or on what is left to say when `body` is None.

    409 `group_too_small` with fewer than two agents left, 422 for a message that isn't
    plain text or when there is nothing to continue.
    """
    if body is not None and (body.images or body.mentions):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "A group only takes text for now, no images, files or skills. Write @ and a name to ask one agent.",
        )
    prompt = await prompt_message(body, store) if body is not None else None

    async def claim(db: AsyncSession, run_id: str) -> str | None:
        """Look at the members and the messages while the group is held, so neither changes before the run is queued."""
        await check_ready(db, session.id)
        if prompt is None and not await group_can_continue(db, session.id):
            return "Nothing to continue: the agents have finished answering."
        return None

    try:
        queued = await queue_run(runs, session, store, "group", prompt=prompt, claim=claim)
    except GroupError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, refusal(exc.code, str(exc))) from exc
    if prompt is not None and session.title is None:
        await store.set_title(session, prompt.text()[:80])
    return queued


# Each way a mention can be refused as the status the web app shows it with.
MENTION_STATUS: dict[MentionErrorKind, int] = {
    "bad_path": status.HTTP_400_BAD_REQUEST,
    "missing": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "not_allowed": status.HTTP_403_FORBIDDEN,
    "asleep": status.HTTP_409_CONFLICT,
    "too_big": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "failed": status.HTTP_502_BAD_GATEWAY,
}


async def with_mentions(
    prompt: UserMessage,
    mentions: list[Mention],
    session: SessionRow,
    store: SessionStore,
    settings: Settings,
    sandboxes: Sandboxes | None,
) -> UserMessage:
    """The prompt with its mentions resolved and added after its text (ADR-064), or the mention's error as a 4xx."""
    # Most messages mention nothing: skip the agent read so they queue as fast as before.
    if not mentions:
        return prompt
    # Read now, as the run will: an agent deleted since the chat loaded refuses here, not halfway through a run.
    agent = await store.db.get(AgentRow, session.agent_id) if session.agent_id else None
    # Files are read from the sandbox, up to 30 s a call, in any order with the reads below: each read gives the
    # request's connection back when done, so no vendor call waits while holding one (ADR-074).

    async def files() -> SessionFiles | Away:
        """The chat's workspace for reading, with no connection held."""
        await release(store.db)
        return await open_files(session, settings=settings, sandboxes=sandboxes)

    async def find_agent(agent_id: str) -> AgentRow | None:
        """The caller's agent, or None for a missing one or someone else's (the same answer for both)."""
        row = await store.db.get(AgentRow, agent_id)
        await release(store.db)
        return row if row is not None and row.user_id == store.user_id else None

    async def load_skills() -> list[Skill]:
        """The caller's skills where the run's tools reach them: in a sandbox, their copies (ADR-035, ADR-069)."""
        skills = (await load_shelf(store.db, settings, store.user_id)).skills
        await release(store.db)
        if settings.workspace_backend == "local" or sandboxes is None:
            return skills
        return [sandbox_skill(skill, skills_folder(sandboxes.home)) for skill in skills]

    scope = MentionScope(session=session, agent=agent, open_files=files, load_skills=load_skills, find_agent=find_agent)
    try:
        blocks = await resolve_mentions(mentions, scope)
    except MentionError as exc:
        raise HTTPException(MENTION_STATUS[exc.kind], str(exc)) from exc
    text: list[UserContent] = [TextContent(text=prompt.content)] if isinstance(prompt.content, str) else prompt.content
    # A prompt of mentions alone keeps no empty text block.
    return UserMessage(content=[*[b for b in text if not (isinstance(b, TextContent) and not b.text)], *blocks])


def nothing_to_continue(messages: list[AgentMessage]) -> str | None:
    """Why a continue run of this transcript would do nothing, or None if it can go on."""
    # Judged on what the model reads: a compacted transcript starts at its latest summary.
    if can_continue(build_context(messages)):
        return None
    return "Nothing to continue: the transcript is empty or already ends with the agent's reply."


async def queue_continue(session: RunnableSessionDep, store: StoreDep, runs: RunsDep) -> QueuedRun:
    """Queue a run on the transcript as it is; 422 if there is nothing to continue."""
    if session.kind == "group":
        return await queue_group(None, session, store, runs)
    return await queue_run(runs, session, store, "continue", refuse=nothing_to_continue)


async def queue_compact(
    session: RunnableSessionDep, store: StoreDep, runs: RunsDep, settings: SettingsDep
) -> QueuedRun:
    """Queue a compaction run; 422 if the conversation is too short to compact."""

    def nothing_to_compact(messages: list[AgentMessage]) -> str | None:
        """Why compacting this transcript would do nothing, or None if it has an older part to summarize."""
        if can_compact(messages, settings.compaction_keep_recent_tokens):
            return None
        return "Nothing to compact: the conversation still fits in what compaction keeps as it is."

    return await queue_run(runs, session, store, "compact", refuse=nothing_to_compact)


@router.post(
    "/{session_id}/messages",
    response_class=EventSourceResponse,
    responses=RUN_EVENTS,
    dependencies=[Depends(no_transform)],
)
@spends("runs")
async def send_message(
    queued: Annotated[QueuedRun, Depends(queue_prompt)], session: SessionRowDep, store: StoreDep, runs: RunsDep
) -> AsyncIterable[ServerSentEvent]:
    """Queue a run on a new user message for a worker (ADR-037), and stream its events as SSE.

    Each SSE `data` field is one `AgentEvent` as JSON; its `type` names the event. The prompt's own
    `message_end` comes first, then `run_queued` until a worker takes the run and sends `agent_start`.
    Its `id` is the event's entry in the session's Redis Stream (ADR-029): send the last one
    as `Last-Event-ID` to `GET .../events` after a dropped connection to get only what was missed.
    The server owns the run (ADR-007): closing this stream only stops listening.
    Reattach with `GET .../events`; stop the run with `POST .../abort`.
    """
    # The stream lasts the whole run; its connection serves other requests meanwhile (ADR-027).
    await release(store.db)
    # TS: each `yield` sends one SSE event to the client the moment it happens.
    async for event in stream(runs, session.id, queued.run_id, queued.start_id):
        yield event


@router.post(
    "/{session_id}/continue",
    response_class=EventSourceResponse,
    responses=RUN_EVENTS,
    dependencies=[Depends(no_transform)],
)
@spends("runs")
async def continue_run(
    queued: Annotated[QueuedRun, Depends(queue_continue)], session: SessionRowDep, store: StoreDep, runs: RunsDep
) -> AsyncIterable[ServerSentEvent]:
    """Queue a run on the transcript as it is, with no new message: a retry after an error, a stop or a crash.

    Streams like `POST .../messages`. 409 if a run is going, 422 if the transcript
    is empty or ends with the agent's reply (pi's `agentLoopContinue`).
    """
    await release(store.db)
    async for event in stream(runs, session.id, queued.run_id, queued.start_id):
        yield event


@router.post(
    "/{session_id}/compact",
    response_class=EventSourceResponse,
    responses=RUN_EVENTS,
    dependencies=[Depends(no_transform)],
)
@spends("runs")
async def compact_session(
    queued: Annotated[QueuedRun, Depends(queue_compact)], session: SessionRowDep, store: StoreDep, runs: RunsDep
) -> AsyncIterable[ServerSentEvent]:
    """Summarize the older part of the transcript now (ADR-009); streams the run's events like `.../continue`.

    409 if a run is going, 422 if the conversation is too short to compact.
    """
    await release(store.db)
    async for event in stream(runs, session.id, queued.run_id, queued.start_id):
        yield event


async def stream(runs: RunManager, session_id: str, run_id: str, after: str) -> AsyncIterator[ServerSentEvent]:
    """The run's events after Stream entry `after` as SSE, each with its id so the client can resume after it.

    Cut off here (the client fell too far behind, or this server is shutting down), the stream just ends early: the
    client follows again from the last id it got, as after any dropped connection (ADR-028, ADR-075).
    """
    try:
        async for entry in runs.follow(session_id, run_id, after):
            yield ServerSentEvent(data=entry.event, id=entry.id)
    except FeedCut:
        return


@router.get(
    "/{session_id}/events",
    response_class=EventSourceResponse,
    responses=WATCH_EVENTS,
    dependencies=[Depends(no_transform)],
)
async def watch_session(
    session: SessionRowDep,
    store: StoreDep,
    runs: RunsDep,
    last_event_id: Annotated[str | None, Header()] = None,
    after: Annotated[int | None, Query(ge=0)] = None,
) -> AsyncIterable[ServerSentEvent]:
    """Attach to the session's run, on whichever server drives it: a `run_snapshot`, then live events until it ends.

    With `Last-Event-ID` (ADR-028), the stream skips the snapshot and sends only the events
    after that id, also when the run has ended since: then they finish with its `agent_end`,
    so a client cut off by a server that stopped still learns why. If they can't be replayed
    (another run, or too old), it falls back to a snapshot. With no run in progress, the
    stream is one snapshot of the saved transcript.

    `after`: the `seq` of the newest message the client has; the snapshot then holds only the messages after it
    (ADR-077). Without it, or when the client is far behind, it holds the newest ones, from its `start`.
    """
    row = await runs.active(store.db, session.id)
    # TS: `:=` assigns inside the condition, like `if (last && (resumed = await runOf(last)))`.
    if last_event_id and (resumed := await runs.log.run_of(session.id, last_event_id)):
        # A newer run cleared the Stream, so an entry still in it is from this run or the one just ended.
        if row is None or row.id == resumed:
            await release(store.db)
            async for event in stream(runs, session.id, resumed, last_event_id):
                yield event
            return
    if row is not None and (
        built := await runs.snapshot(session.id, row.id, lambda end: store.since(session.id, after, end=end))
    ):
        snapshot, covered = built
        # The snapshot covers every entry up to `covered`, so resuming after it starts at the next one.
        yield ServerSentEvent(data=snapshot, id=covered)
        # The stream can last the whole run; its connection serves other requests meanwhile (ADR-027).
        await release(store.db)
        async for event in stream(runs, session.id, row.id, covered):
            yield event
        return
    # Nothing running, or it ended while we looked: the saved transcript is the whole story.
    tail = await store.since(session.id, after)
    yield ServerSentEvent(data=RunSnapshot(running=False, start=tail.start, messages=tail.messages))


def refuse_member(session: SessionRow) -> None:
    """422 for a group member's own chat: its turns are the group's to give, redirect and stop (ADR-110)."""
    if session.kind == "member":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, MEMBER_REFUSAL)


async def queue_message(
    session: SessionRow, store: SessionStore, runs: RunManager, kind: QueueKind, content: str
) -> None:
    """Queue a user message on the session's run, wherever it runs, or 409 if nothing is running."""
    refuse_member(session)
    if not await runs.send(session, store, kind, content):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This session has no run that can take it; send it as a new prompt."
        )


@router.post("/{session_id}/steer", status_code=status.HTTP_202_ACCEPTED)
@spends("runs")
async def steer_run(body: PromptCreate, session: SessionRowDep, store: StoreDep, runs: RunsDep) -> None:
    """Queue a message for the model to see after the current turn; it shows up as a `message_end` when it does.

    A run that is already ending drops it: the client gets back what the run never picked up.
    """
    await queue_message(session, store, runs, "steer", body.content)


@router.post("/{session_id}/follow-up", status_code=status.HTTP_202_ACCEPTED)
@spends("runs")
async def follow_up_run(body: PromptCreate, session: SessionRowDep, store: StoreDep, runs: RunsDep) -> None:
    """Queue a message for when the run would otherwise stop; the run then goes on with it."""
    await queue_message(session, store, runs, "follow_up", body.content)


@router.post(
    "/{session_id}/abort",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={202: {"description": "The stop is on its way; the run's stream ends when it lands."}},
)
async def abort_run(
    session: SessionRowDep, store: StoreDep, runs: RunsDep, tasks: TasksDep, response: Response
) -> None:
    """Stop the session's run and its background tasks (ADR-055); finished messages are kept.

    409 if nothing is running. 204 once it has stopped; 202 if the server driving it hasn't confirmed within a
    few seconds (ADR-029).
    """
    refuse_member(session)
    # Both stops wait for what they stop to end, seconds on another server: nothing may hold a connection meanwhile,
    # and each takes its own only for its short checks (ADR-074).
    await release(store.db)
    # The run first, so it can't start another task while the tasks stop.
    stopped = await runs.abort(session.id)
    stopped_tasks = await tasks.stop_session(session.id)
    # TS: `match` is a switch that compares values here: `case None` is `case null`.
    match stopped:
        case None if not stopped_tasks:
            raise HTTPException(status.HTTP_409_CONFLICT, "This session has no run in progress.")
        case "stopping":
            response.status_code = status.HTTP_202_ACCEPTED


@router.post(
    "/{session_id}/approvals/{tool_call_id}",
    status_code=status.HTTP_202_ACCEPTED,
    responses={409: {"description": "That tool call isn't waiting for an answer (answered, timed out, or ended)."}},
)
@spends("runs")
async def answer_approval(
    tool_call_id: str, body: Answer, session: SessionRowDep, store: StoreDep, runs: RunsDep
) -> None:
    """Allow or deny the tool call the run waits on (ADR-039); the run's stream shows the answer that counted."""
    if not await runs.answer(store.db, session.id, tool_call_id, body):
        raise HTTPException(status.HTTP_409_CONFLICT, "This tool call is no longer waiting for an answer.")
