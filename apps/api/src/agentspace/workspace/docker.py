"""The Docker adapters: `DockerBox` (one running container) and `DockerSandboxes` (find, create, wake) (ADR-106).

A local stand-in for Daytona (`workspace/daytona.py`) for development: the same image, user, memory, CPU and idle stop,
with no account, key or network round trip. Everything goes through the `docker` command, which already knows how to
reach this machine's Docker (Docker Desktop, a context, `DOCKER_HOST`).

What it can't copy, so a check on Daytona is still worth it before a release: the disk has no size limit, the network is
open (Daytona's Tiers 1–2 reach only package sites, git hosts and model providers), and root has Docker's default
privileges, which are fewer than a Daytona sandbox's.
"""

import asyncio
import codecs
import contextlib
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import uuid
from collections.abc import AsyncGenerator, Mapping
from pathlib import Path
from typing import Any

from asyncer import asyncify

from agentspace.agent.tool import ToolError
from agentspace.terminal.local import LocalTerminal, open_on_pty
from agentspace.workspace import DirEntry, PathKind
from agentspace.workspace.docker_guest import ACTIVE_FILE, GUEST_PORT
from agentspace.workspace.exit_marker import ExitMarker
from agentspace.workspace.sandbox import OnBytes, OnOutput, TerminalSize
from agentspace.workspace.sandboxes import (
    SANDBOX_CPU,
    SANDBOX_IMAGE,
    Found,
    SandboxNameTakenError,
    SandboxSpec,
)

log = logging.getLogger(__name__)

# One small call (file info, a kill, an inspect); Docker answers in well under a second unless it is stuck.
CALL_TIMEOUT_SECONDS = 30
# Uploads and downloads move whole files.
TRANSFER_TIMEOUT_SECONDS = 300
# Creating or starting a container; the image is never pulled here (`scripts/sandbox-image.sh`).
LIFECYCLE_TIMEOUT_SECONDS = 60
# How often, 0.1 s apart, to look for a container another create is making at this moment.
NAME_TAKEN_TRIES = 50
# A long command counts as activity this often, so the idle stop doesn't end the sandbox under it.
KEEPALIVE_SECONDS = 60
# After the exit code arrives, how long stderr's last chunk may take.
DRAIN_SECONDS = 0.5
# Read from a command's pipes and a download this much at a time.
PIECE_BYTES = 64 * 1024
# A terminal nobody watches (an MCP server's) is this wide, as on Daytona.
TERMINAL_COLUMNS = 400
# The end of a command's stderr kept to explain why Docker couldn't run it.
STDERR_KEPT = 2000
# A Daytona sandbox's own limits, measured on one (2026-12-28).
PIDS_LIMIT = 16384
OPEN_FILES_LIMIT = 1048576
# Every call into the sandbox starts with this, which resets its idle timer.
_TOUCH = f"touch {ACTIVE_FILE}"
# The container's main process: `docker_guest.py`, from a file, or `ps` in the sandbox would print its whole source. The
# container waits for the file after its start, and gives up (stops) if the API died before sending it.
_GUEST_FILE = "/tmp/.agentspace-guest.py"
_BOOT = 'for _ in {1..300}; do [ -s "$0" ] && exec python3 "$0" "$1"; sleep 0.1; done'
# `docker exec` watches the keyboard for a key sequence that leaves the terminal, by default Ctrl+P Ctrl+Q, and holds
# back every Ctrl+P (previous command) to see what follows. No empty setting exists, so: one nobody types.
_DETACH_KEYS = ",".join(["ctrl-^"] * 8)
# The names a shell can export; anything else could be read as a command.
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOCKER_ERRORS = ("Error response from daemon", "Cannot connect to the Docker daemon", "error during connect")


def _docker() -> str:
    """The `docker` command's path; a `ToolError` when it isn't installed."""
    path = shutil.which("docker")
    if path is None:
        raise ToolError("This chat's computer runs in Docker, and the `docker` command isn't installed here.")
    return path


