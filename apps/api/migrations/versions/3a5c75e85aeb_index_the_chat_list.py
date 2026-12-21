"""index the chat list (ADR-076): a page at a time by latest activity, and each user's latest archive

Revision ID: 3a5c75e85aeb
Revises: e7abf5f26dce
Create Date: 2026-12-22 00:04:48.883238

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a5c75e85aeb"
down_revision: str | Sequence[str] | None = "e7abf5f26dce"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Each index: its name, its columns and the rows it holds, as `SessionRow.__table_args__` declares them.
INDEXES = [
    ("sessions_listed", ["user_id", "updated_at", "id"], "archived_at IS NULL AND parent_session_id IS NULL"),
    ("sessions_archived", ["user_id", "archived_at"], "archived_at IS NOT NULL"),
]


def upgrade() -> None:
    """Build both indexes without holding back writes to `sessions`, so the servers still running keep working."""
    # CONCURRENTLY can't run in a transaction, hence the autocommit block; it waits for open transactions to end rather
    # than blocking writers. A build that failed halfway leaves an invalid index: dropped first, so a retry rebuilds.
    with op.get_context().autocommit_block():
        for name, columns, rows in INDEXES:
            op.drop_index(name, table_name="sessions", if_exists=True, postgresql_concurrently=True)
            op.create_index(name, "sessions", columns, postgresql_where=sa.text(rows), postgresql_concurrently=True)


def downgrade() -> None:
    """Drop both indexes, without blocking writes either."""
    with op.get_context().autocommit_block():
        for name, _, _ in INDEXES:
            op.drop_index(name, table_name="sessions", if_exists=True, postgresql_concurrently=True)
