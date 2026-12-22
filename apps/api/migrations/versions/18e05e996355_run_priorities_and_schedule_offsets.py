"""run priorities and schedule offsets (ADR-084): people's runs before background ones, schedules spread out

Revision ID: 18e05e996355
Revises: 5986cc1f0fd2
Create Date: 2026-12-22 17:40:13.809310

Safe with the code before it still running, as in a rolling deploy or a rollback: a run it queues without a
priority is a person's (the column's default), and a schedule it moves on has no offset for that one start, which
the new code reads as the schedule's own time (`timing.due_of`), so nothing runs twice.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "18e05e996355"
down_revision: str | Sequence[str] | None = "5986cc1f0fd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPREAD_SECONDS = 300
"""`timing.SPREAD` when this was written; copied, so a later change to it can't change what this migration did."""
LOCK_TIMEOUT = "5s"
"""How long each change waits for its table's lock: behind a long transaction it fails, to be run again, rather
than hold up every query on the table while it waits."""

# Each schedule's offset from its id, the sum `timing.offset_seconds` does: the first six bytes of its SHA-256,
# as a number, modulo the spread. Six bytes fit a bigint without a sign.
OFFSET = (
    f"(('x' || encode(substr(sha256(convert_to(id, 'UTF8')), 1, 6), 'hex'))::bit(48)::bigint % {SPREAD_SECONDS})::int"
)
QUEUE = ("runs_queued_by_priority", ["priority", "queued_at", "id"])
OLD_QUEUE = ("runs_queued", ["queued_at", "id"])


def upgrade() -> None:
    """Add the run priority and schedule offsets, move each schedule's next start by its offset, swap the index."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    # A constant default: Postgres adds each column without rewriting the table.
    op.add_column("runs", sa.Column("priority", sa.SmallInteger(), server_default="0", nullable=False))
    op.add_column("schedules", sa.Column("offset_seconds", sa.Integer(), server_default="0", nullable=False))
    # Every schedule's moment, all at once: a few rows per user, so one short statement.
    op.execute(
        "UPDATE schedules SET offset_seconds = spread.seconds,"
        " next_fire_at = schedules.next_fire_at + make_interval(secs => spread.seconds)"
        f" FROM (SELECT id, {OFFSET} AS seconds FROM schedules) AS spread WHERE schedules.id = spread.id"
    )
    op.create_check_constraint(
        "schedules_offset_in_spread", "schedules", f"offset_seconds >= 0 AND offset_seconds < {SPREAD_SECONDS}"
    )
    # Outside the transaction, so building it never holds up the runs being queued and taken meanwhile. A build that
    # failed halfway leaves an invalid index: dropped first, so running this again rebuilds it.
    with op.get_context().autocommit_block():
        name, columns = QUEUE
        op.drop_index(name, table_name="runs", if_exists=True, postgresql_concurrently=True)
        op.create_index(
            name, "runs", columns, postgresql_where=sa.text("status = 'queued'"), postgresql_concurrently=True
        )
        # The old take reads the new index too, sorting the queue it holds, so a rollback still finds it.
        op.drop_index(OLD_QUEUE[0], table_name="runs", if_exists=True, postgresql_concurrently=True)


def downgrade() -> None:
    """Put back the old queue index, start each schedule at its time again, and drop both columns."""
    with op.get_context().autocommit_block():
        name, columns = OLD_QUEUE
        op.drop_index(name, table_name="runs", if_exists=True, postgresql_concurrently=True)
        op.create_index(
            name, "runs", columns, postgresql_where=sa.text("status = 'queued'"), postgresql_concurrently=True
        )
        op.drop_index(QUEUE[0], table_name="runs", if_exists=True, postgresql_concurrently=True)
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.execute("UPDATE schedules SET next_fire_at = next_fire_at - make_interval(secs => offset_seconds)")
    op.drop_constraint("schedules_offset_in_spread", "schedules", type_="check")
    op.drop_column("schedules", "offset_seconds")
    op.drop_column("runs", "priority")
