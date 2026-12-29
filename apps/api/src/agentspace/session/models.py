"""Database tables for sessions.

A session's transcript is an append-only list of `messages` rows. Each row
links to the previous one through `parent_id` (as pi's session entries do); the
chain is linear and `seq` orders it. A branch (ADR-054) is a new session that
copies a prefix of another's chain and records where it came from.
"""

import secrets
import uuid
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel
from sqlmodel.sql.sqltypes import UTCDateTime

from agentspace.agent.approval import ApprovalMode
from agentspace.ai.messages import ThinkingLevel


def utcnow() -> datetime:
    """The current time in UTC, for row timestamps."""
    return datetime.now(UTC)


# What a session is (ADR-110): an ordinary chat (a subagent's too), a group, or one member's own chat in a group.
type SessionKind = Literal["chat", "group", "member"]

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
    # An agent id always comes with its name; a name alone means the agent was deleted (ADR-059 §2).
    __table_args__ = (
        CheckConstraint("agent_id IS NULL OR agent_name IS NOT NULL", name="sessions_agent_has_name"),
        CheckConstraint("approval_mode IN ('ask', 'full')", name="sessions_approval_mode_known"),
        # A member's chat belongs to a group; a group belongs to nobody (ADR-110).
        CheckConstraint(
            "kind = 'chat' OR (kind = 'group' AND parent_session_id IS NULL)"
            " OR (kind = 'member' AND parent_session_id IS NOT NULL)",
            name="sessions_kind_known",
        ),
        # The memory reflector's scan for chats changed since a user's cursor (ADR-065 §3).
        Index("sessions_top_level_updated", "updated_at", postgresql_where=text("parent_session_id IS NULL")),
        # The chat list, a page at a time by (activity, id), and its newest activity for the list's version (ADR-076).
        Index(
            "sessions_listed",
            "user_id",
            "updated_at",
            "id",
            postgresql_where=text("archived_at IS NULL AND parent_session_id IS NULL"),
        ),
        # The user's latest archive, which the list's version also follows (ADR-076).
        Index("sessions_archived", "user_id", "archived_at", postgresql_where=text("archived_at IS NOT NULL")),
    )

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
    # A server default too, so the old code can still insert sessions during a deploy.
    approval_mode: ApprovalMode = Field(
        default="ask", sa_column=Column(String, nullable=False, server_default=text("'ask'"))
    )
    """Whether risky tools ask first (`ask`) or every call runs without asking (`full`, ADR-063)."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    archived_at: datetime | None = None
    """When the session was archived; archived sessions are left out of the list."""
    parent_session_id: str | None = Field(default=None, foreign_key="sessions.id", index=True, ondelete="CASCADE")
    """The session whose `subagent` call started this one (ADR-052), or the group of a member's chat (ADR-110); None
    for a session the user started. A child is left out of the sidebar, works in its parent's workspace and is never
    offered `subagent`. `is_subagent` and `kind` tell the two apart."""
    # A server default too, so the old code can still insert sessions during a deploy.
    kind: SessionKind = Field(default="chat", sa_column=Column(String, nullable=False, server_default=text("'chat'")))
    """`chat`, `group` or `member` (ADR-110)."""
    # Branching (ADR-054): set once when the branch is made, never changed after.
    branched_from_session_id: str | None = Field(
        default=None, foreign_key="sessions.id", ondelete="SET NULL", index=True
    )
    """The chat this one was branched from; None for a chat that isn't a branch, or whose source was deleted."""
    # `use_alter`: sessions and messages point at each other, so this key is added after both tables exist.
    branched_from_message_id: str | None = Field(
        default=None,
        sa_column=Column(
            String,
            ForeignKey(
                "messages.id", ondelete="SET NULL", use_alter=True, name="sessions_branched_from_message_id_fkey"
            ),
            nullable=True,
        ),
    )
    """The source's last copied message, a node of its `parent_id` chain; None when nothing was copied or it's gone."""
    branched_at: int | None = None
    """How many messages were copied: the branch's own messages start at this position. Not None means a branch."""
    branch_files_tree: str | None = None
    """The source's snapshot tree (ADR-050) the branch's files were copied from; None when there was none to copy."""
    # Custom agents (ADR-059 §2). `SET NULL` keeps `agent_name`, so a chat whose agent was deleted is told apart
    # from a default one and refuses to run, instead of quietly getting every tool.
    agent_id: str | None = Field(default=None, foreign_key="agents.id", ondelete="SET NULL", index=True)
    """The agent this chat runs as; None for the built-in default, or when its agent was deleted."""
    agent_name: str | None = None
    """The agent's name, kept current on rename; set with `agent_id` None means its agent was deleted."""

    # TS: a getter; Pydantic leaves properties out of the row's fields, so it is never a column.
    @property
    def is_subagent(self) -> bool:
        """Whether another chat's `subagent` call started this one (ADR-052)."""
        return self.kind == "chat" and self.parent_session_id is not None

    @property
    def agent_deleted(self) -> bool:
        """Whether this chat's agent was deleted: it then can't run (ADR-059 §2)."""
        return self.agent_id is None and self.agent_name is not None

    @property
    def workspace_session_id(self) -> str:
        """The session whose workspace folder or sandbox this session's tools use: a child shares its parent's, and a
        group's members share the group's."""
        return self.parent_session_id or self.id


