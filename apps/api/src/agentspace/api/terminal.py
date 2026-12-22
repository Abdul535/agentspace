"""The in-browser terminal's routes (ADR-062): a ticket over HTTP, then the shell's bytes over a WebSocket.

`POST /sessions/{id}/terminal` is signed in like every route: only the chat's owner gets a ticket (404 otherwise),
and it says whether a shell can open now (the sandbox may be asleep). `WS /terminal/connect` takes the ticket as a
subprotocol, never in the URL, so it stays out of access logs. The socket may land on any API server, whichever one
runs the shell (ADR-080).

The socket speaks a small protocol (`TERMINAL_PROTOCOL`):
- binary frames are the terminal's bytes, both ways;
- text frames are JSON. From the browser: `{"type": "resize", "cols", "rows"}` and `{"type": "close"}` (the user
  ended the shell). From the server: `{"type": "ready", "terminal_id", "resumed"}` once attached,
  `{"type": "skipped"}` before output that follows a gap, and `{"type": "end", "reason", "code", "message"}` just
  before the server closes the socket with one of the codes below.
"""

import asyncio
import contextlib
import json
import logging
import secrets
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field, ValidationError

from agentspace.api.deps import DBDep, SandboxesDep, SessionRowDep, SettingsDep, UserDep, refusal, spends
from agentspace.config import Settings
from agentspace.session.db import release
from agentspace.terminal.attachment import Attachment, Ended, Output, Ready
from agentspace.terminal.computer import Computer, ComputerError, NoComputer, find_computer
from agentspace.terminal.hub import TerminalHub, TerminalLimitError, at_cap
from agentspace.terminal.store import TICKET_TTL_SECONDS, Ticket
from agentspace.workspace.sandbox import TerminalSize

log = logging.getLogger(__name__)

router = APIRouter(prefix="/sessions", tags=["terminal"])
socket_router = APIRouter(tags=["terminal"])

# The subprotocol the socket speaks; the browser offers it beside its ticket, and the server picks it.
TERMINAL_PROTOCOL = "agentspace.terminal.v1"
# The browser sends its ticket as a second subprotocol: `agentspace.ticket.<ticket>`.
TICKET_PROTOCOL_PREFIX = "agentspace.ticket."
# The most one input frame may carry; the web app sends a big paste in smaller pieces.
MAX_INPUT_BYTES = 64 * 1024
# A terminal's size is clamped to this many columns and rows.
MAX_COLS, MAX_ROWS = 500, 200

# Close codes the web app acts on (4000–4999 are the application's own).
CLOSE_EXITED = 4000  # the shell exited; offer a new one
CLOSE_BAD_TICKET = 4401  # missing, expired or used ticket; get a fresh one and try again once
CLOSE_ORIGIN = 4403  # a page from another site tried to connect
CLOSE_GONE = 4404  # no such terminal (any more) on this server; offer a new one
CLOSE_IDLE = 4408  # closed after `terminal_idle_seconds` without typing
CLOSE_SUPERSEDED = 4409  # the same terminal was opened in another tab or socket
CLOSE_AWAY = 4410  # the sandbox fell asleep, or has none, between the ticket and the socket
CLOSE_AT_CAP = 4429  # the user has the most terminals open
CLOSE_FAILED = 4500  # the shell couldn't start
CLOSE_LOST = 4502  # the connection to the sandbox dropped, or the server running the shell died
CLOSE_MOVED = 4503  # this server no longer runs the shell; reconnect, and land where it runs now
CLOSE_RESTART = 1012  # the server is restarting (a deploy): the shell ended with it

# How each ending closes the socket, and what the panel says.
ENDINGS: dict[str, tuple[int, str]] = {
    "exited": (CLOSE_EXITED, "The shell exited."),
    "idle": (CLOSE_IDLE, "Closed after a while without typing, so the computer can sleep."),
    "abandoned": (CLOSE_GONE, "The shell ended while you were away."),
    "closed": (1000, "You closed the shell."),
    "lost": (CLOSE_LOST, "The connection to this chat's computer dropped. It may have gone to sleep."),
    "shutdown": (CLOSE_RESTART, "The server restarted, so the shell ended."),
    "orphaned": (CLOSE_LOST, "The server running this shell stopped, so the shell ended."),
    "superseded": (CLOSE_SUPERSEDED, "This terminal was opened in another tab."),
    "moved": (CLOSE_MOVED, "This shell moved to another server. Reconnecting…"),
}


class TerminalResume(BaseModel):
    """Reattach to a terminal after the connection dropped."""

    terminal_id: str = Field(pattern=r"^term_[A-Za-z0-9_-]{8,64}$")
    cursor: int = Field(ge=0)
    """How many bytes of output the browser already has."""


class TerminalRequest(BaseModel):
    """What the panel asks for: a new shell (optionally waking the computer), or to resume one."""

    cols: int = Field(default=80, ge=1)
    rows: int = Field(default=24, ge=1)
    start: bool = False
    """Wake the sleeping sandbox, or create one if there is none: the user clicked for it. Never on its own."""
    resume: TerminalResume | None = None


