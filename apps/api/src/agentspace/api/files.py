"""HTTP routes for the files panel (ADR-058): a session's workspace folders, files, per-turn diffs, and waking it.

Every route is the session owner's only (another user's session is a 404) and none starts a sleeping sandbox
except `wake`. File bytes are served like outputs (ADR-056 §5): typed from their bytes, sandboxed, downloaded.
Every route gives its DB connection back before it calls the vendor (ADR-074).
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.api.deps import DBDep, SandboxesDep, SessionRowDep, SettingsDep, StoreDep, refusal, spends
from agentspace.api.outputs import SANDBOX_CSP, disposition
from agentspace.api.transfers import BUSY_RESPONSE, ClosingStreamingResponse, transfer_slot
from agentspace.config import Settings
from agentspace.session.db import release
from agentspace.session.models import SessionRow
from agentspace.undo.models import TurnSnapshotRow
from agentspace.workspace.browse import Away, FilesError, FilesErrorKind, SessionFiles, open_files, wake
from agentspace.workspace.sandboxes import Sandboxes

router = APIRouter(prefix="/sessions", tags=["files"])

MIB = 1024 * 1024
# A preview reads at most this much; bigger files are offered as a download only.
MAX_PREVIEW_BYTES = 5 * MIB
# A download reads at most this much, the same cap as `show_file` (ADR-056 §6).
MAX_DOWNLOAD_BYTES = 25 * MIB

# Each kind of failure as the status the web app acts on.
STATUS_OF: dict[FilesErrorKind, int] = {
    "bad_path": status.HTTP_400_BAD_REQUEST,
    "not_found": status.HTTP_404_NOT_FOUND,
    "wrong_kind": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "too_big": status.HTTP_413_CONTENT_TOO_LARGE,
    "failed": status.HTTP_502_BAD_GATEWAY,
}


class WorkspaceEntry(BaseModel):
    """One file or folder in a listing."""

    name: str
    path: str
    """From the workspace root, with `/` separators; what the other routes take as `path`."""
    kind: Literal["file", "dir"]
    heavy: bool
    """A folder known to hold thousands of files (`node_modules`, `.git`, …): opened only when asked."""


class FolderListing(BaseModel):
    """One folder of a workspace that is there to read."""

    status: Literal["ready"] = "ready"
    path: str
    entries: list[WorkspaceEntry]
    total: int
    """How many entries the folder has; more than `entries` when it was cut at the cap."""
    truncated: bool


class WorkspaceAway(BaseModel):
    """No files to show now: the sandbox is asleep (wake it to look), there is none yet, or no Daytona key."""

    status: Literal["asleep", "empty", "no_key"]
    message: str


class TurnFileDiff(BaseModel):
    """How one turn changed one file."""

    status: Literal["ready"] = "ready"
    path: str
    change: Literal["added", "modified", "deleted"]
    patch: str | None
    """The unified diff; None when `binary` or `too_big`."""
    binary: bool
    too_big: bool


class WakeResult(BaseModel):
    """The workspace after a wake: running, or there was none to wake."""

    status: Literal["ready", "empty"]


# The error bodies every route here may answer with.
ERRORS: dict[int | str, dict] = {
    400: {"description": "The path leads outside the workspace."},
    404: {"description": "No such session (or it is someone else's), file or folder."},
    422: {"description": "A file where a folder was expected, or the other way round."},
    502: {"description": "The workspace couldn't be read (the sandbox failed, or git did)."},
}


def http_error(exc: FilesError) -> HTTPException:
    """The `HTTPException` for a failed request; a too-big file says its size, so the panel can show it."""
    if exc.kind == "too_big":
        return HTTPException(STATUS_OF[exc.kind], {"code": "too_big", "message": str(exc), "size": exc.size})
    return HTTPException(STATUS_OF[exc.kind], str(exc))


async def opened(
    session: SessionRow, settings: Settings, sandboxes: Sandboxes | None, db: AsyncSession
) -> SessionFiles | Away:
    """The session's workspace for reading, or why not; a vendor failure is a 502.

    Gives the request's DB connection back first: what follows waits on the vendor, up to 30 s a call.
    """
    await release(db)
    try:
        return await open_files(session, settings=settings, sandboxes=sandboxes)
    except FilesError as exc:
        raise http_error(exc) from exc


@router.get("/{session_id}/files", responses=ERRORS)
@spends("sandbox")
async def list_folder(
    session: SessionRowDep,
    settings: SettingsDep,
    sandboxes: SandboxesDep,
    db: DBDep,
    path: Annotated[str, Query(max_length=4096)] = ".",
) -> FolderListing | WorkspaceAway:
    """One folder of the session's workspace, folders first; or `asleep` / `empty`. Never wakes the sandbox."""
    files = await opened(session, settings, sandboxes, db)
    if isinstance(files, Away):
        return WorkspaceAway(status=files.status, message=files.message)
    try:
        folder = await files.folder(path)
    except FilesError as exc:
        raise http_error(exc) from exc
    entries = [WorkspaceEntry(name=e.name, path=e.path, kind=e.kind, heavy=e.heavy) for e in folder.entries]
    return FolderListing(path=folder.path, entries=entries, total=folder.total, truncated=folder.total > len(entries))