def new_message_id() -> str:
    """A new message's id, made in Python: `SessionStore.append` writes it with plain SQL, not through the ORM."""
    return secrets.token_hex(8)


class MessageRow(SQLModel, table=True):
    """One message of a session's transcript, stored as JSON."""

    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("session_id", "seq"),
        # The few messages a run or the chat page looks up without reading the transcript (ADR-077): the latest
        # compaction summary, where the model's context starts; playbook steps; tool results by tool, such as the
        # latest to-do list or the tools `tool_search` loaded.
        Index("messages_summaries", "session_id", "seq", postgresql_where=text("role = 'compaction_summary'")),
        Index("messages_playbook_steps", "session_id", "seq", postgresql_where=text("role = 'playbook_step'")),
        Index(
            "messages_tool_results",
            "session_id",
            text("(data ->> 'tool_name')"),
            "seq",
            postgresql_where=text("role = 'tool_result'"),
        ),
    )

    id: str = Field(default_factory=new_message_id, primary_key=True)
    # No index of its own: the unique (session_id, seq) index serves lookups by chat, and the planner then always
    # reads a page of a long chat from its end instead of sorting the whole chat (ADR-077).
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE")
    parent_id: str | None = Field(default=None, foreign_key="messages.id")
    seq: int
    role: str
    data: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    """The message itself (`agentspace.ai.messages.Message`), as JSON."""
    created_at: datetime = Field(default_factory=utcnow)


class SessionPromptRow(SQLModel, table=True):
    """A chat's frozen system prompt (ADR-099): the exact text its runs send, kept until compaction, a model switch or
    a change of tools. A table of its own, so reading sessions never reads a prompt of tens of kilobytes."""

    __tablename__ = "session_prompts"

    session_id: str = Field(foreign_key="sessions.id", primary_key=True, ondelete="CASCADE")
    # Server defaults, so rows saved before these columns existed still load; their old key rebuilds them anyway.
    prompt_id: str = Field(default="", sa_column=Column(String, nullable=False, server_default=text("''")))
    """Names this build of the prompt; prompt-change notes say which build they update (ADR-100)."""
    key: str
    """What the prompt was built for (`frozen_prompt.prompt_key`); a run whose key differs builds a new one."""
    text: str
    context_files: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    """The `ContextFileNote`s of the files in `text`, so a run that reuses it shows what the agent follows."""
    state: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )
    """The `PromptState` of `text`: what the agent was told, to work out what changed since (ADR-100)."""
    at: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    """The transcript position the prompt was built at."""
    updated_at: datetime = Field(default_factory=utcnow)


