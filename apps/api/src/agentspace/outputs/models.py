"""The `output_files` table (ADR-056): the bytes of each file the model showed the user, immutable once saved."""

import uuid
from datetime import datetime

from sqlalchemy import Column, Index, LargeBinary
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow


class OutputFileRow(SQLModel, table=True):
    """One shown file: a copy of its bytes when `show_file` ran, so later edits, deletes and undos never touch it."""

    __tablename__ = "output_files"
    __table_args__ = (
        # The session's total, summed against its cap on every save.
        Index("output_files_by_session", "session_id"),
    )

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE")
    """Who may download it; every read filters by it (ADR-025)."""
    session_id: str = Field(foreign_key="sessions.id", ondelete="CASCADE")
    """The session whose run showed it; a branch's copied messages still reach it by id and owner."""
    name: str
    mime_type: str
    size: int
    sha256: str
    # shortcut: bytes live in Postgres under a per-session cap; move to object storage if outputs outgrow it.
    data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    created_at: datetime = Field(default_factory=utcnow)
