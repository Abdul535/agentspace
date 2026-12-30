"""HTTP routes for the MCP servers on the settings page: list, add, change, delete and test (ADR-017).

Each user has their own servers, and their env values are encrypted in the database (ADR-025).
With the `daytona` backend a stdio server runs in the user's own sandbox, so MCP is always on and no
admin token is asked for; with `local` it runs on this server, behind both (ADR-036).

A remote server is a URL plus headers, both encrypted. It is reached from this server only, through
the address guard, and the API never sends a header's value back: only which names are set (§3).

A remote server that wants OAuth is signed in to from here: `POST /{id}/sign-in` returns the provider's page,
and the provider sends the browser back to `GET /mcp-oauth/callback` (`callback_router`, no login needed:
the `state` is the proof). Tokens stay on this server (ADR-047).

Our own to-do server (ADR-107) is added with `POST /todo`, which makes the user's random key and saves it in the
server's headers like any other; from there on it is a remote server like the rest.
"""

import asyncio
import re
import secrets
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal, Self

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from fastapi.responses import RedirectResponse, Response
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import ColumnElement
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.tool import ToolError
from agentspace.api.deps import DBDep, SandboxesDep, SecretBoxDep, SettingsDep, UserDep, spends
from agentspace.config import Settings
from agentspace.encryption import SecretBox, SecretError
from agentspace.mcp.client import McpClient, McpError, StdioClient
from agentspace.mcp.composio import SERVER_NAME as COMPOSIO_SERVER_NAME
from agentspace.mcp.egress import BlockedAddressError
from agentspace.mcp.http import HttpClient, SignInRequiredError
from agentspace.mcp.manager import HttpServer, McpManager, ServerConfig, StdioServer
from agentspace.mcp.sign_in import PENDING_TTL, McpSignIn, SignInError
from agentspace.session.db import release
from agentspace.session.models import McpServerRow, SignInStatus, UserRow, utcnow
from agentspace.todo_mcp import keys as todo_keys
from agentspace.workspace import Workspace
from agentspace.workspace.local import LocalWorkspace
from agentspace.workspace.sandbox import SandboxWorkspace
from agentspace.workspace.sandboxes import (
    Sandboxes,
    WorkspaceStatus,
    mcp_test_sandbox_name,
    session_box,
    workspace_folder,
)

router = APIRouter(prefix="/mcp-servers", tags=["mcp"])
# Reached by the browser coming back from a provider's sign-in page, which carries no login token.
callback_router = APIRouter(tags=["mcp"])

# Letters, digits, `_` and `-`, as pi allows; it becomes part of every tool name.
NAME_PATTERN = r"^[A-Za-z0-9_-]{1,32}$"
# Starting a server and listing its tools; long enough for `npx -y` to download it on a first run.
TEST_TIMEOUT_S = 120
# A remote server is already running: connecting and listing should take seconds.
REMOTE_TEST_TIMEOUT_S = 30
MAX_URL_LENGTH = 2048
MAX_HEADERS = 20
# An HTTP header name (RFC 9110 "token"); a value can't hold a line break, which would start a new header.
HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,100}$")
# Headers the MCP client sets itself, which a saved value must not replace.
RESERVED_HEADERS = frozenset(
    {"host", "content-type", "content-length", "accept", "connection", "transfer-encoding"}
    | {"mcp-session-id", "mcp-protocol-version"}
)


def check_url(url: str) -> str:
    """A remote server's URL, if it's one we may call: `https`, with a host and no user name or password."""
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise ValueError(f"The URL is longer than {MAX_URL_LENGTH} characters.")
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise ValueError(f"That isn't a valid URL: {exc}") from exc
    if parsed.scheme != "https" or not parsed.host:
        raise ValueError("The URL must start with https:// (headers such as tokens are never sent unencrypted).")
    if parsed.userinfo:
        raise ValueError("The URL must not contain a user name or password: put a token in a header instead.")
    return str(parsed.copy_with(fragment=None))


