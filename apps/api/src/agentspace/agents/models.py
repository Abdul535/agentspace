"""The `agents` table (ADR-059 §1): each user's saved agents, versioned by a counter."""

import uuid
from datetime import datetime

from sqlalchemy import Column, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow


class AgentRow(SQLModel, table=True):
    """A user's agent: its instructions, default model, and the tools, skills and MCP servers it may use."""

    __tablename__ = "agents"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", index=True, ondelete="CASCADE")
    name: str
    """Unique per user; shown in the picker and the chat header."""
    description: str = ""
    instructions: str
    """The system prompt's preamble; the tools, rules and workspace sections are added on every run."""
    model: str
    """The model its new chats start with; each chat can switch it after."""
    tools: list[str] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    """Grantable tool names (`policy.GRANTABLE_TOOLS`), in order; empty means none."""
    skills: list[str] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    """Skill names it may read; empty means none."""
    mcp_servers: list[str] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    """Ids of the user's MCP servers it may use; empty means none."""
    version: int = 1
    """Goes up by one on every save; a save must name the version it edited (ADR-059 §1)."""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