async def _start(*args: str, stdin: int = asyncio.subprocess.DEVNULL) -> asyncio.subprocess.Process:
    """Start `docker <args>` with its output piped."""
    try:
        return await asyncio.create_subprocess_exec(
            _docker(),
            *args,
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # Ctrl+C in the terminal running the API is for the API, not for these
        )
    except OSError as exc:  # most likely a command over the kernel's 128 KB for one argument
        raise ToolError(f"The command couldn't be started: {exc.strerror}.") from exc


async def _end(proc: asyncio.subprocess.Process) -> None:
    """Kill the `docker` command if it still runs, and collect it."""
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()


async def _call(
    what: str, *args: str, data: bytes | None = None, timeout: float = CALL_TIMEOUT_SECONDS
) -> tuple[int, bytes, str]:
    """Run `docker <args>` to its end, `data` as its input: the exit code, stdout and stderr. `ToolError` when it takes
    too long."""
    proc = await _start(*args, stdin=asyncio.subprocess.DEVNULL if data is None else asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(timeout):
            out, err = await proc.communicate(data)
    except TimeoutError as exc:
        raise ToolError(f"The sandbox didn't answer in time ({what}). Try again.") from exc
    finally:
        await _end(proc)
    assert proc.returncode is not None  # `_end` waited for it
    return proc.returncode, out, err.decode(errors="replace").strip()


def _failure(what: str, detail: str) -> ToolError:
    """A failed Docker call, in words that say what to do; the detail goes to the log."""
    log.warning("Docker %s failed: %s", what, detail)
    if "Cannot connect to the Docker daemon" in detail or "error during connect" in detail:
        return ToolError("Docker isn't running on this machine, so this chat's computer can't be reached. Start it.")
    if "is not running" in detail:
        return ToolError("This chat's computer stopped. Its files are kept; try again to wake it.")
    if "No such container" in detail:
        return ToolError("This chat's computer was deleted. Try again to get a new, empty one.")
    if "No such image" in detail:
        return ToolError(f"The sandbox image isn't on this machine yet. Run `docker pull {SANDBOX_IMAGE}` (7.7 GB).")
    return ToolError(f"The sandbox failed ({what}): {detail.splitlines()[0] if detail else 'no reason given'}")


async def _inspect(name: str) -> dict[str, Any] | None:
    """What Docker knows about the container called `name` (or with that id), or None when there is none."""
    code, out, err = await _call("find sandbox", "container", "inspect", name)
    if code == 0:
        return json.loads(out)[0]
    if "No such container" in err:
        return None
    raise _failure("find sandbox", err)


class DockerBox:
    """A running container, behind the `Box` port."""

    def __init__(self, container_id: str) -> None:
        """Wraps a container that is already started."""
        self._id = container_id

    @property
    def id(self) -> str:
        """Docker's container id."""
        return self._id

    async def _sh(
        self, what: str, script: str, *args: str, data: bytes | None = None, timeout: float = CALL_TIMEOUT_SECONDS
    ) -> bytes:
        """What a small script of ours prints in the sandbox, `args` as its `$1`…; `ToolError` when it fails."""
        stdin = [] if data is None else ["-i"]
        code, out, err = await _call(
            what, "exec", *stdin, self._id, "bash", "-c", f"{_TOUCH}; {script}", "sh", *args, data=data, timeout=timeout
        )
        if code != 0:
            raise _failure(what, err)
        return out

    async def kind(self, path: str) -> PathKind | None:
        """`test` follows symlinks; anything that exists and isn't a folder counts as a file."""
        script = 'if [ -d "$1" ]; then echo dir; elif [ -e "$1" ]; then echo file; fi'
        match (await self._sh("file info", script, path)).strip():
            case b"dir":
                return "dir"
            case b"file":
                return "file"
            case _:
                return None

    async def download(self, path: str) -> bytes:
        """The file's bytes."""
        return await self._sh("download", 'cat -- "$1"', path, timeout=TRANSFER_TIMEOUT_SECONDS)

    async def download_stream(self, path: str) -> AsyncGenerator[bytes]:
        """The file's bytes as `cat` prints them, each wait for a piece bounded by `CALL_TIMEOUT_SECONDS`."""
        proc = await _start("exec", self._id, "bash", "-c", f'{_TOUCH}; exec cat -- "$1"', "sh", path)
        assert proc.stdout is not None and proc.stderr is not None
        try:
            while True:
                try:
                    async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                        piece = await proc.stdout.read(PIECE_BYTES)
                except TimeoutError as exc:
                    raise ToolError("The sandbox didn't answer in time (download). Try again.") from exc
                if not piece:
                    break
                yield piece
            err = (await proc.stderr.read()).decode(errors="replace").strip()
            if await proc.wait() != 0:
                raise _failure("download", err)
        finally:
            await _end(proc)  # stopping early closes the pipe, which ends `cat` in the sandbox

    async def size(self, path: str) -> int:
        """The file's size, a symlink's target's."""
        return int(await self._sh("file info", 'stat -L -c %s -- "$1"', path))

    async def upload(self, path: str, data: bytes) -> None:
        """Written over the old content, not swapped in, so an executable file stays one."""
        script = 'mkdir -p -- "$1" && cat > "$2"'
        await self._sh("upload", script, posixpath.dirname(path), path, data=data, timeout=TRANSFER_TIMEOUT_SECONDS)

    async def entries(self, path: str) -> list[DirEntry]:
        """The folder's entries; NUL-separated, since a name may hold a newline."""
        # %Y is the type a symlink points to. The slash makes find look into a folder that is itself a symlink.
        out = await self._sh("list folder", "find \"$1/\" -mindepth 1 -maxdepth 1 -printf '%Y%f\\0'", path)
        found = (item.decode(errors="replace") for item in out.split(b"\0") if item)
        return [DirEntry(item[1:], item[0] == "d") for item in found]

    async def run(self, command: str, *, cwd: str, on_stdout: OnOutput, on_stderr: OnOutput) -> int:
        """`docker exec`, streamed; the command's process group is killed when it exits."""
        marker = ExitMarker(uuid.uuid4().hex, on_stdout)
        pidfile = f"/tmp/agentspace-{uuid.uuid4().hex}.pid"
        said = ""  # the end of stderr, where Docker's own errors come too

        def on_error(chunk: str) -> None:
            """One stderr chunk: passed on, its end kept."""
            nonlocal said
            said = (said + chunk)[-STDERR_KEPT:]
            on_stderr(chunk)

        # The outer shell goes quiet once `cd` worked, or its "Killed" notice about the group would join the output; the
        # command writes to the real stderr, kept as 3.
        script = (
            f"{_TOUCH}; cd {shlex.quote(cwd)} && exec 3>&2 2>/dev/null && "
            f"{marker.wrap(command, cwd=cwd, pidfile=pidfile)} 2>&3 3>&-; c=$?; rm -f {pidfile}; exit $c"
        )
        proc = await _start("exec", self._id, "bash", "-c", script)
        assert proc.stdout is not None and proc.stderr is not None
        out = asyncio.create_task(_pump(proc.stdout, marker.feed))
        err = asyncio.create_task(_pump(proc.stderr, on_error))
        seen = asyncio.create_task(marker.seen.wait())
        finished = False
        try:
            while marker.code is None and not out.done():
                await asyncio.wait({out, seen}, timeout=KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                if marker.code is None and not out.done():
                    await self.keep_awake()
            # stderr has its own pipe, so its last chunk may trail the marker by a moment.
            await asyncio.wait({err}, timeout=DRAIN_SECONDS)
            marker.flush()
            if marker.code is not None:
                finished = True
                return marker.code
            # No marker: the shell was killed before its trap ran, `cwd` is missing, or Docker itself failed.
            code = await proc.wait()
            finished = True
            if code != 0 and said.startswith(_DOCKER_ERRORS):
                raise _failure("start command", said.strip())
            state = await _inspect(self._id)
            if state is None or not state["State"]["Running"]:
                raise ToolError("This chat's computer stopped while the command ran. Its files are kept; try again.")
            return code
        finally:
            for task in (seen, out, err):
                task.cancel()
            # Cancelled before the trap ran: the group may still be running, so kill it now.
            if not finished:
                await self._kill_group(pidfile)
            await _end(proc)

    async def _kill_group(self, pidfile: str) -> None:
        """Kill a command's process group by its pid file; best effort, since the run goes on either way."""
        # A command cancelled as it starts hasn't written the file yet; give it a moment, or it would run on.
        script = 'for _ in {1..20}; do [ -s "$1" ] && break; sleep 0.1; done; kill -KILL -- -"$(cat "$1")"; rm -f "$1"'
        try:
            await self._sh("stop command", script, pidfile)
        except ToolError as exc:
            log.warning("Killing a command in container %s failed: %s", self._id[:12], exc)

    async def keep_awake(self) -> None:
        """Reset the idle timer."""
        await self._sh("keep the sandbox awake", "true")

    async def terminal(
        self,
        *,
        cwd: str,
        env: Mapping[str, str],
        on_output: OnBytes,
        size: TerminalSize | None = None,
        name: str | None = None,
    ) -> "DockerTerminal":
        """zsh, as Daytona's terminals run, on a terminal in the container, relayed by `docker exec` on one here."""
        if bad := next((key for key in env if not _VARIABLE.fullmatch(key)), None):
            raise ToolError(f"{bad!r} isn't a valid variable name.")
        pidfile = f"/tmp/agentspace-{name or uuid.uuid4().hex}.pid"
        # The variables go in through a file only the sandbox's user can read, deleted before the shell starts. Given to
        # `docker exec` instead, they would show in `ps` here or, worse, act on that command (LD_PRELOAD, DOCKER_HOST).
        envfile = f"/tmp/agentspace-{uuid.uuid4().hex}.env"
        exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in env.items())
        await self._sh("open a terminal", 'umask 077; cat > "$1"', envfile, data=exports.encode())
        # Deleted before it is read, while PATH is still the image's.
        script = 'echo $$ > "$1"; exec 3< "$2"; rm -f "$2"; . /dev/fd/3; exec 3<&-; exec /usr/bin/zsh -l'
        relay = await open_on_pty(
            [_docker(), "exec", "-it", "--detach-keys", _DETACH_KEYS, "-w", cwd, self._id]
            + ["bash", "-c", script, "sh", pidfile, envfile],
            cwd=Path("/"),
            env=os.environ,
            size=size or TerminalSize(cols=TERMINAL_COLUMNS, rows=24),
            on_output=on_output,
            raw=True,
        )
        return DockerTerminal(self, relay, pidfile)

    async def attach_terminal(self, name: str, *, on_output: OnBytes) -> "DockerTerminal":
        """Not possible: Docker can't attach to a running `exec` again, so a shell ends with the API that opened it."""
        # shortcut: a terminal closes when the API restarts; run shells under a holder in docker_guest.py to keep them.
        raise ToolError("The shell ended when the server restarted. Open a new one.")

    async def preview_url(self, port: int, *, expires_in: int) -> str:
        """The port on its own `*.localhost` origin, passed on by `docker_guest`; works while the container runs.

        `expires_in` isn't enforced: only this machine can reach the link.
        """
        state = await _inspect(self._id)
        published = (state or {}).get("NetworkSettings", {}).get("Ports", {}).get(f"{GUEST_PORT}/tcp")
        if not published:
            raise ToolError("This chat's computer stopped, so its apps did too. Wake it, then start the app again.")
        return f"http://{port}-{self._id[:12]}.localhost:{published[0]['HostPort']}/"


class DockerTerminal:
    """A shell in the container, behind the `Terminal` port; `relay` is the `docker exec` that carries its bytes."""

    def __init__(self, box: DockerBox, relay: LocalTerminal, pidfile: str) -> None:
        """`pidfile` holds the shell's process id in the container, which is also its session's id."""
        self._box = box
        self._relay = relay
        self._pidfile = pidfile

    async def send(self, data: bytes) -> None:
        """Type `data` in."""
        await self._relay.send(data)

    async def wait(self) -> int | None:
        """The shell's exit code, which `docker exec` passes on (137 when the container stopped)."""
        return await self._relay.wait()

    async def keep_awake(self) -> None:
        """Reset the sandbox's idle timer."""
        await self._box.keep_awake()

    async def resize(self, size: TerminalSize) -> None:
        """Resize the terminal here; `docker exec` passes it on."""
        await self._relay.resize(size)

    async def kill(self) -> None:
        """End the shell and everything in its session: ending `docker exec` alone would leave them running."""
        script = 'sid=$(cat "$1") && rm -f "$1" && pkill -KILL -s "$sid"; true'
        try:
            await self._box._sh("close a terminal", script, self._pidfile)
        except ToolError as exc:
            log.info("Closing a terminal in container %s: %s", self._box.id[:12], exc)  # it stopped: nothing to kill
        await self._relay.kill()

    async def detach(self) -> None:
        """Nothing can attach to it again (`attach_terminal`), so leaving it kills it."""
        await self.kill()


class DockerSandboxes:
    """Finds, creates and wakes containers by name, behind the `Sandboxes` port; every user of this API shares them."""

    home = "/home/daytona"
    """The image's user home."""

    def __init__(self, spec: SandboxSpec) -> None:
        """`spec` says how new containers are made; its archive timer has no meaning here."""
        self._spec = spec

    async def find(self, name: str) -> Found | None:
        """The container called `name` and whether it is running, or None when there is none."""
        state = await _inspect(name)
        return None if state is None else Found(DockerBox(state["Id"]), running=state["State"]["Running"])

    async def create(self, name: str, labels: Mapping[str, str]) -> DockerBox:
        """A new running container; `SandboxNameTakenError` if one with this name already exists."""
        memory = f"{self._spec.memory_gib}g"
        code, out, err = await _call(
            "create sandbox",
            *("run", "--detach", "--pull", "never", "--name", name),
            *(part for key, value in labels.items() for part in ("--label", f"{key}={value}")),
            "--init",  # collects the processes a killed command leaves behind
            # The same memory with and without swap means no swap, as on Daytona.
            *("--cpus", str(SANDBOX_CPU), "--memory", memory, "--memory-swap", memory),
            *("--pids-limit", str(PIDS_LIMIT), "--ulimit", f"nofile={OPEN_FILES_LIMIT}:{OPEN_FILES_LIMIT}"),
            *("--publish", f"127.0.0.1::{GUEST_PORT}"),  # a free port, on this machine only
            *("--entrypoint", "bash", SANDBOX_IMAGE),
            *("-c", _BOOT, _GUEST_FILE, str(self._spec.auto_stop_minutes * 60)),
            timeout=LIFECYCLE_TIMEOUT_SECONDS,
        )
        if code == 0:
            return await self._ready(DockerBox(out.decode().strip()))
        if "is already in use by container" in err:
            # Docker takes the name a moment before the container can be found, and the caller looks for it next.
            for _ in range(NAME_TAKEN_TRIES):
                if await _inspect(name) is not None:
                    break
                await asyncio.sleep(0.1)
            raise SandboxNameTakenError(name)
        raise _failure("create sandbox", err)

    async def start(self, name: str) -> DockerBox:
        """Wake the container called `name`; one already running stays as it is."""
        code, _, err = await _call("start sandbox", "start", name, timeout=LIFECYCLE_TIMEOUT_SECONDS)
        state = await _inspect(name) if code == 0 else None
        if state is None:
            raise _failure("start sandbox", err or "No such container")
        return await self._ready(DockerBox(state["Id"]))

    async def _ready(self, box: DockerBox) -> DockerBox:
        """Send a started container its main program. Also on a wake: the first try may have died before this, or a
        command may have emptied /tmp."""
        guest = await asyncify(Path(__file__).with_name("docker_guest.py").read_bytes)()
        # Moved into place, so the container never runs half of it.
        script = 'cat > "$1.new" && mv "$1.new" "$1"'
        await box._sh("start sandbox", script, _GUEST_FILE, data=guest)
        return box


async def _pump(stream: asyncio.StreamReader, on_output: OnOutput) -> None:
    """Hand each chunk to its callback as text until the pipe closes; a character cut across two chunks stays whole."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while chunk := await stream.read(PIECE_BYTES):
        if text := decoder.decode(chunk):
            on_output(text)
    if rest := decoder.decode(b"", final=True):
        on_output(rest)
