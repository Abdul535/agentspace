"""`SandboxWorkspace`: a session's workspace inside a remote sandbox (ADR-035).

The sandbox itself is behind the `Box` port, so the vendor (Daytona, `workspace/daytona.py`) and a
test fake are interchangeable. This module owns what every vendor shares: path checks, the error
wording `LocalWorkspace` uses, the per-file lock, rg's exit codes, the command time limit, and how a
long-running program (a stdio MCP server) is started in a terminal and kept apart from the shell (ADR-036).
"""

import asyncio
import contextlib
import logging
import posixpath
import shlex
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from asyncer import asyncify

from agentspace.agent.tool import ToolError
from agentspace.workspace import MAX_LINE_BYTES, SPAWN_NAME, DirEntry, FileStream, PathKind, too_big
from agentspace.workspace.file_lock import key_lock
from agentspace.workspace.paths import OutsideWorkspaceError

log = logging.getLogger(__name__)

# Text chunks of a command's output, in the order they arrive.
type OnOutput = Callable[[str], None]
# Byte chunks of a terminal's output, in the order they arrive.
type OnBytes = Callable[[bytes], None]

# A spawned program's first line is typed into a terminal still in cooked mode, which cuts a line at 4,095 bytes.
MAX_START_LINE_BYTES = 4000
# How long a terminal may take to open and reach the program's `exec` (not the program's own start-up).
SPAWN_START_TIMEOUT_S = 60
# While a request to a spawned program is in flight, the sandbox is pinged this often so auto-stop (15 min
# without API calls) doesn't stop it under the call, the rule `bash` follows (ADR-036).
KEEPALIVE_SECONDS = 300
# The end of a spawned program's stderr log read back to explain a failure, and how long that read may take.
STDERR_TAIL_BYTES = 2000
STDERR_READ_TIMEOUT_S = 30
# The pre-start output (prompt, echoed command) kept to explain a terminal that closed before the program ran.
START_OUTPUT_KEPT = 2000


@dataclass(frozen=True)
class TerminalSize:
    """A terminal's size in characters."""

    cols: int
    rows: int


class Terminal(Protocol):
    """An interactive shell in a sandbox, opened by `Box.terminal`: bytes in, one stream of bytes out."""

    async def send(self, data: bytes) -> None:
        """Type `data` into it. Raises `ConnectionError` once the terminal is gone."""
        ...

    async def wait(self) -> int | None:
        """Wait until it closes: the shell's (or `exec`ed program's) exit code, or None if the connection was lost."""
        ...

    async def keep_awake(self) -> None:
        """Tell the vendor the sandbox is in use, so auto-stop doesn't count it as idle; may raise `ToolError`."""
        ...

    async def resize(self, size: "TerminalSize") -> None:
        """Change its size in characters, so full-screen programs redraw to fit; may raise `ToolError`."""
        ...

    async def kill(self) -> None:
        """End it and every process in it, and close the connection; best effort, never raises."""
        ...

    async def detach(self) -> None:
        """Close this connection but leave the shell running, for another to attach to (`Box.attach_terminal`).

        A shell that can't outlive its connection (one on the API server's own machine) is killed instead. Best
        effort, never raises; `wait` then returns None.
        """
        ...


