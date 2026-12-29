"""The to-do MCP server (ADR-107): create, read, update and delete the user's to-dos, over streamable HTTP.

Beside the tools, which the agent calls, it has resources, to-dos the user attaches to a message, and prompts, requests
the user picks (`prompts.py`); both are for the user's own programs (ADR-109).

Its own process beside the API and the worker, on the same image and database:
`uvicorn --factory agentspace.todo_mcp.server:create_app`. Built on the official MCP SDK. Every MCP request carries a
random key (`keys.py`), which says whose to-dos it may touch. It keeps nothing in memory between requests but a copy of
the rate limits, so any number of copies can run and a restart loses nothing.

It has two addresses: a private one, which the API and the worker call, and, where `todo_mcp_public_url` is set, one on
the internet for the user's own programs, such as a coding agent (ADR-108). Requests to the second are rate limited.
"""

import hashlib
import ipaddress
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, override

import httpx
from mcp.server.context import ServerRequestContext
from mcp.server.extension import ResourceProvider
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ReadResourceRequestParams, ReadResourceResult, Resource, TextResourceContents, ToolAnnotations
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from agentspace import todos
from agentspace.config import Settings, get_settings
from agentspace.rate_limits import BudgetName, RateLimiter, limiter_client
from agentspace.sentry import start_sentry
from agentspace.session.db import create_engine, session_factory
from agentspace.session.models import TodoRow
from agentspace.todo_mcp.keys import user_for_key
from agentspace.todo_mcp.prompts import add_prompts
from agentspace.todos import Title

MAX_BODY_BYTES = 64 * 1024
"""The largest request read: a call holds one title and an id, so this is far more than any needs."""

INSTRUCTIONS = (
    "The user's own to-do list. It is saved for good and shared by all their chats and coding agents. "
    "It is not a place for your plan of the current job."
)

JSON = "application/json"

MAX_ATTACHED = 100
"""The most to-dos in an attached list, as in one page of `list_todos`: it goes into the conversation whole."""

type DbFactory = async_sessionmaker[AsyncSession]


class Todo(BaseModel):
    """One to-do, as the agent sees it."""

    id: str
    title: str
    done: bool
    created_at: datetime


class TodoPage(BaseModel):
    """Some of the user's to-dos, oldest first."""

    todos: list[Todo]
    next_cursor: str | None
    """Send it as `cursor` for the ones after these; null when these are the last."""


TodoId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9]+$", description="The to-do's id.")]


def _shown(row: TodoRow) -> Todo:
    """The row as the agent sees it."""
    return Todo(id=row.id, title=row.title, done=row.done, created_at=row.created_at)


def _missing(todo_id: str) -> ToolError:
    """The error for an id the user has no to-do with; another user's id gives the same one, so ids don't leak."""
    return ToolError(f"There is no to-do with the id '{todo_id}'. Call list_todos to see the current ones.")


def _user_id(ctx: Context | ServerRequestContext[Any, Any]) -> str:
    """Whose request this is, as `RequireKey` noted on it."""
    request = ctx.request_context.request if isinstance(ctx, Context) else ctx.request
    if request is None:
        raise RuntimeError("The to-do server needs an HTTP request, which carries the key.")
    return request.state.user_id


class TodoLists(ResourceProvider):
    """The user's open and finished to-dos, each a list they can attach to a message.

    A provider, not `@server.resource`: a resource with a fixed address isn't told whose request it answers, and one
    with a variable in its address isn't in the list that programs show.
    """

    identifier = "agentspace/todo-lists"

    LISTS = (
        Resource(
            uri="todos://open",
            name="open",
            title="Open to-dos",
            description=f"The user's to-dos that aren't done yet, the oldest {MAX_ATTACHED}.",
            mime_type=JSON,
        ),
        Resource(
            uri="todos://done",
            name="done",
            title="Finished to-dos",
            description=f"The user's to-dos that are done, the oldest {MAX_ATTACHED}.",
            mime_type=JSON,
        ),
    )

    def __init__(self, db_factory: DbFactory) -> None:
        self.db_factory = db_factory

    @override
    async def list_resources(self, ctx: ServerRequestContext[Any, Any]) -> Sequence[Resource]:
        """Both lists, the same for everyone; only their contents are the user's."""
        return self.LISTS

    @override
    async def read_resource(
        self, ctx: ServerRequestContext[Any, Any], params: ReadResourceRequestParams
    ) -> ReadResourceResult | None:
        """The list at `params.uri` as `list_todos` gives it; None when it isn't one of ours."""
        if params.uri not in {resource.uri for resource in self.LISTS}:
            return None
        async with self.db_factory() as db:
            rows, next_cursor = await todos.page_of_todos(
                db, _user_id(ctx), limit=MAX_ATTACHED, done=params.uri == "todos://done"
            )
        # The cursor works in `list_todos` too, so an agent given a cut list can read on.
        page = TodoPage(todos=[_shown(row) for row in rows], next_cursor=next_cursor)
        return ReadResourceResult(
            contents=[TextResourceContents(uri=params.uri, mime_type=JSON, text=page.model_dump_json())]
        )


