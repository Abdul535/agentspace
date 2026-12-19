"""Per-session MCP connections, after pi's `extensions/mcp/runtime.ts` and `index.ts` (ADR-017).

Each session gets its own server connections, made on its first run. A stdio server
starts through the run's workspace (on this server, or in the session's sandbox,
ADR-036); a remote one is reached over HTTP from this server only (§3). Both are closed
after a while idle. A run waits a short time for servers to connect; a server that
is slow keeps connecting in the background and joins a later run. A built-in server
whose tools we heard recently isn't waited for at all (ADR-071). A dead connection
(a crash, or a sandbox that stopped) is made again on the next call.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from agentspace.agent.tool import Tool, ToolError
from agentspace.mcp.client import McpClient, McpError, McpToolInfo, StdioClient
from agentspace.mcp.egress import GuardedTransport
from agentspace.mcp.http import HttpAuth, HttpClient
from agentspace.mcp.tools import GetClient, McpTool, mcp_tool_name
from agentspace.workspace import Workspace

log = logging.getLogger(__name__)

# How old a remembered tool list may be (ADR-071). Every run refreshes it, so only a quiet user's list gets this old.
TOOL_LIST_MAX_AGE_S = 3600
# Remembered lists kept in one process, one per user of a built-in server; past it the oldest is dropped.
TOOL_LISTS_KEPT = 500


# TS: frozen=True makes the fields readonly; `==` compares field by field, which spots a changed config.
@dataclass(frozen=True)
class StdioServer:
    """What starting one stdio server needs, as saved on the settings page."""

    id: str
    name: str
    command: str
    args: tuple[str, ...]
    env: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class HttpServer:
    """What reaching one remote server needs: its URL and the headers sent with every request (plain, in memory)."""

    id: str
    name: str
    url: str
    headers: tuple[tuple[str, str], ...]
    unasked_tools: frozenset[str] = frozenset()
    """Tools of this server that run without asking (ADR-067): only a built-in server sets it, never a user's."""
    tool_notes: tuple[tuple[str, str], ...] = ()
    """Our own words after a tool's description, by tool name (ADR-070): only a built-in server sets it."""
    remember_tools: bool = False
    """Offer the tools last heard and connect in the background (ADR-071): only a built-in server sets it."""


# TS: a union type; `match config: case HttpServer():` narrows it like a check on a discriminant.
type ServerConfig = StdioServer | HttpServer

# Makes the network a remote server is reached through: the guarded real one, or a fake in tests.
type MakeTransport = Callable[[], httpx.AsyncBaseTransport]
# A remote server's OAuth token source, by server id (ADR-047); None where sign-in isn't wired (tests).
type AuthFor = Callable[[str], HttpAuth | None]


def no_auth(_server_id: str) -> HttpAuth | None:
    """No OAuth: a remote server gets only its saved headers."""
    return None


async def connect(
    workspace: Workspace,
    config: ServerConfig,
    make_transport: MakeTransport = GuardedTransport,
    auth_for: AuthFor = no_auth,
) -> McpClient:
    """Connect and run the handshake; an `McpError` saying why if it fails.

    A stdio server starts in `workspace`; a remote one is called from this server and never touches it.
    """
    match config:
        case HttpServer():
            auth = auth_for(config.id)
            client: McpClient = HttpClient(config.url, dict(config.headers), config.name, make_transport(), auth)
        case StdioServer():
            try:
                process = await workspace.spawn(config.command, config.args, env=dict(config.env), name=config.id)
            except ToolError as exc:
                raise McpError(str(exc)) from exc
            client = StdioClient(process, config.name)
    await client.start()  # closes the client itself (and kills its process) if the handshake fails
    return client


