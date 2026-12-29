"""A minimal MCP client, after pi's `packages/mcp/src/client.ts` and `transports/stdio.ts` (ADR-017).

`McpClient` is the protocol both transports share: the handshake, listing tools and calling one. `StdioClient`
speaks it over a process's pipes (below); `HttpClient` over streamable HTTP (`http.py`, ADR-036 §3).

For stdio, the server is a `Process` the workspace started (`Workspace.spawn`, ADR-036): on this server, or in the
session's sandbox. Each message is one line of JSON-RPC 2.0 on its stdin (to it) or stdout (from it); its
stderr is read only to explain a failure. A reader task matches replies to waiting requests by id.
"""

import asyncio
import contextlib
import itertools
import json
import logging
from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentspace.workspace import Process

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
"""The MCP version we ask for in `initialize`; a server may answer with an older one it supports."""
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
CLIENT_INFO = {"name": "agentspace", "version": "0.1.0"}

# After stdout closes, how long the process gets to report its exit code before we explain without it.
EXIT_WAIT_S = 1.0
# How long a request to a server that just ended waits for the reason (reading a sandbox log takes a few calls).
REASON_WAIT_S = 35.0
# When the pipe broke without an exit code: the sandbox stopped or restarted (a local process always has one).
LOST_MESSAGE = (
    "Lost the connection to the MCP server: the session's computer stopped or restarted. "
    "The server starts again on the next call; check whether this call's work was done before repeating it."
)


# TS: class McpError extends Error {}
class McpError(Exception):
    """A request failed: the server answered with an error, it exited, or the reply was unusable."""


class McpToolInfo(BaseModel):
    """One tool as `tools/list` describes it."""

    # TS: like zod's .passthrough(): unknown fields from newer servers are kept, not rejected.
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str
    title: str | None = None
    description: str | None = None
    # TS: `alias` maps the wire name `inputSchema` to the Python-style `input_schema`.
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"}, alias="inputSchema")