def build_server(db_factory: DbFactory) -> MCPServer:
    """The MCP server with its tools, resources and prompts, which open their DB sessions from `db_factory`."""
    # log_level=None: the SDK leaves logging to the process.
    server = MCPServer(
        "agentspace to-dos", instructions=INSTRUCTIONS, log_level=None, extensions=[TodoLists(db_factory)]
    )
    add_prompts(server)

    # TS: a decorator wraps the function below it, here `server.tool(...)(add_todo)`: the SDK turns its parameters into
    # the tool's JSON schema, its docstring into the description, and checks every call's arguments against them.
    @server.tool(annotations=ToolAnnotations(destructive_hint=False, open_world_hint=False))
    async def add_todo(
        title: Annotated[Title, Field(description="What needs doing, in a few words.")], ctx: Context
    ) -> Todo:
        """Add a to-do to the user's saved to-do list, which lasts across chats. Not for your own plan of this job."""
        async with db_factory() as db:
            try:
                return _shown(await todos.add_todo(db, _user_id(ctx), title))
            except todos.TodoListFullError as exc:
                raise ToolError(str(exc)) from exc

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    async def list_todos(
        ctx: Context,
        done: Annotated[bool | None, Field(description="true: only finished ones. false: only open ones.")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many to return at most.")] = 50,
        cursor: Annotated[
            str | None, Field(max_length=200, description="The next_cursor of the page before, for the next page.")
        ] = None,
    ) -> TodoPage:
        """List the user's saved to-dos with their ids, oldest first. A next_cursor means there are more."""
        async with db_factory() as db:
            try:
                rows, next_cursor = await todos.page_of_todos(db, _user_id(ctx), limit=limit, done=done, cursor=cursor)
            except todos.BadTodoCursorError as exc:
                raise ToolError("That cursor isn't a next_cursor of this list. Leave it out to start over.") from exc
        return TodoPage(todos=[_shown(row) for row in rows], next_cursor=next_cursor)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    async def get_todo(todo_id: TodoId, ctx: Context) -> Todo:
        """Read one of the user's saved to-dos."""
        async with db_factory() as db:
            row = await todos.get_todo(db, _user_id(ctx), todo_id)
        if row is None:
            raise _missing(todo_id)
        return _shown(row)

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True, open_world_hint=False))
    async def update_todo(
        todo_id: TodoId,
        ctx: Context,
        title: Annotated[Title | None, Field(description="The new title; leave out to keep it.")] = None,
        done: Annotated[bool | None, Field(description="true ticks it off, false opens it again.")] = None,
    ) -> Todo:
        """Rename one of the user's saved to-dos, tick it off or open it again. What you leave out stays as it is."""
        if title is None and done is None:
            raise ToolError("Nothing to change: give a title, done, or both.")
        async with db_factory() as db:
            row = await todos.update_todo(db, _user_id(ctx), todo_id, title=title, done=done)
        if row is None:
            raise _missing(todo_id)
        return _shown(row)

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True, open_world_hint=False))
    async def delete_todo(todo_id: TodoId, ctx: Context) -> str:
        """Delete one of the user's saved to-dos for good. To mark one as finished, use update_todo instead."""
        async with db_factory() as db:
            if not await todos.delete_todo(db, _user_id(ctx), todo_id):
                raise _missing(todo_id)
        return f"Deleted the to-do {todo_id}."

    return server


def _sender(scope: Scope) -> str:
    """Who to count a request from the internet against: the address it came from, hashed, as it reaches our logs."""
    # Behind Caddy, uvicorn has put the real sender here (`--forwarded-allow-ips`).
    host = scope["client"][0] if scope.get("client") else "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and address.version == 6:
        # One customer gets a whole /64, so its 2^64 addresses count as one.
        host = str(ipaddress.ip_network((address, 64), strict=False))
    return f"address-{hashlib.sha256(host.encode()).hexdigest()[:16]}"