class TerminalTicket(BaseModel):
    """A ticket to open the socket with, within `expires_in` seconds."""

    status: Literal["ready"] = "ready"
    ticket: str
    terminal_id: str
    expires_in: int


class TerminalAway(BaseModel):
    """No shell can open now: the sandbox is asleep, there is none, terminals are off, or a Daytona key is missing."""

    status: Literal["asleep", "empty", "off", "no_key"]
    message: str


def clamp_size(cols: int, rows: int) -> TerminalSize:
    """A size within what a terminal may be."""
    return TerminalSize(cols=max(1, min(cols, MAX_COLS)), rows=max(1, min(rows, MAX_ROWS)))


def get_hub(request: Request) -> TerminalHub:
    """This API server's terminals."""
    return request.app.state.terminals


HubDep = Annotated[TerminalHub, Depends(get_hub)]


@router.post(
    "/{session_id}/terminal",
    responses={
        404: {"description": "No such session, or it is someone else's."},
        429: {"description": "The user has the most terminals open (`code: too_many_terminals`)."},
        502: {"description": "The sandbox couldn't be reached or started."},
    },
)
@spends("sandbox")
async def terminal_ticket(
    session: SessionRowDep,
    body: TerminalRequest,
    hub: HubDep,
    user: UserDep,
    settings: SettingsDep,
    sandboxes: SandboxesDep,
    db: DBDep,
) -> TerminalTicket | TerminalAway:
    """A one-use ticket to open (or resume) a terminal in the chat's workspace, or why one can't open now.

    Never wakes or creates a sandbox unless `start` is set.
    """
    # Everything below is Redis or the vendor (minutes, to wake a sandbox): no connection is held meanwhile.
    await release(db)
    size = clamp_size(body.cols, body.rows)
    if body.resume is not None:
        # The shell already runs on some server; the socket finds it (or says it ended). No vendor call here.
        ticket = Ticket(
            user_id=user.id,
            session_id=session.id,
            workspace_id=session.workspace_session_id,
            terminal_id=body.resume.terminal_id,
            mode="resume",
            cursor=body.resume.cursor,
            cols=size.cols,
            rows=size.rows,
        )
        return await issue(hub, ticket)
    # Checked here for a friendly answer before any sandbox wakes; the socket takes the slot atomically.
    if await hub.store.count(user.id) >= hub.store.max_per_user:
        detail = refusal(
            "too_many_terminals",
            f"{at_cap(hub.store.max_per_user)} Close one in another chat or tab, then try again.",
        )
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail)
    try:
        found = await find_computer(
            session.workspace_session_id, settings=settings, sandboxes=sandboxes, start=body.start
        )
    except ComputerError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    if not isinstance(found, Computer):
        return TerminalAway(status=found.status, message=found.message)
    ticket = Ticket(
        user_id=user.id,
        session_id=session.id,
        workspace_id=session.workspace_session_id,
        terminal_id=f"term_{secrets.token_urlsafe(12)}",
        mode="new",
        cols=size.cols,
        rows=size.rows,
    )
    return await issue(hub, ticket)


async def issue(hub: TerminalHub, ticket: Ticket) -> TerminalTicket:
    """Store the ticket and hand it out."""
    token = await hub.store.mint(ticket)
    return TerminalTicket(ticket=token, terminal_id=ticket.terminal_id, expires_in=TICKET_TTL_SECONDS)


def offered_ticket(websocket: WebSocket) -> str | None:
    """The ticket among the subprotocols the browser offered, if it offered ours too."""
    offered = websocket.scope.get("subprotocols") or []
    if TERMINAL_PROTOCOL not in offered:
        return None
    # TS: a generator expression with next() is `offered.find(...)`, mapped.
    return next((p.removeprefix(TICKET_PROTOCOL_PREFIX) for p in offered if p.startswith(TICKET_PROTOCOL_PREFIX)), None)


def origin_allowed(websocket: WebSocket, settings: Settings) -> bool:
    """Whether the page that opened the socket is ours: checked when `public_web_url` is set (staging, production).

    Tickets already stop other sites (minting one needs the bearer token, which no other site has); this is a
    second lock. Locally there is no fixed web address, so there is nothing to compare with.
    """
    if not settings.public_web_url:
        return True
    return websocket.headers.get("origin", "").rstrip("/") == settings.public_web_url.rstrip("/")


async def refuse(websocket: WebSocket, code: int, reason: str, message: str) -> None:
    """Accept only to say why not: a browser sees the close code and message, never an HTTP refusal's reason."""
    await websocket.accept(subprotocol=TERMINAL_PROTOCOL)
    await websocket.send_text(json.dumps({"type": "end", "reason": reason, "code": None, "message": message}))
    await websocket.close(code)