class ImageRow(SQLModel, table=True):
    """An image pasted into a prompt or returned by a tool (ADR-077), immutable once saved; its bytes are an object in
    the file store, or in the row itself (ADR-086).

    Its message keeps only its id (`ImageContent.id`), so reading a transcript never reads image bytes.
    """

    __tablename__ = "images"
    __table_args__ = (
        # The bytes are in exactly one place: the row, or the bucket object it names (ADR-086).
        CheckConstraint("(data IS NULL) <> (object_key IS NULL)", name="images_bytes_in_one_place"),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE")
    """Who may read it; every read filters by it (ADR-025)."""
    session_id: str = Field(foreign_key="sessions.id", index=True, ondelete="CASCADE")
    """The chat it was saved in; a branch's copied messages still reach it by id and owner (ADR-054)."""
    mime_type: str
    """One of `image/png`, `image/jpeg`, `image/gif`, `image/webp` (ADR-015)."""
    size: int
    """Bytes."""
    data: bytes | None = Field(default=None, sa_column=Column(LargeBinary, nullable=True))
    """The bytes, when they are kept here: no file store is set (local mode), it failed at save, or the row is older
    than the store (ADR-086). Read through `agentspace.session.images`, never directly."""
    object_key: str | None = None
    """The bytes' object in the file store (`<user>/<session>/images/<id>`); None when `data` holds them."""
    created_at: datetime = Field(default_factory=utcnow)


class McpServerRow(SQLModel, table=True):
    """One MCP server from the settings page: a command that starts it, or a remote URL. Every enabled one joins
    its user's runs. One of them may be our own to-do server (ADR-107), which the page adds with a key."""

    __tablename__ = "mcp_servers"
    __table_args__ = (
        UniqueConstraint("user_id", "name"),
        # Exactly one way to reach it: a stdio command or a remote URL (ADR-036 §3).
        CheckConstraint("(command IS NULL) <> (url IS NULL)", name="mcp_servers_command_or_url"),
        # One to-do server per user, also when Add is clicked in two tabs at once.
        Index(
            "uq_mcp_servers_todo_per_user",
            "user_id",
            unique=True,
            postgresql_where=text("todo_key_hash IS NOT NULL"),
        ),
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
    todo_key_hash: str | None = Field(default=None, index=True, unique=True)
    """Set only on our own to-do server (ADR-107): the hash it knows this user's key by. The key is in `headers`."""
    enabled: bool = True
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ComposioSessionRow(SQLModel, table=True):
    """A user's Composio session, where their built-in `composio` MCP server lives (ADR-067). Holds no secret."""

    __tablename__ = "composio_sessions"

    user_id: str = Field(primary_key=True, foreign_key="users.id", ondelete="CASCADE")
    session_id: str
    """Composio's id for the session; it never expires."""
    mcp_url: str
    """The session's MCP address. Useless without our project key, which is never saved."""
    key_fingerprint: str
    """Which project key made the session: another key is another Composio project, where it doesn't exist."""
    created_at: datetime = Field(default_factory=utcnow)


# The sign-in states of a remote MCP server (ADR-047 §3).
type SignInStatus = Literal["needs_sign_in", "connected", "expired", "error"]


class McpOAuthRow(SQLModel, table=True):
    """A remote MCP server's OAuth sign-in: where to get tokens, our client there, and the tokens (ADR-047)."""

    __tablename__ = "mcp_oauth"
    __table_args__ = (
        CheckConstraint("status IN ('needs_sign_in', 'connected', 'expired', 'error')", name="mcp_oauth_status_known"),
        # Connected means there is a token to send, and only then.
        CheckConstraint("(status = 'connected') = (access_token IS NOT NULL)", name="mcp_oauth_connected_has_token"),
    )

    server_id: str = Field(primary_key=True, foreign_key="mcp_servers.id", ondelete="CASCADE")
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    status: SignInStatus = Field(sa_column=Column(String, nullable=False))
    error: str | None = None
    """Why the last sign-in or refresh failed, for the MCP page; never holds a token."""
    resource_metadata_url: str | None = None
    """The `resource_metadata` the server's 401 pointed at, which discovery reads first."""
    auth_server: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    """The discovered authorization server (`mcp.oauth.AuthServer`): issuer, endpoints, resource, scope."""
    client: str | None = None
    """Our registered client there (`mcp.oauth.OAuthClient` as JSON), encrypted for the user: it may hold a secret."""
    access_token: str | None = None
    """Encrypted for the user (ADR-025); never sent to the browser or a sandbox."""
    refresh_token: str | None = None
    """Encrypted for the user; None when the server gave none (then an expired token means signing in again)."""
    expires_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class McpOAuthPendingRow(SQLModel, table=True):
    """A sign-in started and not finished yet: what the callback needs, found by the hash of its `state`."""

    __tablename__ = "mcp_oauth_pending"

    state_hash: str = Field(primary_key=True)
    """SHA-256 of the `state` sent to the provider, so a leaked table holds no usable state."""
    server_id: str = Field(foreign_key="mcp_servers.id", index=True, ondelete="CASCADE")
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    flow: str
    """The PKCE verifier, redirect URI, authorization server and client, as JSON encrypted for the user."""
    expires_at: datetime
    created_at: datetime = Field(default_factory=utcnow)


class ProviderKeyRow(SQLModel, table=True):
    """A user's own API key for one provider; what they use there is paid with it (ADR-026, ADR-072)."""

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
    """A to-do, from the test page (`/test`) or the to-do MCP server (ADR-107); each user sees only their own."""

    __tablename__ = "todos"

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    title: str
    done: bool = False
    created_at: datetime = Field(default_factory=utcnow)


class TodoKeyRow(SQLModel, table=True):
    """A key the user made for a program of their own, such as a coding agent, to reach their to-dos with (ADR-108).

    The key itself is shown once and never saved. The key of agentspace's own agents is on their `mcp_servers` row.
    """

    __tablename__ = "todo_keys"
    # One key per name, so a double click can't leave a second key nobody knows of.
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE")
    name: str
    """Where the user uses it, in their words: "Claude Code"."""
    key_hash: str = Field(index=True, unique=True)
    hint: str
    """The key's last characters, to tell two keys apart."""
    created_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None
    """The last time it let someone in, to the minute; None until then."""


# A run waits `queued` until a worker takes it (ADR-037), is `running` until it ends; `interrupted` means its
# server stopped or went silent (ADR-029).
type RunStatus = Literal["queued", "running", "done", "aborted", "error", "interrupted"]

# What a worker runs: the transcript as it is (the API saved any prompt when it queued the run), a compaction,
# an undo of file changes (ADR-050), or a new branch's file copy and then its first prompt, if any (ADR-054). `group`
# gives a group's members their turns, each a `member` run on the same worker, never queued (ADR-110).
type RunKind = Literal["continue", "compact", "undo", "branch", "playbook", "group", "member"]


# TS: like `enum RunPriority { Person = 0, Background = 1 }`; each member is also a plain int.
class RunPriority(IntEnum):
    """Who waits for a run to start, which decides when a worker takes it (ADR-084); the lower goes first."""

    PERSON = 0
    """Someone is watching for it: a prompt they typed, a continue, compact, undo, branch or playbook."""
    BACKGROUND = 1
    """Nobody is watching it start: a schedule's prompt, a background task's result coming back."""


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
        # The queue of each priority, oldest first: a worker's take reads the head of each (ADR-037, ADR-084).
        Index("runs_queued_by_priority", "priority", "queued_at", "id", postgresql_where=text("status = 'queued'")),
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
    # A server default too: during a deploy the old code still inserts rows without it, all as people's.
    priority: int = Field(
        default=RunPriority.PERSON, sa_column=Column(SmallInteger, nullable=False, server_default="0")
    )
    """A `RunPriority`: a person's runs are taken first, background ones once they've waited longer (ADR-084)."""
