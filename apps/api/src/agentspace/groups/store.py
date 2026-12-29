"""Groups in the database (ADR-110 §1, §5): making one, who is in it, its messages, and a turn's start and end.

A group is a session, so its transcript is read and written through `SessionStore`; this adds what only groups have.
Every read takes the id of a group the caller already found, so the owner was checked.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Text, and_, cast, func, or_, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.approval import ApprovalMode
from agentspace.agent.messages import AgentMessage, GroupEventMessage, MemberTurnMessage
from agentspace.agents.models import AgentRow
from agentspace.agents.policy import GRANTABLE_TOOLS
from agentspace.groups.models import GroupMemberRow, OpenTurn
from agentspace.groups.prompt import MAX_MESSAGES
from agentspace.groups.turns import Entry, Member, Settled, handle_for, next_turn
from agentspace.session.models import MessageRow, SessionRow, UserRow, utcnow
from agentspace.session.store import SessionStore, message_adapter

MIN_MEMBERS = 2
MAX_MEMBERS = 6


class GroupError(Exception):
    """A group can't do what was asked; `code` is for the web app, the message for the person."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TurnTakenError(Exception):
    """The turn being ended isn't open any more: another worker posted it, so this one mustn't (ADR-110 §5)."""


@dataclass(frozen=True)
class Seat:
    """A member with its agent, as a discussion needs them."""

    row: GroupMemberRow
    agent: AgentRow

    @property
    def member(self) -> Member:
        """The member as the turn rules see it."""
        return Member(id=self.row.id, handle=self.row.handle)


@dataclass(frozen=True)
class News:
    """What was said in the group since a member's last turn, as its next prompt shows it."""

    messages: list[AgentMessage]
    skipped: int
    """How many older messages it hasn't read either."""
    seen: int
    """The position of the group's newest message now."""


async def lock_user(db: AsyncSession, user_id: str) -> None:
    """Line up with the user's other changes and with queueing a run, which takes the same lock (`RunManager.enqueue`),
    so a group's members never change under a run that is being queued."""
    await db.exec(select(UserRow).where(col(UserRow.id) == user_id).with_for_update())


def _seat(group: SessionRow, agent: AgentRow, *, handle: str, position: int) -> tuple[SessionRow, GroupMemberRow]:
    """A new member's own chat and its membership, not saved yet."""
    chat = SessionRow(
        user_id=group.user_id,
        kind="member",
        parent_session_id=group.id,
        title=agent.name,
        provider=group.provider,
        model=agent.model,
        # Recorded for reference; a run reads the agent's current instructions and tools (ADR-059 §2).
        system_prompt=agent.instructions,
        tools=list(GRANTABLE_TOOLS),
        approval_mode=group.approval_mode,
        agent_id=agent.id,
        agent_name=agent.name,
    )
    row = GroupMemberRow(
        group_id=group.id, session_id=chat.id, agent_id=agent.id, name=agent.name, handle=handle, position=position
    )
    return chat, row


async def create_group(
    db: AsyncSession,
    user_id: str,
    agents: Sequence[AgentRow],
    *,
    name: str | None,
    provider: str,
    approval_mode: ApprovalMode,
) -> SessionRow:
    """Save a group of `agents`, in the order they will speak: its chat, and one for each member. One commit."""
    # The group itself never calls a model, so it has no model, prompt or tools of its own.
    group = SessionRow(
        user_id=user_id,
        kind="group",
        title=name,
        provider=provider,
        model="",
        system_prompt="",
        tools=[],
        approval_mode=approval_mode,
    )
    db.add(group)
    await db.flush()  # the group's row first: every other row points at it
    taken: list[str] = []
    seats: list[GroupMemberRow] = []
    for position, agent in enumerate(agents):
        chat, row = _seat(group, agent, handle=handle_for(agent.name, taken), position=position)
        taken.append(row.handle)
        db.add(chat)
        seats.append(row)
    await db.flush()  # the members' chats before the memberships that point at them
    db.add_all(seats)
    await db.commit()
    return group


async def members_of(db: AsyncSession, group_id: str) -> list[GroupMemberRow]:
    """The group's current members in speaking order, the ones whose agent was deleted included."""
    rows = await db.exec(
        select(GroupMemberRow)
        .where(col(GroupMemberRow.group_id) == group_id, col(GroupMemberRow.left_at).is_(None))
        .order_by(col(GroupMemberRow.position))
    )
    return list(rows.all())


