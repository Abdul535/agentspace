"""Tables for scheduled runs (ADR-046): each schedule, and a row per time it fired."""

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Column, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow

# `active` schedules fire; `paused` ones wait for the user (paused by them, or by repeated failures).
type ScheduleStatus = Literal["active", "paused"]

# `firing`: claimed, the run not queued yet. Then `queued` (with a run), `skipped` (session busy, cap) or `failed`.
type FireOutcome = Literal["firing", "queued", "skipped", "failed"]


class ScheduleRow(SQLModel, table=True):
    """A prompt that runs on one session on a timer; its owner and session own it (cascade delete)."""

    __tablename__ = "schedules"
    __table_args__ = (
        # The due schedules, soonest first: what every scheduler's tick scans.
        Index("schedules_due", "next_fire_at", postgresql_where=text("status = 'active'")),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    session_id: str = Field(foreign_key="sessions.id", index=True, ondelete="CASCADE")
    name: str
    prompt: str
    frequency: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    """A `timing.Frequency` as JSON: `{"type": "interval", "minutes": 60}` or `{"type": "cron", "expression": …}`."""
    timezone: str
    """IANA name a cron expression is read in, e.g. `Europe/London`."""
    status: ScheduleStatus = Field(default="active", sa_column=Column(String, nullable=False))
    pause_reason: str | None = None
    """Why it paused itself (repeated failures, archived session); None when the user paused it or it is active."""
    next_fire_at: datetime
    """When it is due next; kept while paused, recomputed on resume."""
    counting_from: datetime = Field(default_factory=utcnow)
    """Failures before this don't count toward pausing it; moved on resume."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ScheduleFireRow(SQLModel, table=True):
    """One due time of a schedule and what came of it: a queued run, a skip or a failure."""

    __tablename__ = "schedule_fires"
    __table_args__ = (
        # The truth behind "once per due time": two schedulers can never record the same slot (ADR-046 §1).
        UniqueConstraint("schedule_id", "due_at", name="schedule_fires_once"),
        # Fires a crashed scheduler left half-done, for the tick that fails them.
        Index("schedule_fires_firing", "fired_at", postgresql_where=text("outcome = 'firing'")),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    schedule_id: str = Field(foreign_key="schedules.id", ondelete="CASCADE")
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    due_at: datetime
    fired_at: datetime
    outcome: FireOutcome = Field(default="firing", sa_column=Column(String, nullable=False))
    detail: str | None = None
    """Why it was skipped or failed, for the user."""
    # No foreign key: a run row may be cleaned up one day; the fire still says it happened.
    run_id: str | None = None
