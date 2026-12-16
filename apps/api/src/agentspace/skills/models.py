"""The `skills` table (ADR-069 §1): one row per skill a user made in the app."""

import uuid
from datetime import datetime

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow


class SkillRow(SQLModel, table=True):
    """One of a user's own skills: a `SKILL.md` kept as its parts; every query filters by `user_id` (ADR-025)."""

    __tablename__ = "skills"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    name: str
    """Unique per user and never changed: agents, `@` mentions and `/skill:` refer to the skill by it."""
    description: str
    """When the model should use it; the only part the system prompt shows."""
    body: str
    """The instructions, as Markdown."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
