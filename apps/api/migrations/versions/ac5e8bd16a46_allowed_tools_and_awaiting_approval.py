"""tool approval: the tools a session always allows, and whether a run waits for an answer (ADR-039)

Revision ID: ac5e8bd16a46
Revises: 6b25facb9151
Create Date: 2026-12-10 03:27:39.183143

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "ac5e8bd16a46"
down_revision: str | Sequence[str] | None = "6b25facb9151"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add `runs.awaiting_approval` and `sessions.allowed_tools`, with defaults so old code can still insert."""
    op.add_column("runs", sa.Column("awaiting_approval", sa.Boolean(), server_default="false", nullable=False))
    op.add_column(
        "sessions",
        sa.Column("allowed_tools", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
    )


def downgrade() -> None:
    """Drop both columns."""
    op.drop_column("sessions", "allowed_tools")
    op.drop_column("runs", "awaiting_approval")
