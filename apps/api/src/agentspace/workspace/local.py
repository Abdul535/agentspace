"""`LocalWorkspace`: a session's workspace as a folder on this server's disk (ADR-004).

Commands run on the host as the API's user. That is not a sandbox: a command can reach
anything the API's user can (ADR-003 step 3), which is why `bash` is off in production.
"""

import asyncio
import contextlib
import os
import shutil
import signal
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import BinaryIO

from asyncer import asyncify

from agentspace.agent.tool import ToolError
from agentspace.workspace import MAX_LINE_BYTES, PIECE_BYTES, DirEntry, FileStream, PathKind, too_big
from agentspace.workspace.file_lock import file_lock
from agentspace.workspace.paths import resolve_in_workspace, resolve_readable

# Environment variables a command or spawned program inherits; everything else (API keys included) stays here.
ENV_ALLOWLIST = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TERM", "TMPDIR")
# Characters of a spawned program's stderr kept, to explain a crash.
STDERR_TAIL_CHARS = 2000
# How long a spawned program gets to exit on its own after stdin closes, then after SIGTERM, before SIGKILL.
STDIN_CLOSE_GRACE_S = 0.5
SIGTERM_GRACE_S = 2.0
# How long `stderr_tail` waits for the last of stderr after the program ended (a child may still hold the pipe).
STDERR_DRAIN_S = 1.0


class LocalWorkspace:
    """The folder `root` on this server, plus read-only folders (skills) that reads may reach."""

    def __init__(self, root: Path, read_roots: Sequence[Path] = ()) -> None:
        """`root` must exist; `read_roots` are folders outside it that may be read but never changed."""
        self.root = root
        self.read_roots = tuple(read_roots)

    def _readable(self, path: str) -> Path:
        """`path` resolved for reading: inside the workspace or a read-only root."""
        return resolve_readable(self.root, self.read_roots, path)

    async def stat(self, path: str) -> PathKind | None:
        """File, folder or nothing; symlinks are followed."""
        target = self._readable(path)
        # TS: these checks block (like fs.statSync); asyncify runs them on a worker thread.
        return await asyncify(_kind)(target)

    async def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """The whole file, read off the event loop; over `max_bytes` it is refused from its size."""
        return await asyncify(_read)(self._readable(path), path, max_bytes)

    async def open_read(self, path: str, *, max_bytes: int) -> FileStream:
        """The file opened and sized on a worker thread, then read a piece at a time, each off the event loop."""
        file, size = await asyncify(_open)(self._readable(path), path, max_bytes)
        return FileStream(size, _pieces(file, size))

    async def list_dir(self, path: str) -> list[DirEntry]:
        """The folder's entries, read off the event loop."""
        return await asyncify(_list)(self._readable(path), path)

    async def update_file[T](
        self, path: str, change: Callable[[bytes | None], tuple[bytes, T]], *, max_bytes: int | None = None
    ) -> T:
        """Read, change and write under the file's lock, on a worker thread; over `max_bytes` it is refused unread."""
        target = resolve_in_workspace(self.root, path)
        # The lock spans the whole read-modify-write, so a parallel call can't write in between.
        # TS: `async with` is like `await using`: the lock is released however the block exits.
        async with file_lock(target):
            return await asyncify(_update)(target, path, change, max_bytes)

    async def write_file(self, path: str, data: bytes) -> None:
        """Write under the file's lock, on a worker thread; what was there is never read."""
        target = resolve_in_workspace(self.root, path)
        async with file_lock(target):
            await asyncify(_write)(target, path, data)

    async def ripgrep(self, args: Sequence[str], *, cwd: str) -> AsyncGenerator[str]:
        """Run the server's `rg` in `cwd` and yield its lines; stopping early kills it."""
        folder = self._readable(cwd)
        rg = shutil.which("rg")  # TS: like the `which` npm package; None when not on PATH
        if rg is None:
            raise ToolError("ripgrep (rg) is not installed on the server. Install it, e.g. `brew install ripgrep`.")
        proc = await asyncio.create_subprocess_exec(
            rg,
            *args,
            cwd=folder,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,  # small with --no-messages: only fatal errors are printed
        )
        assert proc.stdout is not None and proc.stderr is not None  # set because of PIPE; tells the type checker
        try:
            # TS: `async for` over a StreamReader yields one line (bytes) at a time, like readline's `for await`.
            async for line in proc.stdout:
                yield line.decode("utf-8", errors="replace").rstrip("\n")
            stderr = await proc.stderr.read()
            # Exit 1 only means "nothing matched".
            if await proc.wait() not in (0, 1):
                message = stderr.decode(errors="replace").strip()
                raise ToolError(message or f"ripgrep exited with code {proc.returncode}")
        finally:
            # The caller stopped early (a limit) or the run was cancelled: stop rg instead of letting it finish.
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def exec(self, command: str, *, timeout: float | None, output: Path) -> int:
        """Run `command` with bash in the workspace folder; the whole process group is killed at the end."""
        # The command writes straight to the file: no pipe for a background child to hold open, which
        # would make `proc.wait()` hang (asyncio waits for pipes to close), and no writes on the event loop.
        # TS: `with` closes the file when the block ends, like `using` / try-finally.
        with output.open("wb") as out:
            # TS: like child_process.spawn("bash", ["-c", command], { detached: true, ... }).
            proc = await asyncio.create_subprocess_exec(
                "bash",
                "-c",
                command,
                cwd=self.root,
                env={key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ},  # TS: a dict comprehension
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=asyncio.subprocess.STDOUT,  # one stream, in the order the command wrote it
                start_new_session=True,  # own process group, so killpg reaches every child
            )
        try:
            # TS: asyncio.timeout(None) never fires, like skipping the setTimeout.
            async with asyncio.timeout(timeout):
                await proc.wait()
        finally:
            # Background children outlive the shell; on timeout or cancellation the shell is still running too.
            _kill_group(proc.pid)
            if proc.returncode is None:
                await proc.wait()
        code = proc.returncode
        assert code is not None  # set once wait() returned; the assert tells the type checker
        # A signal-killed shell reports -N; report 128 + N as shells do, so it never reads as success.
        return code if code >= 0 else 128 - code

    async def spawn(self, command: str, args: Sequence[str], *, env: Mapping[str, str], name: str) -> "LocalProcess":
        """Start `command` here as a child in its own process group, with only the allowed variables plus `env`."""
        base = {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}
        try:
            proc = await asyncio.create_subprocess_exec(
                command,
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.root,
                env=base | dict(env),  # TS: `|` merges dicts, right side wins, like { ...base, ...env }
                limit=MAX_LINE_BYTES,
                # Its own process group, so stopping it also stops what `npx` / `uvx` started (pi does the same).
                start_new_session=True,
            )
        except OSError as exc:
            raise ToolError(f"Could not start '{command}': {exc}") from exc
        return LocalProcess(proc)


