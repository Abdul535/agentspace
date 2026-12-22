"""The `output_files` table (ADR-056): each file the model showed the user, immutable once saved; its bytes are an
object in the file store, or in the row itself (ADR-086)."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Column, Index, LargeBinary
from sqlmodel import Field, SQLModel

from agentspace.session.models import utcnow


class OutputFileRow(SQLModel, table=True):
    """One shown file: a copy of its bytes when `show_file` ran, so later edits, deletes and undos never touch it."""

    __tablename__ = "output_files"
    __table_args__ = (
        # The session's total, summed against its cap on every save.
        Index("output_files_by_session", "session_id"),
        # The bytes are in exactly one place: the row, or the bucket object it names.
        CheckConstraint("(data IS NULL) <> (object_key IS NULL)", name="output_files_bytes_in_one_place"),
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
    data: bytes | None = Field(default=None, sa_column=Column(LargeBinary, nullable=True))
    """The bytes, when they are kept here: no file store is set (local mode), it failed at save, or the row is older
    than the store (ADR-086). Read through `agentspace.blobs`, never directly."""
    object_key: str | None = None
    """The bytes' object in the file store (`<user>/<session>/outputs/<id>`); None when `data` holds them."""
    created_at: datetime = Field(default_factory=utcnow)
