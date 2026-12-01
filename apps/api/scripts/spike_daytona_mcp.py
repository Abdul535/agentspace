"""Spike for step 60 (ADR-022): can a Daytona sandbox carry a stdio MCP server's messages both ways?

Creates one throwaway sandbox, starts a tiny MCP server in it (Python, stdlib only, so no network is
needed), and drives it over three pipes:

- `pty-cooked`: Daytona's terminal (PTY) WebSocket with only echo turned off.
- `pty-raw`: the same terminal in raw mode (`stty raw -echo`).
- `session`: a background session command; stdin goes in by HTTP (`send_session_command_input`), and
  stdout and stderr come back on the log WebSocket.

For each pipe it checks: the handshake, a 10 KB line (a terminal caps a line at 4096 bytes), UTF-8,
whether stderr stays apart from the JSON, a secret passed in the environment, and the round-trip time.
Then, with every pipe open, it leaves the sandbox idle past its 1-minute auto-stop to see whether an open
connection keeps it awake, stops it if it is still running, and records what each pipe saw and whether
the servers survive a restart. The sandbox is always deleted at the end.

    cd apps/api
    uv run python scripts/spike_daytona_mcp.py

Needs DAYTONA_API_KEY in the environment or in apps/api/.env.
"""

import asyncio
import json
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol

from daytona import AsyncDaytona, AsyncSandbox, CreateSandboxFromSnapshotParams, DaytonaConfig, SessionExecuteRequest

LABEL = {"agentspace-spike": "mcp"}
SECRET = "s3cr3t-" + secrets.token_hex(4)
SERVER_PATH = "/tmp/spike_mcp_server.py"
REPLY_TIMEOUT = 20.0
IDLE_SECONDS = 150  # past the 1-minute auto-stop, with room for Daytona's own check interval
results: list[tuple[str, str]] = []

# The MCP server: newline-delimited JSON-RPC on stdin/stdout, a start line on stderr.
SERVER = r"""
import json, os, sys
sys.stderr.write("spike server started\n"); sys.stderr.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception as exc:
        sys.stderr.write(f"bad json ({len(line)} chars): {exc}\n"); sys.stderr.flush()
        continue
    if "id" not in msg:
        continue
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        info = {"name": "spike", "version": "0"}
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": info}
    elif method == "tools/list":
        schema = {"type": "object"}
        result = {"tools": [{"name": "echo", "inputSchema": schema}, {"name": "env", "inputSchema": schema}]}
    elif method == "tools/call" and params.get("name") == "env":
        result = {"content": [{"type": "text", "text": os.environ.get("SPIKE_SECRET", "<missing>")}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": params.get("arguments", {}).get("text", "")}]}
    else:
        result = None
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n"); sys.stdout.flush()
"""


def load_key() -> str:
    """DAYTONA_API_KEY from the environment, else from apps/api/.env."""
    if key := os.environ.get("DAYTONA_API_KEY"):  # TS: `:=` assigns inside the condition
        return key
    env_file = Path(__file__).resolve().parents[1] / ".env"
    for line in env_file.read_text().splitlines() if env_file.exists() else []:
        name, _, value = line.partition("=")
        if name.strip() == "DAYTONA_API_KEY":
            return value.strip()
    raise SystemExit("Set DAYTONA_API_KEY (environment or apps/api/.env) to run the spike.")


def record(question: str, answer: str) -> None:
    """Keep one finding for the report, and show it as it happens."""
    results.append((question, answer))
    print(f"- {question}: {answer}", flush=True)


