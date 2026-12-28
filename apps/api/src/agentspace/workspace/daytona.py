"""The Daytona adapters: `DaytonaBox` (one running sandbox) and `DaytonaSandboxes` (find, create, wake) (ADR-035).

Everything Daytona-specific lives here; the spike's findings (ADR-004) shape it:
- Plain `exec` returns output only at the end, so commands run as session commands, whose log streams.
- A background child holding the output keeps that log open, and Daytona reports no exit code until it
  closes. So the command's shell prints its exit code into the stream as it exits, then kills its group.
- Auto-stop counts API calls, not running processes, so a long command pings the sandbox now and then.
- Every call is a round trip (0.3–1 s from a laptop), so a command makes as few as it can.
- A long-running program (a stdio MCP server) runs in a terminal (PTY) WebSocket, the one pipe that goes both
  ways without echoing our input back (step 60 spike, ADR-036).
"""

import asyncio
import contextlib
import gc
import hashlib
import logging
import re
import shlex
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

import aiohttp
from daytona import (
    AsyncDaytona,
    AsyncSandbox,
    CreateSandboxFromImageParams,
    DaytonaAuthenticationError,
    DaytonaConfig,
    DaytonaConflictError,
    DaytonaError,
    DaytonaFileAccessDeniedError,
    DaytonaFileNotFoundError,
    DaytonaForbiddenError,
    DaytonaNotFoundError,
    PtySize,
    Resources,
    SandboxState,
    SessionExecuteRequest,
)
from daytona.handle.async_pty_handle import AsyncPtyHandle

from agentspace.agent.tool import ToolError
from agentspace.workspace import DirEntry, PathKind
from agentspace.workspace.sandbox import OnBytes, OnOutput, TerminalSize
from agentspace.workspace.sandboxes import Found, SandboxNameTakenError, SandboxSpec

log = logging.getLogger(__name__)

# The saved-key name and label of the sandbox vendor, on the API keys page (ADR-072).
DAYTONA = "daytona"
DAYTONA_LABEL = "Daytona"

# One API call (file info, a small download, a status poll) may take this long before it counts as failed.
CALL_TIMEOUT_SECONDS = 30
# Uploads and downloads move whole files.
TRANSFER_TIMEOUT_SECONDS = 300
# What a new sandbox is made from: the image of Daytona's default snapshot, which has git, Node, Python, ripgrep and
# Chromium. Named here because only a create from an image takes a memory size, and only by an exact tag (ADR-104).
SANDBOX_IMAGE = "daytonaio/sandbox:0.11.0"
# The default snapshot's CPU and disk, kept: a stopped sandbox still counts its disk against the account (ADR-104).
SANDBOX_CPU = 1
SANDBOX_DISK_GIB = 3
# Creating, starting or waking a sandbox, including from archive.
LIFECYCLE_TIMEOUT_SECONDS = 300
# A long command pings the sandbox this often, so auto-stop (15 min without API calls) doesn't stop it.
KEEPALIVE_SECONDS = 300
# After the exit code arrives, how long stderr's last chunk may take; usually the log closes at once.
DRAIN_SECONDS = 0.5
# A terminal is this wide, so the shell's echo of a start line rarely wraps (it is dropped anyway).
TERMINAL_COLUMNS = 400
# The largest piece of input sent as one WebSocket message. Measured on a real sandbox (2026-12-02): a
# 64,000-byte message got through, a 70,000-byte one closed the terminal with no exit code. Halved for margin.
TERMINAL_FRAME_BYTES = 32 * 1024
# The most clients kept for keys nobody is using right now, the least recently used closed first (ADR-083). A client
# holds 1.4 MB, mostly its two TLS contexts with the CA bundle loaded, so 100 are about 140 MB of a 1 GB task; a key
# whose client was closed pays about 17 ms of CPU and a TLS handshake for a new one. Clients in use don't count.
# shortcut: each client builds TLS contexts of its own; share one (about 25 KB a client) if 100 prove too few.
IDLE_CLIENTS_KEPT = 100
# A client nobody has used for this long is closed: as long as an idle MCP server is kept (`mcp_idle_seconds`).
CLIENT_IDLE_SECONDS = 600
# Closing a client may take this long; its event socket alone may wait 5 s for its tasks.
CLOSE_TIMEOUT_SECONDS = 10
# Every this many closed clients, a full garbage collection runs. A closed client leaves its TLS contexts (1.4 MB) in
# the SDK's reference cycles, and Python's own collections, which count objects rather than bytes, let 1.5 GB of them
# wait in a soak of 5,000 keys. So at most about 70 MB wait, for a pause of about 50 ms (300,000 objects).
COLLECT_AFTER_CLOSES = 50

