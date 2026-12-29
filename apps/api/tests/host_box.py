"""`HostBox`: a fake sandbox on this machine, for testing `SandboxWorkspace` and the lifecycle offline.

Its "sandbox paths" are host paths, so a test can make files with the workspace's own `exec`.
It keeps the `Box` contract a vendor adapter must: output streams to the callbacks, and every
process the command started is killed when it returns or is cancelled. Its terminals are real
pseudo-terminals with an interactive bash, so raw mode, echo and the start marker behave as in a sandbox.

Like a sandbox's, a terminal's shell outlives the connection that opened it: it runs as a `HostShell`, read by a thread
of its own, so a connection from another event loop (another test server) can attach to it by name.
"""

import asyncio
import atexit
import contextlib
import fcntl
import os
import pty
import signal
import struct
import subprocess
import termios
import threading
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping
from pathlib import Path

from agentspace.agent.tool import ToolError
from agentspace.workspace import DirEntry, PathKind
from agentspace.workspace.sandbox import OnBytes, OnOutput, TerminalSize

STREAM_PIECE_BYTES = 64 * 1024
"""The pieces `download_stream` sends, as Daytona's SDK reads them."""


class HostBox:
    """A `Box` whose files and commands are this machine's."""

    def __init__(self, box_id: str = "host") -> None:
        """`box_id` names it in file locks, like a vendor's sandbox id."""
        self._id = box_id
        self.commands: list[str] = []
        """Every command run, for tests that check what the workspace sent."""
        self.terminals: list[HostTerminal] = []
        """Every terminal connection opened or attached, for tests that cut one off or count its keep-awake pings."""
        self.terminal_error: Exception | None = None
        """Raised by the next `terminal`, once (a vendor failure)."""
        self.shells: dict[str, HostShell] = {}
        """Every shell opened, by name, still running or not."""

    @property
    def id(self) -> str:
        """The fake sandbox's id."""
        return self._id

    async def kind(self, path: str) -> PathKind | None:
        """File, folder (following symlinks) or None."""
        target = Path(path)
        if target.is_dir():
            return "dir"
        return "file" if target.exists() else None

    async def download(self, path: str) -> bytes:
        """The file's bytes; a missing file is a vendor failure here, as the contract says it must exist."""
        try:
            return Path(path).read_bytes()
        except OSError as exc:
            raise ToolError(f"The sandbox failed (download): {exc}") from exc

    async def download_stream(self, path: str) -> AsyncGenerator[bytes]:
        """The file's bytes in small pieces, as a vendor streams them; a missing file fails on the first piece."""
        try:
            data = Path(path).read_bytes()
        except OSError as exc:
            raise ToolError(f"The sandbox failed (download): {exc}") from exc
        for start in range(0, len(data), STREAM_PIECE_BYTES):
            yield data[start : start + STREAM_PIECE_BYTES]

    async def size(self, path: str) -> int:
        """The file's size."""
        return Path(path).stat().st_size

    async def upload(self, path: str, data: bytes) -> None:
        """Write, creating parent folders."""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(data)

    async def entries(self, path: str) -> list[DirEntry]:
        """The folder's entries."""
        return [DirEntry(child.name, child.is_dir()) for child in Path(path).iterdir()]

    async def run(self, command: str, *, cwd: str, on_stdout: OnOutput, on_stderr: OnOutput) -> int:
        """bash in its own process group, piped so output streams; the group is killed at the end."""
        self.commands.append(command)
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            command,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert proc.stdout is not None and proc.stderr is not None

        async def pump(stream: asyncio.StreamReader, on_output: OnOutput) -> None:
            """Hand each chunk to its callback until the pipe closes."""
            while chunk := await stream.read(4096):
                on_output(chunk.decode(errors="replace"))

        pumps = [asyncio.create_task(pump(proc.stdout, on_stdout)), asyncio.create_task(pump(proc.stderr, on_stderr))]
        try:
            # Polled, like the Daytona adapter: `proc.wait()` also waits for the pipes, which a child may hold.
            while (code := proc.returncode) is None:
                await asyncio.sleep(0.02)
            # Like the Daytona adapter: the command is done, so its leftover children go, and the pipes close.
            _kill_group(proc.pid)
            await asyncio.gather(*pumps)
            return code if code >= 0 else 128 - code
        finally:
            _kill_group(proc.pid)
            for task in pumps:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if proc.returncode is None:
                await proc.wait()

    async def terminal(
        self,
        *,
        cwd: str,
        env: Mapping[str, str],
        on_output: OnBytes,
        size: TerminalSize | None = None,
        name: str | None = None,
    ) -> "HostTerminal":
        """An interactive bash on a new pseudo-terminal, without rc files, `env` added to a plain environment."""
        if self.terminal_error is not None:
            error, self.terminal_error = self.terminal_error, None
            raise error
        shell = HostShell(cwd, env)
        self.shells[name or f"host-{uuid.uuid4().hex}"] = shell
        terminal = HostTerminal(shell, on_output)
        if size is not None:
            await terminal.resize(size)
        self.terminals.append(terminal)
        return terminal

    async def attach_terminal(self, name: str, *, on_output: OnBytes) -> "HostTerminal":
        """A new connection to the running shell `name`; a vendor failure when there is none, as Daytona's."""
        shell = self.shells.get(name)
        if shell is None or shell.code is not None:
            raise ToolError(f"The sandbox failed (reconnect to a terminal): PTY session {name} not found. Try again.")
        terminal = HostTerminal(shell, on_output)
        self.terminals.append(terminal)
        return terminal

    def kill_shells(self) -> None:
        """Kill every shell still running, as a sandbox's do when it stops."""
        for shell in self.shells.values():
            shell.kill()

    async def preview_url(self, port: int, *, expires_in: int) -> str:
        """A made-up vendor preview URL that names the port and the lifetime, so a test can see what was asked."""
        return f"https://{port}-{self._id}-{expires_in}.preview.test"


