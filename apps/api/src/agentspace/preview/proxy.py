"""The local preview proxy (ADR-061): serves an app in a session's workspace on its own `*.localhost` origin.

A request whose host is `<signed label>.localhost` is answered here and never reaches the API's routes:
1. The label is checked (`PreviewSigner`): forged or expired is a "link expired" page.
2. The label's port must be listening in the label's workspace right now (`local_listener`); the proxy then
   connects to that app's own address. The target comes from the scan, never from the request, so this can't
   be pointed at another host or another chat's app: it is not an open proxy.
3. HTTP is forwarded with size caps both ways; a WebSocket (a dev server's hot reload) is tunnelled.

The app runs on its own origin, so its script can't read the web app's storage or cookies (the Supabase
session). Its responses lose `Domain=` on cookies (no tossing cookies onto `localhost`), framing blocks (so the
pane can show it), and send no referrer (the host is the credential).
"""

import asyncio
import contextlib
import html
import logging
import re
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI
from websockets.typing import Origin

from agentspace.config import Settings
from agentspace.preview.links import LABEL, PreviewSigner
from agentspace.preview.ports import ListeningPort
from agentspace.preview.previews import PortWatch, local_listener

log = logging.getLogger(__name__)

# TS: the ASGI interface, like a Node `(req, res)` handler split into a dict of request facts and two channels.
type Scope = MutableMapping[str, Any]
type Message = MutableMapping[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]
type ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

MIB = 1024 * 1024
# A request body (a form post, an upload to the app) larger than this is refused with 413.
MAX_REQUEST_BYTES = 10 * MIB
# A response larger than this is cut off: refused before it starts when its size is known, else dropped midway.
MAX_RESPONSE_BYTES = 50 * MIB
# One WebSocket message either way; hot-reload messages are a few KB.
MAX_WS_MESSAGE_BYTES = 8 * MIB
# Connecting to an app on this machine is instant or refused; a dev server's first compile can take a while.
CONNECT_SECONDS = 5
READ_SECONDS = 120

# Hop-by-hop fields (RFC 9110 §7.6.1) describe one connection, not the message: never passed on.
_HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding",
     "upgrade", "proxy-connection"}
)  # fmt: skip
# Request fields we set ourselves.
_DROP_REQUEST = _HOP_BY_HOP | {"host", "content-length"}
# Response fields that would stop the pane from framing the app, pin it to HTTPS, or that we set ourselves.
_DROP_RESPONSE = _HOP_BY_HOP | {"x-frame-options", "strict-transport-security", "referrer-policy"}
_COOKIE_DOMAIN = re.compile(r";\s*domain=[^;]*", re.IGNORECASE)


def preview_label(scope: Scope) -> str | None:
    """The signed label when the request's host is `<label>.localhost[:port]`; None for any other host."""
    for name, value in scope.get("headers", ()):
        if name == b"host":
            host = value.decode("latin-1").lower().rsplit(":", 1)[0] if b"]" not in value else ""
            label, _, rest = host.partition(".")
            return label if rest == "localhost" and LABEL.fullmatch(label) else None
    return None


class PreviewProxy:
    """ASGI middleware: answers signed preview hosts itself and passes every other request to the app."""

    def __init__(self, app: ASGIApp, *, settings: Settings, signer: PreviewSigner, watch: PortWatch) -> None:
        """Wraps `app`; `watch` is shared with the routes, so the pane's list and the proxy agree."""
        self.app = app
        self._settings = settings
        self._signer = signer
        self._watch = watch

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Route by host: a preview host is served here, everything else goes on unchanged."""
        label = preview_label(scope) if scope["type"] in ("http", "websocket") else None
        if label is None:
            await self.app(scope, receive, send)
            return
        grant = self._signer.check(label)
        app = await local_listener(self._settings, self._watch, grant) if grant is not None else None
        if scope["type"] == "websocket":
            # Before accepting, a close is the handshake's refusal (HTTP 403); the page shows the HTTP state.
            if app is None:
                await send({"type": "websocket.close", "code": 1008})
                return
            await tunnel(scope, receive, send, app)
            return
        if grant is None:
            await state_page(send, 403, "expired")
            return
        if app is None:
            await state_page(send, 502, "not_listening", port=grant.port)
            return
        await forward(scope, receive, send, app)


def _origin_of(scope: Scope) -> str:
    """The preview origin as the browser sees it, from the request's host."""
    host = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"host"), "")
    return f"{scope.get('scheme', 'http')}://{host}"


def _target_path(scope: Scope) -> str:
    """The request's path and query, as the browser sent them."""
    path = scope.get("raw_path") or scope["path"].encode()
    query = scope.get("query_string") or b""
    return path.decode("latin-1") + (f"?{query.decode('latin-1')}" if query else "")


def _url_host(host: str) -> str:
    """An address as it goes in a URL: IPv6 in brackets."""
    return f"[{host}]" if ":" in host else host