async def allowed_tools_of(db: AsyncSession, members: Sequence[GroupMemberRow]) -> dict[str, list[str]]:
    """The tools each member runs without asking, by the id of its chat, which is where "Always allow" is kept."""
    rows = await db.exec(
        select(SessionRow.id, SessionRow.allowed_tools).where(col(SessionRow.id).in_([m.session_id for m in members]))
    )
    # TS: like Object.fromEntries(rows.map(([id, tools]) => [id, [...tools]])).
    return {session_id: list(tools) for session_id, tools in rows.all()}


async def seats_of(db: AsyncSession, group_id: str) -> list[Seat]:
    """The members that can be given a turn, in speaking order, each with its agent as it is now."""
    rows = await db.exec(
        select(GroupMemberRow, AgentRow)
        .join(AgentRow, col(AgentRow.id) == col(GroupMemberRow.agent_id))
        .where(col(GroupMemberRow.group_id) == group_id, col(GroupMemberRow.left_at).is_(None))
        .order_by(col(GroupMemberRow.position))
    )
    return [Seat(row, agent) for row, agent in rows.all()]


async def check_ready(db: AsyncSession, group_id: str) -> None:
    """`GroupError` when the group has too few members left to talk: agents were removed or deleted."""
    speakers = sum(row.can_speak for row in await members_of(db, group_id))
    if speakers < MIN_MEMBERS:
        left = "one agent" if speakers else "no agents"
        raise GroupError(
            "group_too_small", f"This group has {left} left, and needs at least {MIN_MEMBERS} to talk. Add an agent."
        )


async def can_continue(db: AsyncSession, group_id: str) -> bool:
    """Whether somebody still has to speak: the discussion was paused, stopped or cut off."""
    members = [seat.member for seat in await seats_of(db, group_id)]
    # The limits only choose between speaking now and pausing, and either means there is something to continue.
    return not isinstance(next_turn(members, await talk_of(db, group_id), max_rounds=1, max_replies=1), Settled)


async def rename_agent(db: AsyncSession, agent_id: str, name: str) -> None:
    """Give the agent's memberships and their chats its new name; the handles stay. The caller commits."""
    await db.exec(update(GroupMemberRow).where(col(GroupMemberRow.agent_id) == agent_id).values(name=name))
    chats = (col(SessionRow.agent_id) == agent_id, col(SessionRow.kind) == "member")
    await db.exec(update(SessionRow).where(*chats).values(title=name))


async def add_member(store: SessionStore, group: SessionRow, agent: AgentRow) -> GroupMemberRow:
    """Add `agent` to the group and say so in its transcript; `GroupError` when it is in it already, or it is full.

    Call it under `lock_user`, with no run going. Commits.
    """
    db = store.db
    current = await members_of(db, group.id)
    if any(row.agent_id == agent.id for row in current):
        raise GroupError("already_member", f"{agent.name} is already in this group.")
    if sum(row.can_speak for row in current) >= MAX_MEMBERS:
        raise GroupError("group_full", f"A group has at most {MAX_MEMBERS} agents. Remove one first.")
    last = max((row.position for row in current), default=-1)
    chat, row = _seat(group, agent, handle=handle_for(agent.name, [m.handle for m in current]), position=last + 1)
    db.add(chat)
    await db.flush()
    db.add(row)
    event = GroupEventMessage(event="joined", member_id=row.id, name=row.name, handle=row.handle)
    await store.append(group, event)
    return row


async def remove_member(store: SessionStore, group: SessionRow, row: GroupMemberRow) -> None:
    """Take the member out of the group and say so in its transcript; its chat and its words stay.

    Call it under `lock_user`, with no run going. A second removal changes nothing. Commits.
    """
    # Conditional, so a double click leaves one line in the transcript, not two.
    left = await store.db.exec(
        update(GroupMemberRow)
        .where(col(GroupMemberRow.id) == row.id, col(GroupMemberRow.left_at).is_(None))
        .values(left_at=utcnow())
    )
    if left.rowcount:
        event = GroupEventMessage(event="left", member_id=row.id, name=row.name, handle=row.handle)
        await store.append(group, event, commit=False)
    await store.db.commit()