class HostShell:
    """A shell on a pseudo-terminal here, read by a thread of its own, so it outlives the connection (and the event
    loop) that opened it, as a sandbox's shell does; its output goes to every connection attached at the time."""

    def __init__(self, cwd: str, env: Mapping[str, str]) -> None:
        """Start `bash -i` without rc files in `cwd`, `env` added to a plain environment."""
        main, child = pty.openpty()
        base = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
        try:
            self._proc = subprocess.Popen(
                ["bash", "--noprofile", "--norc", "-i"],
                cwd=cwd,
                env=base | {"PS1": "$ ", "TERM": "dumb"} | dict(env),
                stdin=child,
                stdout=child,
                stderr=child,
                start_new_session=True,  # a session leader, so the terminal becomes its controlling terminal
            )
        finally:
            os.close(child)
        self._main = main
        self._lock = threading.Lock()
        self._connections: list[HostTerminal] = []
        self.code: int | None = None
        """Its exit code once it exited (128 + n when signal n killed it)."""
        _running.add(self)
        # TS: like a worker thread: a blocking read loop that doesn't hold up any event loop.
        self._reader = threading.Thread(target=self._read, name="host-shell", daemon=True)

    def attach(self, connection: "HostTerminal") -> None:
        """Send the shell's output to `connection` from now on; the first one gets it from the start."""
        with self._lock:
            self._connections.append(connection)
            # Read only once somebody listens: on a busy machine the first prompt was read, and lost, before that.
            if self._reader.ident is None:
                self._reader.start()

    def detach(self, connection: "HostTerminal") -> None:
        """Stop sending output to `connection`."""
        with self._lock:
            if connection in self._connections:
                self._connections.remove(connection)

    def write(self, data: bytes) -> None:
        """Type `data` in; `ConnectionError` once the shell is gone."""
        view = memoryview(data)
        while view:
            try:
                view = view[os.write(self._main, view) :]
            except OSError as exc:
                raise ConnectionError(str(exc)) from exc

    def resize(self, size: TerminalSize) -> None:
        """Set the pseudo-terminal's size, as a sandbox's resize call does."""
        with contextlib.suppress(OSError):
            fcntl.ioctl(self._main, termios.TIOCSWINSZ, struct.pack("HHHH", size.rows, size.cols, 0, 0))

    def kill(self) -> None:
        """Kill everything in the shell's session; its connections learn the exit code."""
        _kill_group(self._proc.pid)

    def _read(self) -> None:
        """Pass on what the terminal prints until its other end closes, then tell every connection how it exited."""
        while True:
            try:
                data = os.read(self._main, 65536)
            except OSError:
                data = b""
            if not data:
                break
            with self._lock:
                connections = list(self._connections)
            for connection in connections:
                connection.deliver(data)
        code = self._proc.wait()
        self.code = code if code >= 0 else 128 - code
        _running.discard(self)
        with self._lock:
            connections, self._connections = self._connections, []
        for connection in connections:
            connection.closed(self.code)


