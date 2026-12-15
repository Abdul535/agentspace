"""add sessions.approval_mode (ADR-063): ask before risky tools, or give the agent full access

Revision ID: e3e620cefe99
Revises: 2636454a3712
Create Date: 2026-12-16 00:45:21.932076

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e3e620cefe99"
down_revision: str | Sequence[str] | None = "2636454a3712"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the column, defaulting to "ask" so every existing chat keeps asking as before."""
    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("approval_mode", sa.String(), server_default=sa.text("'ask'"), nullable=False))
        batch_op.create_check_constraint("sessions_approval_mode_known", "approval_mode IN ('ask', 'full')")


def downgrade() -> None:
    """Drop the column; every chat asks again."""
    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.drop_constraint("sessions_approval_mode_known", type_="check")
        batch_op.drop_column("approval_mode")