def request_headers(scope: Scope, app: ListeningPort) -> list[tuple[str, str]]:
    """The browser's headers for the app: hop-by-hop dropped, and this origin swapped for the app's own.

    Dev servers check `Host` and `Origin` (Vite's allowed hosts, Next.js's cross-origin dev check), so they see
    the request as if it came from `http://localhost:<port>`, where they expect it.
    """
    preview = _origin_of(scope)
    upstream = f"http://localhost:{app.port}"
    headers = [("host", f"localhost:{app.port}")]
    for raw_name, raw_value in scope["headers"]:
        name, value = raw_name.decode("latin-1").lower(), raw_value.decode("latin-1")
        if name in _DROP_REQUEST:
            continue
        if name in ("origin", "referer") and value.startswith(preview):
            value = upstream + value[len(preview) :]
        headers.append((name, value))
    return headers


def response_headers(headers: httpx.Headers, origin: str, app: ListeningPort) -> list[tuple[bytes, bytes]]:
    """The app's headers for the browser: redirects back onto the preview origin, cookies host-only, framable."""
    out: list[tuple[bytes, bytes]] = []
    for name, value in headers.multi_items():
        lower = name.lower()
        if lower in _DROP_RESPONSE:
            continue
        if lower == "location":
            for own in (f"http://localhost:{app.port}", f"http://127.0.0.1:{app.port}", f"http://[::1]:{app.port}"):
                if value == own or value.startswith(own + "/") or value.startswith(own + "?"):
                    value = origin + value[len(own) :]
        elif lower == "set-cookie":
            # A cookie for `Domain=localhost` would reach the web app's origin too: keep every cookie host-only.
            value = _COOKIE_DOMAIN.sub("", value)
        elif lower == "content-security-policy":
            value = _without_frame_ancestors(value)
            if not value:
                continue
        out.append((lower.encode("latin-1"), value.encode("latin-1")))
    # The host is the credential: never send it on to the sites the app links to or loads from.
    out.append((b"referrer-policy", b"no-referrer"))
    out.append((b"x-robots-tag", b"noindex"))
    return out


def _without_frame_ancestors(csp: str) -> str:
    """A CSP without `frame-ancestors`, so the pane can frame the app; each comma-separated policy is cleaned."""
    policies = []
    for policy in csp.split(","):
        directives = (d.strip() for d in policy.split(";"))
        kept = [d for d in directives if d and not d.lower().startswith("frame-ancestors")]
        if kept:
            policies.append("; ".join(kept))
    return ", ".join(policies)


async def _read_body(receive: Receive) -> bytes | None:
    """The whole request body, or None once it passes `MAX_REQUEST_BYTES` (the rest is not read)."""
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return b"".join(chunks)
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_REQUEST_BYTES:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


async def forward(scope: Scope, receive: Receive, send: Send, app: ListeningPort) -> None:
    """One HTTP request to the app and its response back, streamed, within the size caps."""
    target = _target_path(scope)
    # Only a path goes on: the app's address comes from the scan, never from what the request names.
    if not target.startswith("/") or target.startswith("//"):
        await state_page(send, 400, "bad_request")
        return
    body = await _read_body(receive)
    if body is None:
        await state_page(send, 413, "too_big_request")
        return
    url = f"http://{_url_host(app.host)}:{app.port}{target}"
    timeout = httpx.Timeout(READ_SECONDS, connect=CONNECT_SECONDS)
    # A client per request: the app is on this machine, so there is no connection worth pooling.
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        request = client.build_request(scope["method"], url, headers=request_headers(scope, app), content=body)
        try:
            response = await client.send(request, stream=True)
        except httpx.ConnectError:
            await state_page(send, 502, "not_listening", port=app.port)
            return
        except httpx.TimeoutException:
            await state_page(send, 504, "timeout", port=app.port)
            return
        except httpx.HTTPError as exc:
            log.info("Preview of port %d failed before its response: %s", app.port, exc)
            await state_page(send, 502, "crashed", port=app.port)
            return
        try:
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                await state_page(send, 502, "too_big_response", port=app.port)
                return
            await send(
                {
                    "type": "http.response.start",
                    "status": response.status_code,
                    "headers": response_headers(response.headers, _origin_of(scope), app),
                }
            )
            sent = 0
            try:
                # Raw bytes, still compressed if the app compressed them: its Content-Encoding goes on unchanged.
                async for chunk in response.aiter_raw():
                    sent += len(chunk)
                    if sent > MAX_RESPONSE_BYTES:
                        # Too late for a status: end without completing, so the server drops the connection.
                        log.warning("Preview of port %d cut off past %d bytes.", app.port, MAX_RESPONSE_BYTES)
                        return
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            except httpx.HTTPError as exc:
                # The app died midway; the browser sees a cut-off response, as it would from the app itself.
                log.info("Preview of port %d broke off: %s", app.port, exc)
                return
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            await response.aclose()


