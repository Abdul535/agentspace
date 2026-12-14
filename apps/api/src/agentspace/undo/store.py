"""The `turn_snapshots` rows (ADR-050): written by a turn as it snapshots, claimed and closed by an undo run."""

from collections.abc import Sequence

from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.undo.models import TurnSnapshotRow
from agentspace.workspace.snapshots import FileChange

# Snapshots an undo can still restore or roll past: not undone, and not missing a tree.
UNDOABLE = col(TurnSnapshotRow.status).in_(("recording", "ready"))
# Oldest turn first.
IN_ORDER = (col(TurnSnapshotRow.start_index), col(TurnSnapshotRow.created_at))
# Snapshots that still stand: everything an undo of an earlier turn rolls back.
STANDING = col(TurnSnapshotRow.status) != "undone"


class SnapshotStore:
    """Reads and writes a session's turn snapshots, each call on a connection of its own."""

    def __init__(self, db_factory: async_sessionmaker[AsyncSession]) -> None:
        """`db_factory` opens a database session per call, so a run holds no connection while it works."""
        self.db_factory = db_factory

    async def start(
        self,
        *,
        session_id: str,
        user_id: str,
        run_id: str,
        start_index: int,
        before_tree: str | None,
        reason: str | None,
    ) -> None:
        """Record a turn's "before" tree, or why it has none; a second call for the same run changes nothing."""
        values = {
            "session_id": session_id,
            "user_id": user_id,
            "run_id": run_id,
            "start_index": start_index,
            "status": "recording" if before_tree else "unavailable",
            "before_tree": before_tree,
            "reason": reason,
        }
        async with self.db_factory() as db:
            row = TurnSnapshotRow.model_validate(values)
            # The unique run id makes this idempotent: a retried or doubled write keeps the first snapshot.
            await db.exec(
                insert(TurnSnapshotRow).values(row.model_dump()).on_conflict_do_nothing(index_elements=["run_id"])
            )
            await db.commit()

    async def finish(
        self, run_id: str, *, end_index: int, after_tree: str | None, files: Sequence[FileChange] | None
    ) -> None:
        """Close a turn's snapshot: where it ended, and its "after" tree and changed paths when they were taken."""
        async with self.db_factory() as db:
            await db.exec(
                update(TurnSnapshotRow).where(col(TurnSnapshotRow.run_id) == run_id).values(end_index=end_index)
            )
            if after_tree is not None and files is not None:
                # Only a turn still recording becomes ready: an undo that already rolled it back wins.
                await db.exec(
                    update(TurnSnapshotRow)
                    .where(col(TurnSnapshotRow.run_id) == run_id, col(TurnSnapshotRow.status) == "recording")
                    .values(status="ready", after_tree=after_tree, files=[f.model_dump() for f in files])
                )
            await db.commit()

    async def claimed(self, undo_run_id: str) -> list[TurnSnapshotRow]:
        """The snapshots an undo run claimed, oldest first; the first one's "before" tree is where it goes back to."""
        async with self.db_factory() as db:
            query = select(TurnSnapshotRow).where(col(TurnSnapshotRow.undo_run_id) == undo_run_id).order_by(*IN_ORDER)
            return list(await db.exec(query))

    async def mark_undone(self, undo_run_id: str, at_index: int) -> None:
        """Mark what the undo run claimed as undone, once its files are back; `at_index` is its message's position."""
        async with self.db_factory() as db:
            await db.exec(
                update(TurnSnapshotRow)
                .where(col(TurnSnapshotRow.undo_run_id) == undo_run_id, STANDING)
                .values(status="undone", undone_at=func.now(), undo_index=at_index)
            )
            await db.commit()


async def session_snapshots(db: AsyncSession, session_id: str) -> list[TurnSnapshotRow]:
    """The session's turn snapshots, oldest turn first; the caller checked who owns the session."""
    query = select(TurnSnapshotRow).where(col(TurnSnapshotRow.session_id) == session_id).order_by(*IN_ORDER)
    return list(await db.exec(query))


async def claim_undo(db: AsyncSession, *, session_id: str, snapshot_id: str, undo_run_id: str) -> str | None:
    """Claim snapshot `snapshot_id` and every later standing one for an undo run; or say why it can't be undone.

    Runs inside the transaction that queues the run (`RunManager.enqueue`'s `claim`), so the session's run slot
    is held: no turn can add a snapshot meanwhile, and two undos can't both claim.
    """
    target = (
        await db.exec(
            select(TurnSnapshotRow)
            .where(col(TurnSnapshotRow.id) == snapshot_id, col(TurnSnapshotRow.session_id) == session_id)
            .with_for_update()
        )
    ).first()
    if target is None:
        return "That turn has no file changes to undo."
    if target.status == "undone":
        return "This turn's file changes were already undone."
    if target.status == "unavailable" or target.before_tree is None:
        return f"This turn's files weren't saved, so they can't be put back: {target.reason or 'no snapshot.'}"
    await db.exec(
        update(TurnSnapshotRow)
        .where(
            col(TurnSnapshotRow.session_id) == session_id,
            col(TurnSnapshotRow.start_index) >= target.start_index,
            STANDING,
        )
        .values(undo_run_id=undo_run_id)
    )
    return None


def undo_preview(rows: Sequence[TurnSnapshotRow], target: TurnSnapshotRow) -> list[FileChange] | None:
    """What undoing `target` would change, from the saved paths of it and every later standing turn.

    Each path is seen from before `target` to now: added (the undo removes it), modified or deleted (written
    back). None when a turn's paths aren't known: still going, its worker died before the "after" tree, or a
    later turn had no snapshot (its changes go back too, but were never listed).
    """
    later = [r for r in rows if r.start_index >= target.start_index and r.status != "undone"]
    first: dict[str, str] = {}
    last: dict[str, str] = {}
    for row in later:
        if row.files is None:
            return None
        for item in row.files:
            change = FileChange.model_validate(item)
            first.setdefault(change.path, change.change)
            last[change.path] = change.change
    preview: list[FileChange] = []
    for path, was in first.items():
        existed = was != "added"
        exists = last[path] != "deleted"
        if existed and exists:
            preview.append(FileChange(path=path, change="modified"))
        elif existed:
            preview.append(FileChange(path=path, change="deleted"))
        elif exists:
            preview.append(FileChange(path=path, change="added"))
        # Made and removed again after the snapshot: nothing to undo.
    return sorted(preview, key=lambda c: c.path)