# --- The discussion -----------------------------------------------------------------------------------------------


def _field(name: str):
    """A top-level field of a message's JSON, as text."""
    return col(MessageRow.data).op("->>")(name)


async def talk_of(db: AsyncSession, group_id: str) -> list[Entry]:
    """The group's messages the turn rules read: from the user's last message on, and any messages of theirs just
    before it that nobody had answered. Its cost doesn't grow with the group's history."""
    in_group = col(MessageRow.session_id) == group_id
    last_user = select(func.max(MessageRow.seq)).where(in_group, col(MessageRow.role) == "user").scalar_subquery()
    # Just after the last turn before that message: what lies between is the user's alone.
    last_turn = (
        select(func.max(MessageRow.seq))
        .where(in_group, col(MessageRow.role) == "member_turn", col(MessageRow.seq) < last_user)
        .scalar_subquery()
    )
    rows = await db.exec(
        select(MessageRow.seq, cast(MessageRow.data, Text))
        .where(in_group, col(MessageRow.seq) > func.coalesce(last_turn, -1), last_user.is_not(None))
        .order_by(col(MessageRow.seq))
    )
    return [Entry(seq, message_adapter.validate_json(str(data))) for seq, data in rows.all()]


async def news_for(db: AsyncSession, row: GroupMemberRow) -> News:
    """What the member hasn't read yet: the user's messages, the others' replies, and who came or went."""
    unread = and_(
        col(MessageRow.session_id) == row.group_id,
        col(MessageRow.seq) > row.seen_through,
        or_(
            col(MessageRow.role) == "user",
            and_(col(MessageRow.role) == "member_turn", _field("outcome") == "said", _field("member_id") != row.id),
            and_(col(MessageRow.role) == "group_event", _field("event").in_(("joined", "left")))
            & (_field("member_id") != row.id),
        ),
    )
    count = (await db.exec(select(func.count()).select_from(MessageRow).where(unread))).one()
    newest = await db.exec(
        select(cast(MessageRow.data, Text)).where(unread).order_by(col(MessageRow.seq).desc()).limit(MAX_MESSAGES)
    )
    messages = [message_adapter.validate_json(str(data)) for data in reversed(newest.all())]
    seen = (await db.exec(select(func.max(MessageRow.seq)).where(MessageRow.session_id == row.group_id))).one()
    return News(messages=messages, skipped=count - len(messages), seen=seen if seen is not None else -1)


async def open_turn(db: AsyncSession, group: SessionRow, seat: Seat, turn: OpenTurn) -> SessionRow:
    """Record on the member that its turn is under way, and give its chat the group's approval mode and its agent's
    current model. Its chat's row; the caller commits, with the turn's prompt and run (ADR-110 §5)."""
    chat = await db.get(SessionRow, seat.row.session_id)
    if chat is None:
        raise LookupError(f"Member {seat.row.id} of group {group.id} has no chat.")
    chat.model = seat.agent.model
    chat.approval_mode = group.approval_mode
    db.add(chat)
    await db.exec(
        update(GroupMemberRow)
        .where(col(GroupMemberRow.id) == seat.row.id)
        .values(open_turn=turn.model_dump(), seen_through=turn.seen)
    )
    return chat


async def close_turn(db: AsyncSession, message: MemberTurnMessage) -> None:
    """Mark the turn over, in the transaction that saves its message in the group: so it is posted exactly once.

    `TurnTakenError` when it isn't open any more. The caller commits.
    """
    closed = await db.exec(
        update(GroupMemberRow)
        .where(
            col(GroupMemberRow.id) == message.member_id,
            col(GroupMemberRow.open_turn).op("->>")("run_id") == message.run_id,
        )
        .values(open_turn=None)
    )
    if not closed.rowcount:
        raise TurnTakenError(f"Turn {message.run_id} of member {message.member_id} was already ended.")


async def open_turns(db: AsyncSession, group_id: str) -> list[tuple[GroupMemberRow, OpenTurn]]:
    """Turns a run that died left open, each with its member, who may have left or lost its agent since."""
    rows = await db.exec(
        select(GroupMemberRow).where(
            col(GroupMemberRow.group_id) == group_id, col(GroupMemberRow.open_turn).is_not(None)
        )
    )
    return [(row, OpenTurn.model_validate(row.open_turn)) for row in rows.all()]
