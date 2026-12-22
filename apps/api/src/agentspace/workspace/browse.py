"""The files panel's view of a session's workspace (ADR-058): open it without waking it, list, read and diff.

Everything goes through the `Workspace` protocol, so a folder on this server and a Daytona sandbox behave the
same. A sleeping sandbox is never started here except by `wake`, the user's own click.
"""

import posixpath
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Literal

from agentspace.agent.tool import ToolError
from agentspace.config import Settings
from agentspace.outputs.sniff import sniff_output
from agentspace.session.models import SessionRow
from agentspace.tools.ripgrep import rg_lines
from agentspace.undo.models import TurnSnapshotRow
from agentspace.workspace import FileTooBigError, Workspace
from agentspace.workspace.local import LocalWorkspace
from agentspace.workspace.paths import OutsideWorkspaceError
from agentspace.workspace.sandbox import Box, SandboxWorkspace
from agentspace.workspace.sandboxes import Sandboxes, SandboxKeyError, sandbox_name, workspace_folder
from agentspace.workspace.snapshots import (
    FileChange,
    FileDiff,
    SnapshotError,
    WorkspaceSnapshots,
    local_git_dir,
    sandbox_git_dir,
)

# A folder lists at most this many entries; the rest are counted, not sent.
MAX_ENTRIES = 500
DIGITS = re.compile(r"(\d+)")
# Folders known to hold thousands of files: marked, so the panel never opens them on its own.
HEAVY_FOLDERS = frozenset(
    {"node_modules", ".git", ".venv", "venv", "__pycache__", ".next", ".turbo", "dist", "build", ".cache", "target"}
)

# Why there are no files to show: the sandbox sleeps, there is no workspace yet, or no Daytona key to reach one.
type AwayStatus = Literal["asleep", "empty", "no_key"]
# What went wrong with one request, each mapped to its own HTTP status by the route.
type FilesErrorKind = Literal["bad_path", "not_found", "wrong_kind", "too_big", "failed"]


class FilesError(Exception):
    """A request the panel can't answer; `kind` says which, the message is safe to show."""

    def __init__(self, kind: FilesErrorKind, message: str, *, size: int | None = None) -> None:
        """`size` is the file's size, for `too_big`."""
        super().__init__(message)
        self.kind = kind
        self.size = size


def natural_key(name: str) -> list[tuple[int, int | str]]:
    """Sort key that compares runs of digits as numbers, so `f2` comes before `f10`."""
    # TS: like localeCompare(b, undefined, { numeric: true, sensitivity: "base" }).
    # The (0|1, ...) tag keeps numbers and text from being compared with each other.
    return [(0, int(part)) if part.isdigit() else (1, part.lower()) for part in DIGITS.split(name) if part]


@dataclass(frozen=True)
class Away:
    """No files to show right now, and why."""

    status: AwayStatus
    message: str


@dataclass(frozen=True)
class Entry:
    """One item of a folder, with its path from the workspace root."""

    name: str
    path: str
    kind: Literal["file", "dir"]
    heavy: bool


@dataclass(frozen=True)
class Folder:
    """A folder's first `MAX_ENTRIES` entries, folders first, and how many it has in all."""

    path: str
    entries: list[Entry]
    total: int


@dataclass(frozen=True)
class FileBytes:
    """A file's bytes, with the type and preview its bytes say it has (ADR-056 §4)."""

    name: str
    data: bytes
    mime_type: str
    preview: str


@dataclass(frozen=True)
class OpenFile:
    """A file on its way out (ADR-086): its name and size, the type and preview its first bytes say (ADR-056 §4),
    then all its bytes a piece at a time. Close `pieces` when stopping early."""

    name: str
    size: int
    mime_type: str
    preview: str
    pieces: AsyncGenerator[bytes]


# How much of a file is read before its response starts, to type it from its bytes.
SNIFF_BYTES = 64 * 1024

# A file search reads at most this many paths of the workspace (ADR-064).
MAX_SEARCHED = 20_000


@dataclass(frozen=True)
class FileSearch:
    """The best matches of a file search, and whether the workspace had more files than were searched."""

    paths: list[str]
    truncated: bool


def clean_path(path: str) -> str:
    """`path` as a relative path inside the workspace ("." for the root), or `FilesError("bad_path")`.

    Checked before the workspace sees it: no absolute paths, `..`, backslashes or NULs. The workspace then
    refuses anything outside again, symlinks included on this server.
    """
    if "\0" in path or "\\" in path or path.startswith("/"):
        raise FilesError("bad_path", f"Path '{path}' is outside the workspace.")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise FilesError("bad_path", f"Path '{path}' is outside the workspace.")
    return "/".join(parts) or "."