class LocalProcess:
    """A program `LocalWorkspace.spawn` started on this server, behind the `Process` protocol."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        """Starts keeping the end of its stderr at once, so the pipe never fills and blocks it."""
        self._proc = proc
        self._stderr: deque[str] = deque(maxlen=50)
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def lines(self) -> AsyncIterator[bytes]:
        """stdout lines until it closes, or until a line is over `MAX_LINE_BYTES`."""
        stdout = self._proc.stdout
        assert stdout is not None  # set because of PIPE; tells the type checker
        try:
            # TS: `:=` assigns inside the condition, like `while ((line = await read()))`.
            while line := await stdout.readline():
                yield line.rstrip(b"\n")
        except (ValueError, ConnectionError):  # ValueError: a line over the limit
            return

    async def write(self, data: bytes) -> None:
        """Write and wait until the pipe took it; a closed pipe is a `ConnectionError`."""
        stdin = self._proc.stdin
        if stdin is None or stdin.is_closing():
            raise ConnectionError("The process's stdin is closed.")
        try:
            stdin.write(data)
            await stdin.drain()
        except (ConnectionError, RuntimeError) as exc:
            raise ConnectionError(str(exc)) from exc

    async def wait(self) -> int | None:
        """Its exit code once it exits; a local process can't be "lost", so never None."""
        return await self._proc.wait()

    async def stderr_tail(self) -> str:
        """The end of its stderr, after giving the last lines a moment to arrive."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(self._stderr_task), STDERR_DRAIN_S)
        return "".join(self._stderr)[-STDERR_TAIL_CHARS:]

    # TS: a context manager that does nothing, like `{ [Symbol.asyncDispose]() {} }`; nothing here can fall asleep.
    def keep_awake(self) -> contextlib.AbstractAsyncContextManager[None]:
        """Nothing to keep awake on this server."""
        return contextlib.nullcontext()

    async def kill(self) -> None:
        """Close stdin, then SIGTERM, then SIGKILL its process group, waiting a little between."""
        proc = self._proc
        if proc.returncode is None:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):  # TS: try { ... } catch {} — closing a dead pipe may fail
                    proc.stdin.close()
            for sig, grace in ((None, STDIN_CLOSE_GRACE_S), (signal.SIGTERM, SIGTERM_GRACE_S), (signal.SIGKILL, 5.0)):
                if sig is not None:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, sig)  # the whole group: the program and anything it started
                try:
                    async with asyncio.timeout(grace):
                        await proc.wait()
                    break
                except TimeoutError:
                    continue
        # A child that outlived the group signal (it made its own group) may hold stderr open; stop reading.
        self._stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._stderr_task

    async def _read_stderr(self) -> None:
        """Keep the last lines it logs, so a crash can say why."""
        stderr = self._proc.stderr
        assert stderr is not None
        with contextlib.suppress(ValueError, ConnectionError):
            while line := await stderr.readline():
                self._stderr.append(line.decode(errors="replace"))


def _kind(target: Path) -> PathKind | None:
    """What is at `target`, following symlinks."""
    if target.is_dir():
        return "dir"
    return "file" if target.exists() else None


def _read(target: Path, shown_path: str, max_bytes: int | None) -> bytes:
    """The file's bytes, or a `ToolError` the model can act on."""
    if not target.exists():
        raise ToolError(f"File not found: {shown_path}")
    if target.is_dir():
        raise ToolError(f"{shown_path} is a directory, not a file.")
    return _bytes_of(target, shown_path, max_bytes)


