"""The `tasks` table (ADR-055): slow work a tool started in the background, and its result for the model."""

import secrets
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Column, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow

# What a task runs: a shell command, or a subagent (ADR-052).
# TS: type TaskKind = "bash" | "subagent"
type TaskKind = Literal["bash", "subagent"]

# `running` until it ends; `interrupted` means its server stopped or went silent, and it never runs again.
type TaskStatus = Literal["running", "done", "failed", "stopped", "timed_out", "interrupted"]

RUNNING_TASK = "status = 'running'"
"""The filter of the partial indexes on running tasks."""


def new_task_id() -> str:
    """A short id the model can copy back: `task_` and 12 hex characters."""
    return f"task_{secrets.token_hex(6)}"


class TaskRow(SQLModel, table=True):
    """One background task of a session, driven by the worker that started it; kept after it ends."""

    __tablename__ = "tasks"
    __table_args__ = (
        # The session's tasks, newest first: the task list and the `task` tool.
        Index("tasks_by_session", "session_id", "started_at"),
        # Running tasks, counted against the caps and checked in by their owner.
        Index("tasks_running_by_user", "user_id", postgresql_where=text(RUNNING_TASK)),
        Index("tasks_running_by_owner", "owner", postgresql_where=text(RUNNING_TASK)),
        # Results waiting to reach the model: what every run's poll reads.
        Index(
            "tasks_undelivered",
            "session_id",
            postgresql_where=text("status <> 'running' AND delivered_at IS NULL"),
        ),
    )

    id: str = Field(default_factory=new_task_id, primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE")
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE")
    tool_call_id: str
    """The call that started it; the chat links the two."""
    kind: TaskKind = Field(sa_column=Column(String, nullable=False))
    label: str
    """The command, or the subagent's description, cut to `LABEL_MAX_CHARS`."""
    status: TaskStatus = Field(default="running", sa_column=Column(String, nullable=False))
    owner: str
    """The process driving it, as `RunManager.owner` names it."""
    heartbeat_at: datetime = Field(default_factory=utcnow)
    started_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = None
    output_tail: str = Field(default="", sa_column=Column(Text, nullable=False, server_default=""))
    """The end of the output so far (a command), or a line of progress (a subagent), for the task list."""
    result: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB))
    """The final `ToolResult` as JSON: what the model reads, and details for the UI. None while running."""
    child_session_id: str | None = Field(default=None, foreign_key="sessions.id", ondelete="SET NULL")
    """A subagent's own session (ADR-052)."""
    notify: bool = True
    """Whether its end starts a run when the session is idle; False once the user stopped it."""
    delivered_at: datetime | None = None
    """When its result went into the transcript (or a `task` call read it); None while waiting to."""