class Connection:
    """One server for one session: its client, connected on demand and again after it dies."""

    def __init__(
        self,
        config: ServerConfig,
        workspace: Workspace,
        connect_timeout: float,
        make_transport: MakeTransport,
        auth_for: AuthFor = no_auth,
    ) -> None:
        self.config = config
        self.make_transport = make_transport
        self.auth_for = auth_for
        self.workspace = workspace
        """The latest run's workspace: a reconnect starts the server there (and wakes its sandbox if asleep)."""
        self.connect_timeout = connect_timeout
        self.client: McpClient | None = None
        self.connecting: asyncio.Task[McpClient] | None = None
        self.closed = False
        """Set once the server was stopped for good, so a tool still holding it can't start an untracked process."""

    async def get_client(self) -> McpClient:
        """The live client, connecting first if there is none or it died."""
        if self.closed:
            raise McpError("This server was changed or removed; the next message will use its new settings.")
        if self.client is not None and self.client.alive:
            return self.client
        if self.connecting is None or self.connecting.done():
            self.connecting = asyncio.create_task(self._connect())
            self.connecting.add_done_callback(self._log_failure)
        # TS: shield means a caller that gives up (timeout, abort) doesn't cancel the connect for everyone else.
        return await asyncio.shield(self.connecting)

    async def _connect(self) -> McpClient:
        """Start the process and handshake, within the connect timeout (long, for `npx` downloads)."""
        async with asyncio.timeout(self.connect_timeout):
            client = await connect(self.workspace, self.config, self.make_transport, self.auth_for)
        self.client = client
        return client

    def _log_failure(self, task: asyncio.Task[McpClient]) -> None:
        """Log a failed connect; reading the error here also stops asyncio warning that nobody did."""
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.warning("MCP server %s failed to connect: %s", self.config.name, exc)

    async def close(self) -> None:
        """Stop connecting and stop the process."""
        self.closed = True
        if self.connecting is not None and not self.connecting.done():
            self.connecting.cancel()
            with contextlib.suppress(BaseException):
                await self.connecting
        if self.client is not None:
            await self.client.close()


@dataclass
class SessionConnections:
    """The servers of one session, and when it last used them."""

    servers: dict[str, Connection] = field(default_factory=dict)
    last_used: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class ToolList:
    """The tools a server last offered, and when it said so."""

    tools: list[McpToolInfo]
    heard_at: float


