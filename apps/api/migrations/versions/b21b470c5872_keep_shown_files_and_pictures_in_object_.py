"""keep the bytes of shown files and stored pictures in a file store, their rows naming the object (ADR-086)

Revision ID: b21b470c5872
Revises: 18e05e996355
Create Date: 2026-12-22 20:12:17.112035

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b21b470c5872"
down_revision: str | Sequence[str] | None = "18e05e996355"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Each table whose bytes may move, and the name of its check that they are in exactly one place.
TABLES = [("output_files", "output_files_bytes_in_one_place"), ("images", "images_bytes_in_one_place")]
LOCK_TIMEOUT = "5s"
"""How long each change waits for its table's lock: behind a long transaction it fails, to be run again, rather
than hold up every query on the table while it waits."""


def upgrade() -> None:
    """Let a row name a bucket object instead of holding its bytes.

    Rows saved before keep their bytes and are read as they are, so none is rewritten here. Each check is added
    `NOT VALID` (new rows only, no scan while the table is locked), then validated after the commit, which reads every
    row without blocking writes; every existing row passes, holding its bytes and no key.
    """
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for table, check in TABLES:
        op.add_column(table, sa.Column("object_key", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        op.alter_column(table, "data", existing_type=sa.LargeBinary(), nullable=True)
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {check} CHECK ((data IS NULL) <> (object_key IS NULL)) NOT VALID"
        )
    # Outside the transaction, whose locks would otherwise keep every query off the tables while their rows are read;
    # validating takes a lock that lets reads and writes go on. Validating a valid check again does nothing.
    with op.get_context().autocommit_block():
        for table, check in TABLES:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {check}")


def downgrade() -> None:
    """Back to bytes in rows only; refused while any row's bytes are in the file store, which SQL can't fetch back."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    connection = op.get_bind()
    for table, _ in TABLES:
        stored = connection.execute(sa.text(f"SELECT count(*) FROM {table} WHERE object_key IS NOT NULL")).scalar_one()
        if stored:
            raise RuntimeError(
                f"{stored} rows of {table} have their bytes in the file store: copy them back into `data` "
                "(and clear `object_key`) before downgrading."
            )
    for table, check in TABLES:
        op.drop_constraint(check, table, type_="check")
        op.drop_column(table, "object_key")
        op.alter_column(table, "data", existing_type=sa.LargeBinary(), nullable=False)
