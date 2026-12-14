"""The `playbooks` table (ADR-057 §1): each user's saved playbooks, versioned by a counter."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Column, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow


class PlaybookRow(SQLModel, table=True):
    """A user's playbook: named inputs and ordered steps, stored as JSON in `plan.Step`'s shape."""

    __tablename__ = "playbooks"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    name: str
    description: str = ""
    inputs: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    """`plan.PlaybookInput`s as JSON."""
    steps: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    """`plan.PromptStep` and `plan.EmbedStep`s as JSON, in order."""
    version: int = 1
    """Goes up by one on every save; a save must name the version it edited (ADR-057 §1)."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
