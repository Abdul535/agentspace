"""HTTP routes for custom agents (ADR-059): save the caller's own, describe the default, and draft one with a model.

Another user's agent is the same 404 as a missing one (ADR-025). Saves are versioned like playbooks: a save names
the version it edited, and a stale one is a 409. The allow-lists are checked against what exists when saved; the
run applies them (`agents/policy.py`).
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agents.draft import AgentDraft, DraftError, DraftOptions, Option, draft_agent
from agentspace.agents.models import AgentRow
from agentspace.agents.policy import GRANTABLE_TOOLS
from agentspace.api.deps import DBDep, ProviderLookupDep, SettingsDep, UserDep, provider_or_refusal, spends
from agentspace.config import Settings
from agentspace.groups.store import rename_agent
from agentspace.memory.tool import MemoryTool
from agentspace.session.models import McpServerRow, SessionRow, UserRow, utcnow
from agentspace.skills.shelf import load_shelf
from agentspace.tools import TOOL_CLASSES, TOOL_SETS, WEB_TOOLS
from agentspace.tools.bash import BASH
from agentspace.tools.show_file import ShowFileTool
from agentspace.tools.subagent import SubagentTool

router = APIRouter(prefix="/agents", tags=["agents"])

MAX_AGENTS = 50
"""Per user; checked under a lock on the user's row, so two creates at once can't both pass."""
MAX_NAME_CHARS = 60
MAX_DESCRIPTION_CHARS = 200
MAX_INSTRUCTIONS_CHARS = 20_000
MAX_LIST = 100
"""The most names one allow-list can hold; far more than exist, so only a broken client hits it."""

DEFAULT_AGENT_NAME = "Default agent"
DEFAULT_AGENT_DESCRIPTION = "The built-in agent: every tool, every skill and every enabled MCP server."

# TS: `Annotated[str, StringConstraints(...)]` is like `z.string().trim().min(1).max(60)`, reused as a type.
type Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NAME_CHARS)]
type Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_DESCRIPTION_CHARS)]
type Instructions = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_INSTRUCTIONS_CHARS)
]
type Model = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
type Picks = Annotated[list[str], Field(max_length=MAX_LIST)]


# TS: a Pydantic model is a zod schema and its type in one; FastAPI validates the body with it (422 on failure).
class AgentCreate(BaseModel):
    """A new agent. Every list is explicit: empty means none (least privilege)."""

    name: Name
    description: Description = ""
    instructions: Instructions
    model: Model
    tools: Picks = []
    skills: Picks = []
    mcp_servers: Picks = []
    """Ids of the caller's MCP servers."""


class AgentUpdate(BaseModel):
    """Fields to change, and the version they were edited from; unset fields stay."""

    version: int
    """The version the client loaded; a save from an older one is a 409."""
    name: Name | None = None
    description: Description | None = None
    instructions: Instructions | None = None
    model: Model | None = None
    tools: Picks | None = None
    skills: Picks | None = None
    mcp_servers: Picks | None = None


class AgentPublic(BaseModel):
    """An agent as the API returns it."""

    id: str
    name: str
    description: str
    instructions: str
    model: str
    tools: list[str]
    skills: list[str]
    mcp_servers: list[str]
    version: int
    chats: int = 0
    """How many of the caller's chats run as it; they stop working if it is deleted."""
    created_at: datetime
    updated_at: datetime


class DefaultAgent(BaseModel):
    """The built-in agent a chat without one runs as; read-only, but it can be duplicated."""

    name: str
    description: str
    instructions: str
    model: str
    tools: list[str]


class ToolOption(BaseModel):
    """A tool the form can grant, and whether this server can run it."""

    name: str
    description: str
    available: bool = True
    unavailable_reason: str | None = None
    """Why the server can't run it (e.g. web tools are off); granting it is allowed but does nothing until then."""


class SkillOption(BaseModel):
    """A skill the form can grant."""

    name: str
    description: str


class ServerOption(BaseModel):
    """One of the caller's MCP servers the form can grant."""

    id: str
    name: str
    enabled: bool


class AgentOptions(BaseModel):
    """Everything an agent can be given, for the form and the drafter."""

    tools: list[ToolOption]
    skills: list[SkillOption]
    mcp_servers: list[ServerOption]
    mcp_enabled: bool
    """False when MCP is off on this server: granted servers then join no run."""


class DraftRequest(BaseModel):
    """What the agent should do, in the user's words."""

    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2_000)]
    model: Model | None = None
    """The model that writes the draft; the app's default when left out."""


def public(row: AgentRow, chats: int = 0) -> AgentPublic:
    """The API's view of an agent row."""
    out = AgentPublic.model_validate(row, from_attributes=True)
    out.chats = chats
    return out