class Lines:
    """Splits a byte stream into lines: JSON messages by id, everything else kept as junk."""

    def __init__(self) -> None:
        """Empty buffers; `closed_at` is set when the stream ends."""
        self.pending = b""
        self.replies: dict[int, dict[str, Any]] = {}
        self.junk: list[str] = []
        self.arrived = asyncio.Event()
        self.closed_at: float | None = None

    def feed(self, data: bytes) -> None:
        """Add a chunk; complete lines are parsed."""
        *lines, self.pending = (self.pending + data).split(b"\n")  # TS: like const [...lines, last] = ...
        for raw in lines:
            text = raw.decode("utf-8", "replace").strip("\r")
            try:
                msg = json.loads(text)
            except ValueError:
                if text.strip():
                    self.junk.append(text[:120])
                continue
            if isinstance(msg, dict) and isinstance(msg.get("id"), int):
                self.replies[msg["id"]] = msg
                self.arrived.set()
            else:
                self.junk.append(text[:120])

    async def reply(self, request_id: int) -> dict[str, Any]:
        """Wait for the reply with this id."""
        async with asyncio.timeout(REPLY_TIMEOUT):
            while request_id not in self.replies:
                self.arrived.clear()
                await self.arrived.wait()
        return self.replies.pop(request_id)


class Pipe(Protocol):
    """One way of talking to the server: send a line, read lines from `out`."""

    name: str
    out: Lines
    stderr: list[str]

    async def send(self, line: str) -> None:
        """Write `line` and a newline to the server's stdin."""
        ...

    def alive(self) -> bool:
        """Whether the connection still looks open from our side."""
        ...


class PtyPipe:
    """The server started in Daytona's terminal; `raw` sets the terminal to raw mode first."""

    def __init__(self, sandbox: AsyncSandbox, *, raw: bool) -> None:
        """Not connected until `start`."""
        self.sandbox = sandbox
        self.raw = raw
        self.name = "pty-raw" if raw else "pty-cooked"
        self.id = f"spike-{self.name}-{secrets.token_hex(3)}"
        self.out = Lines()
        self.stderr: list[str] = []  # a terminal has one stream; stderr arrives as junk lines
        self.handle: Any = None

    async def start(self) -> None:
        """Open the terminal (secret passed as its env), start the server, drop the shell's start-up output."""
        self.handle = await self.sandbox.process.create_pty_session(
            id=self.id, on_data=self.out.feed, envs={"SPIKE_SECRET": SECRET}
        )
        mode = "stty raw -echo" if self.raw else "stty -echo"
        await self.handle.send_input(f"{mode}; exec python3 -u {SERVER_PATH}\n")
        await asyncio.sleep(2)
        self.out.junk.clear()  # the prompt and the command line itself, before the server took over

    async def send(self, line: str) -> None:
        """Type the line into the terminal."""
        await self.handle.send_input(line + "\n")

    def alive(self) -> bool:
        """The SDK's view of the WebSocket."""
        return bool(self.handle and self.handle.is_connected())


class SessionPipe:
    """The server as a background session command: stdin by HTTP, output on the log WebSocket."""

    def __init__(self, sandbox: AsyncSandbox) -> None:
        """Not started until `start`."""
        self.sandbox = sandbox
        self.name = "session"
        self.session = f"spike-session-{secrets.token_hex(3)}"
        self.out = Lines()
        self.stderr: list[str] = []
        self.command_id = ""
        self.logs: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the command and follow its logs."""
        process = self.sandbox.process
        await process.create_session(self.session)
        response = await process.execute_session_command(
            self.session,
            SessionExecuteRequest(command=f"SPIKE_SECRET={SECRET} python3 -u {SERVER_PATH}", run_async=True),
        )
        assert response.cmd_id is not None
        self.command_id = response.cmd_id

        def on_stdout(chunk: str) -> None:
            """Log chunks are text; the line splitter wants bytes."""
            self.out.feed(chunk.encode())

        async def follow() -> None:
            """Follow the log until it ends, then note when."""
            try:
                await process.get_session_command_logs_async(
                    self.session, self.command_id, on_stdout, self.stderr.append
                )
            finally:
                self.out.closed_at = time.monotonic()

        self.logs = asyncio.create_task(follow())
        await asyncio.sleep(2)

    async def send(self, line: str) -> None:
        """One HTTP request per line."""
        await self.sandbox.process.send_session_command_input(self.session, self.command_id, line + "\n")

    def alive(self) -> bool:
        """Whether the log WebSocket is still being followed."""
        return bool(self.logs and not self.logs.done())


async def call(pipe: Pipe, request_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send one request (UTF-8 kept as is, not \\u-escaped) and wait for its reply."""
    message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
    await pipe.send(json.dumps(message, ensure_ascii=False))
    return await pipe.out.reply(request_id)