class McpManager:
    """Every session's MCP connections, in this process's memory, like runs (ADR-007)."""

    def __init__(
        self,
        *,
        wait_timeout: float = 10,
        connect_timeout: float = 120,
        call_timeout: float = 60,
        idle_timeout: float = 600,
        is_busy: Callable[[str], bool] = lambda _session_id: False,
        make_http_transport: MakeTransport = GuardedTransport,
        auth_for: AuthFor = no_auth,
    ) -> None:
        self.wait_timeout = wait_timeout
        """How long a run waits for its servers before going on without the slow ones."""
        self.connect_timeout = connect_timeout
        """How long one connect may take in the background before it counts as failed."""
        self.call_timeout = call_timeout
        self.idle_timeout = idle_timeout
        self.is_busy = is_busy
        """Whether a session is running; its servers are never reaped mid-run, however long since a call."""
        self.make_http_transport = make_http_transport
        """The network remote servers are reached through: one guarded transport per connection (ADR-036 §3)."""
        self.auth_for = auth_for
        """Each remote server's OAuth token source (ADR-047), so a signed-in server gets its bearer token."""
        self.sessions: dict[str, SessionConnections] = {}
        self.tool_lists: dict[ServerConfig, ToolList] = {}
        """Tools last heard from `remember_tools` servers, by config, so an edited one or another user's never mixes."""
        self.refreshing: set[asyncio.Task[None]] = set()
        """Background connects of those servers, kept so shutdown can cancel them."""
        self.reaper: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the task that closes idle sessions' servers."""
        self.reaper = asyncio.create_task(self._reap_idle())

    async def tools_for(self, session_id: str, workspace: Workspace, configs: list[ServerConfig]) -> list[Tool]:
        """The tools of the session's servers that connect within the wait, connecting or reconnecting as needed.

        Servers start in `workspace`, the run's own: in a sandbox, the first connect opens (or wakes) it.
        """
        session = self.sessions.setdefault(session_id, SessionConnections())
        session.last_used = time.monotonic()
        wanted = {config.id: config for config in configs}
        # A server removed, disabled or edited since the last run is stopped; an edited one starts again below.
        for server_id, conn in list(session.servers.items()):
            if wanted.get(server_id) != conn.config:
                del session.servers[server_id]
                await conn.close()
        for config in configs:
            if config.id not in session.servers:
                session.servers[config.id] = Connection(
                    config, workspace, self.connect_timeout, self.make_http_transport, self.auth_for
                )
            # A server kept from an earlier run reconnects through this run's workspace, never a finished run's.
            session.servers[config.id].workspace = workspace
        if not session.servers:
            return []

        # In the configs' order, not the order this process first met them: every worker then lists the same tools
        # in the same order, which a provider's prompt cache over the tool list needs (ADR-053).
        conns = [session.servers[config.id] for config in configs]
        listing = [asyncio.create_task(self._list(conn)) for conn in conns]
        done, slow = await asyncio.wait(listing, timeout=self.wait_timeout)
        for task in slow:
            task.cancel()  # Only the listing; the connect itself goes on (shielded) for the next run.
        tools: list[Tool] = []
        taken: set[str] = set()
        for conn, task in zip(conns, listing, strict=True):
            if task not in done or task.exception() is not None:
                continue
            # TS: `dict(pairs)` is Object.fromEntries(pairs).
            notes = dict(conn.config.tool_notes) if isinstance(conn.config, HttpServer) else {}
            for info in task.result():
                name = mcp_tool_name(conn.config.name, info.name, taken)
                taken.add(name)
                tools.append(
                    McpTool(
                        name=name,
                        server=conn.config.name,
                        info=info,
                        get_client=self._client_getter(session, conn),
                        timeout=self.call_timeout,
                        needs_approval=not (
                            isinstance(conn.config, HttpServer) and info.name in conn.config.unasked_tools
                        ),
                        note=notes.get(info.name),
                    )
                )
        return tools

    async def _list(self, conn: Connection) -> list[McpToolInfo]:
        """The server's tools: the ones last heard if it allows that, else asked for, connecting first if needed."""
        saved = self.tool_lists.get(conn.config)
        if saved is None or time.monotonic() - saved.heard_at > TOOL_LIST_MAX_AGE_S:
            return await self._ask(conn)
        # Connects now, while the model writes, so the first call usually finds the server ready.
        task = asyncio.create_task(self._refresh(conn))
        self.refreshing.add(task)
        task.add_done_callback(self.refreshing.discard)
        return saved.tools

    async def _ask(self, conn: Connection) -> list[McpToolInfo]:
        """Ask the server for its tools, connecting first if needed, and remember them if it allows that."""
        try:
            client = await conn.get_client()
            tools = await client.list_tools()
        except Exception:
            # Not offered from memory again until it answers: the next run waits for it and may go on without it.
            self.tool_lists.pop(conn.config, None)
            raise
        if isinstance(conn.config, HttpServer) and conn.config.remember_tools:
            # Popped first, so a refreshed list moves to the end and the first one is the oldest.
            self.tool_lists.pop(conn.config, None)
            self.tool_lists[conn.config] = ToolList(tools, time.monotonic())
            if len(self.tool_lists) > TOOL_LISTS_KEPT:
                # TS: `next(iter(d))` is the first key, like `map.keys().next().value`.
                del self.tool_lists[next(iter(self.tool_lists))]
        return tools

    async def _refresh(self, conn: Connection) -> None:
        """Connect and hear the tools again in the background; a failure only means the next run asks and waits."""
        try:
            await self._ask(conn)
        except Exception as exc:
            log.warning("MCP server %s: refreshing its tools failed: %s", conn.config.name, exc)

    def _client_getter(self, session: SessionConnections, conn: Connection) -> GetClient:
        """For a tool: its server's client, marking the session as in use."""

        async def get_client() -> McpClient:
            """Mark the session used, then return the live client (reconnecting if it died)."""
            session.last_used = time.monotonic()
            return await conn.get_client()

        return get_client

    async def close_server(self, server_id: str) -> None:
        """Stop one server in every session, after it was edited, disabled or deleted."""
        for session in self.sessions.values():
            if (conn := session.servers.pop(server_id, None)) is not None:
                await conn.close()

    async def close_session(self, session_id: str) -> None:
        """Stop every server of one session."""
        if (session := self.sessions.pop(session_id, None)) is not None:
            await asyncio.gather(*(conn.close() for conn in session.servers.values()))

    async def _reap_idle(self) -> None:
        """Every minute, stop the servers of sessions unused for `idle_timeout`."""
        while True:
            await asyncio.sleep(min(60, self.idle_timeout))
            now = time.monotonic()
            for session_id, session in list(self.sessions.items()):
                if now - session.last_used > self.idle_timeout and not self.is_busy(session_id):
                    await self.close_session(session_id)

    async def shutdown(self) -> None:
        """Stop the reaper and every server, when the API shuts down."""
        if self.reaper is not None:
            self.reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.reaper
        for task in self.refreshing:
            task.cancel()
        await asyncio.gather(*self.refreshing, return_exceptions=True)
        await asyncio.gather(*(self.close_session(sid) for sid in list(self.sessions)))