def check_headers[V: (str, str | None)](headers: dict[str, V]) -> dict[str, V]:
    """Header names and values that are safe to send, none of them one the client sets itself."""
    # TS: `[V: ...]` is a generic, like `<V extends string | null>`: create sends values, update may send null.
    if len(headers) > MAX_HEADERS:
        raise ValueError(f"At most {MAX_HEADERS} headers.")
    for name, value in headers.items():
        if not HEADER_NAME.match(name):
            raise ValueError(f"'{name}' isn't a valid header name (letters, digits and - only, no spaces).")
        if name.lower() in RESERVED_HEADERS:
            raise ValueError(f"'{name}' is set by the MCP client itself and can't be saved.")
        if value is not None and ("\r" in value or "\n" in value):
            raise ValueError(f"The value of '{name}' can't contain a line break.")
    return headers


def get_mcp(request: Request) -> McpManager:
    """The app-wide MCP connection manager."""
    return request.app.state.mcp


McpDep = Annotated[McpManager, Depends(get_mcp)]


def get_sign_in(request: Request) -> McpSignIn:
    """The app-wide MCP sign-in module (ADR-047)."""
    return request.app.state.services.mcp_sign_in


SignInDep = Annotated[McpSignIn, Depends(get_sign_in)]

# Read by hand below (auto_error=False), so a missing header gets our own message.
admin_token_header = APIKeyHeader(name="X-MCP-Admin-Token", auto_error=False)


def require_mcp_admin(settings: SettingsDep, token: Annotated[str | None, Security(admin_token_header)] = None) -> None:
    """With the `local` backend, only callers with the admin token may save or start a command: it runs on the host.

    With a sandbox backend a server reaches only its user's own sandbox, no more than their `bash` (ADR-036).
    """
    if settings.workspace_backend != "local":
        return
    expected = settings.mcp_admin_token
    if not expected:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Set AGENTSPACE_MCP_ADMIN_TOKEN on the API to add, change or test MCP servers.",
        )
    # compare_digest takes the same time however much of the token matches, so timing can't reveal it.
    if token is None or not secrets.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong or missing MCP admin token.")


# Added to every route that saves a command; the ones on a saved server use `AdminOrTodoServer`.
AdminOnly = [Depends(require_mcp_admin)]


class McpServerCreate(BaseModel):
    """A new server: a stdio `command` with its args and env, or a remote `url` with its headers."""

    name: str = Field(pattern=NAME_PATTERN)  # TS: z.string().regex(...)
    command: str | None = Field(default=None, min_length=1)
    args: list[str] = []
    env: dict[str, str] = {}
    url: str | None = None
    headers: dict[str, str] = {}
    enabled: bool = True

    # TS: a field_validator is like zod's `.transform()` on one field; raising ValueError gives a 422.
    @field_validator("url")
    @classmethod
    def _check_url(cls, url: str | None) -> str | None:
        """Only an https URL with no password in it."""
        return None if url is None else check_url(url)

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, headers: dict[str, str]) -> dict[str, str]:
        """Only valid header names and values."""
        return check_headers(headers)

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        """Exactly one way to reach the server, with only that kind's fields."""
        if (self.command is None) == (self.url is None):
            raise ValueError("Give either a command (a stdio server) or a URL (a remote server), not both.")
        if self.url is not None and (self.args or self.env):
            raise ValueError("A remote server has headers, not args or env.")
        if self.command is not None and self.headers:
            raise ValueError("A stdio server has env, not headers.")
        return self


class McpServerUpdate(BaseModel):
    """Fields to change on a server; unset ones stay. Its running connections restart on the next message."""

    name: str | None = Field(default=None, pattern=NAME_PATTERN)
    command: str | None = Field(default=None, min_length=1)
    args: list[str] | None = None
    env: dict[str, str] | None = None
    url: str | None = None
    headers: dict[str, str | None] | None = None
    """The full set of header names; `null` keeps that header's saved value, and a name left out is removed."""
    enabled: bool | None = None

    @field_validator("url")
    @classmethod
    def _check_url(cls, url: str | None) -> str | None:
        """Only an https URL with no password in it."""
        return None if url is None else check_url(url)

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, headers: dict[str, str | None] | None) -> dict[str, str | None] | None:
        """Only valid header names and values."""
        return None if headers is None else check_headers(headers)


class McpSignInPublic(BaseModel):
    """A remote server's OAuth sign-in as the MCP page shows it; tokens never leave the API (ADR-047)."""

    status: SignInStatus
    """`needs_sign_in`: the server asked for one. `connected`: runs send its token. `expired`: the provider
    refused a refresh or revoked it. `error`: the last sign-in failed, `error` says why."""
    error: str | None