class FileMatches(BaseModel):
    """Files of the workspace whose path matches a search, best first: the `@` picker's Files group (ADR-064)."""

    status: Literal["ready"] = "ready"
    query: str
    paths: list[str]
    truncated: bool
    """The workspace has more files than one search reads, so a match may be missing; type more of its path."""


# The most matches one search returns: the picker shows a handful, and a narrower query finds the rest.
MAX_MATCHES = 50


@router.get("/{session_id}/files/search", responses=ERRORS)
@spends("sandbox")
async def search_files(
    session: SessionRowDep,
    settings: SettingsDep,
    sandboxes: SandboxesDep,
    db: DBDep,
    q: Annotated[str, Query(max_length=200)] = "",
) -> FileMatches | WorkspaceAway:
    """Files whose path contains `q` (any case), names first; or `asleep` / `empty`. Never wakes the sandbox."""
    files = await opened(session, settings, sandboxes, db)
    if isinstance(files, Away):
        return WorkspaceAway(status=files.status, message=files.message)
    try:
        found = await files.search(q, limit=MAX_MATCHES)
    except FilesError as exc:
        raise http_error(exc) from exc
    return FileMatches(query=q, paths=found.paths, truncated=found.truncated)


FILE_RESPONSES: dict[int | str, dict] = {
    200: {
        "description": "The file's bytes, as an attachment typed from its content. `X-File-Preview` says how the "
        "panel may show it (ADR-056 §4) and `X-File-Size` its size.",
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    },
    409: {"description": "The sandbox is asleep (`code: asleep`) or there is no workspace (`code: empty`)."},
    413: {"description": "Over the preview or download cap; the body has the file's `size`."},
    **ERRORS,
    **BUSY_RESPONSE,
}


# A counted transfer (ADR-086): the slot is held until the last piece is sent.
@router.get(
    "/{session_id}/files/content",
    response_class=Response,
    responses=FILE_RESPONSES,
    dependencies=[Depends(transfer_slot)],
)
@spends("sandbox")
async def read_file(
    session: SessionRowDep,
    settings: SettingsDep,
    sandboxes: SandboxesDep,
    db: DBDep,
    path: Annotated[str, Query(min_length=1, max_length=4096)],
    download: bool = False,
) -> Response:
    """A workspace file's bytes, capped at 5 MB for a preview and 25 MB for a download; never rendered.

    Sent a piece at a time as the workspace reads it, so a big file never sits whole in this server's memory; typed
    from its first bytes.
    """
    files = await opened(session, settings, sandboxes, db)
    if isinstance(files, Away):
        raise HTTPException(status.HTTP_409_CONFLICT, refusal(files.status, files.message))
    try:
        file = await files.open(path, max_bytes=MAX_DOWNLOAD_BYTES if download else MAX_PREVIEW_BYTES)
    except FilesError as exc:
        raise http_error(exc) from exc
    return ClosingStreamingResponse(
        file.pieces,
        media_type=file.mime_type,
        headers={
            # Known before the first byte, so the browser shows progress and a cut-off body reads as cut.
            "Content-Length": str(file.size),
            "Content-Disposition": disposition(file.name),
            "Content-Security-Policy": SANDBOX_CSP,
            "X-Content-Type-Options": "nosniff",
            # The file changes under the same URL as the agent works, and the browser's cache isn't per user.
            "Cache-Control": "no-store",
            "X-File-Preview": file.preview,
            "X-File-Size": str(file.size),
        },
    )


@router.get("/{session_id}/snapshots/{snapshot_id}/diff", responses={**ERRORS, 409: {"description": "Still going."}})
@spends("sandbox")
async def turn_diff(
    snapshot_id: str,
    session: SessionRowDep,
    store: StoreDep,
    settings: SettingsDep,
    sandboxes: SandboxesDep,
    path: Annotated[str, Query(min_length=1, max_length=4096)],
) -> TurnFileDiff | WorkspaceAway:
    """How one turn changed one of its files, from its "before" tree to its "after" tree (ADR-050)."""
    row = (
        await store.db.exec(
            select(TurnSnapshotRow).where(
                col(TurnSnapshotRow.id) == snapshot_id, col(TurnSnapshotRow.session_id) == session.id
            )
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That turn has no file changes.")
    if row.status == "unavailable":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, row.reason or "This turn's files weren't saved.")
    if row.after_tree is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This turn is still going; its changes show when it ends.")
    files = await opened(session, settings, sandboxes, store.db)
    if isinstance(files, Away):
        return WorkspaceAway(status=files.status, message=files.message)
    try:
        change, diff = await files.diff(row, path)
    except FilesError as exc:
        raise http_error(exc) from exc
    return TurnFileDiff(
        path=diff.path, change=change.change, patch=diff.patch, binary=diff.binary, too_big=diff.too_big
    )


@router.post("/{session_id}/workspace/wake", responses=ERRORS)
@spends("sandbox")
async def wake_workspace(
    session: SessionRowDep, settings: SettingsDep, sandboxes: SandboxesDep, db: DBDep
) -> WakeResult:
    """Start the session's sleeping sandbox so the panel can read it; a no-op when it runs or there is none."""
    # Waking can take minutes: no connection is held meanwhile.
    await release(db)
    try:
        return WakeResult(status=await wake(session, settings=settings, sandboxes=sandboxes))
    except FilesError as exc:
        raise http_error(exc) from exc