# States a sandbox passes through on its way to running or stopped; we wait them out.
_WAKING = {
    SandboxState.PENDING_BUILD,
    SandboxState.BUILDING_SNAPSHOT,
    SandboxState.PULLING_SNAPSHOT,
    SandboxState.CREATING,
    SandboxState.STARTING,
    SandboxState.RESTORING,
    SandboxState.RESUMING,
}
_SLEEPING = {SandboxState.STOPPING, SandboxState.ARCHIVING, SandboxState.PAUSING}
_ASLEEP = {SandboxState.STOPPED, SandboxState.ARCHIVED, SandboxState.PAUSED}

# How Daytona says the account's running (or stored) sandboxes use up its tier: a plain 400, told apart by its text.
_ACCOUNT_FULL = re.compile(r"Total (\w+) limit exceeded", re.IGNORECASE)

# Session deletions still in flight; kept here so they aren't garbage-collected mid-call.
_forgetting: set[asyncio.Task[None]] = set()


@asynccontextmanager
async def _vendor_call(what: str, timeout: float = CALL_TIMEOUT_SECONDS) -> AsyncGenerator[None]:
    """Bound one Daytona call in time, and turn its failures into a `ToolError` the model can read."""
    try:
        async with asyncio.timeout(timeout):
            yield
    except TimeoutError as exc:
        raise ToolError(f"The sandbox didn't answer in time ({what}). Try again.") from exc
    except DaytonaError as exc:
        # The detail goes to the log; the model gets the kind of failure, never request internals.
        log.warning("Daytona %s failed: %s", what, exc)
        # The account is the user's own (ADR-072), so these are theirs to fix, and trying again at once won't.
        if full := _ACCOUNT_FULL.search(str(exc)):  # TS: `:=` assigns inside the condition
            raise ToolError(
                f"Your Daytona account is at its {full[1].lower()} limit, so this chat's computer can't start. Another "
                "chat's computer stops by itself some minutes after its last use; then try again. To have room for "
                "more, delete sandboxes you don't need or raise the limit at https://app.daytona.io/dashboard/limits."
            ) from exc
        if isinstance(exc, DaytonaAuthenticationError):
            raise ToolError("Daytona refused your API key. Replace it in Settings → API keys.") from exc
        if isinstance(exc, DaytonaForbiddenError) and not isinstance(exc, DaytonaFileAccessDeniedError):
            raise ToolError(
                f"Your Daytona account didn't allow this ({what}). At app.daytona.io, check that the key may write "
                "sandboxes and that the account has credit."
            ) from exc
        raise ToolError(f"The sandbox failed ({what}): {type(exc).__name__}. Try again.") from exc