class Box(Protocol):
    """One running sandbox: files by absolute path, and commands.

    Vendor failures (unreachable, timed out, refused) raise `ToolError` with a message safe to show.
    """

    @property
    def id(self) -> str:
        """The vendor's id for this sandbox; names its file locks."""
        ...

    async def kind(self, path: str) -> PathKind | None:
        """File, folder (symlinks followed), or None when nothing is at `path`."""
        ...

    async def download(self, path: str) -> bytes:
        """The whole file at `path`, which must exist and be a file."""
        ...

    def download_stream(self, path: str) -> AsyncGenerator[bytes]:
        """The file at `path`, which must exist and be a file, a piece at a time as the vendor sends it (ADR-086).

        Nothing is asked for until the first piece is; close it when stopping early, to end the vendor's stream.
        """
        ...

    async def size(self, path: str) -> int:
        """The size in bytes of the file at `path`, which must exist and be a file."""
        ...

    async def upload(self, path: str, data: bytes) -> None:
        """Write `data` to `path`, creating its parent folders."""
        ...

    async def entries(self, path: str) -> list[DirEntry]:
        """The entries of the folder at `path`, which must exist and be a folder."""
        ...

    async def run(self, command: str, *, cwd: str, on_stdout: OnOutput, on_stderr: OnOutput) -> int:
        """Run `command` with bash in `cwd`, stdin empty, and return its exit code once it exits.

        Output reaches the callbacks as it is written. Every process the command started is killed on
        return and when the call is cancelled, so a background child can't hold the call open.
        """
        ...

    async def terminal(
        self,
        *,
        cwd: str,
        env: Mapping[str, str],
        on_output: OnBytes,
        size: TerminalSize | None = None,
        name: str | None = None,
    ) -> Terminal:
        """Open an interactive shell in `cwd`, `env` added to its environment, its output going to `on_output`.

        `size` is the terminal's starting size; None is a wide one for programs nobody watches (MCP servers).
        `name` names the shell in the sandbox, for `attach_terminal`; None picks a unique one.

        `env` travels outside the URL and the command line (Daytona: a WebSocket subprotocol), so secrets
        stay out of access logs and `ps`. The terminal stays open until it is killed or its shell exits.
        """
        ...

    async def attach_terminal(self, name: str, *, on_output: OnBytes) -> Terminal:
        """A new connection to the running shell `name`, from now on: what it printed before is not sent again.

        Raises `ToolError` when there is no such shell (it exited, was killed, or the sandbox stopped).
        """
        ...

    async def preview_url(self, port: int, *, expires_in: int) -> str:
        """A browser URL for `port` inside the sandbox, on its own origin, working for `expires_in` seconds (ADR-061).

        The vendor's proxy serves it; the URL itself is the credential, so it goes only to the session's owner.
        """
        ...


# Opens (creates or wakes) the session's sandbox; called on first use, again only if it failed.
type OpenBox = Callable[[], Awaitable[Box]]