def _bytes_of(target: Path, shown_path: str, max_bytes: int | None) -> bytes:
    """The existing file's bytes. With `max_bytes`, refused from its size, and read at most one byte past the cap, so
    one that grows after it was sized (a command still writing it) can't fill memory either."""
    if max_bytes is None:
        return target.read_bytes()
    with target.open("rb") as file:
        if (size := os.fstat(file.fileno()).st_size) > max_bytes:
            raise too_big(shown_path, size, max_bytes)
        data = file.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise too_big(shown_path, max(len(data), os.fstat(file.fileno()).st_size), max_bytes)
    return data


def _open(target: Path, shown_path: str, max_bytes: int) -> tuple[BinaryIO, int]:
    """The open file and its size, or a `ToolError` the model can act on; sized after opening, so a file swapped in
    between can't pass the cap."""
    if not target.exists():
        raise ToolError(f"File not found: {shown_path}")
    if target.is_dir():
        raise ToolError(f"{shown_path} is a directory, not a file.")
    try:
        file = target.open("rb")
    except OSError as exc:
        raise ToolError(f"Couldn't read {shown_path}: {exc.strerror or exc}") from exc
    size = os.fstat(file.fileno()).st_size
    if size > max_bytes:
        file.close()
        raise too_big(shown_path, size, max_bytes)
    return file, size


async def _pieces(file: BinaryIO, size: int) -> AsyncGenerator[bytes]:
    """The file's first `size` bytes, a piece at a time, each read on a worker thread; closed at the end or when the
    reader stops early. A file that shrank meanwhile ends early."""
    try:
        left = size
        while left > 0:
            try:
                piece = await asyncify(file.read)(min(PIECE_BYTES, left))
            except OSError as exc:
                raise ToolError(f"Couldn't read the file: {exc.strerror or exc}") from exc
            if not piece:
                return
            left -= len(piece)
            yield piece
    finally:
        file.close()


def _list(target: Path, shown_path: str) -> list[DirEntry]:
    """The folder's entries; `is_dir()` follows symlinks, so a link to a folder counts as one."""
    if not target.exists():
        raise ToolError(f"Path not found: {shown_path}")
    if not target.is_dir():
        raise ToolError(f"Not a directory: {shown_path}")
    return [DirEntry(child.name, child.is_dir()) for child in target.iterdir()]


def _update[T](
    target: Path, shown_path: str, change: Callable[[bytes | None], tuple[bytes, T]], max_bytes: int | None
) -> T:
    """One read-modify-write of `target`; nothing is written if `change` raises."""
    if target.is_dir():
        raise ToolError(f"{shown_path} is a directory, not a file.")
    data, result = change(_bytes_of(target, shown_path, max_bytes) if target.exists() else None)
    _write(target, shown_path, data)
    return result


def _write(target: Path, shown_path: str, data: bytes) -> None:
    """Replace `target` with `data`, making its folders."""
    if target.is_dir():
        raise ToolError(f"{shown_path} is a directory, not a file.")
    target.parent.mkdir(parents=True, exist_ok=True)  # TS: fs.mkdirSync(dirname, { recursive: true })
    target.write_bytes(data)


def _kill_group(pid: int) -> None:
    """SIGKILL every process in the command's group; fine if they are already gone."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # TS: a tuple catches either class, like two instanceof checks
        pass