class McpServerPublic(BaseModel):
    """A server as the API returns it."""

    id: str
    name: str
    transport: Literal["stdio", "http"]
    command: str | None
    args: list[str]
    env: dict[str, str]
    url: str | None
    header_names: list[str]
    """Which headers a remote server has saved; their values never leave the API."""
    sign_in: McpSignInPublic | None = None
    """A remote server's OAuth sign-in; None while it never asked for one."""
    is_todo: bool
    """Our own to-do server (ADR-107): it can be switched off, tested and deleted, but has nothing to edit."""
    enabled: bool
    created_at: datetime
    updated_at: datetime


class McpServerList(BaseModel):
    """The saved servers, where they run, and whether the API starts them at all."""

    mcp_enabled: bool
    """Always true in a sandbox; on this server, false until `AGENTSPACE_ENABLE_MCP=true` (saved but never started)."""
    runs_in_sandbox: bool
    """Servers start in the user's own sandbox (`daytona` backend): no admin token, and the env is readable there."""
    admin_token_set: bool
    """Whether `AGENTSPACE_MCP_ADMIN_TOKEN` is set; locally, nobody can add, change or test servers without it."""
    todo_offered: bool
    """Whether this agentspace runs the to-do server (ADR-107), so `POST /mcp-servers/todo` can add it."""
    servers: list[McpServerPublic]


class McpToolSummary(BaseModel):
    """One tool a server offers, as the test shows it."""

    name: str
    description: str | None


class McpServerTest(BaseModel):
    """The outcome of starting a server and listing its tools."""

    ok: bool
    error: str | None = None
    blocked: bool = False
    """The URL leads to a private address, so nothing was sent (ADR-036 §3); the page says so on its own."""
    needs_sign_in: bool = False
    """The server wants an OAuth sign-in (or a new one); the page offers its Sign in button (ADR-047)."""
    server_name: str | None = None
    server_version: str | None = None
    instructions: str | None = None
    tools: list[McpToolSummary] = []


def decrypted[T](row: McpServerRow, read: Callable[[], T]) -> T:
    """`read()`, which decrypts some of the row's values, or a 500 that says why they can't be."""
    try:
        return read()
    except SecretError as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"MCP server '{row.name}': {exc}") from exc


def plain_env(row: McpServerRow, box: SecretBox) -> dict[str, str]:
    """The row's env values decrypted."""
    return decrypted(row, lambda: box.decrypt_dict(row.user_id, row.env))


def plain_url(row: McpServerRow, box: SecretBox) -> str | None:
    """A remote server's URL decrypted; None for a stdio server."""
    url = row.url
    return None if url is None else decrypted(row, lambda: box.decrypt(row.user_id, url))


def public(row: McpServerRow, box: SecretBox, sign_in: McpSignInPublic | None = None) -> McpServerPublic:
    """The server as the API returns it, to its owner only: env and URL readable for the edit form, no header values."""
    # TS: `a | b` on dicts is `{ ...a, ...b }`: the row's fields with the secret ones swapped for what may be shown.
    shown = {
        "transport": "stdio" if row.url is None else "http",
        "env": plain_env(row, box),
        "url": plain_url(row, box),
        "header_names": sorted(row.headers),
        "sign_in": sign_in,
        "is_todo": row.todo_key_hash is not None,
    }
    return McpServerPublic.model_validate(row.model_dump(exclude={"headers", "todo_key_hash"}) | shown)


def server_config(row: McpServerRow, box: SecretBox) -> ServerConfig:
    """The row as what the manager needs to reach it, secrets decrypted (they stay on this server)."""
    if (url := plain_url(row, box)) is not None:
        headers = decrypted(row, lambda: box.decrypt_dict(row.user_id, row.headers))
        # Reading their own to-dos needs no yes; every other tool of a saved server asks (ADR-039).
        unasked = todo_keys.READ_TOOLS if row.todo_key_hash is not None else frozenset[str]()
        return HttpServer(
            id=row.id, name=row.name, url=url, headers=tuple(sorted(headers.items())), unasked_tools=unasked
        )
    return StdioServer(
        id=row.id,
        name=row.name,
        command=row.command or "",
        args=tuple(row.args),
        env=tuple(sorted(plain_env(row, box).items())),
    )