class SandboxWorkspace:
    """The folder `root` inside a sandbox, opened on first use, plus read-only folders (skills) reads may reach."""

    def __init__(
        self,
        open_box: OpenBox,
        *,
        root: str,
        read_roots: Sequence[str] = (),
        default_timeout: float,
        keepalive_seconds: float = KEEPALIVE_SECONDS,
    ) -> None:
        """`root` and `read_roots` are absolute paths in the sandbox; `default_timeout` caps a command given none.

        `keepalive_seconds`: how often a spawned program's request in flight pings the sandbox (tests shorten it).
        """
        self._open_box = open_box
        self._box: Box | None = None
        self._opening = asyncio.Lock()
        self.root = posixpath.normpath(root)
        self.read_roots = tuple(posixpath.normpath(r) for r in read_roots)
        self.default_timeout = default_timeout
        # Spawned programs' stderr logs: next to the workspace, so the model's file tools don't list them.
        self.logs = posixpath.join(posixpath.dirname(self.root), ".agentspace", "mcp")
        self.keepalive_seconds = keepalive_seconds

    async def _get_box(self) -> Box:
        """The sandbox, opened once; parallel tool calls wait for the same opening."""
        async with self._opening:
            if self._box is None:
                # Not cached on failure, so the next tool call tries again.
                self._box = await self._open_box()
            return self._box

    async def _reopen_box(self, stale: Box) -> Box:
        """Forget `stale` and open the sandbox again (waking it if it stopped); parallel callers share one reopen."""
        async with self._opening:
            if self._box is stale:
                self._box = None
        return await self._get_box()

    def _inside(self, path: str) -> str:
        """`path` as an absolute sandbox path, refused unless it is in the workspace.

        Lexical only: the sandbox is the security boundary, so a symlink out of the folder reaches
        nothing but the session's own sandbox (ADR-035).
        """
        resolved = _normalize(self.root, path)
        if not _within(resolved, self.root):
            raise OutsideWorkspaceError(path)
        return resolved

    def _readable(self, path: str) -> str:
        """`path` resolved for reading: inside the workspace, or (given absolute) inside a read-only root."""
        try:
            return self._inside(path)
        except ToolError:
            resolved = _normalize(self.root, path)
            if posixpath.isabs(path) and any(_within(resolved, r) for r in self.read_roots):
                return resolved
            raise

    async def stat(self, path: str) -> PathKind | None:
        """File, folder or nothing."""
        target = self._readable(path)
        return await (await self._get_box()).kind(target)

    async def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """The whole file, or the same `ToolError`s as `LocalWorkspace`; never more than `max_bytes` of it held."""
        target = self._readable(path)
        box = await self._get_box()
        match await box.kind(target):  # TS: `match` is a switch that compares values (and shapes)
            case None:
                raise ToolError(f"File not found: {path}")
            case "dir":
                raise ToolError(f"{path} is a directory, not a file.")
            case "file":
                return await _download(box, target, path, max_bytes)

    async def open_read(self, path: str, *, max_bytes: int) -> FileStream:
        """Checked like `read_bytes`, then streamed from the sandbox; over `max_bytes` it is never downloaded."""
        target = self._readable(path)
        box = await self._get_box()
        match await box.kind(target):
            case None:
                raise ToolError(f"File not found: {path}")
            case "dir":
                raise ToolError(f"{path} is a directory, not a file.")
            case "file":
                size = await box.size(target)
                if size > max_bytes:
                    raise too_big(path, size, max_bytes)
                return FileStream(size, _first_bytes(box.download_stream(target), size))

    async def list_dir(self, path: str) -> list[DirEntry]:
        """The folder's entries, or the same `ToolError`s as `LocalWorkspace`."""
        target = self._readable(path)
        box = await self._get_box()
        match await box.kind(target):
            case None:
                raise ToolError(f"Path not found: {path}")
            case "file":
                raise ToolError(f"Not a directory: {path}")
            case "dir":
                return await box.entries(target)

    async def update_file[T](
        self, path: str, change: Callable[[bytes | None], tuple[bytes, T]], *, max_bytes: int | None = None
    ) -> T:
        """Download, change and upload under the file's lock (in-process: one server owns a run, ADR-029).

        Over `max_bytes` the file is refused from its size, and never more than that is held (`_download`).
        """
        target = self._inside(path)
        box = await self._get_box()
        async with key_lock(f"sandbox:{box.id}:{target}"):
            kind = await box.kind(target)
            if kind == "dir":
                raise ToolError(f"{path} is a directory, not a file.")
            current = await _download(box, target, path, max_bytes) if kind == "file" else None
            # TS: asyncify runs `change` (an edit's diff on a big file, say) on a worker thread.
            data, result = await asyncify(change)(current)
            await box.upload(target, data)
            return result

    async def write_file(self, path: str, data: bytes) -> None:
        """Upload under the same lock as `update_file`; what was there is never downloaded."""
        target = self._inside(path)
        box = await self._get_box()
        async with key_lock(f"sandbox:{box.id}:{target}"):
            if await box.kind(target) == "dir":
                raise ToolError(f"{path} is a directory, not a file.")
            await box.upload(target, data)

    async def ripgrep(self, args: Sequence[str], *, cwd: str) -> AsyncGenerator[str]:
        """Run the sandbox's `rg` in `cwd` and yield its lines as they arrive; stopping early kills it."""
        folder = self._readable(cwd)
        box = await self._get_box()
        chunks: asyncio.Queue[str | None] = asyncio.Queue()  # None marks the end of the output
        stderr: list[str] = []

        async def run() -> int:
            """rg to completion, then the end marker."""
            try:
                return await box.run(
                    shlex.join(["rg", *args]), cwd=folder, on_stdout=chunks.put_nowait, on_stderr=stderr.append
                )
            finally:
                chunks.put_nowait(None)

        task = asyncio.create_task(run())
        try:
            pending = ""
            while (chunk := await chunks.get()) is not None:
                lines = (pending + chunk).split("\n")
                pending = lines.pop()  # the last piece may be half a line; it waits for the next chunk
                for line in lines:
                    yield line
            if pending:
                yield pending
            code = await task
            if code == 127:
                raise ToolError("ripgrep (rg) is not installed in the sandbox.")
            if code not in (0, 1):  # 1 only means "nothing matched"
                raise ToolError("".join(stderr).strip() or f"ripgrep exited with code {code}")
        finally:
            # The caller stopped early or the run was cancelled: cancelling `run` kills rg in the sandbox.
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def exec(self, command: str, *, timeout: float | None, output: Path) -> int:
        """Run `command` with bash in the workspace folder, its output copied into `output` as it arrives.

        A command given no timeout still gets `default_timeout`: in a sandbox, a background child holding
        the output open would otherwise keep the call open forever (ADR-004 spike, question 2).
        """
        box = await self._get_box()
        with output.open("wb") as out:

            def write(chunk: str) -> None:
                """Append one chunk; small writes, so done on the event loop."""
                out.write(chunk.encode())
                out.flush()  # bash's live view reads the file while the command runs

            # One stream, in the order written: a vendor's separate stdout and stderr pipes can reorder them.
            merged = f"exec 2>&1\n{command}"
            async with asyncio.timeout(timeout or self.default_timeout):
                return await box.run(merged, cwd=self.root, on_stdout=write, on_stderr=write)

    async def spawn(self, command: str, args: Sequence[str], *, env: Mapping[str, str], name: str) -> "TerminalProcess":
        """Start `command` in a terminal in the workspace root, its stdout clean and its stderr in `<logs>/<name>.log`.

        The terminal is switched to raw mode first: cooked mode cuts any line over 4,095 bytes, and echo would
        send our own input back as output (step 60 spike). Everything before a one-time marker, printed just
        before the program takes over the shell with `exec`, is the shell's own noise and is dropped.
        """
        if not SPAWN_NAME.fullmatch(name):
            raise ValueError(f"Not a valid process name: {name!r}")
        log_file = f"{self.logs}/{name}.log"
        # Printed in two halves, so the shell's echo of this very line never contains the whole marker.
        left, right = uuid.uuid4().hex, uuid.uuid4().hex
        program = shlex.join([command, *args])
        # `2>` (not `2>>`): each start gets a fresh log, so its tail never shows an older run's error.
        # The bare `exec 2>` moves the shell's own stderr to the log too, so what the shell says after the
        # marker (bash 5 prints "exit" when it quits) can't leak into the program's output.
        # `exec` only returns when it failed (say, command not found); `exit` then ends the terminal with its code.
        start = (
            f"mkdir -p {shlex.quote(self.logs)} && stty raw -echo && printf '%s%s\\n' {left} {right} && "
            f"exec 2>{shlex.quote(log_file)} && exec {program}; exit $?\n"
        )
        if len(start.encode()) > MAX_START_LINE_BYTES:
            raise ToolError(f"The command line of '{command}' is too long to start in the sandbox.")
        marker = (left + right).encode()
        box = await self._get_box()
        process = TerminalProcess(box, marker=marker, log_file=log_file, keepalive=self.keepalive_seconds)
        try:
            terminal = await box.terminal(cwd=self.root, env=env, on_output=process.feed)
        except ToolError:
            # The sandbox may have stopped since this workspace opened it (Daytona refuses the terminal, 400).
            # Open it again, which wakes it, and try once more; nothing has started yet, so a retry is safe.
            box = await self._reopen_box(box)
            process = TerminalProcess(box, marker=marker, log_file=log_file, keepalive=self.keepalive_seconds)
            terminal = await box.terminal(cwd=self.root, env=env, on_output=process.feed)
        try:
            await process.attach(terminal, start.encode())
        except BaseException:
            # TS: like `catch (e) { await process.kill(); throw e }`; BaseException also covers cancellation.
            await process.kill()
            raise
        return process


