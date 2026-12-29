"""The `group_members` table (ADR-110 §1): which agents are, or were, in each group."""

import uuid
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import Column, Index, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow

CURRENT = text("left_at IS NULL")


class OpenTurn(BaseModel):
    """A turn a member was given and whose outcome isn't in the group's transcript yet (ADR-110 §5)."""

    run_id: str
    round: int
    seen: int
    """The group's newest message when the turn began (`MemberTurnMessage.seen`)."""
    start: int
    """Where in the member's own chat its answer starts: just after the turn's prompt."""


class GroupMemberRow(SQLModel, table=True):
    """One agent's membership of a group. Kept after it leaves, as its chat and the group's history point at it."""

    __tablename__ = "group_members"
    __table_args__ = (
        # An agent is in a group once, and a handle names one member; both may come back after leaving.
        Index("group_members_agent", "group_id", "agent_id", unique=True, postgresql_where=CURRENT),
        Index("group_members_handle", "group_id", "handle", unique=True, postgresql_where=CURRENT),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    group_id: str = Field(foreign_key="sessions.id", index=True, ondelete="CASCADE")
    session_id: str = Field(foreign_key="sessions.id", unique=True, ondelete="CASCADE")
    """The member's own chat (`SessionRow.kind` = `member`)."""
    agent_id: str | None = Field(default=None, foreign_key="agents.id", index=True, ondelete="SET NULL")
    """None once the agent was deleted: the member then stays by name and gets no more turns."""
    name: str
    """The agent's name, kept current on rename; the last one it had once it was deleted."""
    handle: str
    """What `@` calls it by; fixed when it joins, so old messages stay true."""
    position: int
    """Its place in the order members speak in."""
    seen_through: int = -1
    """The position of the newest group message it was given; -1 before its first turn."""
    open_turn: dict | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    """The `OpenTurn` under way, as JSON; None between turns."""
    joined_at: datetime = Field(default_factory=utcnow)
    left_at: datetime | None = None

    @property
    def can_speak(self) -> bool:
        """Whether it can be given a turn: still in the group, and its agent still exists."""
        return self.left_at is None and self.agent_id is not None
