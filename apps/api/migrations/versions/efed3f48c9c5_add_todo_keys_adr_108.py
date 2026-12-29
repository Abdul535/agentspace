"""add todo_keys (ADR-108): the keys a user's own programs reach their to-dos with, saved as hashes

Revision ID: efed3f48c9c5
Revises: 0784467b1d61
Create Date: 2026-12-29 13:55:46.325683

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "efed3f48c9c5"
down_revision: str | Sequence[str] | None = "0784467b1d61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
"""Give up rather than queue behind a long transaction: the foreign key takes a lock on `users`."""


def upgrade() -> None:
    """Add the empty table. Old code never reads it, so either version can run against it."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.create_table(
        "todo_keys",
        sa.Column("id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("user_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("key_hash", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("hint", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("last_used_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "name"),
    )
    op.create_index(op.f("ix_todo_keys_key_hash"), "todo_keys", ["key_hash"], unique=True)


def downgrade() -> None:
    """Drop the table: every key stops working, and users make new ones. The to-dos stay."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_index(op.f("ix_todo_keys_key_hash"), table_name="todo_keys")
    op.drop_table("todo_keys")