class SessionFiles:
    """A session's open workspace, for reading: folders, files, and one turn's change to a file."""

    def __init__(self, workspace: Workspace, snapshots: WorkspaceSnapshots) -> None:
        """`snapshots` is the session's shadow repository (ADR-050), for diffs."""
        self.workspace = workspace
        self.snapshots = snapshots

    async def folder(self, path: str) -> Folder:
        """The folder's entries, folders first then files, by name; a missing root is an empty workspace."""
        where = clean_path(path)
        kind = await self._stat(where)
        if kind is None:
            if where == ".":
                return Folder(path=where, entries=[], total=0)
            raise FilesError("not_found", f"Folder not found: {where}")
        if kind == "file":
            raise FilesError("wrong_kind", f"{where} is a file, not a folder.")
        try:
            items = await self.workspace.list_dir(where)
        except OutsideWorkspaceError as exc:
            raise FilesError("bad_path", str(exc)) from exc
        except ToolError as exc:
            raise FilesError("failed", str(exc)) from exc
        # TS: `sorted(key=...)` sorts by a computed key, like .sort((a, b) => cmp(key(a), key(b))).
        items = sorted(items, key=lambda item: (not item.is_dir, natural_key(item.name), item.name))
        entries = [
            Entry(
                name=item.name,
                path=item.name if where == "." else f"{where}/{item.name}",
                kind="dir" if item.is_dir else "file",
                heavy=item.is_dir and item.name in HEAVY_FOLDERS,
            )
            for item in items[:MAX_ENTRIES]
        ]
        return Folder(path=where, entries=entries, total=len(items))

    async def read(self, path: str, *, max_bytes: int) -> FileBytes:
        """The file's bytes and sniffed type; over `max_bytes` it is refused from its size, before it is read."""
        where = clean_path(path)
        if where == ".":
            raise FilesError("wrong_kind", "The workspace root is a folder, not a file.")
        kind = await self._stat(where)
        if kind is None:
            raise FilesError("not_found", f"File not found: {where}")
        if kind == "dir":
            raise FilesError("wrong_kind", f"{where} is a folder, not a file.")
        try:
            data = await self.workspace.read_bytes(where, max_bytes=max_bytes)
        except FileTooBigError as exc:
            raise FilesError("too_big", str(exc), size=exc.size) from exc
        except OutsideWorkspaceError as exc:
            raise FilesError("bad_path", str(exc)) from exc
        except ToolError as exc:
            raise FilesError("failed", str(exc)) from exc
        name = posixpath.basename(where)
        mime_type, preview = sniff_output(data, name)
        return FileBytes(name=name, data=data, mime_type=mime_type, preview=preview)

    async def open(self, path: str, *, max_bytes: int) -> OpenFile:
        """The file to send a piece at a time, typed from its first bytes; over `max_bytes` it is refused from its
        size, before any of it is read. A failure later, mid-file, raises from `pieces` and cuts the response."""
        where = clean_path(path)
        if where == ".":
            raise FilesError("wrong_kind", "The workspace root is a folder, not a file.")
        kind = await self._stat(where)
        if kind is None:
            raise FilesError("not_found", f"File not found: {where}")
        if kind == "dir":
            raise FilesError("wrong_kind", f"{where} is a folder, not a file.")
        try:
            stream = await self.workspace.open_read(where, max_bytes=max_bytes)
        except FileTooBigError as exc:
            raise FilesError("too_big", str(exc), size=exc.size) from exc
        except OutsideWorkspaceError as exc:
            raise FilesError("bad_path", str(exc)) from exc
        except ToolError as exc:
            raise FilesError("failed", str(exc)) from exc
        # The first bytes are read now, so a sandbox that fails at once is a clear error, not a cut-off download.
        head: list[bytes] = []
        read = 0
        try:
            async for piece in stream.pieces:
                head.append(piece)
                read += len(piece)
                if read >= SNIFF_BYTES:
                    break
        except ToolError as exc:
            await stream.pieces.aclose()
            raise FilesError("failed", str(exc)) from exc
        name = posixpath.basename(where)
        mime_type, preview = sniff_output(b"".join(head), name, whole=read >= stream.size)
        return OpenFile(name, stream.size, mime_type, preview, _after(head, stream.pieces))

    async def search(self, query: str, *, limit: int) -> FileSearch:
        """Up to `limit` files whose path contains `query` (any case), best first: name matches, then shorter paths.

        Lists with `rg --files` (`.gitignore`d files and `.git/` left out, as `find` does), stopping after
        `MAX_SEARCHED` paths so a huge workspace stays one quick request.
        """
        needle = query.strip().casefold()
        found: list[str] = []
        scanned = 0
        try:
            async with aclosing(rg_lines(self.workspace, ["--files"], ["."], ".")) as lines:
                async for line in lines:
                    scanned += 1
                    if scanned > MAX_SEARCHED:
                        break
                    path = line.removeprefix("./")
                    if needle in path.casefold():
                        found.append(path)
        except OutsideWorkspaceError as exc:
            raise FilesError("bad_path", str(exc)) from exc
        except ToolError as exc:
            # A workspace whose folder doesn't exist yet has no files: not a failure.
            if "not found" in str(exc).lower():
                return FileSearch(paths=[], truncated=False)
            raise FilesError("failed", str(exc)) from exc

        def rank(path: str) -> tuple[int, int, str]:
            """Name starts with the query, then name contains it, then only the folders do; shorter first."""
            name = posixpath.basename(path).casefold()
            where = 0 if name.startswith(needle) else 1 if needle in name else 2
            return (where, len(path), path)

        return FileSearch(paths=sorted(found, key=rank)[:limit], truncated=scanned > MAX_SEARCHED)

    async def diff(self, row: TurnSnapshotRow, path: str) -> tuple[FileChange, FileDiff]:
        """How the turn of `row` changed `path`: its change kind and the diff from its "before" to "after" tree.

        Only a path the row lists can be asked for, so no other file of the shadow repository is reachable.
        """
        change = next((FileChange.model_validate(f) for f in row.files or [] if f.get("path") == path), None)
        if change is None:
            raise FilesError("not_found", f"This turn didn't change {path}.")
        if row.before_tree is None or row.after_tree is None:
            raise FilesError("not_found", "This turn's files weren't saved, so there is nothing to compare.")
        try:
            return change, await self.snapshots.diff(row.before_tree, row.after_tree, path)
        except SnapshotError as exc:
            raise FilesError("failed", str(exc)) from exc

    async def _stat(self, where: str) -> Literal["file", "dir"] | None:
        """What is at `where`, with the workspace's errors as `FilesError`s."""
        try:
            return await self.workspace.stat(where)
        except OutsideWorkspaceError as exc:
            raise FilesError("bad_path", str(exc)) from exc
        except ToolError as exc:
            raise FilesError("failed", str(exc)) from exc