async def tunnel(scope: Scope, receive: Receive, send: Send, app: ListeningPort) -> None:
    """A WebSocket between the browser and the app, message by message, until either side closes."""
    first = await receive()
    if first["type"] != "websocket.connect":
        return
    target = _target_path(scope)
    if not target.startswith("/") or target.startswith("//"):
        await send({"type": "websocket.close", "code": 1008})
        return
    forwarded = [(k, v) for k, v in request_headers(scope, app) if k in ("cookie", "user-agent", "origin")]
    origin = next((v for k, v in forwarded if k == "origin"), None)
    try:
        upstream = await connect(
            f"ws://localhost:{app.port}{target}",
            host=app.host,
            port=app.port,
            subprotocols=scope.get("subprotocols") or None,
            additional_headers=[(k, v) for k, v in forwarded if k != "origin"],
            origin=Origin(origin) if origin else None,
            max_size=MAX_WS_MESSAGE_BYTES,
            open_timeout=CONNECT_SECONDS,
            proxy=None,
        )
    except (OSError, TimeoutError, InvalidHandshake, InvalidURI) as exc:
        log.info("Preview WebSocket to port %d refused: %s", app.port, exc)
        await send({"type": "websocket.close", "code": 1011})
        return
    await send({"type": "websocket.accept", "subprotocol": upstream.subprotocol})
    async with upstream:
        browser_closed = asyncio.create_task(_browser_to_app(receive, upstream))
        try:
            code = await _app_to_browser(upstream, send)
        finally:
            browser_closed.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await browser_closed
        with contextlib.suppress(Exception):  # the browser may already be gone; nothing to tell it then
            await send({"type": "websocket.close", "code": code})


async def _browser_to_app(receive: Receive, upstream: ClientConnection) -> None:
    """Pass the browser's messages on; when the browser leaves, close the app's side, which ends the other pump."""
    with contextlib.suppress(ConnectionClosed):
        while True:
            message = await receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("text") is not None:
                await upstream.send(message["text"])
            elif message.get("bytes") is not None:
                await upstream.send(message["bytes"])
    await upstream.close()


async def _app_to_browser(upstream: ClientConnection, send: Send) -> int:
    """Pass the app's messages on until it closes; returns the close code to give the browser."""
    try:
        async for message in upstream:
            if isinstance(message, str):
                await send({"type": "websocket.send", "text": message})
            else:
                await send({"type": "websocket.send", "bytes": message})
    except ConnectionClosed:
        pass
    code = upstream.close_code
    # 1005/1006 mean "no code" and "dropped"; neither may be sent in a close frame.
    return code if code is not None and code not in (1005, 1006) else 1000


# Each state the proxy can answer with: a title, what happened and what to do next.
STATES: dict[str, tuple[str, str]] = {
    "expired": ("This preview link expired", "Open the preview again from the chat to get a new link."),
    "not_listening": (
        "Port {port} isn't answering",
        "Start the app, or try again. If the agent started it in the background, it may have stopped.",
    ),
    "crashed": ("The app stopped answering", "It may have crashed. Check its output in the chat, then try again."),
    "timeout": ("The app took too long", "Port {port} accepted the request but didn't answer in time. Try again."),
    "bad_request": ("That address can't be previewed", "A preview only serves paths of its own app."),
    "too_big_request": ("That request is too big", "The preview takes requests up to 10 MB."),
    "too_big_response": ("That response is too big", "The preview shows responses up to 50 MB."),
}


async def state_page(send: Send, status: int, state: str, *, port: int | None = None) -> None:
    """A small page, in the app's design, saying what happened and what to do; never cached."""
    title, detail = (part.format(port=port) for part in STATES[state])
    body = _STATE_HTML.format(title=html.escape(title), detail=html.escape(detail), state=state).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"cache-control", b"no-store"),
                (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'"),
                (b"referrer-policy", b"no-referrer"),
                (b"x-preview-state", state.encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


# The state page: the Workshop palette (DESIGN.md), dark or light with the OS, and a plain link to reload.
_STATE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
:root{{--bg:#f4f4f2;--fg:#141414;--muted:#6b6b6b;--border:#b5b5b0;--card:#fff}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141414;--fg:#ececec;--muted:#9a9a9a;--border:#454545;--card:#1c1c1c}}}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
font:13px/1.5 ui-sans-serif,system-ui,sans-serif;-webkit-font-smoothing:antialiased}}
main{{max-width:26rem;padding:24px;text-align:center}}
small{{font:10.5px ui-monospace,monospace;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}}
h1{{font-size:15px;margin:8px 0 4px;text-wrap:balance}}p{{color:var(--muted);margin:0 0 16px;text-wrap:pretty}}
a{{display:inline-block;padding:6px 12px;border:1px solid var(--border);background:var(--card);color:var(--fg);
text-decoration:none;font-weight:600}}a:hover{{filter:brightness(1.1)}}
</style></head><body><main data-state="{state}"><small>Preview</small><h1>{title}</h1><p>{detail}</p>
<a href="">Try again</a></main></body></html>"""
