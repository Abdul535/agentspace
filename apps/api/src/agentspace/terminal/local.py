"""A shell on a pseudo-terminal on this server, for the local backend (ADR-062), behind the `Terminal` port.

It starts in the session's workspace folder, with that folder as `HOME` and a plain environment (no API keys).
That is a starting place, not a wall: the shell runs as the API's user and can `cd` anywhere that user can. So it is
only offered when local commands are on (`AGENTSPACE_ENABLE_BASH`), like the `bash` tool (ADR-003).
"""

import asyncio
import contextlib
import fcntl
import os
import pty
import shutil
import signal
import struct
import sys
import termios
import tty
from collections.abc import Mapping, Sequence
from pathlib import Path

from agentspace.workspace.local import ENV_ALLOWLIST
from agentspace.workspace.sandbox import OnBytes, TerminalSize

# Read from the terminal this much at a time.
READ_BYTES = 64 * 1024
# After the shell exits, how long its last output may take to arrive before the terminal is closed.
DRAIN_SECONDS = 0.3
# How long the shell gets to exit after a hang-up before everything in its session is killed.
HANGUP_GRACE_SECONDS = 1.0
# The prompt: the folder, dimmed, then `$`. `\[ \]` tell bash the colour codes take no room.
PROMPT = r"\[\e[2m\]\w\[\e[0m\] \$ "

# Runs in the new process before the shell: makes the pseudo-terminal its controlling terminal, so Ctrl+C and
# job control work, then becomes the shell. A fresh interpreter, because doing this between fork and exec in our
# own process (`preexec_fn`) isn't safe with threads. `-I` keeps the workspace folder off its import path.
_CONTROLLING_TTY = (
    "import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])"
)


def _set_size(fd: int, size: TerminalSize) -> None:
    """Set the pseudo-terminal's size; the kernel tells the program in front (SIGWINCH)."""
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", size.rows, size.cols, 0, 0))


async def open_local_terminal(folder: Path, size: TerminalSize, on_output: OnBytes) -> "LocalTerminal":
    """Start an interactive shell in `folder` on a new pseudo-terminal of `size`; its output goes to `on_output`."""
    shell = shutil.which("bash") or "/bin/sh"
    # Absolute, so bash shows the folder as `~` in the prompt.
    folder = folder.resolve()
    env = {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ} | {
        "HOME": str(folder),
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
        "PS1": PROMPT,
        # Keeps `.bash_history` out of the workspace (and so out of the files panel).
        "HISTFILE": "/dev/null",
        # macOS's bash otherwise opens every shell with "the default interactive shell is now zsh".
        "BASH_SILENCE_DEPRECATION_WARNING": "1",
    }
    args = [shell, "--noprofile", "--norc", "-i"] if shell.endswith("bash") else [shell, "-i"]
    return await open_on_pty(args, cwd=folder, env=env, size=size, on_output=on_output)


async def open_on_pty(
    args: Sequence[str], *, cwd: Path, env: Mapping[str, str], size: TerminalSize, on_output: OnBytes, raw: bool = False
) -> "LocalTerminal":
    """Run a program (`args`, its path first) on a new pseudo-terminal here, with exactly the environment `env`.

    `raw` passes every byte through as it is from the start, for a program that relays to a terminal elsewhere.
    """
    main, child = pty.openpty()
    try:
        _set_size(main, size)
        if raw:
            tty.setraw(child)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            _CONTROLLING_TTY,
            *args,
            cwd=cwd,
            env=env,
            stdin=child,
            stdout=child,
            stderr=child,
            start_new_session=True,  # its own session, so a kill reaches everything started in it
        )
    except BaseException:
        os.close(main)
        raise
    finally:
        os.close(child)
    return LocalTerminal(proc, main, on_output)


class LocalTerminal:
    """A running shell on a pseudo-terminal here; its output is read on the event loop as it comes."""

    def __init__(self, proc: asyncio.subprocess.Process, main: int, on_output: OnBytes) -> None:
        """Takes the shell's process and our end of its pseudo-terminal."""
        self._proc = proc
        self._main = main
        self._on_output = on_output
        self._closed = asyncio.Event()
        os.set_blocking(main, False)
        asyncio.get_running_loop().add_reader(main, self._read)

    def _read(self) -> None:
        """Pass on what the terminal printed; an empty read or an error (EIO on Linux) means its other end closed."""
        try:
            data = os.read(self._main, READ_BYTES)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self._on_output(data)
        else:
            self._close()

    def _close(self) -> None:
        """Stop reading and release our end of the terminal; safe to call twice."""
        if self._closed.is_set():
            return
        asyncio.get_running_loop().remove_reader(self._main)
        os.close(self._main)
        self._closed.set()

    async def send(self, data: bytes) -> None:
        """Type `data` in, waiting while the terminal's input buffer is full; `ConnectionError` once it's closed."""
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

    async def resize(self, size: TerminalSize) -> None:
        """Set the terminal's size; ignored once it has closed."""
        if not self._closed.is_set():
            _set_size(self._main, size)

    async def wait(self) -> int | None:
        """The shell's exit code once it exits (128 + n when a signal killed it); its session is cleaned up then."""
        code = await self._proc.wait()
        # A background job may still hold the terminal open; give the shell's last words a moment, then end it.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._closed.wait(), DRAIN_SECONDS)
        self._kill_session(signal.SIGKILL)
        self._close()
        return code if code >= 0 else 128 - code

    async def keep_awake(self) -> None:
        """Nothing to keep awake on this server."""

    async def kill(self) -> None:
        """Hang up like a closed terminal window, then kill whatever is left in the shell's session."""
        self._kill_session(signal.SIGHUP)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._proc.wait(), HANGUP_GRACE_SECONDS)
        self._kill_session(signal.SIGKILL)
        if self._proc.returncode is None:
            await self._proc.wait()
        self._close()

    async def detach(self) -> None:
        """A shell on this server's machine can't outlive its server, so leaving it kills it."""
        await self.kill()

    def _kill_session(self, sig: signal.Signals) -> None:
        """Signal every process in the shell's process group; a program that left it with `setsid` escapes."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._proc.pid, sig)
