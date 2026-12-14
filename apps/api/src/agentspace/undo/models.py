"""The `turn_snapshots` table (ADR-050): one row per turn that wrote files, with its before and after trees."""

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import CheckConstraint, Column, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow

# `recording`: the "before" tree is saved and the turn is going (or its worker died before the "after").
# `ready`: both trees and the changed paths are saved. `unavailable`: no snapshot could be taken (`reason` says
# why). `undone`: an undo put the files back to this turn's "before" tree.
type SnapshotStatus = Literal["recording", "ready", "unavailable", "undone"]


class TurnSnapshotRow(SQLModel, table=True):
    """The workspace before and after one turn (a run) that wrote files; the trees live in the shadow repository."""

    __tablename__ = "turn_snapshots"
    __table_args__ = (
        # The session's turns in order: what the chat lists and an undo scans.
        Index("turn_snapshots_by_session", "session_id", "start_index"),
        # A tree for every snapshot that has one, so an undo never meets a row it can't restore.
        CheckConstraint("status = 'unavailable' OR before_tree IS NOT NULL", name="turn_snapshots_have_a_tree"),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE")
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE")
    run_id: str = Field(foreign_key="runs.id", ondelete="CASCADE", unique=True)
    """The run that made the changes: one snapshot per turn, even if two tool calls race to take it."""
    start_index: int
    """The transcript position of the turn's first message (its prompt), so the chat can place the control."""
    end_index: int | None = None
    """The position just after the turn's last message; None until the turn ends."""
    status: SnapshotStatus = Field(default="recording", sa_column=Column(String, nullable=False))
    reason: str | None = None
    """Why there is no snapshot (`unavailable`), safe to show."""
    before_tree: str | None = None
    after_tree: str | None = None
    files: list[dict[str, Any]] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    """The changed paths as `FileChange`s (`{"path", "change"}`); None until the "after" tree is taken."""
    undo_run_id: str | None = None
    """The undo run that claimed this snapshot (the turn it targets, or an earlier one); set as the run is queued."""
    undo_index: int | None = None
    """The transcript position of the undo's `file_undo` message, once undone; branching reads it (ADR-054)."""
    created_at: datetime = Field(default_factory=utcnow)
    undone_at: datetime | None = None