def owned_by(user: UserRow) -> ColumnElement[bool]:
    """The filter every query here uses: only the caller's servers."""
    return col(McpServerRow.user_id) == user.id


async def enabled_server_configs(
    db: AsyncSession, settings: Settings, box: SecretBox, user_id: str
) -> list[ServerConfig]:
    """The servers a user's runs connect to: their enabled ones, or none while MCP is off. The worker calls it."""
    if not settings.mcp_on:
        return []
    rows = await db.exec(
        select(McpServerRow)
        .where(col(McpServerRow.user_id) == user_id, col(McpServerRow.enabled))
        .order_by(col(McpServerRow.name))
    )
    return [server_config(row, box) for row in rows]


async def get_server_row(server_id: str, db: DBDep, user: UserDep) -> McpServerRow:
    """The caller's server named in the path, or a 404, also when it is someone else's."""
    row = (await db.exec(select(McpServerRow).where(McpServerRow.id == server_id, owned_by(user)))).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP server {server_id} not found.")
    return row


ServerRowDep = Annotated[McpServerRow, Depends(get_server_row)]


def require_admin_unless_todo(
    row: ServerRowDep, settings: SettingsDep, token: Annotated[str | None, Security(admin_token_header)] = None
) -> None:
    """The admin token for a saved server, except our own to-do server: it runs no command on this machine."""
    if row.todo_key_hash is None:
        require_mcp_admin(settings, token)


# Added to every route that changes, deletes or starts a saved server.
AdminOrTodoServer = [Depends(require_admin_unless_todo)]


async def check_name_free(db: DBDep, user: UserDep, name: str, except_id: str | None = None) -> None:
    """409 if another of the caller's servers has this name, counting `-` and `_` as the same (tool names clash)."""
    key = name.replace("-", "_")
    if key.lower() == COMPOSIO_SERVER_NAME:
        raise HTTPException(status.HTTP_409_CONFLICT, f"'{name}' is reserved for the built-in Composio server.")
    for row in await db.exec(select(McpServerRow).where(owned_by(user))):
        if row.id != except_id and row.name.replace("-", "_") == key:
            raise HTTPException(status.HTTP_409_CONFLICT, f"An MCP server named '{row.name}' already exists.")


@router.get("")
async def list_servers(
    db: DBDep, settings: SettingsDep, user: UserDep, box: SecretBoxDep, sign_in: SignInDep
) -> McpServerList:
    """The caller's saved servers, by name, each remote one with its sign-in state."""
    rows = await db.exec(select(McpServerRow).where(owned_by(user)).order_by(col(McpServerRow.name)))
    states = await sign_in.states(db, user.id)
    shown = {sid: McpSignInPublic(status=st.status, error=st.error) for sid, st in states.items()}
    servers = [public(row, box, shown.get(row.id)) for row in rows]
    return McpServerList(
        mcp_enabled=settings.mcp_on,
        runs_in_sandbox=settings.workspace_backend != "local",
        admin_token_set=bool(settings.mcp_admin_token),
        todo_offered=bool(settings.todo_mcp_url),
        servers=servers,
    )


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=AdminOnly)
async def create_server(body: McpServerCreate, db: DBDep, user: UserDep, box: SecretBoxDep) -> McpServerPublic:
    """Save a server for the caller; 409 if they have one by that name. Their sessions pick it up next message."""
    await check_name_free(db, user, body.name)
    row = McpServerRow(
        user_id=user.id,
        name=body.name,
        command=body.command,
        args=body.args,
        env=box.encrypt_dict(user.id, body.env),
        url=None if body.url is None else box.encrypt(user.id, body.url),
        headers=box.encrypt_dict(user.id, body.headers),
        enabled=body.enabled,
    )
    db.add(row)
    await db.commit()
    return public(row, box)