def asleep(settings: Settings) -> Away:
    """The answer for a sandbox that exists but isn't running."""
    return Away(
        "asleep",
        f"This chat's computer is asleep. It sleeps after {settings.sandbox_auto_stop_minutes} idle minutes; "
        "its files are kept.",
    )


EMPTY = Away("empty", "No files yet. Files the agent writes in this chat show up here.")
NO_KEY = Away("no_key", "This chat's files live on your own Daytona account. Add your Daytona API key to see them.")


async def open_files(session: SessionRow, *, settings: Settings, sandboxes: Sandboxes | None) -> SessionFiles | Away:
    """The session's workspace for reading, or why there is none to read now. Never starts a sandbox.

    A subagent's session reads its parent's workspace, as its tools do (ADR-052).
    """
    owner = session.workspace_session_id
    if settings.workspace_backend == "local":
        folder = settings.workspaces_dir / owner
        if not folder.is_dir():
            return EMPTY
        local = LocalWorkspace(folder)
        return SessionFiles(local, WorkspaceSnapshots(local, git_dir=local_git_dir(settings.workspaces_dir, owner)))
    if sandboxes is None:
        raise RuntimeError("The daytona workspace backend needs `sandboxes`.")
    try:
        found = await sandboxes.find(sandbox_name(settings.sandbox_prefix, owner))
    except SandboxKeyError:
        return NO_KEY
    except ToolError as exc:
        raise FilesError("failed", str(exc)) from exc
    if found is None:
        return EMPTY
    if not found.running:
        return asleep(settings)
    box = found.box

    async def open_box() -> Box:
        """The sandbox found running just now; this view never starts one."""
        return box

    sandbox = SandboxWorkspace(
        open_box, root=workspace_folder(sandboxes.home), default_timeout=settings.sandbox_exec_timeout_seconds
    )
    return SessionFiles(sandbox, WorkspaceSnapshots(sandbox, git_dir=sandbox_git_dir(sandboxes.home)))


async def wake(session: SessionRow, *, settings: Settings, sandboxes: Sandboxes | None) -> Literal["ready", "empty"]:
    """Start the session's sleeping sandbox, the user having asked; never creates one (a new one has no files).

    Safe to call twice at once: the vendor's `start` waits out a wake already under way (ADR-035).
    """
    owner = session.workspace_session_id
    if settings.workspace_backend == "local":
        return "ready" if (settings.workspaces_dir / owner).is_dir() else "empty"
    if sandboxes is None:
        raise RuntimeError("The daytona workspace backend needs `sandboxes`.")
    name = sandbox_name(settings.sandbox_prefix, owner)
    try:
        found = await sandboxes.find(name)
        if found is None:
            return "empty"
        if not found.running:
            await sandboxes.start(name)
    except ToolError as exc:
        raise FilesError("failed", f"This chat's computer couldn't start: {exc}") from exc
    return "ready"


async def _after(head: list[bytes], rest: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
    """The pieces already read, then the rest of the stream, which is closed at the end or when the reader stops."""
    try:
        for piece in head:
            yield piece
        async for piece in rest:
            yield piece
    finally:
        await rest.aclose()