@socket_router.websocket("/terminal/connect")
async def terminal_socket(websocket: WebSocket) -> None:
    """One browser's connection to one terminal: redeem the ticket, open or reattach, then pump bytes both ways."""
    settings: Settings = websocket.app.state.settings
    hub: TerminalHub = websocket.app.state.terminals
    if not origin_allowed(websocket, settings):
        await refuse(websocket, CLOSE_ORIGIN, "origin", "This page isn't allowed to open terminals.")
        return
    token = offered_ticket(websocket)
    ticket = await hub.store.redeem(token) if token else None
    if ticket is None:
        await refuse(websocket, CLOSE_BAD_TICKET, "ticket", "The terminal's ticket expired. Reconnecting…")
        return

    if ticket.mode == "resume":
        # Wherever the shell runs; a terminal whose server stopped is taken over here first.
        attachment = await hub.attach(ticket)
        if attachment is None:
            await refuse(websocket, CLOSE_GONE, "gone", "That shell has ended. Start a new one.")
            return
    else:
        try:
            opened = await hub.open(ticket)
        except ComputerError as exc:
            await refuse(websocket, CLOSE_FAILED, "failed", str(exc))
            return
        except TerminalLimitError as exc:
            await refuse(websocket, CLOSE_AT_CAP, "too_many_terminals", str(exc))
            return
        except Exception as exc:
            # A sandbox that refused the terminal, or a local shell that couldn't start: the user can retry.
            log.warning("Opening terminal %s for session %s failed: %s", ticket.terminal_id, ticket.session_id, exc)
            await refuse(websocket, CLOSE_FAILED, "failed", "The shell couldn't start. Try again.")
            return
        if isinstance(opened, NoComputer):
            await refuse(websocket, CLOSE_AWAY, opened.status, opened.message)
            return
        attachment = opened

    await websocket.accept(subprotocol=TERMINAL_PROTOCOL)
    if ticket.mode == "resume":
        # The browser may have changed size while it was away.
        await attachment.resize(clamp_size(ticket.cols, ticket.rows))
    await pump(websocket, attachment)


async def pump(websocket: WebSocket, attachment: Attachment) -> None:
    """Move bytes until either side ends: output to the browser, input and control messages to the shell."""
    # TS: like Promise.race over the two loops; the other one is then cancelled.
    outbound = asyncio.create_task(send_output(websocket, attachment))
    inbound = asyncio.create_task(receive_input(websocket, attachment))
    try:
        await asyncio.wait({outbound, inbound}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (outbound, inbound):
            task.cancel()
        for task in (outbound, inbound):
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                await task
        # Gone without a `close` message: the shell waits a while for the browser to come back.
        await attachment.detach()


async def send_output(websocket: WebSocket, attachment: Attachment) -> None:
    """Say `ready` once attached, then send output as it comes; when the terminal ends, say how and close the socket
    with the matching code."""
    while True:
        item = await attachment.next()
        if isinstance(item, Ready):
            ready = {"type": "ready", "terminal_id": attachment.terminal_id, "resumed": item.resumed}
            await websocket.send_text(json.dumps(ready))
            continue
        if isinstance(item, Output):
            if item.skipped:
                await websocket.send_text(json.dumps({"type": "skipped"}))
            await websocket.send_bytes(item.data)
            continue
        await send_end(websocket, item)
        return


async def send_end(websocket: WebSocket, ended: Ended) -> None:
    """The `end` message, then the close code for how the terminal ended."""
    code, message = ENDINGS[ended.reason]
    if ended.reason == "exited" and ended.code is not None:
        message = f"The shell exited with code {ended.code}."
    end = {"type": "end", "reason": ended.reason, "code": ended.code, "message": message}
    await websocket.send_text(json.dumps(end))
    await websocket.close(code)


# The control messages the browser may send.
class ResizeMessage(BaseModel):
    """The browser's terminal changed size."""

    type: Literal["resize"]
    cols: int
    rows: int


class CloseMessage(BaseModel):
    """The user ended the shell."""

    type: Literal["close"]


# TS: a discriminated union, like z.discriminatedUnion("type", [...]).
type ControlMessage = Annotated[ResizeMessage | CloseMessage, Field(discriminator="type")]


class Control(BaseModel):
    """Wrapper that parses one control message."""

    message: ControlMessage


async def receive_input(websocket: WebSocket, attachment: Attachment) -> None:
    """Type the browser's bytes into the shell and apply its control messages; returns when the browser leaves."""
    while True:
        event = await websocket.receive()
        if event["type"] == "websocket.disconnect":
            return
        if (data := event.get("bytes")) is not None:
            if len(data) > MAX_INPUT_BYTES:
                await websocket.close(1009, "Input frame too big.")  # 1009: message too big
                return
            await attachment.send(data)
            continue
        try:
            control = Control.model_validate({"message": json.loads(event.get("text") or "")}).message
        except (ValueError, ValidationError):
            log.info("Ignoring a malformed terminal control message")
            continue
        # TS: `match` on a class is like a switch over a discriminated union's `type`.
        match control:
            case ResizeMessage(cols=cols, rows=rows):
                await attachment.resize(clamp_size(cols, rows))
            case CloseMessage():
                await attachment.close()
                # The output side sends `end` and closes the socket once it reads the ending.