class TerminalProcess:
    """A program running in a sandbox terminal, behind the `Process` protocol; made by `SandboxWorkspace.spawn`."""

    def __init__(self, box: Box, *, marker: bytes, log_file: str, keepalive: float) -> None:
        """Not started until `attach`; `marker` is the line that says the shell's noise is over."""
        self._box = box
        self._marker = marker + b"\n"
        self._log_file = log_file
        self._keepalive = keepalive
        self._terminal: Terminal | None = None
        self._before = b""
        """Output before the marker: the prompt and echoed input, dropped (its end kept for errors)."""
        self._started = asyncio.Event()
        self._pending = b""
        self._lines: asyncio.Queue[bytes | None] = asyncio.Queue()  # None marks the end of stdout
        self._ended = False
        self._watcher: asyncio.Task[int | None] | None = None
        self._busy = 0
        self._pinger: asyncio.Task[None] | None = None

    def feed(self, chunk: bytes) -> None:
        """One chunk of terminal output: dropped until the marker line, then split into stdout lines."""
        if self._ended:
            return
        if not self._started.is_set():
            data = self._before + chunk
            at = data.find(self._marker)
            if at == -1:
                # Keep enough to find a marker cut across two chunks, and the end for an error message.
                self._before = data[-max(START_OUTPUT_KEPT, len(self._marker)) :]
                return
            self._before = data[:at][-START_OUTPUT_KEPT:]
            self._started.set()
            chunk = data[at + len(self._marker) :]
        *lines, self._pending = (self._pending + chunk).split(b"\n")  # TS: like const [...lines, last] = ...
        for line in lines:
            self._lines.put_nowait(line)
        if len(self._pending) > MAX_LINE_BYTES:
            log.warning("A spawned program's stdout line passed %d bytes; ending its stream.", MAX_LINE_BYTES)
            self._end()

    async def attach(self, terminal: Terminal, start: bytes) -> None:
        """Type the start line into `terminal` and wait until the program has taken over (the marker came)."""
        self._terminal = terminal
        self._watcher = asyncio.create_task(self._watch(terminal))
        await terminal.send(start)
        started = asyncio.create_task(self._started.wait())
        try:
            done, _ = await asyncio.wait(
                {started, self._watcher}, timeout=SPAWN_START_TIMEOUT_S, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            started.cancel()
        if self._started.is_set():
            return
        seen = self._before.decode(errors="replace").strip()[-500:]
        if self._watcher in done:
            raise ToolError(f"The sandbox's terminal closed before the program started. Its output:\n{seen}")
        raise ToolError(f"The sandbox's terminal didn't start the program within {SPAWN_START_TIMEOUT_S} s.")

    async def _watch(self, terminal: Terminal) -> int | None:
        """Wait for the terminal to close, then end stdout; returns what `wait` reports."""
        try:
            return await terminal.wait()
        finally:
            self._end()

    def _end(self) -> None:
        """End stdout once: what's left of a line, then the end marker."""
        if self._ended:
            return
        self._ended = True
        if self._pending and self._started.is_set() and len(self._pending) <= MAX_LINE_BYTES:
            self._lines.put_nowait(self._pending)
        self._pending = b""
        self._lines.put_nowait(None)

    async def lines(self) -> AsyncIterator[bytes]:
        """stdout lines, in order, until the terminal closes."""
        while (line := await self._lines.get()) is not None:
            yield line

    async def write(self, data: bytes) -> None:
        """Type `data` into the terminal; raw mode passes it to the program as it is."""
        if self._terminal is None or self._ended:
            raise ConnectionError("The program's terminal is closed.")
        await self._terminal.send(data)

    async def wait(self) -> int | None:
        """The program's exit code, or None when the connection to the sandbox was lost."""
        assert self._watcher is not None, "wait() before attach()"
        # TS: shield: a caller that stops waiting doesn't stop the watcher everyone else relies on.
        return await asyncio.shield(self._watcher)

    async def stderr_tail(self) -> str:
        """The end of the program's stderr log, read with a command in the sandbox; "" if it can't be read."""
        out: list[str] = []
        command = f"tail -c {STDERR_TAIL_BYTES} {shlex.quote(self._log_file)} 2>/dev/null || true"
        try:
            async with asyncio.timeout(STDERR_READ_TIMEOUT_S):
                await self._box.run(command, cwd="/", on_stdout=out.append, on_stderr=lambda _chunk: None)
        except (ToolError, TimeoutError) as exc:
            log.warning("Reading %s failed: %s", self._log_file, exc)
            return ""
        return "".join(out)

    # TS: @asynccontextmanager turns this generator into something for `async with`; code before `yield` runs on
    # entry, the `finally` on exit, like a try/finally around the block.
    @contextlib.asynccontextmanager
    async def keep_awake(self) -> AsyncGenerator[None]:
        """Ping the sandbox every `keepalive` seconds while at least one block is inside."""
        self._busy += 1
        if self._pinger is None:
            self._pinger = asyncio.create_task(self._ping())
        try:
            yield
        finally:
            self._busy -= 1
            if self._busy == 0 and self._pinger is not None:
                self._pinger.cancel()
                self._pinger = None

    async def _ping(self) -> None:
        """Keep the sandbox awake until cancelled; a failed ping is logged, and the call goes on."""
        while True:
            await asyncio.sleep(self._keepalive)
            if self._terminal is None:
                continue
            try:
                await self._terminal.keep_awake()
            except ToolError as exc:
                log.warning("Keeping the sandbox awake for a spawned program failed: %s", exc)

    async def kill(self) -> None:
        """Kill the terminal, which takes the program (and what it started) with it."""
        if self._pinger is not None:
            self._pinger.cancel()
            self._pinger = None
        if self._terminal is not None:
            await self._terminal.kill()
        if self._watcher is not None:
            # A killed terminal closes at once; `wait` (unlike `wait_for`) never raises, so this can't fail the kill.
            await asyncio.wait({self._watcher}, timeout=5)
            if not self._watcher.done():
                self._watcher.cancel()
        self._end()


def _normalize(root: str, path: str) -> str:
    """`path` made absolute against `root`, with `.` and `..` folded away."""
    joined = path if posixpath.isabs(path) else posixpath.join(root, path)
    normalized = posixpath.normpath(joined)
    # POSIX keeps a leading `//` as is; it means the same folder as `/`.
    return "/" + normalized.lstrip("/")


def _within(path: str, folder: str) -> bool:
    """Whether `path` is `folder` or inside it (both normalized)."""
    return path == folder or path.startswith(folder.rstrip("/") + "/")


async def _download(box: Box, target: str, shown_path: str, max_bytes: int | None) -> bytes:
    """The existing file's bytes. With `max_bytes`, refused from its size, then streamed and dropped once it passes the
    cap, so one that grows after it was sized (a command still writing it) can't fill this server's memory."""
    if max_bytes is None:
        return await box.download(target)
    if (size := await box.size(target)) > max_bytes:
        raise too_big(shown_path, size, max_bytes)
    data = bytearray()  # TS: a growable byte buffer; `+=` appends in place instead of copying
    pieces = box.download_stream(target)
    try:
        async for piece in pieces:
            data += piece
            if len(data) > max_bytes:
                raise too_big(shown_path, max(len(data), await box.size(target)), max_bytes)
    finally:
        await pieces.aclose()  # ends the vendor's download at once when the cap stops it
    return bytes(data)


async def _first_bytes(pieces: AsyncGenerator[bytes], size: int) -> AsyncGenerator[bytes]:
    """The stream's first `size` bytes, so a file that grew after it was sized can't pass the cap it was checked
    against; the stream is closed at the end, or when the reader stops early."""
    try:
        left = size
        if left > 0:
            async for piece in pieces:
                yield piece[:left]
                left -= len(piece)
                if left <= 0:
                    break
    finally:
        await pieces.aclose()
