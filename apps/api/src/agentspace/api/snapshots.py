"""HTTP routes for undoing a turn's file changes (ADR-050): list the session's turn snapshots, and undo one."""

from collections.abc import AsyncIterable
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.api.deps import RunsDep, SessionRowDep, StoreDep, TasksDep, queue_run, spends
from agentspace.api.sessions import RUN_EVENTS, no_transform, stream
from agentspace.runs import QueuedRun
from agentspace.session.db import release
from agentspace.undo.models import SnapshotStatus, TurnSnapshotRow
from agentspace.undo.store import claim_undo, session_snapshots, undo_preview
from agentspace.workspace.snapshots import FileChange

router = APIRouter(prefix="/sessions", tags=["sessions"])


class TurnSnapshotPublic(BaseModel):
    """One turn that wrote files, as the chat shows it under the turn."""

    id: str
    start_index: int
    """The transcript position of the first message the turn added."""
    end_index: int | None
    """The position just after its last message; None while it is going (or its worker died)."""
    status: SnapshotStatus
    reason: str | None
    """Why the turn has no snapshot, when `status` is `unavailable`."""
    files: list[FileChange] | None
    """What the turn itself changed; None until it ended."""
    undo_files: list[FileChange] | None
    """What undoing it would change now, later turns included (`added` files go, the others come back); None
    when that isn't known. Empty when nothing would change."""
    later_turns: int
    """How many later turns' file changes an undo of this one rolls back too."""
    undoable: bool
    """Whether it can be undone at all (a run going is checked by the caller: the session's `running`)."""


def public(rows: list[TurnSnapshotRow], row: TurnSnapshotRow) -> TurnSnapshotPublic:
    """A row for the chat, with what undoing it would change given the turns after it."""
    standing = row.status in ("recording", "ready")
    later = [r for r in rows if r.start_index > row.start_index and r.status != "undone"]
    files = [FileChange.model_validate(f) for f in row.files] if row.files is not None else None
    return TurnSnapshotPublic(
        id=row.id,
        start_index=row.start_index,
        end_index=row.end_index,
        status=row.status,
        reason=row.reason,
        files=files,
        undo_files=undo_preview(rows, row) if standing else None,
        later_turns=len(later),
        undoable=standing,
    )


@router.get("/{session_id}/snapshots")
async def list_snapshots(session: SessionRowDep, store: StoreDep) -> list[TurnSnapshotPublic]:
    """The session's turns that wrote files, oldest first, each with what undoing it would change.

    Read from the database only: listing never wakes a sleeping sandbox.
    """
    rows = await session_snapshots(store.db, session.id)
    return [public(rows, row) for row in rows]


async def queue_undo(
    snapshot_id: str, session: SessionRowDep, store: StoreDep, runs: RunsDep, tasks: TasksDep
) -> QueuedRun:
    """Queue an undo run claiming the snapshot; 409 while a run is going, 422 if it can't be undone, 404 unknown."""

    async def claim(db: AsyncSession, run_id: str) -> str | None:
        """Claim the turn (and the later ones) for this run, in the transaction that queues it."""
        # A background command could write again right after the files went back (ADR-055 §9).
        if await tasks.running(db, session.id):
            return "A background task is still running in this chat. Wait for it to finish, or stop it, then undo."
        return await claim_undo(db, session_id=session.id, snapshot_id=snapshot_id, undo_run_id=run_id)

    return await queue_run(runs, session, store, "undo", claim=claim)


# The busy message the web app shows; the generic one talks about prompts.
BUSY: dict[int | str, dict] = {409: {"description": "A run is going; wait for it to finish, then undo."}}


@router.post(
    "/{session_id}/snapshots/{snapshot_id}/undo",
    response_class=EventSourceResponse,
    responses={**RUN_EVENTS, **BUSY},
    dependencies=[Depends(no_transform)],
)
@spends("runs")
async def undo_turn(
    queued: Annotated[QueuedRun, Depends(queue_undo)], session: SessionRowDep, store: StoreDep, runs: RunsDep
) -> AsyncIterable[ServerSentEvent]:
    """Put the files back to how they were before this turn, undoing every later turn's file changes too.

    Queued as a run, so nothing else runs on the session meanwhile, and streamed like `.../compact`. The run
    saves a `file_undo` message, or a notice saying why it failed. Needs no model or API key.
    """
    await release(store.db)
    async for event in stream(runs, session.id, queued.run_id, queued.start_id):
        yield event
