"""add group chats (ADR-110): `sessions.kind`, and which agents are in each group

Revision ID: c5e8e13c21b5
Revises: efed3f48c9c5
Create Date: 2026-12-29 16:03:02.518302

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c5e8e13c21b5"
down_revision: str | Sequence[str] | None = "efed3f48c9c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
"""Give up rather than queue behind a long transaction: this locks `sessions`, which every request reads."""
CURRENT = sa.text("left_at IS NULL")
KIND_KNOWN = (
    "kind = 'chat' OR (kind = 'group' AND parent_session_id IS NULL)"
    " OR (kind = 'member' AND parent_session_id IS NOT NULL)"
)


def upgrade() -> None:
    """Only additions: old code keeps inserting chats, which get the default kind."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    # A constant default: Postgres adds the column without rewriting the table. Every row so far is a chat.
    op.add_column("sessions", sa.Column("kind", sa.String(), server_default=sa.text("'chat'"), nullable=False))
    # `NOT VALID`: checks new rows only, so the table isn't read while it is locked; validated below.
    op.execute(f"ALTER TABLE sessions ADD CONSTRAINT sessions_kind_known CHECK ({KIND_KNOWN}) NOT VALID")
    op.create_table(
        "group_members",
        sa.Column("id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("group_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("session_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("agent_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("handle", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("seen_through", sa.Integer(), nullable=False),
        sa.Column("open_turn", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
        sa.Column("joined_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("left_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["group_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id"),
    )
    # The table is new and empty, so its indexes build at once.
    op.create_index(
        "group_members_agent", "group_members", ["group_id", "agent_id"], unique=True, postgresql_where=CURRENT
    )
    op.create_index(
        "group_members_handle", "group_members", ["group_id", "handle"], unique=True, postgresql_where=CURRENT
    )
    op.create_index(op.f("ix_group_members_agent_id"), "group_members", ["agent_id"])
    op.create_index(op.f("ix_group_members_group_id"), "group_members", ["group_id"])
    # After the commit, whose lock would otherwise keep every query off `sessions` while its rows are read; validating
    # lets reads and writes go on. Every row passes: each is a chat.
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE sessions VALIDATE CONSTRAINT sessions_kind_known")


def downgrade() -> None:
    """Drop who is in which group. The groups stay in the chat list as plain chats that can be read, and their
    members' chats as chats with a parent."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_table("group_members")
    op.drop_constraint("sessions_kind_known", "sessions", type_="check")
    op.drop_column("sessions", "kind")
