"""`HostBox`: a fake sandbox on this machine, for testing `SandboxWorkspace` and the lifecycle offline.

Its "sandbox paths" are host paths, so a test can make files with the workspace's own `exec`.
It keeps the `Box` contract a vendor adapter must: output streams to the callbacks, and every
process the command started is killed when it returns or is cancelled. Its terminals are real
pseudo-terminals with an interactive bash, so raw mode, echo and the start marker behave as in a sandbox.
"""

import asyncio
import contextlib
import fcntl
import os
import pty
import signal
import struct
import termios
from collections.abc import Mapping
from pathlib import Path

from agentspace.agent.tool import ToolError
from agentspace.workspace import DirEntry, PathKind
from agentspace.workspace.sandbox import OnBytes, OnOutput, TerminalSize


class HostBox:
    """A `Box` whose files and commands are this machine's."""

    def __init__(self, box_id: str = "host") -> None:
        """`box_id` names it in file locks, like a vendor's sandbox id."""
        self._id = box_id
        self.commands: list[str] = []
        """Every command run, for tests that check what the workspace sent."""
        self.terminals: list[HostTerminal] = []
        """Every terminal opened, for tests that cut one off or count its keep-awake pings."""
        self.terminal_error: Exception | None = None
        """Raised by the next `terminal`, once (a vendor failure)."""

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
        self, *, cwd: str, env: Mapping[str, str], on_output: OnBytes, size: TerminalSize | None = None
    ) -> "HostTerminal":
        """An interactive bash on a new pseudo-terminal, without rc files, `env` added to a plain environment."""
        if self.terminal_error is not None:
            error, self.terminal_error = self.terminal_error, None
            raise error
        main, child = pty.openpty()
        base = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "--noprofile",
            "--norc",
            "-i",
            cwd=cwd,
            env=base | {"PS1": "$ ", "TERM": "dumb"} | dict(env),
            stdin=child,
            stdout=child,
            stderr=child,
            start_new_session=True,  # a session leader, so the terminal becomes its controlling terminal
        )
        os.close(child)
        terminal = HostTerminal(proc, main, on_output)
        if size is not None:
            await terminal.resize(size)
        self.terminals.append(terminal)
        return terminal

    async def preview_url(self, port: int, *, expires_in: int) -> str:
        """A made-up vendor preview URL that names the port and the lifetime, so a test can see what was asked."""
        return f"https://{port}-{self._id}-{expires_in}.preview.test"


class HostTerminal:
    """A pseudo-terminal on this machine, behind the `Terminal` port; `lose()` plays a sandbox that stopped."""

    def __init__(self, proc: asyncio.subprocess.Process, main: int, on_output: OnBytes) -> None:
        """Reads the terminal's output on the event loop as it comes."""
        self._proc = proc
        self._main = main
        self._on_output = on_output
        self._lost = False
        self._closed = asyncio.Event()
        self.pings = 0
        self.size: TerminalSize | None = None
        self.sent: list[bytes] = []
        """Everything typed into it, for tests that check what reached the terminal."""
        os.set_blocking(main, False)
        asyncio.get_running_loop().add_reader(main, self._read)

    def _read(self) -> None:
        """Pass on what the terminal printed; an error means its other end closed."""
        try:
            data = os.read(self._main, 65536)
        except OSError:
            data = b""
        if data:
            self._on_output(data)
        else:
            self._close()

    def _close(self) -> None:
        """Stop reading and release the terminal."""
        if self._closed.is_set():
            return
        asyncio.get_running_loop().remove_reader(self._main)
        os.close(self._main)
        self._closed.set()

    async def send(self, data: bytes) -> None:
        """Write everything, waiting while the terminal's input buffer is full."""
        self.sent.append(data)
        view = memoryview(data)
        while view:
            if self._closed.is_set():
                raise ConnectionError("The terminal is closed.")
            try:
                view = view[os.write(self._main, view) :]
            except BlockingIOError:
                await asyncio.sleep(0.01)
            except OSError as exc:
                raise ConnectionError(str(exc)) from exc

    async def wait(self) -> int | None:
        """The shell's exit code once the terminal closed; None after `lose()`."""
        await self._closed.wait()
        if self._lost:
            return None
        code = await self._proc.wait()
        return code if code >= 0 else 128 - code

    async def keep_awake(self) -> None:
        """Count the ping."""
        self.pings += 1

    async def resize(self, size: TerminalSize) -> None:
        """Set the pseudo-terminal's size, as a sandbox's resize call does."""
        self.size = size
        fcntl.ioctl(self._main, termios.TIOCSWINSZ, struct.pack("HHHH", size.rows, size.cols, 0, 0))

    async def kill(self) -> None:
        """Kill everything in the terminal's session and close it."""
        _kill_group(self._proc.pid)
        if self._proc.returncode is None:
            await self._proc.wait()
        self._close()

    def lose(self) -> None:
        """Drop the connection with no exit code, as when the sandbox stops; the processes die with it."""
        self._lost = True
        _kill_group(self._proc.pid)
        self._close()


def _kill_group(pid: int) -> None:
    """SIGKILL the command's process group; fine if it is gone."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
