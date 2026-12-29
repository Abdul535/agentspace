"""add mcp_servers.todo_key_hash (ADR-107): the hash our own to-do MCP server knows a user's key by

Revision ID: 0784467b1d61
Revises: 5a125bd4cca9
Create Date: 2026-12-29 12:22:02.788473

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0784467b1d61"
down_revision: str | Sequence[str] | None = "5a125bd4cca9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
"""Give up rather than queue behind a long transaction, which would hold up every other query on the table."""


def upgrade() -> None:
    """Add the empty column and its indexes; the table has a few rows per user, so building them is instant."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.add_column("mcp_servers", sa.Column("todo_key_hash", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.create_index(op.f("ix_mcp_servers_todo_key_hash"), "mcp_servers", ["todo_key_hash"], unique=True)
    op.create_index(
        "uq_mcp_servers_todo_per_user",
        "mcp_servers",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("todo_key_hash IS NOT NULL"),
    )


def downgrade() -> None:
    """Drop the column and its indexes. To-do servers already added stay as rows, but their keys stop working."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_index("uq_mcp_servers_todo_per_user", table_name="mcp_servers")
    op.drop_index(op.f("ix_mcp_servers_todo_key_hash"), table_name="mcp_servers")
    op.drop_column("mcp_servers", "todo_key_hash")