async def owned(db: AsyncSession, user_id: str, agent_id: str) -> AgentRow:
    """The caller's agent with this id, or the same 404 whether it's missing or someone else's."""
    row = await db.get(AgentRow, agent_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such agent.")
    return row


async def chat_counts(db: AsyncSession, user_id: str) -> dict[str, int]:
    """How many of the user's chats run as each of their agents, in one grouped query."""
    rows = await db.exec(
        select(SessionRow.agent_id, func.count())
        .where(SessionRow.user_id == user_id, col(SessionRow.agent_id).is_not(None))
        .group_by(col(SessionRow.agent_id))
    )
    return {agent_id: count for agent_id, count in rows if agent_id is not None}


def tool_options(settings: Settings) -> list[ToolOption]:
    """Every grantable tool with its one-line description, marked when this server can't run it."""
    snippets = {name: cls.snippet for name, cls in TOOL_CLASSES.items()}
    snippets[SubagentTool.name] = SubagentTool.snippet
    snippets[ShowFileTool.name] = ShowFileTool.snippet
    snippets[MemoryTool.name] = MemoryTool.snippet
    out: list[ToolOption] = []
    for name in GRANTABLE_TOOLS:
        reason = None
        if name == BASH and not (settings.enable_bash or settings.workspace_backend != "local"):
            reason = "bash is off on this server."
        elif name in WEB_TOOLS and not settings.enable_web_tools:
            reason = "Web tools are off on this server."
        elif name == MemoryTool.name and not settings.memory_enabled:
            reason = "Memory is off on this server."
        out.append(
            ToolOption(name=name, description=snippets[name], available=reason is None, unavailable_reason=reason)
        )
    return out


async def skill_options(db: AsyncSession, settings: Settings, user_id: str) -> list[SkillOption]:
    """The caller's skills, built-in and their own, reloaded on each request like runs do (ADR-016, ADR-069)."""
    shelf = await load_shelf(db, settings, user_id)
    return [SkillOption(name=s.name, description=s.description) for s in shelf.skills]


async def server_options(db: AsyncSession, user_id: str) -> list[ServerOption]:
    """The caller's MCP servers, by name."""
    rows = await db.exec(select(McpServerRow).where(McpServerRow.user_id == user_id).order_by(col(McpServerRow.name)))
    return [ServerOption(id=r.id, name=r.name, enabled=r.enabled) for r in rows]


def unprocessable(text: str) -> HTTPException:
    """A 422 with a message for the user."""
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, text)


def checked(picked: Sequence[str], known: Sequence[str], what: str) -> list[str]:
    """`picked` deduped in order; a 422 naming any that doesn't exist, so a typo or stale form shows at once."""
    unknown = [p for p in dict.fromkeys(picked) if p not in known]
    if unknown:
        raise unprocessable(f"Unknown {what}: {', '.join(unknown)}. Reload the page and pick again.")
    return list(dict.fromkeys(picked))  # TS: [...new Set(picked)], in order


async def checked_lists(
    db: AsyncSession,
    settings: Settings,
    user_id: str,
    tools: Sequence[str],
    skills: Sequence[str],
    servers: Sequence[str],
) -> tuple[list[str], list[str], list[str]]:
    """The three allow-lists, each checked against what exists for this user."""
    # Only read what is being changed: a save that keeps the skills never rescans the folder.
    skill_names = [s.name for s in await skill_options(db, settings, user_id)] if skills else []
    server_ids = [s.id for s in await server_options(db, user_id)] if servers else []
    return (
        checked(tools, GRANTABLE_TOOLS, "tools"),
        checked(skills, skill_names, "skills"),
        checked(servers, server_ids, "MCP servers"),
    )


async def commit_or_conflict(db: AsyncSession, name: str) -> None:
    """Commit, turning the unique `(user_id, name)` constraint into a 409 that names the clash."""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"You already have an agent called {name}.") from exc


@router.get("")
async def list_agents(db: DBDep, user: UserDep) -> list[AgentPublic]:
    """The caller's agents, sorted by name, each with how many chats run as it."""
    rows = await db.exec(select(AgentRow).where(AgentRow.user_id == user.id).order_by(func.lower(AgentRow.name)))
    counts = await chat_counts(db, user.id)
    return [public(row, counts.get(row.id, 0)) for row in rows]


@router.get("/default")
async def get_default_agent(settings: SettingsDep) -> DefaultAgent:
    """The built-in agent: what a chat with no agent runs as."""
    # Like `show_file`, every default chat gets `memory` without storing it (ADR-065 §4).
    tools = [*TOOL_SETS[settings.default_tool_set], ShowFileTool.name, MemoryTool.name]
    return DefaultAgent(
        name=DEFAULT_AGENT_NAME,
        description=DEFAULT_AGENT_DESCRIPTION,
        instructions=settings.default_system_prompt,
        model=settings.default_model,
        tools=[name for name in GRANTABLE_TOOLS if name in tools],
    )