class DaytonaBox:
    """A running Daytona sandbox, behind the `Box` port."""

    def __init__(self, sandbox: AsyncSandbox, lease: "DaytonaSandboxes | None" = None) -> None:
        """Wraps an SDK sandbox that is already started; holding `lease`, the `DaytonaSandboxes` that found it, keeps
        its client open while this box lives (ADR-083)."""
        self._sandbox = sandbox
        self._lease = lease  # never read: holding it is the point

    @property
    def id(self) -> str:
        """Daytona's sandbox id."""
        return self._sandbox.id

    async def kind(self, path: str) -> PathKind | None:
        """From the file's info; a missing path is None, not an error."""
        async with _vendor_call("file info"):
            try:
                info = await self._sandbox.fs.get_file_info(path)
            except (DaytonaFileNotFoundError, DaytonaNotFoundError):
                return None  # the normal answer for a missing path, so not logged as a failure
        return "dir" if info.is_dir else "file"

    async def download(self, path: str) -> bytes:
        """The file's bytes."""
        async with _vendor_call("download", TRANSFER_TIMEOUT_SECONDS):
            data = await self._sandbox.fs.download_file(path)
        return data or b""  # the SDK types an empty file's body as None

    async def download_stream(self, path: str) -> AsyncGenerator[bytes]:
        """The file's bytes as the SDK streams them (64 KB reads), never all of it in memory; each wait for a piece
        bounded by `CALL_TIMEOUT_SECONDS`, so a stalled sandbox fails instead of hanging the download."""
        # The SDK's own timeout is per read, not for the whole download, which a slow browser may stretch to minutes.
        stream = await self._sandbox.fs.download_file_stream(path, timeout=CALL_TIMEOUT_SECONDS)
        try:
            while True:
                async with _vendor_call("download", CALL_TIMEOUT_SECONDS):
                    try:
                        piece = await anext(stream, None)
                    # The SDK maps errors only for its whole-file calls: a stream's surface as aiohttp's own.
                    except aiohttp.ClientError as exc:
                        log.warning("Daytona download failed: %s", exc)
                        raise ToolError(f"The sandbox failed (download): {type(exc).__name__}. Try again.") from exc
                if piece is None:
                    return
                yield piece
        finally:
            # Ends the SDK's HTTP request at once when the browser stops reading.
            if isinstance(stream, AsyncGenerator):
                await stream.aclose()

    async def size(self, path: str) -> int:
        """From the file's info."""
        async with _vendor_call("file info"):
            info = await self._sandbox.fs.get_file_info(path)
        return info.size

    async def upload(self, path: str, data: bytes) -> None:
        """Daytona creates the parent folders (spike question 3)."""
        async with _vendor_call("upload", TRANSFER_TIMEOUT_SECONDS):
            await self._sandbox.fs.upload_file(data, path)

    async def entries(self, path: str) -> list[DirEntry]:
        """The folder's entries."""
        async with _vendor_call("list folder"):
            files = await self._sandbox.fs.list_files(path)
        return [DirEntry(f.name, bool(f.is_dir)) for f in files]

    async def run(self, command: str, *, cwd: str, on_stdout: OnOutput, on_stderr: OnOutput) -> int:
        """A session command in its own process group, streamed; the group is killed when it exits."""
        process = self._sandbox.process
        session = f"agentspace-{uuid.uuid4().hex}"
        pidfile = f"/tmp/{session}.pid"
        marker = ExitMarker(uuid.uuid4().hex, on_stdout)
        # setsid gives the command its own process group, whose id the leader writes down (for a cancel).
        # `eval` keeps a bare `exit` from ending the session's shell (spike Q2b). On exit the trap prints
        # the code with a one-time nonce, then kills the group: the code arrives even while a background
        # child holds the output open, and no extra call is needed to clean up. It goes to stdout, after
        # everything the command wrote there, so seeing it means stdout is complete.
        trap = f"c=$?; printf '\\n{marker.nonce}:%d\\n' $c; kill -KILL -- -$$"
        inner = f'trap {shlex.quote(trap)} EXIT; echo $$ > "$0"; eval "$1"'
        setsid = shlex.join(["setsid", "-w", "bash", "-c", inner, pidfile, command])
        script = f"cd {shlex.quote(cwd)} && {setsid} < /dev/null"
        async with _vendor_call("start command"):
            await process.create_session(session)
            response = await process.execute_session_command(
                session, SessionExecuteRequest(command=script, run_async=True)
            )
        command_id = response.cmd_id
        assert command_id is not None  # always set for run_async; tells the type checker
        logs = asyncio.create_task(process.get_session_command_logs_async(session, command_id, marker.feed, on_stderr))
        seen = asyncio.create_task(marker.seen.wait())
        finished = False
        try:
            while marker.code is None and not logs.done():
                await asyncio.wait({logs, seen}, timeout=KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                if marker.code is None and not logs.done():
                    async with _vendor_call("keep the sandbox awake"):
                        await self._sandbox.refresh_activity()
            # stderr has its own pipe, so its last chunk may trail the marker by a moment.
            with contextlib.suppress(TimeoutError, DaytonaError):
                await asyncio.wait_for(asyncio.shield(logs), DRAIN_SECONDS)
            marker.flush()
            if marker.code is not None:
                finished = True
                return marker.code
            # The log ended without the code (a dropped connection): ask Daytona.
            async with _vendor_call("command status"):
                status = await process.get_session_command(session, command_id)
            if status.exit_code is None:
                raise ToolError("Lost the connection to the sandbox while the command ran. Try again.")
            finished = True
            return status.exit_code
        finally:
            seen.cancel()
            logs.cancel()
            with contextlib.suppress(asyncio.CancelledError, DaytonaError):
                await logs
            # Cancelled or failed before the trap ran: the group may still be running, so kill it now.
            if not finished:
                await self._kill(pidfile)
            self._forget(session)

    def _forget(self, session: str) -> None:
        """Delete a finished command's Daytona session without making the tool call wait for it."""

        async def forget() -> None:
            """One bounded delete; a leftover session goes when the sandbox stops. Holds this box, so its client too."""
            try:
                async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                    await self._sandbox.process.delete_session(session)
            except (TimeoutError, DaytonaError) as exc:
                log.warning("Deleting Daytona session %s in %s failed: %s", session, self.id, exc)

        task = asyncio.create_task(forget())
        _forgetting.add(task)
        task.add_done_callback(_forgetting.discard)

    async def _kill(self, pidfile: str) -> None:
        """Kill a command's process group by its pid file; best effort, since the run goes on either way."""
        quoted = shlex.quote(pidfile)
        try:
            async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                await self._sandbox.process.exec(
                    f'kill -KILL -- -"$(cat {quoted})" 2>/dev/null; rm -f {quoted}', timeout=10
                )
        except (TimeoutError, DaytonaError) as exc:
            # A leftover process dies with the sandbox's next stop; nothing the user can act on.
            log.warning("Killing a Daytona command in %s failed: %s", self.id, exc)

    async def terminal(
        self,
        *,
        cwd: str,
        env: Mapping[str, str],
        on_output: OnBytes,
        size: TerminalSize | None = None,
        name: str | None = None,
    ) -> "DaytonaTerminal":
        """A new PTY session; `env` goes as a WebSocket subprotocol, never in the URL (the SDK's own choice)."""
        start = size or TerminalSize(cols=TERMINAL_COLUMNS, rows=24)
        session = name or f"agentspace-{uuid.uuid4().hex}"
        async with _vendor_call("open a terminal"):
            handle = await self._sandbox.process.create_pty_session(
                id=session,
                on_data=on_output,
                cwd=cwd,
                envs=dict(env) or None,
                pty_size=PtySize(cols=start.cols, rows=start.rows),
            )
        return DaytonaTerminal(self._sandbox, handle, session, self._lease)

    async def attach_terminal(self, name: str, *, on_output: OnBytes) -> "DaytonaTerminal":
        """Connect to the PTY session `name` again. Spike (ADR-080): a session outlives its connection and takes several
        at once, but replays nothing; an unknown or killed one fails with "PTY session ... not found"."""
        async with _vendor_call("reconnect to a terminal"):
            handle = await self._sandbox.process.connect_pty_session(name, on_output)
        return DaytonaTerminal(self._sandbox, handle, name, self._lease)

    async def preview_url(self, port: int, *, expires_in: int) -> str:
        """A signed preview URL: `https://<port>-<token>.<daytona proxy>`, its token in the host (ADR-061 spike)."""
        async with _vendor_call("make a preview link"):
            signed = await self._sandbox.create_signed_preview_url(port, expires_in_seconds=expires_in)
        return signed.url


class DaytonaTerminal:
    """One open PTY session, behind the `Terminal` port."""

    def __init__(
        self, sandbox: AsyncSandbox, handle: AsyncPtyHandle, session: str, lease: "DaytonaSandboxes | None" = None
    ) -> None:
        """Wraps a connected SDK handle; `session` is its id, used to kill it; `lease` keeps the client open while this
        terminal lives, which may be hours (ADR-083)."""
        self._sandbox = sandbox
        self._handle = handle
        self._session = session
        self._lease = lease  # never read: holding it is the point
        self._sending = asyncio.Lock()

    async def send(self, data: bytes) -> None:
        """`data` in frames of at most `TERMINAL_FRAME_BYTES`, in order; a dead socket is a `ConnectionError`.

        One lock for the whole write, so two writers' frames never interleave.
        """
        try:
            async with self._sending:
                for start in range(0, len(data), TERMINAL_FRAME_BYTES):
                    async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                        await self._handle.send_input(data[start : start + TERMINAL_FRAME_BYTES])
        except (DaytonaError, TimeoutError) as exc:
            raise ConnectionError(f"The sandbox's terminal is gone: {exc}") from exc

    async def wait(self) -> int | None:
        """The exit code Daytona reports when the terminal ends; None when the socket closed without one."""
        try:
            result = await self._handle.wait()
        except asyncio.CancelledError:
            # `disconnect()` cancels the SDK's reader task, which `wait()` re-raises here. Only a cancel aimed
            # at us (our task is `cancelling()`) must go on; the reader's own means the connection is gone.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return None
        return result.exit_code

    async def keep_awake(self) -> None:
        """Daytona's auto-stop counts API calls, so one call resets it (spike: an open socket doesn't)."""
        async with _vendor_call("keep the sandbox awake"):
            await self._sandbox.refresh_activity()

    async def resize(self, size: TerminalSize) -> None:
        """Daytona's resize call; the shell gets SIGWINCH from the sandbox's kernel."""
        async with _vendor_call("resize the terminal"):
            await self._handle.resize(PtySize(cols=size.cols, rows=size.rows))

    async def kill(self) -> None:
        """Kill the PTY session (its shell, and the program `exec`ed in it) and close the socket."""
        try:
            async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                await self._sandbox.process.kill_pty_session(self._session)
        except (TimeoutError, DaytonaError) as exc:
            # Already gone (it exited, or the sandbox stopped): a leftover dies with the sandbox's next stop.
            log.info("Killing Daytona terminal %s in %s: %s", self._session, self._sandbox.id, exc)
        await self._handle.disconnect()

    async def detach(self) -> None:
        """Close the socket only: the PTY session keeps running in the sandbox for another to attach to."""
        await self._handle.disconnect()


class ExitMarker:
    """Takes a command's stdout, passes it on, and picks out the `<nonce>:<code>` line its exit trap prints."""

    def __init__(self, nonce: str, on_output: OnOutput) -> None:
        """`nonce` is unique to the command, so its output can't fake the line."""
        self.nonce = nonce
        self._line = f"\n{nonce}:"
        self._on_output = on_output
        self._pending = ""
        self.code: int | None = None
        self.seen = asyncio.Event()

    def feed(self, chunk: str) -> None:
        """One stdout chunk; text that might be the start of the marker is held back until the next one."""
        if self.code is not None:
            return
        text = self._pending + chunk
        start = text.find(self._line)
        if start != -1:
            end = text.find("\n", start + len(self._line))
            if end != -1:
                self._pending = ""
                if start:
                    self._on_output(text[:start])
                self.code = int(text[start + len(self._line) : end])
                self.seen.set()
                return
            self._pending = text[start:]  # the marker's line hasn't ended yet
            if start:
                self._on_output(text[:start])
            return
        # Hold back a tail that could be the marker's beginning, cut across two chunks.
        keep = max((n for n in range(1, len(self._line)) if text.endswith(self._line[:n])), default=0)
        self._pending = text[len(text) - keep :] if keep else ""
        if passed := text[: len(text) - keep]:
            self._on_output(passed)

    def flush(self) -> None:
        """Pass on what was held back once the output has ended."""
        if self._pending and self.code is None:
            self._on_output(self._pending)
        self._pending = ""


class DaytonaSandboxes:
    """Finds, creates and wakes Daytona sandboxes by name, behind the `Sandboxes` port.

    One from `DaytonaAccounts.for_key` is a lease on its client (ADR-083): every box and terminal made through it holds
    it, so the client stays open while any of them lives.
    """

    home = "/home/daytona"
    """The default snapshot's user home (spike: the work dir)."""

    def __init__(self, client: AsyncDaytona, spec: SandboxSpec) -> None:
        """`client` is shared by every session; `spec` says how new sandboxes are made."""
        self._client = client
        self._spec = spec

    async def find(self, name: str) -> Found | None:
        """The sandbox called `name` and whether it is running, or None when there is none.

        One whose image never built is deleted and reported as none: it never ran, so it holds no files, and its name
        would otherwise keep the chat from ever getting a computer.
        """
        async with _vendor_call("find sandbox"):
            try:
                sandbox = await self._client.get(name)
            except DaytonaNotFoundError:
                return None
        if sandbox.state == SandboxState.BUILD_FAILED:
            log.warning("Deleting Daytona sandbox %s, whose image didn't build: %s", name, sandbox.error_reason)
            async with _vendor_call("delete a broken sandbox", LIFECYCLE_TIMEOUT_SECONDS):
                # Another server may have deleted it first. `wait`: the name is free only once it is gone.
                with contextlib.suppress(DaytonaNotFoundError):
                    await self._client.delete(sandbox, timeout=LIFECYCLE_TIMEOUT_SECONDS, wait=True)
            return None
        return Found(DaytonaBox(sandbox, self), running=sandbox.state == SandboxState.STARTED)

    async def create(self, name: str, labels: Mapping[str, str]) -> DaytonaBox:
        """A new started sandbox; `SandboxNameTakenError` if one with this name already exists."""
        params = CreateSandboxFromImageParams(
            name=name,
            image=SANDBOX_IMAGE,
            resources=Resources(cpu=SANDBOX_CPU, memory=self._spec.memory_gib, disk=SANDBOX_DISK_GIB),
            labels=dict(labels),
            auto_stop_interval=self._spec.auto_stop_minutes,
            auto_archive_interval=self._spec.auto_archive_minutes,
            domain_allow_list=self._allow_list(),
            network_block_all=self._spec.network == "blocked" or None,
        )
        try:
            async with _vendor_call("create sandbox", LIFECYCLE_TIMEOUT_SECONDS):
                sandbox = await self._client.create(params, timeout=LIFECYCLE_TIMEOUT_SECONDS)
        except ToolError as exc:
            if isinstance(exc.__cause__, DaytonaConflictError):
                raise SandboxNameTakenError(name) from exc
            raise
        return DaytonaBox(sandbox, self)

    async def start(self, name: str) -> DaytonaBox:
        """Wake the sandbox called `name`, waiting out a stop or start already under way."""
        async with _vendor_call("start sandbox", LIFECYCLE_TIMEOUT_SECONDS):
            sandbox = await self._client.get(name)
            if sandbox.state in _SLEEPING:
                await sandbox.wait_for_sandbox_stop(timeout=LIFECYCLE_TIMEOUT_SECONDS)
                await sandbox.refresh_data()
            if sandbox.state in _ASLEEP:
                try:
                    await self._client.start(sandbox, timeout=LIFECYCLE_TIMEOUT_SECONDS)
                except DaytonaConflictError:
                    # Another server woke it at the same moment; wait for theirs instead.
                    await sandbox.wait_for_sandbox_start(timeout=LIFECYCLE_TIMEOUT_SECONDS)
            elif sandbox.state in _WAKING:
                await sandbox.wait_for_sandbox_start(timeout=LIFECYCLE_TIMEOUT_SECONDS)
            elif sandbox.state != SandboxState.STARTED:
                raise ToolError(f"The sandbox is in state '{sandbox.state}' and can't be started.")
            # A sandbox made before the network policy changed gets the current one. Not for the vendor's
            # default: Daytona's lower tiers refuse any per-sandbox network call.
            if self._spec.network == "allow_list":
                await sandbox.update_network_settings(domain_allow_list=self._allow_list())
            elif self._spec.network == "blocked":
                await sandbox.update_network_settings(network_block_all=True)
        return DaytonaBox(sandbox, self)

    def _allow_list(self) -> str | None:
        """Daytona's comma-separated domain allow list, when the spec asks for one."""
        return ",".join(self._spec.allowed_domains) if self._spec.network == "allow_list" else None


# Makes the client of one API key; tests pass a fake.
# TS: type Connect = (apiKey: string) => AsyncDaytona
type Connect = Callable[[str], AsyncDaytona]


def _connect(api_key: str) -> AsyncDaytona:
    """The SDK's client of the account `api_key` opens."""
    return AsyncDaytona(DaytonaConfig(api_key=api_key))


# TS: `eq=False` keeps comparing by identity, as with a class instance; a plain dataclass compares field by field.
@dataclass(eq=False)
class _Account:
    """One key's client, and how many leases on it (`DaytonaSandboxes`) are alive."""

    index: str
    """A hash of the key, the cache's index: the raw key is never a dictionary key that a log could print."""
    client: AsyncDaytona
    users: int = 0
    idle_since: float = 0.0
    """When its last lease went; meaningful only while `users` is 0."""


class DaytonaAccounts:
    """One `DaytonaSandboxes` per API key, so each user's sandboxes live on their own Daytona account (ADR-072).

    A key keeps its client between calls, in a bounded cache (ADR-083). `for_key` hands out a lease on it, which every
    box and terminal made through it holds, so a run, a terminal or an MCP server keeps the client for as long as it
    lives. A client is closed only once no lease on it is alive: at most `IDLE_CLIENTS_KEPT` such idle clients are
    kept, each for at most `CLIENT_IDLE_SECONDS`, so the client of a replaced key ages out. Shutdown closes them all.
    """

    def __init__(
        self, spec: SandboxSpec, *, connect: Connect = _connect, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """`spec` says how every user's new sandboxes are made; tests swap `connect` and `clock`."""
        self._spec = spec
        self._connect = connect
        self._clock = clock
        # TS: like a Map, which keeps insertion order too; `move_to_end` makes an entry the newest.
        self._accounts: OrderedDict[str, _Account] = OrderedDict()
        """By `_Account.index`, least recently used first."""
        self._closing: set[asyncio.Task[None]] = set()
        self._closed_since_collection = 0

    def for_key(self, api_key: str) -> DaytonaSandboxes:
        """The account `api_key` opens, on the one client every caller with this key shares. Call it on the event loop.

        The client counts the answer as a user until it, and every box and terminal made through it, is garbage.
        """
        loop = asyncio.get_running_loop()  # first: without a loop, nothing may be counted
        index = hashlib.sha256(api_key.encode()).hexdigest()
        account = self._accounts.get(index)
        if account is None:
            account = self._accounts[index] = _Account(index, self._connect(api_key))
        self._accounts.move_to_end(index)
        account.users += 1
        lease = DaytonaSandboxes(account.client, self._spec)
        # The garbage collector may free the lease on any thread; the count only changes on the event loop's.
        # TS: like registering the lease with a FinalizationRegistry: the callback runs once it is garbage.
        released = weakref.finalize(lease, _call_soon, loop, self._release, account)
        released.atexit = False  # nothing left to count once the process exits
        self._trim()
        return lease

    def _release(self, account: _Account) -> None:
        """A lease on `account` is gone; with none left, its client is idle from now."""
        if self._accounts.get(account.index) is not account:
            return  # closed at shutdown already
        account.users -= 1
        if account.users == 0:
            account.idle_since = self._clock()
            self._accounts.move_to_end(account.index)
            self._trim()

    def _trim(self) -> None:
        """Close the idle clients past `IDLE_CLIENTS_KEPT`, least recently used first, and any idle for too long."""
        idle = [account for account in self._accounts.values() if account.users == 0]  # least recently used first
        extra = len(idle) - IDLE_CLIENTS_KEPT
        now = self._clock()
        for account in idle:
            if extra <= 0 and now - account.idle_since < CLIENT_IDLE_SECONDS:
                break  # the rest went idle later
            extra -= 1
            del self._accounts[account.index]
            task = asyncio.create_task(self._close_client(account), name="daytona-client-close")
            self._closing.add(task)
            task.add_done_callback(self._closed)

    async def _close_client(self, account: _Account) -> None:
        """Close one client's connections; a failure is only logged, since the client is dropped either way."""
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
                await account.client.close()
        except Exception as exc:  # noqa: BLE001 — whatever the SDK raises on its way out
            log.warning("Closing the Daytona client of key %s… failed: %s", account.index[:8], exc)

    def _closed(self, task: asyncio.Task[None]) -> None:
        """A dropped client is closed; every `COLLECT_AFTER_CLOSES` of them, free what they left in reference cycles."""
        self._closing.discard(task)
        self._closed_since_collection += 1
        if self._closed_since_collection >= COLLECT_AFTER_CLOSES:
            self._closed_since_collection = 0
            gc.collect()

    async def close(self) -> None:
        """Close every client, in use or not, and wait for those already closing; one failing doesn't stop the rest."""
        accounts = list(self._accounts.values())
        self._accounts.clear()
        await asyncio.gather(*(self._close_client(account) for account in accounts), *self._closing)


def _call_soon(loop: asyncio.AbstractEventLoop, callback: Callable[[_Account], None], account: _Account) -> None:
    """Run `callback(account)` on `loop`'s thread, from whichever thread the garbage collector freed a lease in."""
    with contextlib.suppress(RuntimeError):  # the loop has closed: the process is stopping
        loop.call_soon_threadsafe(callback, account)
