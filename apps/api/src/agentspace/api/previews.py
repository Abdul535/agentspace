"""HTTP routes for live app previews (ADR-061): the apps listening in a session's workspace, and a link to one.

Both routes are the session owner's only (another user's session is a 404) and neither wakes a sleeping sandbox;
the files panel's `POST /sessions/{id}/workspace/wake` does that, on the user's click.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.api.deps import DBDep, SandboxesDep, SessionRowDep, SettingsDep, refusal, spends
from agentspace.config import Settings
from agentspace.preview.links import PreviewSigner
from agentspace.preview.previews import (
    Asleep,
    PortWatch,
    PreviewError,
    PreviewErrorKind,
    SessionPreviews,
    open_previews,
)
from agentspace.session.db import release
from agentspace.session.models import SessionRow
from agentspace.workspace.sandboxes import Sandboxes

router = APIRouter(prefix="/sessions", tags=["previews"])

STATUS_OF: dict[PreviewErrorKind, int] = {
    "not_listening": status.HTTP_409_CONFLICT,
    "failed": status.HTTP_502_BAD_GATEWAY,
}


class PreviewApp(BaseModel):
    """One app listening in the workspace."""

    port: int
    label: str
    """What it is, from its command line: "Vite app", "Python server", or the program's name."""
    folder: str
    """Where it runs, from the workspace root; "" for the root."""


class PreviewList(BaseModel):
    """The apps listening in the session's workspace now, by port; empty when nothing listens."""

    status: Literal["ready"] = "ready"
    apps: list[PreviewApp]


class PreviewsAsleep(BaseModel):
    """The session's sandbox is asleep, so nothing listens; wake it, then start the app again."""

    status: Literal["asleep"] = "asleep"
    message: str


class PreviewLinkOut(BaseModel):
    """Where to open one app. The URL is the credential: it is for the owner's own browser only."""

    url: str
    expires_at: int
    """Unix seconds; ask for a new link after this."""
    app: PreviewApp


ERRORS: dict[int | str, dict] = {
    404: {"description": "No such session, or it is someone else's."},
    502: {"description": "The sandbox couldn't be reached."},
}


def get_preview_parts(request: Request) -> tuple[PortWatch, PreviewSigner]:
    """The app-wide port cache (shared with the local proxy) and link signer."""
    return request.app.state.preview_watch, request.app.state.preview_signer


PartsDep = Annotated[tuple[PortWatch, PreviewSigner], Depends(get_preview_parts)]


async def opened(
    session: SessionRow,
    settings: Settings,
    sandboxes: Sandboxes | None,
    parts: tuple[PortWatch, PreviewSigner],
    db: AsyncSession,
) -> SessionPreviews | Asleep:
    """The session's previews, or `Asleep`; a vendor failure is a 502.

    Gives the request's DB connection back first: what follows waits on the vendor (ADR-074).
    """
    await release(db)
    watch, signer = parts
    try:
        return await open_previews(session, settings=settings, sandboxes=sandboxes, watch=watch, signer=signer)
    except PreviewError as exc:
        raise HTTPException(STATUS_OF[exc.kind], str(exc)) from exc


@router.get("/{session_id}/previews", responses=ERRORS)
@spends("sandbox")
async def list_previews(
    session: SessionRowDep, settings: SettingsDep, sandboxes: SandboxesDep, parts: PartsDep, db: DBDep
) -> PreviewList | PreviewsAsleep:
    """The apps listening in the session's workspace, by port; or `asleep`. Never wakes the sandbox."""
    previews = await opened(session, settings, sandboxes, parts, db)
    if isinstance(previews, Asleep):
        return PreviewsAsleep(message=previews.message)
    try:
        apps = await previews.apps()
    except PreviewError as exc:
        raise HTTPException(STATUS_OF[exc.kind], str(exc)) from exc
    return PreviewList(apps=[PreviewApp(port=a.port, label=a.label, folder=a.folder) for a in apps])


@router.post(
    "/{session_id}/previews/{port}/link",
    responses={
        **ERRORS,
        409: {"description": "Nothing listens on that port (`code: not_listening`), or the sandbox sleeps (`asleep`)."},
    },
)
@spends("sandbox")
async def preview_link(
    port: Annotated[int, Path(ge=1, le=65535)],
    session: SessionRowDep,
    settings: SettingsDep,
    sandboxes: SandboxesDep,
    parts: PartsDep,
    db: DBDep,
) -> PreviewLinkOut:
    """A link to the app on `port`, only while an app in the workspace listens there; it works for hours."""
    previews = await opened(session, settings, sandboxes, parts, db)
    if isinstance(previews, Asleep):
        raise HTTPException(status.HTTP_409_CONFLICT, refusal("asleep", previews.message))
    try:
        link = await previews.link(port)
    except PreviewError as exc:
        detail = refusal(exc.kind, str(exc)) if exc.kind == "not_listening" else str(exc)
        raise HTTPException(STATUS_OF[exc.kind], detail) from exc
    app = PreviewApp(port=link.app.port, label=link.app.label, folder=link.app.folder)
    return PreviewLinkOut(url=link.url, expires_at=link.expires_at, app=app)