@router.get("/options")
async def get_agent_options(db: DBDep, user: UserDep, settings: SettingsDep) -> AgentOptions:
    """What an agent can be given: the grantable tools, the skills, and the caller's MCP servers."""
    return AgentOptions(
        tools=tool_options(settings),
        skills=await skill_options(db, settings, user.id),
        mcp_servers=await server_options(db, user.id),
        mcp_enabled=settings.mcp_on,
    )


@router.post("/draft")
@spends("runs")
async def draft(
    body: DraftRequest, db: DBDep, user: UserDep, settings: SettingsDep, lookup: ProviderLookupDep
) -> AgentDraft:
    """Draft an agent from a description with one model call; nothing is saved. 409 without a key, 502 no draft."""
    provider = provider_or_refusal(lookup, settings.default_provider)
    options = DraftOptions(
        tools=[Option(id=t.name, label=t.name, description=t.description) for t in tool_options(settings)],
        skills=[
            Option(id=s.name, label=s.name, description=s.description)
            for s in await skill_options(db, settings, user.id)
        ],
        mcp_servers=[Option(id=s.id, label=s.name, description=s.name) for s in await server_options(db, user.id)],
    )
    # Not held while the model writes: the draft can take a while.
    await db.commit()
    try:
        return await draft_agent(provider, body.model or settings.default_model, body.description, options)
    except DraftError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"{exc} Try again, or start blank and write it yourself."
        ) from exc


@router.get("/{agent_id}")
async def get_agent(agent_id: str, db: DBDep, user: UserDep) -> AgentPublic:
    """One of the caller's agents."""
    row = await owned(db, user.id, agent_id)
    return public(row, (await chat_counts(db, user.id)).get(row.id, 0))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_agent(body: AgentCreate, db: DBDep, user: UserDep, settings: SettingsDep) -> AgentPublic:
    """Save a new agent; 409 when the name is taken or the user is at the limit, 422 for an unknown pick."""
    tools, skills, servers = await checked_lists(db, settings, user.id, body.tools, body.skills, body.mcp_servers)
    # Lock the user's row first, so a second create waits here and then counts this one (no check-then-act race).
    await db.exec(select(UserRow).where(UserRow.id == user.id).with_for_update())
    count = (await db.exec(select(func.count()).select_from(AgentRow).where(AgentRow.user_id == user.id))).one()
    if count >= MAX_AGENTS:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"You can save at most {MAX_AGENTS} agents. Delete one first.")
    row = AgentRow(
        user_id=user.id,
        name=body.name,
        description=" ".join(body.description.split()),
        instructions=body.instructions,
        model=body.model,
        tools=tools,
        skills=skills,
        mcp_servers=servers,
    )
    db.add(row)
    await commit_or_conflict(db, body.name)
    await db.refresh(row)
    return public(row)


@router.patch("/{agent_id}")
async def update_agent(
    agent_id: str, change: AgentUpdate, db: DBDep, user: UserDep, settings: SettingsDep
) -> AgentPublic:
    """Save a new version; 409 when another tab saved first or the new name is taken, 422 for an unknown pick.

    Its chats use it from their next run (ADR-059 §2).
    """
    row = await owned(db, user.id, agent_id)
    tools, skills, servers = await checked_lists(
        db, settings, user.id, change.tools or [], change.skills or [], change.mcp_servers or []
    )
    name = change.name if change.name is not None else row.name
    # Read before the update: the ORM writes the new values onto `row` in memory when it runs.
    renamed = name != row.name
    # Conditional on the version the client edited: zero rows means another save got there first.
    result = await db.exec(
        update(AgentRow)
        .where(col(AgentRow.id) == row.id, col(AgentRow.version) == change.version)
        .values(
            name=name,
            description=" ".join(change.description.split()) if change.description is not None else row.description,
            instructions=change.instructions if change.instructions is not None else row.instructions,
            model=change.model if change.model is not None else row.model,
            tools=tools if change.tools is not None else row.tools,
            skills=skills if change.skills is not None else row.skills,
            mcp_servers=servers if change.mcp_servers is not None else row.mcp_servers,
            version=AgentRow.version + 1,
            updated_at=utcnow(),
        )
    )
    if result.rowcount == 0:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This agent was changed somewhere else. Reload it, then make your edit again."
        )
    if renamed:
        # Same transaction: the chat headers never show a name the agent no longer has.
        await db.exec(update(SessionRow).where(col(SessionRow.agent_id) == row.id).values(agent_name=name))
        await rename_agent(db, row.id, name)
    await commit_or_conflict(db, name)
    await db.refresh(row)
    return public(row, (await chat_counts(db, user.id)).get(row.id, 0))


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent(agent_id: str, db: DBDep, user: UserDep) -> Response:
    """Delete an agent. Its chats keep their transcript but can't run again (ADR-059 §2).

    A run already going finishes with what it read when it started; the chat's next run is refused.
    """
    row = await owned(db, user.id, agent_id)
    # The foreign key sets the chats' `agent_id` to NULL and keeps `agent_name`: that pair marks a deleted agent.
    await db.delete(row)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
