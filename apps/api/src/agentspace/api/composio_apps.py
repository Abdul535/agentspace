"""HTTP routes for the Apps page (ADR-068): the apps Composio connects, and connecting or disconnecting the caller's.

Each call goes through the caller's own Composio session (ADR-067), so a user only sees and changes their own
sign-ins. Our project key stays on this server; the browser only ever gets Composio's sign-in page address.
"""

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from pydantic import BaseModel

from agentspace.api.deps import DBDep, ServicesDep, SettingsDep, UserDep, spends
from agentspace.mcp.composio import App, Composio, ComposioError
from agentspace.session.db import release

log = logging.getLogger(__name__)

router = APIRouter(prefix="/composio/apps", tags=["composio"])

# Composio's toolkit slugs: lowercase letters, digits, `_` and `-`.
type Slug = Annotated[str, Path(pattern=r"^[a-z0-9_-]{1,64}$")]
PAGE_SIZE = 30


class AppPublic(BaseModel):
    """One app as the page shows it."""

    slug: str
    name: str
    description: str | None
    logo: str | None
    """An https image address, or null for none."""
    connected: bool
    no_auth: bool
    """Works without a sign-in: nothing to connect."""


class AppsPublic(BaseModel):
    """A page of apps, and whether the agent can use them at all."""

    status: Literal["ready", "not_configured"]
    """`not_configured`: the server has no COMPOSIO_API_KEY, so there are no apps."""
    mcp_enabled: bool
    """Without MCP on, a connected app still isn't offered to the agent."""
    apps: list[AppPublic]
    next_cursor: str | None
    total: int


class ConnectStart(BaseModel):
    """Composio's sign-in page for one app, for the browser to open."""

    url: str


def get_composio(services: ServicesDep) -> Composio | None:
    """The process's Composio client, or None when the server has no key."""
    return services.composio


# TS: FastAPI dependency injection, like the other `XDep`s in deps.py.
ComposioDep = Annotated[Composio | None, Depends(get_composio)]


def require(composio: Composio | None) -> Composio:
    """Composio, or a 503 that says how to set it up."""
    if composio is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Composio isn't set up: set COMPOSIO_API_KEY.")
    return composio


def bad_gateway(exc: ComposioError, user_id: str) -> HTTPException:
    """A 502 for a Composio failure, logged; its message never names the key."""
    log.warning("Composio apps call failed for user %s: %s", user_id, exc)
    return HTTPException(status.HTTP_502_BAD_GATEWAY, f"Composio didn't answer as expected: {exc}")


def public(app: App) -> AppPublic:
    """The page's view of an app."""
    return AppPublic(
        slug=app.slug,
        name=app.name,
        description=app.description,
        logo=app.logo,
        connected=app.connected,
        no_auth=app.no_auth,
    )


@router.get("")
@spends("sandbox")
async def list_apps(
    composio: ComposioDep,
    settings: SettingsDep,
    user: UserDep,
    db: DBDep,
    search: Annotated[str, Query(max_length=100)] = "",
    connected: bool = False,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> AppsPublic:
    """A page of apps, most used first; `search` matches names, `connected` keeps only the caller's connected ones."""
    if composio is None:
        return AppsPublic(status="not_configured", mcp_enabled=settings.mcp_on, apps=[], next_cursor=None, total=0)
    # Composio answers over the network, and the user's Composio session is saved on a connection of its own:
    # none is held meanwhile, here and in the routes below (ADR-074).
    await release(db)
    try:
        page = await composio.apps(
            user.id, search=search.strip(), connected_only=connected, cursor=cursor, limit=PAGE_SIZE
        )
    except ComposioError as exc:
        raise bad_gateway(exc, user.id) from exc
    return AppsPublic(
        status="ready",
        mcp_enabled=settings.mcp_on,
        # TS: a list comprehension, like `page.apps.map(public)`.
        apps=[public(app) for app in page.apps],
        next_cursor=page.next_cursor,
        total=page.total,
    )


@router.post("/{slug}/connect")
@spends("sandbox")
async def connect_app(slug: Slug, composio: ComposioDep, user: UserDep, db: DBDep) -> ConnectStart:
    """Start the caller's sign-in to one app: the page opens the returned address in a new tab."""
    await release(db)
    try:
        return ConnectStart(url=await require(composio).connect(user.id, slug))
    except ComposioError as exc:
        raise bad_gateway(exc, user.id) from exc


@router.delete("/{slug}/connection", status_code=status.HTTP_204_NO_CONTENT)
@spends("sandbox")
async def disconnect_app(slug: Slug, composio: ComposioDep, user: UserDep, db: DBDep) -> Response:
    """Remove the caller's sign-in to one app; 404 when they had none."""
    await release(db)
    try:
        removed = await require(composio).disconnect(user.id, slug)
    except ComposioError as exc:
        raise bad_gateway(exc, user.id) from exc
    if not removed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"You aren't connected to {slug}.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