@router.post("/todo", status_code=status.HTTP_201_CREATED)
async def add_todo_server(db: DBDep, user: UserDep, box: SecretBoxDep, settings: SettingsDep) -> McpServerPublic:
    """Give the caller's agents our to-do server (ADR-107), with a new random key only they have.

    Calling it again returns the one they have. 404 when this agentspace doesn't run the server; 409 when another of
    the caller's servers has its name. No admin token: nothing the caller chose is saved or run.
    """
    if not settings.todo_mcp_url:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This agentspace doesn't run the to-do server.")
    mine = select(McpServerRow).where(owned_by(user), col(McpServerRow.todo_key_hash).is_not(None))
    if (row := (await db.exec(mine)).first()) is not None:
        return public(row, box)
    key = todo_keys.new_key()
    # shortcut: the address is saved with the server; if it ever moves, users delete the server and add it again.
    row = McpServerRow(
        user_id=user.id,
        name=todo_keys.SERVER_NAME,
        url=box.encrypt(user.id, settings.todo_mcp_url),
        headers=box.encrypt_dict(user.id, {"Authorization": f"Bearer {key}"}),
        todo_key_hash=todo_keys.hash_key(key),
    )
    # Two clicks at once both get here; the unique indexes let one in, and the other returns that one. No check before
    # it that the name is free: it would see the first click's new server and refuse the second.
    await db.exec(insert(McpServerRow).values(row.model_dump()).on_conflict_do_nothing())
    await db.commit()
    saved = (await db.exec(mine)).first()
    if saved is None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"An MCP server named '{todo_keys.SERVER_NAME}' already exists.")
    return public(saved, box)


@router.patch("/{server_id}", dependencies=AdminOrTodoServer)
async def update_server(
    body: McpServerUpdate,
    row: ServerRowDep,
    db: DBDep,
    user: UserDep,
    box: SecretBoxDep,
    mcp: McpDep,
    sign_in: SignInDep,
) -> McpServerPublic:
    """Change a server; its running connections stop now and start again with the new settings when next needed."""
    if row.todo_key_hash is not None and body.model_fields_set - {"name", "enabled"}:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "The to-do server's address and key are set by agentspace. For a new key, delete it and add it again.",
        )
    if body.name is not None:
        await check_name_free(db, user, body.name, except_id=row.id)
    # exclude_unset: only the fields the client sent, so a missing field never resets one.
    changes = {key: value for key, value in body.model_dump(exclude_unset=True).items() if value is not None}
    other_kind = {"command", "args", "env"} if row.url is not None else {"url", "headers"}
    if wrong := sorted(other_kind & changes.keys()):
        kind = "connects to a URL" if row.url is not None else "runs a command"
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"This server {kind}, so it has no {', '.join(wrong)}. Delete it and add it again to change its kind.",
        )
    if "url" in changes and moves_site(plain_url(row, box), changes["url"]):
        # The saved header values would follow the URL there, and their owner can't read them back to check:
        # a new site gets new values, typed in this same change.
        given = changes.get("headers") or {}
        if any(given.get(name) is None for name in row.headers):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "The URL now points at another site, so its saved headers aren't sent there: type their values "
                "again (or remove them).",
            )
    if "url" in changes and changes["url"] != plain_url(row, box):
        # The tokens were issued for the old address; a new one signs in again (ADR-047 §3).
        await sign_in.forget(db, row.id)
    for key, value in changes.items():
        if key == "env":
            value = box.encrypt_dict(user.id, value)
        elif key == "url":
            value = box.encrypt(user.id, value)
        elif key == "headers":
            value = merged_headers(row, value, box)
        setattr(row, key, value)  # TS: row[key] = value
    row.updated_at = utcnow()
    db.add(row)
    await db.commit()
    await mcp.close_server(row.id)
    return public(row, box)


def moves_site(old: str | None, new: str) -> bool:
    """Whether `new` is on another site (scheme, host or port) than `old`."""
    if old is None:
        return True
    a, b = httpx.URL(old), httpx.URL(new)
    return (a.scheme, a.host, a.port) != (b.scheme, b.host, b.port)


def merged_headers(row: McpServerRow, wanted: dict[str, str | None], box: SecretBox) -> dict[str, str]:
    """The new encrypted headers: a value given is encrypted, `None` keeps the saved one, a name left out goes."""
    headers: dict[str, str] = {}
    for name, value in wanted.items():
        if value is not None:
            headers[name] = box.encrypt(row.user_id, value)
        elif name in row.headers:
            headers[name] = row.headers[name]
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"The header '{name}' has no saved value.")
    return headers


