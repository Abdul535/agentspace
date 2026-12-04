"""add run queue: runs wait `queued` until a worker takes them (ADR-037)

Revision ID: b511bc1c7699
Revises: 3b465a6b3187
Create Date: 2026-12-04 19:14:10.452708

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b511bc1c7699"
down_revision: str | Sequence[str] | None = "3b465a6b3187"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVE = sa.text("status IN ('queued', 'running')")
RUNNING = sa.text("status = 'running'")


def upgrade() -> None:
    """Add what a queued run needs, and make the slot and cap indexes count queued runs too."""
    op.add_column("runs", sa.Column("kind", sa.String(), server_default="continue", nullable=False))
    # Existing rows ran already, so `now()` is as good a queue time as any; the old code, still running during the
    # deploy, inserts rows without it.
    op.add_column(
        "runs",
        sa.Column("queued_at", sqlmodel.sql.sqltypes.UTCDateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.alter_column("runs", "owner", existing_type=sa.String(), nullable=True)
    op.alter_column("runs", "started_at", existing_type=sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True)
    # Dropped and made again in this one transaction, so no other writer ever sees the table without them.
    op.drop_index("runs_one_active", table_name="runs")
    op.drop_index("runs_active_by_user", table_name="runs")
    op.create_index("runs_one_active", "runs", ["session_id"], unique=True, postgresql_where=ACTIVE)
    op.create_index("runs_active_by_user", "runs", ["user_id"], postgresql_where=ACTIVE)
    op.create_index("runs_queued", "runs", ["queued_at", "id"], postgresql_where=sa.text("status = 'queued'"))


def downgrade() -> None:
    """Back to runs that start where they are claimed; queued runs are dropped, as the old code can't take them."""
    op.execute("DELETE FROM runs WHERE status = 'queued'")
    op.drop_index("runs_queued", table_name="runs")
    op.drop_index("runs_active_by_user", table_name="runs")
    op.drop_index("runs_one_active", table_name="runs")
    op.create_index("runs_active_by_user", "runs", ["user_id"], postgresql_where=RUNNING)
    op.create_index("runs_one_active", "runs", ["session_id"], unique=True, postgresql_where=RUNNING)
    op.execute("UPDATE runs SET started_at = queued_at WHERE started_at IS NULL")
    op.execute("UPDATE runs SET owner = '' WHERE owner IS NULL")
    op.alter_column("runs", "started_at", existing_type=sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False)
    op.alter_column("runs", "owner", existing_type=sa.String(), nullable=False)
    op.drop_column("runs", "queued_at")
    op.drop_column("runs", "kind")