class HostTerminal:
    """One connection to a `HostShell`, behind the `Terminal` port, on the event loop that made it; `lose()` plays a
    sandbox that stopped."""

    def __init__(self, shell: HostShell, on_output: OnBytes) -> None:
        """Attached from now on: output printed before isn't sent again."""
        self._shell = shell
        self._on_output = on_output
        self._loop = asyncio.get_running_loop()
        self._result: asyncio.Future[int | None] = self._loop.create_future()
        self.pings = 0
        self.size: TerminalSize | None = None
        self.sent: list[bytes] = []
        """Everything typed into it, for tests that check what reached the terminal."""
        shell.attach(self)

    def deliver(self, data: bytes) -> None:
        """Output from the shell's reader thread, handed to this connection's event loop."""
        self._soon(self._feed, data)

    def closed(self, code: int | None) -> None:
        """The shell exited (from its reader thread)."""
        self._soon(self._finish, code)

    async def send(self, data: bytes) -> None:
        """Write everything; `ConnectionError` once this connection or the shell is gone."""
        self.sent.append(data)
        if self._result.done():
            raise ConnectionError("The terminal is closed.")
        await asyncio.to_thread(self._shell.write, data)

    async def wait(self) -> int | None:
        """The shell's exit code once it exited; None after `lose()` or `detach()`."""
        return await self._result

    async def keep_awake(self) -> None:
        """Count the ping."""
        self.pings += 1

    async def resize(self, size: TerminalSize) -> None:
        """Set the pseudo-terminal's size, as a sandbox's resize call does."""
        self.size = size
        self._shell.resize(size)

    async def kill(self) -> None:
        """Kill everything in the shell's session and wait for it to close."""
        self._shell.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(self._result), 5)

    async def detach(self) -> None:
        """Drop this connection only: the shell runs on for another to attach to."""
        self._shell.detach(self)
        self._finish(None)

    def lose(self) -> None:
        """Drop the connection with no exit code, as when the sandbox stops; the processes die with it."""
        self._shell.detach(self)
        self._soon(self._finish, None)
        self._shell.kill()

    def _feed(self, data: bytes) -> None:
        """Pass output on, while this connection is open."""
        if not self._result.done():
            self._on_output(data)

    def _finish(self, code: int | None) -> None:
        """This connection is over; `wait` returns `code`."""
        if not self._result.done():
            self._result.set_result(code)

    # TS: `[*Args]` is a variadic generic, like `<A extends unknown[]>(callback: (...a: A) => void, ...a: A)`.
    def _soon[*Args](self, callback: Callable[[*Args], None], *args: *Args) -> None:
        """Run `callback` on this connection's event loop; nothing once that loop has closed (its test ended)."""
        with contextlib.suppress(RuntimeError):
            # TS: like posting a message to another thread's event loop: the callback runs there, soon.
            self._loop.call_soon_threadsafe(callback, *args)


# Shells still running, killed when the test run ends, so one a test left running (handed off) doesn't outlive it.
_running: set[HostShell] = set()


# TS: like process.on("exit", ...): runs when the test process ends.
@atexit.register
def _kill_running() -> None:
    """Kill every shell still running."""
    for shell in list(_running):
        shell.kill()


def _kill_group(pid: int) -> None:
    """SIGKILL the command's process group; fine if it is gone."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