@router.delete("/{server_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=AdminOrTodoServer)
async def delete_server(row: ServerRowDep, db: DBDep, mcp: McpDep) -> None:
    """Delete a server and stop its processes."""
    await db.delete(row)
    await db.commit()
    await mcp.close_server(row.id)


async def _no_status(_status: WorkspaceStatus, _error: str | None) -> None:
    """The test's sandbox has no run stream to report to; the page shows its own "Starting a test computer"."""


def workspace_for_test(settings: Settings, sandboxes: Sandboxes | None, user_id: str) -> Workspace:
    """Where a test starts a server: a scratch folder on this server, or the user's own test sandbox (ADR-036).

    The test sandbox is get-or-create by name like a session's (ADR-035): nothing exists before the first
    test, and it stops after the same idle time as any other sandbox.
    """
    if settings.workspace_backend == "local":
        cwd = settings.data_dir / "mcp-test"
        cwd.mkdir(parents=True, exist_ok=True)
        return LocalWorkspace(cwd)
    if sandboxes is None:
        raise RuntimeError("The daytona workspace backend needs `sandboxes`.")
    open_box = session_box(
        sandboxes,
        name=mcp_test_sandbox_name(settings.sandbox_prefix, user_id),
        labels={"agentspace.mcptest": user_id, "agentspace.prefix": settings.sandbox_prefix},
        skills=[],
        on_status=_no_status,
    )
    return SandboxWorkspace(
        open_box, root=workspace_folder(sandboxes.home), default_timeout=settings.sandbox_exec_timeout_seconds
    )


def test_result(client: McpClient, tools: list) -> McpServerTest:
    """A successful test: who the server says it is, and its tools."""
    return McpServerTest(
        ok=True,
        server_name=client.server_info.get("name"),
        server_version=client.server_info.get("version"),
        instructions=client.instructions,
        tools=[McpToolSummary(name=tool.name, description=tool.description) for tool in tools],
    )


async def test_remote(config: HttpServer, mcp: McpManager) -> McpServerTest:
    """Connect to a remote server from this server (never a sandbox), list its tools and disconnect."""
    client = HttpClient(
        config.url, dict(config.headers), config.name, mcp.make_http_transport(), mcp.auth_for(config.id)
    )
    try:
        async with asyncio.timeout(REMOTE_TEST_TIMEOUT_S):
            await client.start()
            tools = await client.list_tools()
    except BlockedAddressError as exc:
        return McpServerTest(ok=False, blocked=True, error=str(exc))
    except SignInRequiredError as exc:
        return McpServerTest(ok=False, needs_sign_in=True, error=str(exc))
    except (McpError, TimeoutError) as exc:
        return McpServerTest(ok=False, error=str(exc) or f"No answer within {REMOTE_TEST_TIMEOUT_S} s.")
    finally:
        await client.close()
    return test_result(client, tools)


@router.post("/{server_id}/test", dependencies=AdminOrTodoServer)
@spends("sandbox")
async def test_server(
    row: ServerRowDep,
    settings: SettingsDep,
    box: SecretBoxDep,
    user: UserDep,
    sandboxes: SandboxesDep,
    mcp: McpDep,
    db: DBDep,
) -> McpServerTest:
    """Connect to the server once, list its tools and stop. A failure is a result with `ok: false`, not an HTTP error.

    A stdio server starts in the caller's test sandbox with a sandbox backend, created or woken first (which can
    take a minute); a remote one is called from this server. 403 while MCP is off on this server.
    """
    if not settings.mcp_on:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "MCP is off. Set AGENTSPACE_ENABLE_MCP=true to start servers.")
    # The test waits on the server or a sandbox, and reads its sign-in on a connection of its own: none is held
    # meanwhile (ADR-074).
    await release(db)
    config = server_config(row, box)
    if isinstance(config, HttpServer):
        return await test_remote(config, mcp)
    workspace = workspace_for_test(settings, sandboxes, user.id)
    try:
        # Not inside the test's time limit: in a sandbox this includes creating or waking it.
        process = await workspace.spawn(config.command, config.args, env=dict(config.env), name=config.id)
    except ToolError as exc:
        return McpServerTest(ok=False, error=str(exc))
    client = StdioClient(process, row.name)
    try:
        async with asyncio.timeout(TEST_TIMEOUT_S):
            await client.start()
            tools = await client.list_tools()
    except (McpError, TimeoutError) as exc:
        message = str(exc) or f"No answer within {TEST_TIMEOUT_S} s."
        if isinstance(exc, TimeoutError) and (tail := (await process.stderr_tail()).strip()):
            message += f" Its last output:\n{tail}"
        return McpServerTest(ok=False, error=message)
    finally:
        await client.close()
    return test_result(client, tools)


