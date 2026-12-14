"""The MCP client over streamable HTTP, for remote servers by URL (ADR-017 stage 2, ADR-036 §3).

After pi's `packages/mcp/src/transports/streamable-http.ts`, with httpx and no MCP SDK. Each request is a
POST; the server answers with one JSON body or an event stream (SSE) that ends with the reply. The
`Mcp-Session-Id` from `initialize` goes on every later request. It runs on our server only: the URL and its
headers (bearer tokens) never reach a sandbox, and every request goes through the address guard (`egress.py`).

A server that needs an OAuth sign-in gets its bearer token from an `HttpAuth` (ADR-047): a 401 asks it for a
fresh token (refreshed under a lock, `sign_in.py`) and the request is sent once more.

Not built yet (pi has them): the GET stream for messages the server starts on its own, and resuming a broken
event stream with `Last-Event-ID`.
"""

import asyncio
import codecs
import contextlib
import itertools
import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx

from agentspace.mcp.client import McpClient, McpError

log = logging.getLogger(__name__)

# The largest reply we read, as pi allows: big enough for screenshots, small enough to never exhaust memory.
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
# How much of an error page goes into the message.
ERROR_SNIPPET_CHARS = 300
# Connects and lists are resent this many times when the server is busy (408, 429, 5xx) or unreachable.
RETRIES = 2
RETRY_DELAY_S = 0.5
MAX_REDIRECTS = 5
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# Ending the session on close is a courtesy; the server expires it anyway.
CLOSE_TIMEOUT_S = 2.0
# SSE lines end with CRLF, LF or a lone CR.
LINE_BREAK = re.compile(r"\r\n|\r|\n")


class RetryableError(McpError):
    """The server was busy or unreachable: a request that can't have acted may be sent again."""


class SessionExpiredError(McpError):
    """The server no longer knows our session (it restarted, or the session timed out)."""


class SignInRequiredError(McpError):
    """The server wants an OAuth sign-in, and there is no usable one: the user signs in on the MCP page."""


# TS: like an interface — any class with these two methods fits, no "implements" needed.
class HttpAuth(Protocol):
    """Where a remote server's OAuth bearer token comes from (ADR-047)."""

    async def token(self) -> str | None:
        """The access token to send, refreshed first if it's about to expire; None when not signed in."""
        ...

    async def rejected(self, token: str | None, challenge: str | None) -> str:
        """The server answered 401 to `token` (with this `WWW-Authenticate`): a token to try instead.

        Raises `SignInRequiredError` when only the user can fix it, or `McpError` for a passing failure.
        """
        ...


def snippet(text: str) -> str:
    """The start of an error body, on one line, for a message."""
    text = " ".join(text.split())
    return f": {text[:ERROR_SNIPPET_CHARS]}" if text else ""


async def read_capped(response: httpx.Response, limit: int = MAX_MESSAGE_BYTES) -> bytes:
    """The whole body, or an `McpError` once it passes `limit` bytes (so a huge body is never held whole)."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > limit:
            raise McpError(f"The MCP server's reply is over {limit // (1024 * 1024)} MB.")
        chunks.append(chunk)
    return b"".join(chunks)


async def read_start(response: httpx.Response, limit: int = 8 * 1024) -> str:
    """The first `limit` bytes of the body as text; the rest is left unread (for error messages)."""
    data = b""
    async for chunk in response.aiter_bytes():
        data += chunk
        if len(data) >= limit:
            break
    return data[:limit].decode(errors="replace")


async def sse_lines(response: httpx.Response, limit: int = MAX_MESSAGE_BYTES) -> AsyncIterator[str]:
    """Every line of an event stream, decoded, then one empty line so the last event always ends."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    async for chunk in response.aiter_bytes():
        buffer += decoder.decode(chunk)
        # A CR at the very end may be the first half of a CRLF split across chunks: hold it back.
        held = "\r" if buffer.endswith("\r") else ""
        # TS: like `const [...lines, rest] = ...`: every complete line, and the unfinished rest.
        *lines, buffer = LINE_BREAK.split(buffer.removesuffix(held))
        buffer += held
        for line in lines:
            yield line
        if len(buffer) > limit:
            raise McpError(f"An event from the MCP server is over {limit // (1024 * 1024)} MB.")
    for line in LINE_BREAK.split(buffer + decoder.decode(b"", final=True)):
        yield line
    yield ""


async def sse_messages(response: httpx.Response, limit: int = MAX_MESSAGE_BYTES) -> AsyncIterator[str]:
    """The `data` of each `message` event in an event stream, joined across its `data:` lines (the SSE spec)."""
    data: list[str] = []
    event = "message"
    size = 0
    async for line in sse_lines(response, limit):
        if line == "":
            if data and event == "message":
                yield "\n".join(data)
            data, event, size = [], "message", 0
        elif not line.startswith(":"):  # a line starting with `:` is a comment, often a keep-alive
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "data":
                size += len(value) + 1  # with its line break, so a flood of empty lines counts too
                if size > limit:
                    raise McpError(f"An event from the MCP server is over {limit // (1024 * 1024)} MB.")
                data.append(value)
            elif field == "event":
                event = value


