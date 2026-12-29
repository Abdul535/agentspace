"""HTTP routes for group chats (ADR-110 §6): make a group of the caller's agents, and change who is in it.

Everything else a group does (messages, events, Stop, Continue, archive) is under `/sessions`: a group is a session.
Someone else's group or agent is the same 404 as a missing one (ADR-025).
"""

from collections.abc import Sequence
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.approval import ApprovalMode
from agentspace.agents.models import AgentRow
from agentspace.api.deps import RunsDep, SettingsDep, StoreDep, refusal
from agentspace.api.sessions import MemberPublic, SessionPublic, is_running, public
from agentspace.groups.models import GroupMemberRow
from agentspace.groups.store import (
    MAX_MEMBERS,
    MIN_MEMBERS,
    GroupError,
    add_member,
    create_group,
    lock_user,
    members_of,
    remove_member,
)
from agentspace.session.models import SessionRow

MAX_NAME_CHARS = 100


def groups_on(settings: SettingsDep) -> None:
    """403 while group chats are off on this server."""
    if not settings.groups_enabled:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, refusal("groups_off", "Group chats are turned off on this server.")
        )


router = APIRouter(prefix="/groups", tags=["groups"], dependencies=[Depends(groups_on)])

# TS: like `z.string().trim().max(100)`, reused as a type.
type GroupName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_NAME_CHARS)]


# TS: a Pydantic model is a zod schema and its type in one; FastAPI validates the body with it (422 on failure).
class GroupCreate(BaseModel):
    """A new group: its agents, in the order they will speak."""

    name: GroupName | None = None
    """Left out or blank, the group is named after its first message, as a chat is."""
    agent_ids: list[str] = Field(min_length=MIN_MEMBERS, max_length=MAX_MEMBERS)
    approval_mode: ApprovalMode = "ask"
    """Whether its members' risky tools ask first; the same for all of them."""

    # TS: like zod's `.refine()` on this field.
    @field_validator("agent_ids")
    @classmethod
    def _once_each(cls, ids: list[str]) -> list[str]:
        """The ids, or a 422 when an agent is listed twice."""
        if len(set(ids)) < len(ids):
            raise ValueError("an agent can be in a group only once")
        return ids


class GroupPublic(SessionPublic):
    """A new group as the API returns it: its session, and who is in it."""

    members: list[MemberPublic]


class MemberCreate(BaseModel):
    """An agent to add to a group."""

    agent_id: str


async def owned_agents(db: AsyncSession, user_id: str, ids: Sequence[str]) -> list[AgentRow]:
    """The caller's agents with these ids, in that order; 404 unless all of them exist and are the caller's.

    Each is held until the commit, so one deleted or renamed at this moment can't slip in half gone.
    """
    # `FOR KEY SHARE`: a delete or a rename waits for us, anything else about the agent goes on.
    rows = await db.exec(
        select(AgentRow)
        .where(col(AgentRow.id).in_(ids), col(AgentRow.user_id) == user_id)
        .with_for_update(read=True, key_share=True)
    )
    found = {row.id: row for row in rows}  # TS: new Map(rows.map((row) => [row.id, row]))
    if len(found) < len(ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such agent.")
    return [found[id] for id in ids]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create(body: GroupCreate, store: StoreDep, settings: SettingsDep) -> GroupPublic:
    """Make a group of 2 to 6 of the caller's agents. 404 for an agent that isn't theirs."""
    agents = await owned_agents(store.db, store.user_id, body.agent_ids)
    group = await create_group(
        store.db,
        store.user_id,
        agents,
        name=body.name or None,
        provider=settings.default_provider,
        approval_mode=body.approval_mode,
    )
    members = [MemberPublic.of(row) for row in await members_of(store.db, group.id)]
    return GroupPublic(**public(group, running=False).model_dump(), members=members)


async def open_group(group_id: str, store: StoreDep, runs: RunsDep) -> SessionRow:
    """The caller's group named in the path, held so that no run starts on it before the change is saved.

    404 when it isn't a group of theirs, 409 while its agents talk: they were told who is there.
    """
    group = await store.get(group_id)
    if group is None or group.kind != "group":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such group.")
    # Queueing a run takes the same lock, so a run is either seen here or finds the change made.
    await lock_user(store.db, store.user_id)
    if await is_running(runs, store, group.id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Wait for the agents to finish, or stop them, before you add or remove one.",
        )
    return group


OpenGroupDep = Annotated[SessionRow, Depends(open_group)]


@router.post(
    "/{group_id}/members",  # noqa: FAST003 (read by `OpenGroupDep`)
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {
            "description": "The agents are talking, the agent is already in the group (`already_member`), or the "
            "group is full (`group_full`)."
        }
    },
)
async def add(body: MemberCreate, group: OpenGroupDep, store: StoreDep) -> MemberPublic:
    """Add one of the caller's agents. It speaks last, and answers from the next message on."""
    [agent] = await owned_agents(store.db, store.user_id, [body.agent_id])
    try:
        return MemberPublic.of(await add_member(store, group, agent))
    except GroupError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, refusal(exc.code, str(exc))) from exc


# noqa below: `group_id` is read by `OpenGroupDep`.
@router.delete("/{group_id}/members/{member_id}", status_code=status.HTTP_204_NO_CONTENT)  # noqa: FAST003
async def remove(member_id: str, group: OpenGroupDep, store: StoreDep) -> None:
    """Take an agent out of the group; what it said stays. Doing it twice is the same as once."""
    row = await store.db.get(GroupMemberRow, member_id)
    if row is None or row.group_id != group.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such member in this group.")
    await remove_member(store, group, row)