class RequireKey:
    """ASGI middleware that lets a request through only with a valid key, and notes whose it is.

    A request from outside also spends two budgets: its address's, before the key is looked up, and its user's. The
    API's and the worker's don't: they come from one address for all users, and runs have their own limits.

    Not the SDK's own `auth=`, which is OAuth: its 401 sends clients looking for a sign-in page, and there is none.
    """

    def __init__(self, app: ASGIApp, db_factory: DbFactory, private_host: str, limiter: RateLimiter | None) -> None:
        """`private_host` is the name only our own processes can call the server by; no `limiter`, no limits."""
        self.app = app
        self.db_factory = db_factory
        self.private_host = private_host
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer 401 unless `Authorization: Bearer <key>` holds a key we made, and 429 past a budget."""
        headers = Headers(scope=scope)
        # Can't be faked from outside: Caddy passes on only requests made to its own domain.
        outside = headers.get("host") != self.private_host
        if outside and (too_many := await self._over(_sender(scope), "todo_addresses")):
            await too_many(scope, receive, send)
            return
        scheme, _, key = headers.get("authorization", "").partition(" ")
        user_id = None
        if scheme.lower() == "bearer" and key:
            # Closed before the tool runs, so a call never holds two connections at once (ADR-074).
            async with self.db_factory() as db:
                user_id = await user_for_key(db, key.strip())
        if user_id is None:
            refused = JSONResponse(
                {"error": "Missing or wrong key. Send the to-do server's key as 'Authorization: Bearer <key>'."},
                status_code=401,
                # A 401 must name a scheme. Not `Bearer`, which MCP clients (ours too) take for an OAuth sign-in.
                headers={"WWW-Authenticate": 'ApiKey realm="todos"'},
            )
            await refused(scope, receive, send)
            return
        if outside and (too_many := await self._over(user_id, "todos")):
            await too_many(scope, receive, send)
            return
        # TS: `request.state` in the tools reads this dict, like `res.locals` in Express.
        await self.app({**scope, "state": {**scope.get("state", {}), "user_id": user_id}}, receive, send)

    async def _over(self, who: str, budget: BudgetName) -> JSONResponse | None:
        """Spend one request of `who`'s budget: None when it may go on, else the 429 to answer with."""
        refused = None if self.limiter is None else await self.limiter.spend(who, budget)
        if refused is None:
            return None
        return JSONResponse(
            {"error": f"Too many requests. Try again in {refused.retry_after} s."},
            status_code=429,
            headers={"Retry-After": str(refused.retry_after)},
        )


async def health(_request: Request) -> JSONResponse:
    """For Docker's health check; the only address open without a key."""
    return JSONResponse({"status": "ok"})


def create_app(settings: Settings | None = None) -> Starlette:
    """The server as an ASGI app: `/mcp` behind a key, `/health` open. Fails at startup without its own address."""
    if settings is None:
        # Started by uvicorn as a process of its own; tests and the evals pass settings, inside another process.
        settings = get_settings()
        start_sentry(settings, "todo-mcp")
    if not settings.todo_mcp_url:
        raise RuntimeError("Set AGENTSPACE_TODO_MCP_URL to this server's address, as the API and the worker have it.")
    engine = create_engine(
        settings.database_url,
        pool_size=settings.database_pool_size,
        statement_timeout_ms=settings.database_statement_timeout_ms,
        transaction_pooler_port=settings.database_transaction_pooler_port,
    )
    db_factory = session_factory(engine)
    redis = limiter_client(settings.redis_url) if settings.enable_rate_limits else None
    limiter = (
        RateLimiter(redis, settings.redis_prefix, settings.rate_budgets, redis_url=settings.redis_url)
        if redis is not None
        else None
    )
    # The names this server is called by, `host:port` as the Host header has it; the first is the private one.
    hosts = [httpx.URL(url).netloc.decode() for url in (settings.todo_mcp_url, settings.todo_mcp_public_url) if url]
    server = build_server(db_factory)
    mcp_app = server.streamable_http_app(
        # Each request stands alone and gets one JSON reply: no session to lose on a restart or to pin to one copy.
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_BODY_BYTES,
        # Only requests made to our own addresses, so a web page can't reach it through a DNS name of its own.
        transport_security=TransportSecuritySettings(allowed_hosts=hosts),
    )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        """Run the SDK's request handling while the app is up, then close its connections."""
        try:
            # A mounted app's own lifespan never runs, so the SDK's part is started here.
            async with server.session_manager.run():
                yield
        finally:
            await engine.dispose()
            if redis is not None:
                await redis.aclose()

    guarded = RequireKey(mcp_app, db_factory, private_host=hosts[0], limiter=limiter)
    return Starlette(routes=[Route("/health", health), Mount("/", app=guarded)], lifespan=lifespan)
