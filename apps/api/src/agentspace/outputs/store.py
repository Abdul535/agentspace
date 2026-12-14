"""Saving and reading outputs (ADR-056): one owner's copies, each save checked against the session's cap."""

import hashlib
from collections.abc import Awaitable, Callable, Sequence
from pathlib import PurePosixPath

from sqlalchemy import func
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.ai.messages import FileContent
from agentspace.outputs.models import OutputFileRow
from agentspace.outputs.sniff import sniff_output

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
            data=data,
        )
        async with self.db_factory() as db:
            # One save per session at a time, until commit: two parallel calls can't both fit under the cap.
            await db.exec(select(func.pg_advisory_xact_lock(func.hashtext(f"outputs:{session_id}"))))
            used = (
                await db.exec(
                    select(func.coalesce(func.sum(OutputFileRow.size), 0)).where(OutputFileRow.session_id == session_id)
                )
            ).one()
            if self.after_sum is not None:
                await self.after_sum()
            if used + len(data) > self.max_session_bytes:
                raise OutputLimitError(
                    f"This chat's shown files would pass {megabytes(self.max_session_bytes)} "
                    f"({megabytes(used)} used); show fewer or smaller files."
                )
            db.add(row)
            await db.commit()
        return FileContent(id=row.id, name=name, mime_type=mime_type, size=len(data), preview=preview)


async def owned_output(db: AsyncSession, user_id: str, output_id: str) -> OutputFileRow | None:
    """The user's output by id, or None, also when it is someone else's (ADR-025)."""
    return (
        await db.exec(select(OutputFileRow).where(OutputFileRow.id == output_id, OutputFileRow.user_id == user_id))
    ).first()


async def owned_bytes(db: AsyncSession, user_id: str, output_ids: Sequence[str]) -> dict[str, bytes]:
    """The bytes of those of the user's outputs that still exist, by id, in one query (for export)."""
    if not output_ids:
        return {}
    rows = await db.exec(
        select(OutputFileRow.id, OutputFileRow.data).where(
            col(OutputFileRow.id).in_(list(output_ids)), OutputFileRow.user_id == user_id
        )
    )
    # TS: a dict comprehension, like Object.fromEntries(rows.map(([id, data]) => [id, data])).
    return {output_id: data for output_id, data in rows.all()}
