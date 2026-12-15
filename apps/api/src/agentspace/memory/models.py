"""The memory tables (ADR-065 §1): one row per remembered fact, and one reflector cursor per user."""

import uuid
from datetime import date, datetime
from typing import Literal

from sqlalchemy import CheckConstraint, Column, Computed, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow

# Where a memory applies: every chat of the user, the chats of one agent (its "project"), or one chat.
# TS: type MemoryScope = "user" | "project" | "chat"
type MemoryScope = Literal["user", "project", "chat"]

# Who wrote it last: the agent's `memory` tool, the reflector, or the user on the Memory page.
type MemorySource = Literal["agent", "reflector", "user"]


class MemoryRow(SQLModel, table=True):
    """One remembered fact, owned by one user; every query filters by `user_id` (ADR-025)."""

    __tablename__ = "memories"
    __table_args__ = (
        CheckConstraint("scope IN ('user', 'project', 'chat')", name="memories_scope_known"),
        CheckConstraint("source IN ('agent', 'reflector', 'user')", name="memories_source_known"),
        # Each scope says which of the two keys it uses, so a row can't be half one scope and half another.
        CheckConstraint(
            "(scope = 'user' AND agent_id IS NULL AND session_id IS NULL)"
            " OR (scope = 'project' AND session_id IS NULL)"
            " OR (scope = 'chat' AND agent_id IS NULL AND session_id IS NOT NULL)",
            name="memories_scope_keys",
        ),
        # The same fact saved twice (a retry, two tabs, the reflector and the tool at once) is one row.
        UniqueConstraint("user_id", "fingerprint", name="memories_one_per_fact"),
        Index("memories_search", "search", postgresql_using="gin"),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    scope: MemoryScope = Field(sa_column=Column(String, nullable=False))
    agent_id: str | None = Field(default=None, foreign_key="agents.id", ondelete="CASCADE", index=True)
    """For `project`: the custom agent whose chats it applies to; None is the built-in default agent."""
    session_id: str | None = Field(default=None, foreign_key="sessions.id", ondelete="CASCADE", index=True)
    """For `chat`: the chat it belongs to."""
    content: str
    """The fact, one or two sentences, whitespace collapsed (`store.MAX_CONTENT` at most)."""
    fingerprint: str
    """Hash of the scope, its key and the lower-cased content; unique per user, so a fact is saved once."""
    source: MemorySource = Field(sa_column=Column(String, nullable=False))
    version: int = 1
    """Goes up on every edit; edits name the version they read, so a stale one loses (ADR-059 §1's rule)."""
    # Kept up to date by Postgres from `content`, so the read path's full-text search uses an index.
    search: str | None = Field(
        default=None,
        sa_column=Column(TSVECTOR, Computed("to_tsvector('english', content)", persisted=True), nullable=True),
    )
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None
    """When a run last put it in its prompt; the reflector reads it to judge what has gone stale."""


class MemoryReflectionRow(SQLModel, table=True):
    """Where the reflector got to for one user, and who holds that user's pass right now (ADR-065 §3)."""

    __tablename__ = "memory_reflections"

    user_id: str = Field(primary_key=True, foreign_key="users.id", ondelete="CASCADE")
    reflected_through: datetime | None = None
    """Chats updated at or before this were read; the next pass reads the ones updated after it."""
    lease_id: str | None = None
    """The pass that holds the user now; its writes commit only while it still holds this lease."""
    leased_until: datetime | None = None
    """When the lease runs out; a crashed pass's lease expires and the next tick takes the user again."""
    last_run_at: datetime | None = None
    """When the last pass ended, worked or not; passes for one user are at least the min interval apart."""
    last_error: str | None = None
    """Why the last pass changed nothing (no key, the model failed), for the Memory page."""
    day: date | None = None
    runs_today: int = 0
    """Passes on `day`, capped per user per day, so a broken model can't burn the user's credit."""