class HttpClient(McpClient):
    """The session with one remote MCP server, one POST per message."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        label: str,
        transport: httpx.AsyncBaseTransport,
        auth: HttpAuth | None = None,
    ) -> None:
        """`headers` go on every request (e.g. `Authorization`); `transport` is the guarded network.

        With `auth`, its token replaces any saved `Authorization` header once the user signed in.
        """
        super().__init__(label)
        self.url = httpx.URL(url)
        self.headers = headers
        self.auth = auth
        self.token: str | None = None
        """The OAuth access token sent last, so a 401 can say which one was refused."""
        # trust_env=False: a proxy from the environment would connect to the name itself, around the guard's
        # checked address. No timeout on reads: an event stream can be quiet for long; `request` has the limit.
        self.http = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=httpx.Timeout(30, read=None)
        )
        self.ids = itertools.count(1)
        self.session_id: str | None = None
        self.closed = False

    @property
    def alive(self) -> bool:
        """Usable until closed or until the server forgot the session."""
        return not self.closed

    @property
    def shown_url(self) -> str:
        """The URL for messages and logs: without its query, where some providers put a key."""
        return str(self.url.copy_with(query=None, fragment=None))

    async def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 60, retry: bool = False
    ) -> dict[str, Any]:
        """POST the request and read its reply; with `retry`, resend it after a busy or unreachable server."""
        if self.closed:
            raise McpError("The connection to the MCP server was closed. It reconnects on the next call.")
        request_id = next(self.ids)
        message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
        try:
            async with asyncio.timeout(timeout):
                for attempt in itertools.count():
                    try:
                        return await self._exchange(message)
                    except RetryableError:
                        if not retry or attempt >= RETRIES:
                            raise
                        await asyncio.sleep(RETRY_DELAY_S * 2**attempt)
        except (TimeoutError, asyncio.CancelledError):
            # The server may still be working on it; tell it to stop (best effort, never awaited for long).
            if self.session_id and not self.closed:
                with contextlib.suppress(Exception):  # TS: try { ... } catch {}
                    async with asyncio.timeout(5):
                        await self.notify("notifications/cancelled", {"requestId": request_id, "reason": "cancelled"})
            raise
        raise AssertionError("unreachable")  # the loop above only ends by returning or raising

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """POST a notification; the server acknowledges it with no reply."""
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send_and_discard(message)

    async def _send_and_discard(self, message: dict[str, Any]) -> None:
        """POST a message that gets no reply (a notification, or our answer to the server)."""
        response = await self._post(message)
        await response.aclose()

    async def _exchange(self, message: dict[str, Any]) -> dict[str, Any]:
        """POST one request and return the result of its reply, from a JSON body or an event stream."""
        response = await self._post(message)
        try:
            kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if kind == "application/json":
                body = json.loads(await read_capped(response))
                # A server may batch its messages; ours is the reply with our id.
                for item in body if isinstance(body, list) else [body]:
                    if isinstance(item, dict) and item.get("id") == message["id"] and "method" not in item:
                        return self._result(item, message["method"])
                raise McpError(f"The MCP server's answer to {message['method']} had no reply in it.")
            if kind == "text/event-stream":
                async for data in sse_messages(response):
                    if (item := self._parse(data)) is None:
                        continue
                    if "method" in item:
                        await self._answer_server(item)
                    elif item.get("id") == message["id"]:
                        return self._result(item, message["method"])
                raise RetryableError(f"The MCP server's event stream ended before it answered {message['method']}.")
            raise McpError(
                f"{self.shown_url} is not an MCP server: it answered with {kind or 'no content type'}, not JSON or an "
                "event stream. Check the URL (it often ends in /mcp). Servers that only offer the older HTTP+SSE "
                "transport (a URL ending in /sse) aren't supported yet."
            )
        except json.JSONDecodeError as exc:
            raise McpError(f"The MCP server sent JSON that can't be read: {exc}") from exc
        except httpx.TransportError as exc:
            raise RetryableError(f"The connection to {self.url.host} broke while reading the reply: {exc}") from exc
        finally:
            await response.aclose()

    def _parse(self, data: str) -> dict[str, Any] | None:
        """One event's JSON-RPC message, or None for anything else (logged, then skipped)."""
        try:
            item = json.loads(data)
        except json.JSONDecodeError:
            log.debug("MCP %s: non-JSON event: %r", self.label, data[:200])
            return None
        return item if isinstance(item, dict) else None

    @staticmethod
    def _result(item: dict[str, Any], method: str) -> dict[str, Any]:
        """The reply's result, or an `McpError` with the server's own error message."""
        if (error := item.get("error")) is not None:
            raise McpError(f"{error.get('message', 'error')} (code {error.get('code')})")
        result = item.get("result")
        if not isinstance(result, dict):
            raise McpError(f"{method} returned {type(result).__name__}, not an object")
        return result

    async def _answer_server(self, item: dict[str, Any]) -> None:
        """Answer a request the server sent inside a stream: `ping`, and "not supported" for the rest."""
        if item.get("id") is None:
            return  # a notification (progress, logs): nothing to answer
        if item["method"] == "ping":
            answer: dict[str, Any] = {"jsonrpc": "2.0", "id": item["id"], "result": {}}
        else:
            error = {"code": -32601, "message": f"Method not found: {item['method']}"}
            answer = {"jsonrpc": "2.0", "id": item["id"], "error": error}
        with contextlib.suppress(McpError):
            await self._send_and_discard(answer)

    def _headers(self) -> dict[str, str]:
        """The user's headers plus the protocol's own, which always win."""
        headers = {**self.headers, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if self.token is not None:
            # Case-insensitively: a saved `authorization` header must not be sent next to ours.
            headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
            headers["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    async def _post(self, message: dict[str, Any]) -> httpx.Response:
        """POST `message`; the open (streaming) response once its status is OK. Follows same-site redirects."""
        body = json.dumps(message, separators=(",", ":"))
        url = self.url
        if self.auth is not None:
            self.token = await self.auth.token()
        refreshed = False
        redirects = 0
        while redirects <= MAX_REDIRECTS:
            try:
                request = self.http.build_request("POST", url, headers=self._headers(), content=body)
                response = await self.http.send(request, stream=True)
            except httpx.TransportError as exc:
                raise RetryableError(f"Couldn't reach {url.host}: {exc}") from exc
            if response.status_code == 401 and self.auth is not None:
                # A 401 means the server didn't act, so sending it again is safe, even for a tool call. A second
                # 401, to the fresh token, tells the auth the grant was revoked: it raises "sign in again".
                challenge = response.headers.get("www-authenticate")
                await response.aclose()
                token = await self.auth.rejected(self.token, challenge)
                if refreshed:
                    raise McpError("The MCP server refused a fresh sign-in token twice. Try again in a moment.")
                self.token, refreshed = token, True
                continue
            if response.status_code not in REDIRECT_STATUSES:
                await self._check_status(response)
                self._keep_session(response)
                return response
            await response.aclose()
            url = self._redirect_target(url, response)
            # Later requests go straight to where the server moved.
            self.url = url
            redirects += 1
        raise McpError(f"The MCP server at {self.shown_url} redirected more than {MAX_REDIRECTS} times.")

    def _redirect_target(self, url: httpx.URL, response: httpx.Response) -> httpx.URL:
        """Where a redirect points; refused if it leaves the site, as the user's headers (tokens) would follow."""
        location = response.headers.get("location")
        if not location:
            raise McpError(f"The MCP server answered {response.status_code} with no place to go.")
        target = url.join(location)
        if (target.scheme, target.host, target.port) != (url.scheme, url.host, url.port):
            raise McpError(
                f"The MCP server redirected to {target.scheme}://{target.host}, another site. Its headers would go "
                "there too, so it wasn't followed: if that's the right server, save its URL instead."
            )
        return target

    async def _check_status(self, response: httpx.Response) -> None:
        """Turn an error status into an `McpError` that says what to do about it."""
        status = response.status_code
        if response.is_success:
            return
        # A web page's HTML says nothing useful in a one-line message; a JSON or text error often does.
        is_page = response.headers.get("content-type", "").startswith("text/html")
        text = "" if is_page else snippet(await read_start(response))
        await response.aclose()
        if status == 404 and self.session_id:
            self.closed = True  # the manager's next call connects again, with a new session
            raise SessionExpiredError("The MCP server ended the session. It reconnects on the next call.")
        if status in (401, 403):
            raise McpError(
                f"The MCP server refused the request (HTTP {status}){text}. Check the headers, for example the "
                "Authorization token."
            )
        if status == 408 or status == 429 or status >= 500:
            raise RetryableError(f"The MCP server is busy or failing (HTTP {status}){text}")
        if status in (404, 405):
            raise McpError(
                f"{self.shown_url} answered HTTP {status}{text}: it's not an MCP address. Check the URL: it often "
                "ends in /mcp. Servers that only offer the older HTTP+SSE transport (a URL ending in /sse) aren't "
                "supported."
            )
        raise McpError(f"The MCP server answered HTTP {status}{text}")

    def _keep_session(self, response: httpx.Response) -> None:
        """Remember the session id the server gave, for every later request."""
        if session := response.headers.get("mcp-session-id"):
            self.session_id = session

    async def close(self) -> None:
        """End the session on the server (best effort), then close our connections."""
        if self.closed and self.http.is_closed:
            return
        was_open = not self.closed
        self.closed = True
        if was_open and self.session_id:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(CLOSE_TIMEOUT_S):
                    response = await self.http.delete(self.url, headers=self._headers())
                    await response.aclose()
        await self.http.aclose()
