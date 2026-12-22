"""Saving and reading outputs (ADR-056): one owner's copies, each save checked against the session's cap.

Their bytes go to the file store when there is one, else into the row (ADR-086, `agentspace.blobs`).
"""

import hashlib
from collections.abc import Awaitable, Callable, Sequence
from pathlib import PurePosixPath

from sqlalchemy import func
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from agentspace.ai.messages import FileContent
from agentspace.blobs import keep_bytes, read_bytes, without_bytes
from agentspace.outputs.models import OutputFileRow
from agentspace.outputs.sniff import sniff_output
from agentspace.session.db import release

MAX_FILE_BYTES = 25 * 1024 * 1024
"""The biggest file `show_file` copies."""
MAX_SESSION_BYTES = 200 * 1024 * 1024
"""All of one session's outputs together."""


class OutputLimitError(Exception):
    """Saving would pass a limit; the message is safe to show the model and ends with a full stop."""


def megabytes(size: int) -> str:
    """A byte count as MB with one decimal, for messages."""
    return f"{size / 1024 / 1024:.1f} MB"


class OutputStore:
    """Writes outputs, each save on a connection of its own, so a run holds none while it works."""

    def __init__(
        self,
        db_factory: async_sessionmaker[AsyncSession],
        *,
        max_session_bytes: int = MAX_SESSION_BYTES,
        after_sum: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """`max_session_bytes` caps one session's outputs together (tests lower it).

        `after_sum` is a test hook, awaited between reading the session's total and inserting, to widen the race.
        """
        self.db_factory = db_factory
        self.max_session_bytes = max_session_bytes
        self.after_sum = after_sum

    async def save(self, *, session_id: str, user_id: str, path: str, data: bytes) -> FileContent:
        """Copy `data` as an output named after `path`'s last part; raises `OutputLimitError` over a limit."""
        if not data:
            raise OutputLimitError("The file is empty, so there is nothing to show.")
        if len(data) > MAX_FILE_BYTES:
            raise OutputLimitError(f"The file is {megabytes(len(data))}; the limit is {megabytes(MAX_FILE_BYTES)}.")
        name = PurePosixPath(path).name or "file"
        mime_type, preview = sniff_output(data, name)
        row = OutputFileRow(
            user_id=user_id,
            session_id=session_id,
            name=name,
            mime_type=mime_type,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        async with self.db_factory() as db:
            # A chat already over the cap is refused before the upload, which then costs nothing.
            self._check_room(await self._used(db, session_id), len(data))
            # No connection is held while the bytes go to the file store, which can take a second or two.
            await release(db)
            # Uploaded first, the row written after: an object whose row is refused below is deleted again.
            await keep_bytes(db, row, data, "outputs")
            # One save per session at a time, until commit: two parallel calls can't both fit under the cap.
            await db.exec(select(func.pg_advisory_xact_lock(func.hashtext(f"outputs:{session_id}"))))
            used = await self._used(db, session_id)
            if self.after_sum is not None:
                await self.after_sum()
            self._check_room(used, len(data))
            db.add(row)
            await db.commit()
        return FileContent(id=row.id, name=name, mime_type=mime_type, size=len(data), preview=preview)

    async def _used(self, db: AsyncSession, session_id: str) -> int:
        """The bytes of the session's outputs so far."""
        total = select(func.coalesce(func.sum(OutputFileRow.size), 0)).where(OutputFileRow.session_id == session_id)
        return (await db.exec(total)).one()

    def _check_room(self, used: int, size: int) -> None:
        """Raise `OutputLimitError` when `size` more bytes would take the session past its cap."""
        if used + size > self.max_session_bytes:
            raise OutputLimitError(
                f"This chat's shown files would pass {megabytes(self.max_session_bytes)} "
                f"({megabytes(used)} used); show fewer or smaller files."
            )


def owned(user_id: str, output_ids: Sequence[str]) -> SelectOfScalar[OutputFileRow]:
    """The query for the user's outputs among `output_ids`, without their bytes: `agentspace.blobs` reads those."""
    return (
        select(OutputFileRow)
        .options(without_bytes(OutputFileRow))
        .where(col(OutputFileRow.id).in_(list(output_ids)), OutputFileRow.user_id == user_id)
    )


async def owned_output(db: AsyncSession, user_id: str, output_id: str) -> OutputFileRow | None:
    """The user's output by id, without its bytes (`blobs.open_bytes` streams them), or None, also when it is someone
    else's (ADR-025)."""
    return (await db.exec(owned(user_id, [output_id]))).first()


async def owned_bytes(db: AsyncSession, user_id: str, output_ids: Sequence[str]) -> dict[str, bytes]:
    """The bytes of those of the user's outputs that still exist, by id (an export's embedded images).

    A failing file store raises `blobs.StorageError`.
    """
    if not output_ids:
        return {}
    rows = (await db.exec(owned(user_id, output_ids))).all()
    return await read_bytes(db, rows)
