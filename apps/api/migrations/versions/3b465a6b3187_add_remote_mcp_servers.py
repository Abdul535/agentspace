"""add remote MCP servers: a URL and headers instead of a command (ADR-036 §3)

Revision ID: 3b465a6b3187
Revises: 08f8cb127d20
Create Date: 2026-12-02 21:16:26.134203

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "3b465a6b3187"
down_revision: str | Sequence[str] | None = "08f8cb127d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema: only additions, so servers still running the old code keep working (expand first)."""
    op.add_column("mcp_servers", sa.Column("url", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column(
        "mcp_servers",
        sa.Column("headers", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
    )
    op.alter_column("mcp_servers", "command", existing_type=sa.VARCHAR(), nullable=True)
    op.create_check_constraint("mcp_servers_command_or_url", "mcp_servers", "(command IS NULL) <> (url IS NULL)")


def downgrade() -> None:
    """Downgrade schema; remote servers have no command, so they are deleted."""
    op.drop_constraint("mcp_servers_command_or_url", "mcp_servers", type_="check")
    op.execute("DELETE FROM mcp_servers WHERE command IS NULL")
    op.alter_column("mcp_servers", "command", existing_type=sa.VARCHAR(), nullable=False)
    op.drop_column("mcp_servers", "headers")
    op.drop_column("mcp_servers", "url")
