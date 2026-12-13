"""Database tables for sessions.

A session's transcript is an append-only list of `messages` rows. Each row
links to the previous one through `parent_id` (as pi's session entries do), so
branching can be added later without a schema change; today the chain is linear
and `seq` orders it.
"""

import secrets
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Boolean, CheckConstraint, Column, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel
from sqlmodel.sql.sqltypes import UTCDateTime

from agentspace.ai.messages import ThinkingLevel


def utcnow() -> datetime:
    """The current time in UTC, for row timestamps."""
    return datetime.now(UTC)


LOCAL_USER_ID = "local"
"""The one user of local mode (no login), who also owns every row made before users existed (ADR-025)."""


# JSON columns are JSONB: stored parsed, so Postgres can index and query inside them (ADR-027).


# TS: like a Drizzle table definition: one class is both the table schema and the row type.
class UserRow(SQLModel, table=True):
    """Someone who signed in; their sessions and MCP servers are theirs alone (ADR-025)."""

    __tablename__ = "users"

    id: str = Field(primary_key=True)
    """The sign-in provider's user id (Supabase's `sub`), or `local`."""
    email: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class SessionRow(SQLModel, table=True):
    """One session: which provider and model it uses, how hard it thinks, and its system prompt."""

    __tablename__ = "sessions"

    # TS: `lambda: ...` is an arrow function, here `() => crypto.randomUUID()` without dashes.
    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    """Who owns it; every query filters by it, so other users can't see it exists."""
    title: str | None = None
    provider: str
    model: str
    system_prompt: str
    tools: list[str] = Field(sa_column=Column(JSONB, nullable=False))
    """Names of the tools the agent may call, in order; `bash` still needs the server to enable it."""
    # A plain string column: SQLModel can't map a Literal type itself, so the column is spelled out.
    thinking_level: ThinkingLevel = Field(default="off", sa_column=Column(String, nullable=False))
    """How hard the model thinks on this session's runs (ADR-012)."""
    # A server default too: during a deploy the old code still inserts sessions, without this column.
    allowed_tools: list[str] = Field(
        default_factory=list, sa_column=Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    )
    """Tools the user said "always allow" for (ADR-039): their calls run without asking."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    archived_at: datetime | None = None
    """When the session was archived; archived sessions are left out of the list."""


class MessageRow(SQLModel, table=True):
    """One message of a session's transcript, stored as JSON."""

    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("session_id", "seq"),)

    id: str = Field(default_factory=lambda: secrets.token_hex(8), primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", index=True, ondelete="CASCADE")
    parent_id: str | None = Field(default=None, foreign_key="messages.id")
    seq: int
    role: str
    data: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    """The message itself (`agentspace.ai.messages.Message`), as JSON."""
    created_at: datetime = Field(default_factory=utcnow)


class McpServerRow(SQLModel, table=True):
    """One MCP server from the settings page: a command that starts it, or a remote URL. Every enabled one joins
    its user's runs."""

    __tablename__ = "mcp_servers"
    __table_args__ = (
        UniqueConstraint("user_id", "name"),
        # Exactly one way to reach it: a stdio command or a remote URL (ADR-036 §3).
        CheckConstraint("(command IS NULL) <> (url IS NULL)", name="mcp_servers_command_or_url"),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    name: str
    """Unique per user. Names its tools `mcp__<name>__<tool>`; letters, digits, `_` and `-` only."""
    command: str | None = None
    """A stdio server's one executable, not a shell line: e.g. `npx`. None for a remote server."""
    args: list[str] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    env: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    """Extra environment variables for the process; each value is encrypted for its user (ADR-025)."""
    url: str | None = None
    """A remote server's streamable-HTTP address, encrypted for its user (it may hold a key). None for stdio."""
    headers: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default="{}"))
    """Sent with every request to a remote server; names readable, values encrypted and never sent back."""
    enabled: bool = True
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ProviderKeyRow(SQLModel, table=True):
    """A user's own API key for one model provider; their runs are paid with it (ADR-026)."""

    __tablename__ = "provider_keys"

    user_id: str = Field(foreign_key="users.id", primary_key=True, ondelete="CASCADE")
    provider: str = Field(primary_key=True)
    """A name from the provider registry, e.g. `openrouter`."""
    api_key: str
    """Encrypted for its user (ADR-025); never sent back to the browser."""
    last4: str
    """The key's last four characters, so the settings page can show which key is saved."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class PromptTemplateRow(SQLModel, table=True):
    """A saved prompt the user types as `/name args` in the composer (ADR-044); each user's are their own."""

    __tablename__ = "prompt_templates"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    name: str
    """Unique per user; the command is `/<name>`. Lowercase letters, digits and single hyphens."""
    description: str = ""
    """Shown in the menu; empty means the menu shows the body's first line."""
    body: str
    """The prompt, with `$1`, `$ARGUMENTS` and `${N:-default}` placeholders."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class TodoRow(SQLModel, table=True):
    """A todo from the test page (`/test`); each user sees only their own."""

    __tablename__ = "todos"

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    title: str
    done: bool = False
    created_at: datetime = Field(default_factory=utcnow)


# A run waits `queued` until a worker takes it (ADR-037), is `running` until it ends; `interrupted` means its
# server stopped or went silent (ADR-029).
type RunStatus = Literal["queued", "running", "done", "aborted", "error", "interrupted"]

# What a worker runs: the transcript as it is (the API saved any prompt when it queued the run), or a compaction.
type RunKind = Literal["continue", "compact"]

# A run that holds its session's slot: waiting for a worker or driven by one.
ACTIVE_STATUSES = "status IN ('queued', 'running')"


class RunRow(SQLModel, table=True):
    """One run of a session: queued, then driven by a worker that checks in (ADR-029, ADR-037). Kept after it ends."""

    __tablename__ = "runs"
    __table_args__ = (
        # One active run per session: Postgres refuses a second queued or running row, even from another server.
        Index("runs_one_active", "session_id", unique=True, postgresql_where=text(ACTIVE_STATUSES)),
        # The user's active runs, counted against their cap (ADR-026).
        Index("runs_active_by_user", "user_id", postgresql_where=text(ACTIVE_STATUSES)),
        # The queue, oldest first: what a worker's take scans (ADR-037).
        Index("runs_queued", "queued_at", "id", postgresql_where=text("status = 'queued'")),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE")
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE")
    status: RunStatus = Field(default="queued", sa_column=Column(String, nullable=False))
    kind: RunKind = Field(default="continue", sa_column=Column(String, nullable=False, server_default="continue"))
    owner: str | None = None
    """The worker driving it: `<hostname>:<pid>:<boot id>`, new on every start; None while queued."""
    heartbeat_at: datetime = Field(default_factory=utcnow)
    """The owner's last check-in; set from the database's clock, so servers with skewed clocks agree."""
    # A server default too: during a deploy the old code still inserts rows, without this column (ADR-037).
    queued_at: datetime = Field(
        default_factory=utcnow, sa_column=Column(UTCDateTime, nullable=False, server_default=func.now())
    )
    started_at: datetime | None = None
    """When a worker took it; None while queued."""
    ended_at: datetime | None = None
    awaiting_approval: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default="false"))
    """A tool call of the run waits for the user's answer (ADR-039), so the sidebar can say so."""