def text_of(reply: dict[str, Any]) -> str:
    """The text of a tools/call reply."""
    try:
        return reply["result"]["content"][0]["text"]
    except (KeyError, IndexError, TypeError):
        return f"<odd reply: {json.dumps(reply)[:300]}>"


async def check(pipe: Pipe) -> None:
    """Run every message check on one pipe."""
    name = pipe.name
    try:
        init = await call(pipe, 1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        record(f"{name}: handshake", "ok" if init["result"]["serverInfo"]["name"] == "spike" else f"odd: {init}")
        listed = await call(pipe, 2, "tools/list")
        record(f"{name}: tools/list", ", ".join(t["name"] for t in listed["result"]["tools"]))
    except TimeoutError:
        record(f"{name}: handshake", f"NO REPLY in {REPLY_TIMEOUT:.0f}s; junk seen: {pipe.out.junk[:5]}")
        return

    for size in (4000, 10_000):
        payload = "x" * size
        try:
            got = text_of(await call(pipe, 10 + size, "tools/call", {"name": "echo", "arguments": {"text": payload}}))
            changed = f"CHANGED (got {len(got)} chars: {got[:200]!r}; stderr {pipe.stderr[-2:]})"
            record(f"{name}: {size}-char line", "intact" if got == payload else changed)
        except TimeoutError:
            record(f"{name}: {size}-char line", "NO REPLY (line lost or cut)")

    utf8 = "héllo 👋 — ünïcode\ttab"
    try:
        got = text_of(await call(pipe, 3, "tools/call", {"name": "echo", "arguments": {"text": utf8}}))
        record(f"{name}: UTF-8 + tab", "intact" if got == utf8 else f"CHANGED: {got!r}")
    except TimeoutError:
        record(f"{name}: UTF-8 + tab", "NO REPLY")

    try:
        got = text_of(await call(pipe, 4, "tools/call", {"name": "env"}))
        record(f"{name}: secret from env", "reached the server" if got == SECRET else f"not seen ({got!r})")
    except TimeoutError:
        record(f"{name}: secret from env", "NO REPLY")

    took: list[float] = []
    for i in range(10):
        started = time.monotonic()
        await call(pipe, 100 + i, "tools/call", {"name": "echo", "arguments": {"text": "ping"}})
        took.append(time.monotonic() - started)
    took.sort()
    record(f"{name}: round trip (10 calls)", f"median {took[5] * 1000:.0f} ms, worst {took[-1] * 1000:.0f} ms")

    record(f"{name}: non-JSON lines in stdout", f"{len(pipe.out.junk)} {pipe.out.junk[:3]}")
    record(f"{name}: stderr kept apart", f"yes: {pipe.stderr[:2]}" if pipe.stderr else "no separate stderr")


async def sandbox_state(sandbox: AsyncSandbox) -> str:
    """The sandbox's state as Daytona reports it now."""
    await sandbox.refresh_data()
    return str(sandbox.state)


async def sleep_and_wake(daytona: AsyncDaytona, sandbox: AsyncSandbox, pipes: list[Pipe]) -> None:
    """Idle with every pipe open, then stop if needed, restart, and see what is left."""
    print(f"\nidling {IDLE_SECONDS}s with every pipe open (auto-stop is 1 minute)...", flush=True)
    started = time.monotonic()
    await asyncio.sleep(IDLE_SECONDS)
    state = await sandbox_state(sandbox)
    record("idle with pipes open", f"state after {IDLE_SECONDS}s: {state}")
    if "started" in state.lower():
        stop_at = time.monotonic()
        await sandbox.stop()
        record("explicit stop", f"took {time.monotonic() - stop_at:.0f}s")
        started = stop_at
    await asyncio.sleep(5)
    for pipe in pipes:
        closed = pipe.out.closed_at
        when = f"closed {closed - started:.0f}s after the idle/stop began" if closed else "no close seen"
        record(f"{pipe.name}: after sleep", f"connected={pipe.alive()}, {when}")

    wake_at = time.monotonic()
    await sandbox.start()
    record("wake", f"start took {time.monotonic() - wake_at:.0f}s")
    found = await sandbox.process.exec("pgrep -fc spike_mcp_server.py || true")
    record("servers after wake", f"{found.result.strip()} still running")
    for pipe in pipes:
        try:
            await call(pipe, 900, "tools/list")
            record(f"{pipe.name}: old pipe after wake", "still answers")
        except Exception as exc:  # the spike wants whichever error the dead pipe gives
            record(f"{pipe.name}: old pipe after wake", f"dead ({type(exc).__name__})")
    pty = next((p for p in pipes if isinstance(p, PtyPipe)), None)
    if pty:
        try:
            await sandbox.process.connect_pty_session(pty.id, on_data=lambda _b: None)
            record("reconnect to old terminal by id", "connected")
        except Exception as exc:  # see above
            record("reconnect to old terminal by id", f"refused ({type(exc).__name__}: {str(exc)[:80]})")


async def run(daytona: AsyncDaytona, sandbox: AsyncSandbox) -> None:
    """Upload the server, check each pipe, then the sleep test."""
    await sandbox.fs.upload_file(SERVER.encode(), SERVER_PATH)
    version = await sandbox.process.exec("python3 --version; command -v node || echo 'no node'")
    record("sandbox tools", version.result.strip().replace("\n", " | "))

    pipes: list[Pipe] = []
    makers: list[Callable[[], Awaitable[Pipe]]] = [
        lambda: _started(PtyPipe(sandbox, raw=False)),
        lambda: _started(PtyPipe(sandbox, raw=True)),
        lambda: _started(SessionPipe(sandbox)),
    ]
    if only := os.environ.get("SPIKE_ONLY"):  # e.g. SPIKE_ONLY=2 runs just the session pipe
        makers = [makers[int(only)]]
    for make in makers:
        try:
            pipe = await make()
        except Exception as exc:  # one pipe failing to open is a finding, not the end of the spike
            record("open pipe", f"failed: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        print(f"\n[{pipe.name}]", flush=True)
        await check(pipe)
        pipes.append(pipe)
    if not os.environ.get("SPIKE_SKIP_SLEEP"):  # the sleep test takes ~3 minutes
        await sleep_and_wake(daytona, sandbox, pipes)


async def _started[P: PtyPipe | SessionPipe](pipe: P) -> P:
    """`pipe`, once its server is running."""
    await pipe.start()
    return pipe


async def main() -> None:
    """Create the sandbox, run the checks, always delete it, then print the report."""
    async with AsyncDaytona(DaytonaConfig(api_key=load_key())) as daytona:  # TS: `async with` ≈ await using
        name = f"agentspace-spike-mcp-{secrets.token_hex(3)}"
        params = CreateSandboxFromSnapshotParams(name=name, labels=LABEL, auto_stop_interval=1, network_block_all=True)
        sandbox = await daytona.create(params)
        print(f"sandbox {sandbox.id} created", flush=True)
        try:
            await run(daytona, sandbox)
        finally:
            await daytona.delete(sandbox)
            print("sandbox deleted", flush=True)
    print("\n## Report")
    for question, answer in results:
        print(f"| {question} | {answer} |")


if __name__ == "__main__":
    asyncio.run(main())
