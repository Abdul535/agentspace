"""store images apart from messages, and index the messages read without the transcript (ADR-077)

Revision ID: 5986cc1f0fd2
Revises: 3a5c75e85aeb
Create Date: 2026-12-22 01:25:19.717110

"""

import base64
import json
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5986cc1f0fd2"
down_revision: str | Sequence[str] | None = "3a5c75e85aeb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Each index on `messages`: its name, its columns and the rows it holds, as `MessageRow.__table_args__` declares them.
INDEXES = [
    ("messages_summaries", ["session_id", "seq"], "role = 'compaction_summary'"),
    ("messages_playbook_steps", ["session_id", "seq"], "role = 'playbook_step'"),
    (
        "messages_tool_results",
        ["session_id", sa.literal_column("(data ->> 'tool_name')"), "seq"],
        "role = 'tool_result'",
    ),
]


def upgrade() -> None:
    """Add the images table, then build the message indexes and drop the redundant one without holding back writes
    to `messages`.

    Messages saved before keep their images inline as base64 (ADR-015); the app reads both shapes, so no row is
    rewritten here.
    """
    op.create_table(
        "images",
        sa.Column("id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("user_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("session_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("mime_type", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_images_session_id"), "images", ["session_id"], unique=False)
    # CONCURRENTLY can't run in a transaction, hence the autocommit block; it waits for open transactions to end rather
    # than blocking writers. A build that failed halfway leaves an invalid index: dropped first, so a retry rebuilds.
    with op.get_context().autocommit_block():
        for name, columns, rows in INDEXES:
            op.drop_index(name, table_name="messages", if_exists=True, postgresql_concurrently=True)
            op.create_index(name, "messages", columns, postgresql_where=sa.text(rows), postgresql_concurrently=True)
        # The unique (session_id, seq) index serves every lookup by chat. With this one beside it, a planner that
        # misjudges a chat's size reads all of a long chat to sort it, where a page needs its last 50 rows.
        op.drop_index("ix_messages_session_id", table_name="messages", if_exists=True, postgresql_concurrently=True)


def downgrade() -> None:
    """Put each stored image back into its messages, then the chat index back and the others away without blocking
    writes, then drop the images table: the code before reads every chat as it was.
    """
    inline_images()
    with op.get_context().autocommit_block():
        op.drop_index("ix_messages_session_id", table_name="messages", if_exists=True, postgresql_concurrently=True)
        op.create_index("ix_messages_session_id", "messages", ["session_id"], postgresql_concurrently=True)
        for name, _, _ in INDEXES:
            op.drop_index(name, table_name="messages", if_exists=True, postgresql_concurrently=True)
    op.drop_index(op.f("ix_images_session_id"), table_name="images")
    op.drop_table("images")


# A message that points at a stored image: one of its blocks is an image with an id. A plain string, never input.
POINTS_AT_IMAGE = """jsonb_path_exists(data, '$.content[*] ? (@.type == "image" && exists(@.id))')"""
BATCH = 200
"""Messages rewritten per round, so no read holds a huge result."""
GONE = "[Image not shown: its saved copy is gone.]"
"""Stands in for an image whose copy is missing, as `LOST_IMAGE` does in the app; copied, so this revision stays put."""


def inline_images() -> None:
    """Write each stored image's bytes back into the messages that point at it, as base64 (ADR-015), in batches."""
    bind = op.get_bind()
    after = ""
    while True:
        rows = bind.execute(
            sa.text(
                f"SELECT id, data::text FROM messages WHERE id > :after AND {POINTS_AT_IMAGE} ORDER BY id LIMIT {BATCH}"
            ),
            {"after": after},
        ).all()
        if not rows:
            return
        # TS: like `rows.map(([id, text]) => [id, JSON.parse(text)])`.
        messages = [(message_id, json.loads(text)) for message_id, text in rows]
        ids = [block["id"] for _, message in messages for block in message["content"] if stored(block)]
        found = bind.execute(
            sa.text("SELECT id, data FROM images WHERE id IN :ids").bindparams(sa.bindparam("ids", expanding=True)),
            {"ids": ids},
        ).all()
        data = {image_id: base64.b64encode(raw).decode() for image_id, raw in found}
        for message_id, message in messages:
            message["content"] = [inline(block, data) for block in message["content"]]
            bind.execute(
                sa.text("UPDATE messages SET data = CAST(:data AS jsonb) WHERE id = :id"),
                {"data": json.dumps(message), "id": message_id},
            )
        after = rows[-1][0]


def stored(block: dict) -> bool:
    """Whether a content block is an image kept in the images table."""
    return block.get("type") == "image" and bool(block.get("id"))


def inline(block: dict, data: dict[str, str]) -> dict:
    """The block as the code before reads it: a stored image with its bytes inline, or a note if they're gone."""
    if not stored(block):
        return block
    if block["id"] not in data:
        return {"type": "text", "text": GONE}
    return {"type": "image", "data": data[block["id"]], "mime_type": block["mime_type"]}