class CallToolResult(BaseModel):
    """What `tools/call` returns: content blocks for the model, and whether the tool failed."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    content: list[dict[str, Any]] = []
    structured_content: Any = Field(default=None, alias="structuredContent")
    is_error: bool = Field(default=False, alias="isError")


# TS: an abstract class; a subclass must implement every @abstractmethod before it can be created.
class McpClient(ABC):
    """One session with one MCP server: the handshake, tools and calls, on top of a transport's `request`."""

    def __init__(self, label: str) -> None:
        """`label` names the server in logs and errors; nothing is sent until `start`."""
        self.label = label
        self.instructions: str | None = None
        """What the server says about itself in `initialize`; shown on the settings page's test result."""
        self.server_info: dict[str, Any] = {}
        self.protocol_version: str | None = None

    @property
    @abstractmethod
    def alive(self) -> bool:
        """Whether the session is usable; a dead one is replaced by a new connect on the next call."""

    @abstractmethod
    async def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 60, retry: bool = False
    ) -> dict[str, Any]:
        """Send a request and return its result. `retry`: the transport may resend it if the server was busy."""

    @abstractmethod
    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send a notification: a message that gets no reply."""

    @abstractmethod
    async def close(self) -> None:
        """End the session and free what it holds."""

    async def _open(self) -> None:  # noqa: B027 — a hook with a default, not a method subclasses must write
        """Get the transport ready before the handshake; nothing to do by default."""

    async def start(self) -> None:
        """Run the `initialize` handshake. Closes the session if any step fails."""
        try:
            await self._open()
            result = await self.request(
                "initialize",
                {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO},
                retry=True,
            )
            version = result.get("protocolVersion")
            if version not in SUPPORTED_VERSIONS:
                raise McpError(f"The server chose an unsupported MCP version: {version}")
            self.protocol_version = version
            self.instructions = result.get("instructions")
            self.server_info = result.get("serverInfo") or {}
            await self.notify("notifications/initialized")
        except BaseException:
            # TS: like `catch (e) { await this.close(); throw e }`; BaseException also covers cancellation.
            await self.close()
            raise

    async def list_tools(self) -> list[McpToolInfo]:
        """Every tool the server offers, following `nextCursor` across pages."""
        tools: list[McpToolInfo] = []
        cursor: str | None = None
        for _ in range(100):  # A guard against a server that pages forever.
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {}, retry=True)
            tools.extend(McpToolInfo.model_validate(tool) for tool in result.get("tools", []))
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
        raise McpError("tools/list returned more than 100 pages")

    async def call_tool(self, name: str, arguments: dict[str, Any], timeout: float) -> CallToolResult:
        """Call a tool and wait for its result; `TimeoutError` after `timeout` seconds. Never resent: it may act."""
        result = await self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        return CallToolResult.model_validate(result)


class StdioClient(McpClient):
    """The JSON-RPC session with one running MCP server, on top of its `Process`."""

    def __init__(self, process: Process, label: str) -> None:
        """`label` names the server in logs; nothing is sent until `start`."""
        super().__init__(label)
        self.process = process
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.ids = itertools.count(1)  # TS: a generator of 1, 2, 3, ...; next(self.ids) takes the next one
        self.write_lock = asyncio.Lock()
        self.reader: asyncio.Task[None] | None = None
        self.closed = False
        self.exit_message: str | None = None
        """Why the server can't be reached, once known (its exit code, its last output, or a lost sandbox)."""

    @property
    def alive(self) -> bool:
        """Whether the session is usable: the server's stdout is open and we haven't closed it."""
        return not self.closed

    async def _open(self) -> None:
        """Start reading the server's stdout, where its replies arrive."""
        self.reader = asyncio.create_task(self._read_stdout())

    async def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 60, retry: bool = False
    ) -> dict[str, Any]:
        """Send a request and wait for its reply; on timeout or cancellation, tell the server to stop working on it.

        `retry` is ignored: a pipe has no "busy, try again" answer.

        While it waits, the server's sandbox is kept awake, so auto-stop can't cut the call off (ADR-036).
        """
        if not self.alive:
            # It may have just ended (a command not found exits at once): wait for the reader to say why.
            if self.reader is not None and self.reader is not asyncio.current_task():
                await asyncio.wait({self.reader}, timeout=REASON_WAIT_S)
            raise McpError(self._why_gone())
        request_id = next(self.ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            # TS: `async with` runs cleanup on exit, like try/finally (here: stop pinging the sandbox).
            async with self.process.keep_awake():
                await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
                # This one raises TimeoutError when time runs out.
                async with asyncio.timeout(timeout):
                    result = await future
        except (TimeoutError, asyncio.CancelledError):
            # The server may still be working on it; tell it to stop (best effort, never awaited for long).
            if self.alive:
                with contextlib.suppress(Exception):  # TS: try { ... } catch {} — any failure here is ignored
                    async with asyncio.timeout(5):
                        await self.notify("notifications/cancelled", {"requestId": request_id, "reason": "cancelled"})
            raise
        finally:
            self.pending.pop(request_id, None)
            # When the write failed, the reader may have failed this future too, and nobody awaits it: take its error,
            # or asyncio logs it as never retrieved.
            if future.done() and not future.cancelled():
                future.exception()
        if not isinstance(result, dict):
            raise McpError(f"{method} returned {type(result).__name__}, not an object")
        return result

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send a notification: a message that gets no reply."""
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send(message)

    async def _send(self, message: dict[str, Any]) -> None:
        """Write one message as a line on the server's stdin; a gone server ends the session."""
        if self.closed:
            raise McpError(self._why_gone())
        # ASCII-only JSON (the default): a terminal in a sandbox then never sees a control or multi-byte character.
        line = json.dumps(message, separators=(",", ":")) + "\n"
        # One writer at a time, so two concurrent calls can't interleave their bytes.
        async with self.write_lock:
            try:
                await self.process.write(line.encode())
            except ConnectionError as exc:
                # The pipe is gone: the server just exited (a command not found does at once), or its sandbox stopped,
                # which often shows only here. Asked before `closed` is set, so the reader still explains an exit too.
                reason = await self._explain_exit(unknown=LOST_MESSAGE)
                # Killing it ends the reader, which fails every other waiting call with the same reason; the next call
                # reconnects.
                self.closed = True
                self.exit_message = self.exit_message or reason
                await self.process.kill()
                raise McpError(self.exit_message) from exc

    async def _read_stdout(self) -> None:
        """Read messages until the server's stdout ends, then fail whatever is still waiting, saying why."""
        try:
            async for line in self.process.lines():
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    # Servers sometimes print logs to stdout; skip anything that isn't JSON.
                    log.debug("MCP %s: non-JSON stdout line: %r", self.label, line[:200])
                    continue
                if isinstance(message, dict):
                    await self._dispatch(message)
        finally:
            # Unusable from here on; a request that arrives meanwhile waits for the reason (see `request`).
            # Closed on our side (`close`, a broken pipe): nothing to explain, and no time to spend reading logs.
            ended_by_us = self.closed
            self.closed = True
            self.exit_message = self.exit_message or (
                "The MCP server was stopped." if ended_by_us else await self._explain_exit()
            )
            error = McpError(self.exit_message)
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(error)

    async def _explain_exit(
        self, unknown: str = "The MCP server closed its output. It starts again on the next call."
    ) -> str:
        """Why the server is gone: its exit code and the end of stderr, or that the sandbox's connection was lost;
        `unknown` when it hasn't ended."""
        try:
            async with asyncio.timeout(EXIT_WAIT_S):
                code = await self.process.wait()
        except TimeoutError:
            return unknown
        if code is None:
            return LOST_MESSAGE
        text = f"The MCP server exited with code {code}"
        tail = (await self.process.stderr_tail()).strip()
        return f"{text}. Its last output:\n{tail}" if tail else f"{text}."

    def _why_gone(self) -> str:
        """The reason the server can't be reached, or a general one while it is still being worked out."""
        return self.exit_message or "The MCP server is not running. It starts again on the next call."

    async def _dispatch(self, message: dict[str, Any]) -> None:
        """Route one message: a reply to us, a request from the server, or a notification (ignored for now)."""
        method, request_id = message.get("method"), message.get("id")
        if method is None:
            future = self.pending.get(request_id) if isinstance(request_id, int) else None
            if future is None or future.done():
                return
            if (error := message.get("error")) is not None:
                future.set_exception(McpError(f"{error.get('message', 'error')} (code {error.get('code')})"))
            else:
                future.set_result(message.get("result"))
        elif request_id is not None:
            # The server asks us something. We answer `ping` and refuse the rest (sampling, roots, elicitation).
            if method == "ping":
                reply: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "result": {}}
            else:
                error = {"code": -32601, "message": f"Method not found: {method}"}
                reply = {"jsonrpc": "2.0", "id": request_id, "error": error}
            with contextlib.suppress(McpError):
                await self._send(reply)

    async def close(self) -> None:
        """End the session: kill the process (and what it started), then stop the reader."""
        self.closed = True
        await self.process.kill()
        if self.reader is not None:
            self.reader.cancel()
            # TS: like Promise.allSettled: wait for the reader to stop, ignoring its error.
            await asyncio.gather(self.reader, return_exceptions=True)