class SignInStart(BaseModel):
    """Where to send the browser to sign in."""

    authorization_url: str


def web_url_for(request: Request, settings: Settings) -> str:
    """The web app's address for the redirect URI: the setting, or (local) the page the request came from."""
    if settings.public_web_url:
        return settings.public_web_url.rstrip("/")
    origin = request.headers.get("origin")
    if origin and origin.startswith(("http://", "https://")):
        return origin.rstrip("/")
    raise HTTPException(
        status.HTTP_400_BAD_REQUEST,
        "Set AGENTSPACE_PUBLIC_WEB_URL to the web app's address, so the sign-in knows where to come back to.",
    )


# Ties a sign-in to the browser that started it (ADR-047 §1); one per browser, shared by its tabs.
BROWSER_COOKIE = "mcp_oauth_browser"


@router.post("/{server_id}/sign-in")
@spends("sandbox")
async def start_sign_in(
    row: ServerRowDep,
    request: Request,
    response: Response,
    settings: SettingsDep,
    box: SecretBoxDep,
    sign_in: SignInDep,
    db: DBDep,
) -> SignInStart:
    """Start an OAuth sign-in to a remote server: the provider's page to send the browser to (ADR-047 §1).

    422 for a stdio server; 502 with the reason when the server can't be signed in to (no OAuth, no dynamic
    registration, unreachable), which the page shows next to the server.
    """
    url = plain_url(row, box)
    if url is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Only a remote (URL) server can be signed in to.")
    web_url = web_url_for(request, settings)
    browser = request.cookies.get(BROWSER_COOKIE) or secrets.token_urlsafe(32)
    # The sign-in asks the server's provider over the network, and keeps its state on connections of its own.
    await release(db)
    try:
        authorization_url = await sign_in.start(row.user_id, row.id, url, web_url, browser)
    except SignInError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    # HttpOnly: page scripts can't read it. Lax: sent on the provider's top-level redirect back to us.
    response.set_cookie(
        BROWSER_COOKIE,
        browser,
        max_age=int(PENDING_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=web_url.startswith("https://"),
    )
    return SignInStart(authorization_url=authorization_url)


@router.delete("/{server_id}/sign-in", status_code=status.HTTP_204_NO_CONTENT)
@spends("sandbox")
async def disconnect(row: ServerRowDep, sign_in: SignInDep, mcp: McpDep, db: DBDep) -> None:
    """Sign out of a remote server: its tokens are revoked (best effort) and forgotten; it needs a sign-in again."""
    # Revoking calls the provider, and the sign-out keeps its state on a connection of its own.
    await release(db)
    await sign_in.disconnect(row.user_id, row.id)
    await mcp.close_server(row.id)


@callback_router.get("/mcp-oauth/callback", include_in_schema=False)
async def sign_in_callback(
    request: Request,
    sign_in: SignInDep,
    mcp: McpDep,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
    iss: str | None = None,
) -> RedirectResponse:
    """The provider sends the browser back here; we finish the sign-in and return it to the MCP page."""
    done = await sign_in.finish(state, code, error, iss, request.cookies.get(BROWSER_COOKIE))
    if done.result == "signed_in" and done.server_id is not None:
        # Connections made before the sign-in hold no token; the next run connects with it.
        await mcp.close_server(done.server_id)
    query = {"sign_in": done.result} if done.server_id is None else {"server": done.server_id, "sign_in": done.result}
    # Relative: the browser is on the web app (it came through its `/api` rewrite) and stays there. Nothing saved
    # with the sign-in, such as the address it started from, can send the browser to another site.
    return RedirectResponse(str(httpx.URL("/mcp").copy_merge_params(query)), status_code=status.HTTP_303_SEE_OTHER)
