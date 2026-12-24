"""The `Workspace` protocol: the only way tools touch a session's files or run commands (ADR-004, ADR-034).

Tools hand a workspace the path string the model sent; the workspace resolves it, refuses
anything outside, and does the work. `LocalWorkspace` does it on this server's disk. A
sandbox backend (ADR-035) does it inside a remote sandbox, and no tool changes. `spawn` starts a
long-running program there, such as a stdio MCP server (ADR-036).
"""

import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from agentspace.agent.tool import ToolError

# One stdout line of a spawned program may hold a large tool result or an image (asyncio's default limit is 64 KB).
MAX_LINE_BYTES = 32 * 1024 * 1024
# The biggest file a tool loads whole into this server's memory (`read`, `edit`, context files). A worker runs many
# users' runs in 1 GB, and a file costs a few times its size once decoded and split, so a huge one would crash it.
MAX_WHOLE_FILE_BYTES = 10 * 1024 * 1024
# A spawned program's `name`: it names its stderr log file in a sandbox, so nothing that could leave the folder.
SPAWN_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")

# TS: type PathKind = "file" | "dir"
type PathKind = Literal["file", "dir"]


@dataclass(frozen=True)
class DirEntry:
    """One entry of a directory listing."""

    name: str
    is_dir: bool
    """True for a folder, and for a symlink to one."""


class Process(Protocol):
    """A program started by `Workspace.spawn`, talked to through its stdin and stdout (ADR-036).

    Its stderr is kept apart (in memory, or a log file in a sandbox) and only read to explain a failure.
    """

    def lines(self) -> AsyncIterator[bytes]:
        """Its stdout, one line at a time without the newline; ends when stdout closes. Iterate it once.

        A line longer than `MAX_LINE_BYTES` ends the stream too.
        """
        ...

    async def write(self, data: bytes) -> None:
        """Write `data` to its stdin. Raises `ConnectionError` once it is gone."""
        ...

    async def wait(self) -> int | None:
        """Wait until it ends: its exit code, or None when the connection to it was lost (its sandbox stopped)."""
        ...

    async def stderr_tail(self) -> str:
        """The end of what it wrote to stderr, to explain a failure; "" when there is nothing or it can't be read."""
        ...

    def keep_awake(self) -> AbstractAsyncContextManager[None]:
        """Keep its sandbox from stopping while the block runs (a request in flight); a no-op on this server."""
        ...

    async def kill(self) -> None:
        """Stop it and everything it started; safe to call twice, and never raises."""
        ...


class FileTooBigError(ToolError):
    """A read refused because the file is over its `max_bytes`; a `ToolError`, so tools show it as before."""

    def __init__(self, shown_path: str, size: int, max_bytes: int) -> None:
        """Keeps the sizes, so a route can say how big the file is (ADR-058)."""
        super().__init__(f"{shown_path} is {size / 1024 / 1024:.1f} MB; the limit is {max_bytes / 1024 / 1024:.1f} MB.")
        self.size = size
        self.max_bytes = max_bytes


def too_big(shown_path: str, size: int, max_bytes: int) -> FileTooBigError:
    """The error for a file over a read's `max_bytes`, in MB, naming the path as given."""
    return FileTooBigError(shown_path, size, max_bytes)


PIECE_BYTES = 256 * 1024
"""A piece of a file read a piece at a time (`Workspace.open_read`)."""


@dataclass(frozen=True)
class FileStream:
    """A file being read a piece at a time (ADR-086): its size when it was opened, and its bytes, at most that many.

    Close `pieces` (`await stream.pieces.aclose()`) when stopping early, to free the file or the sandbox's stream.
    """

    size: int
    pieces: AsyncGenerator[bytes]


# TS: like an interface — any class with these methods fits, no "implements" needed.
class Workspace(Protocol):
    """A session's files and commands, wherever they live.

    Every `path` is the string the model sent: relative to the workspace root, or absolute.
    A path outside the workspace raises `ToolError("Path '<path>' is outside the workspace.")`.
    The read methods (`stat`, `read_bytes`, `list_dir`, `ripgrep`) may also reach the read-only
    roots (loaded skills' folders, ADR-016); `update_file`, `write_file` and `exec` never can.
    Every error a tool should show the model is a `ToolError` naming the path as given.
    """

    async def stat(self, path: str) -> PathKind | None:
        """Whether `path` is a file or a folder (following symlinks), or None if nothing is there."""
        ...

    async def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """The whole file. Raises `ToolError` "File not found: …" or "… is a directory, not a file.".

        With `max_bytes`, a bigger file raises `too_big(...)` from its size, before any of it is read, and one that
        grows past it while being read raises it too: never more than the cap is held.
        """
        ...

    async def open_read(self, path: str, *, max_bytes: int) -> FileStream:
        """The file to read a piece at a time, so a big one is never held whole in memory (ADR-086).

        Checked like `read_bytes` before any of it is read: the same `ToolError`s, and `too_big(...)` over `max_bytes`.
        A failure while reading the pieces raises `ToolError`.
        """
        ...

    async def list_dir(self, path: str) -> list[DirEntry]:
        """The folder's entries, unsorted. Raises `ToolError` "Path not found: …" or "Not a directory: …"."""
        ...

    async def update_file[T](
        self, path: str, change: Callable[[bytes | None], tuple[bytes, T]], *, max_bytes: int | None = None
    ) -> T:
        """Read the file, write what `change` returns, and hand back its second value; creates parent folders.

        `change` gets the current bytes, or None when the file doesn't exist; it may raise `ToolError`
        to leave the file untouched. Calls on the same file run one at a time, so parallel `write` and
        `edit` calls never lose each other's changes. Raises `ToolError` "… is a directory, not a file.".
        With `max_bytes`, a bigger file raises `too_big(...)` from its size, before any of it is read, and one that
        grows past it while being read raises it too: never more than the cap is held.
        """
        ...

    async def write_file(self, path: str, data: bytes) -> None:
        """Replace the file with `data` without reading what was there; creates parent folders.

        Waits for an `update_file` of the same file, as those calls wait for each other.
        Raises `ToolError` "… is a directory, not a file.".
        """
        ...

    def ripgrep(self, args: Sequence[str], *, cwd: str) -> AsyncGenerator[str]:
        """Run `rg` with `args` in the folder `cwd` and yield its output lines.

        Iterate it inside `contextlib.aclosing(...)`, so stopping early stops rg at once.
        Exit code 1 (no match) is not an error; anything else, or rg missing, raises `ToolError`.
        """
        ...

    async def exec(self, command: str, *, timeout: float | None, output: Path) -> int:
        """Run a shell command in the workspace root and return its exit code (128 + N if killed by signal N).

        stdout and stderr go to the local file `output`, merged in the order written, while it runs.
        Raises `TimeoutError` after `timeout` seconds. Every process the command started is gone on return.
        """
        ...

    async def spawn(self, command: str, args: Sequence[str], *, env: Mapping[str, str], name: str) -> Process:
        """Start `command` with `args` in the workspace root, stdin kept open, and return it running.

        It gets `env` on top of a few harmless variables (PATH, HOME, ...), never this server's secrets.
        `name` matches `SPAWN_NAME` and names its stderr log. Raises `ToolError` when it can't be started;
        a command that starts and exits at once is a `Process` whose `lines()` end straight away.
        """
        ...
