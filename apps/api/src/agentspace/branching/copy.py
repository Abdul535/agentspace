"""The `branch` run's first step (ADR-054): copy the source's files at the branch point into the branch's workspace.

The tree comes out of the source's shadow repository as a tar and is unpacked in the branch's workspace, both
through the `Workspace` protocol, so the same code copies between two folders here or two Daytona sandboxes.
"""

import contextlib
import io
import logging
import os
import shlex
import tarfile
import tempfile
import uuid
from pathlib import Path

from asyncer import asyncify
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.events import MessageEndEvent, MessageStartEvent, WorkspaceStatusEvent
from agentspace.agent.loop import Emit
from agentspace.agent.messages import NoticeMessage
from agentspace.agent.run_recipe import session_workspace
from agentspace.agent.tool import ToolError
from agentspace.config import Settings
from agentspace.session.models import SessionRow
from agentspace.workspace import Workspace
from agentspace.workspace.sandboxes import Sandboxes, WorkspaceStatus
from agentspace.workspace.snapshots import SnapshotError

log = logging.getLogger(__name__)

# How long unpacking may take; a tar of the snapshot limits (200 MiB) unpacks well within it.
UNPACK_TIMEOUT_SECONDS = 120
NO_FILES = "This branch starts with no files."


class CopyError(Exception):
    """The files couldn't be copied; the message is safe to show and ends with a full stop."""


def file_count(archive: bytes) -> int:
    """How many files and symlinks a tar holds (folders don't count)."""
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return sum(1 for member in tar.getmembers() if not member.isdir())


async def unpack(workspace: Workspace, archive: bytes) -> None:
    """Write `archive` into the workspace root and unpack it there; the tar itself never stays behind."""
    name = f".agentspace-branch-{uuid.uuid4().hex}.tar"
    await workspace.update_file(name, lambda _: (archive, None))
    quoted = shlex.quote(name)
    # The tar goes whatever happens, so a failed unpack doesn't leave it among the user's files.
    script = f'tar -xf {quoted}; status=$?; rm -f {quoted}; [ "$status" -eq 0 ] || echo "unpack failed: $status"'
    fd, out_name = tempfile.mkstemp(prefix="agentspace-branch-", suffix=".log")
    os.close(fd)
    out = Path(out_name)
    try:
        try:
            code = await workspace.exec(script, timeout=UNPACK_TIMEOUT_SECONDS, output=out)
        except TimeoutError as exc:
            raise CopyError(f"unpacking them took longer than {UNPACK_TIMEOUT_SECONDS} s.") from exc
        output = await asyncify(out.read_text)(errors="replace")
    finally:
        with contextlib.suppress(OSError):
            out.unlink()
    if code != 0 or "unpack failed" in output:
        raise CopyError(f"unpacking them failed: {output.strip()[-300:] or 'no output'}.")


async def copy_branch_files(
    branch: SessionRow,
    *,
    settings: Settings,
    sandboxes: Sandboxes | None,
    db_factory: async_sessionmaker[AsyncSession],
    emit: Emit,
) -> bool:
    """Copy the branch's files from its source, and save a notice saying what happened; False if it failed.

    Does nothing (and returns True) when the branch has no tree to copy. Opening a sleeping source sandbox wakes
    it, behind the usual "Starting this session's computer" state. Never raises for a failed copy.
    """
    tree = branch.branch_files_tree
    if tree is None:
        return True

    async def on_status(status: WorkspaceStatus, error: str | None) -> None:
        """The same "starting the computer" states a turn shows, for either sandbox."""
        await emit(WorkspaceStatusEvent(status=status, error=error))

    ok = True
    try:
        async with db_factory() as db:
            source = await db.get(SessionRow, branch.branched_from_session_id or "")
        if source is None:
            raise CopyError("the chat this branched from was deleted.")
        _, _, snapshots = session_workspace(
            source,
            settings.workspaces_dir / source.workspace_session_id,
            settings=settings,
            sandboxes=sandboxes,
            skills=[],
            on_status=on_status,
        )
        target, _, _ = session_workspace(
            branch,
            settings.workspaces_dir / branch.workspace_session_id,
            settings=settings,
            sandboxes=sandboxes,
            skills=[],
            on_status=on_status,
        )
        archive = await snapshots.archive(tree)
        count = await asyncify(file_count)(archive)
        await unpack(target, archive)
        text = f"Copied {count} {'file' if count == 1 else 'files'} from the chat this branched from."
    except (CopyError, SnapshotError, ToolError, tarfile.TarError) as exc:
        log.warning("Couldn't copy the files of branch %s: %s", branch.id, exc)
        detail = str(exc) if isinstance(exc, CopyError) else f"{str(exc).rstrip('.')}."
        text, ok = f"Couldn't copy the files: {detail} {NO_FILES}", False
    message = NoticeMessage(text=text)
    await emit(MessageStartEvent(message=message))
    await emit(MessageEndEvent(message=message))
    return ok
