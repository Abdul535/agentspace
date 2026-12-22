"""The streams an API server holds open: its SSE responses and WebSockets (ADR-082).

A load balancer counts a stream as one request however long it stays open, so its request count says little about a
server that holds hundreds of chat streams and terminals. Each server counts its own here and reports the count as the
`OpenStreams` metric, which the API's autoscaling reads beside its CPU.
"""

import asyncio
import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentspace.metrics import MetricSink, open_streams_record

log = logging.getLogger(__name__)

SSE_TYPE = b"text/event-stream"
"""The content type that marks a response as a stream of server-sent events."""


class OpenStreams:
    """How many streams this server holds open now; `CountOpenStreams` keeps the count, `report` sends it."""

    def __init__(self) -> None:
        self.count = 0

    async def report(self, sink: MetricSink, namespace: str, every_seconds: float) -> None:
        """Send the count to `sink` now and every `every_seconds` after, until cancelled."""
        while True:
            try:
                sink(open_streams_record(self.count, namespace))
            except Exception:
                # A failed write (stdout closed) loses one data point; the next one is due soon anyway.
                log.exception("Reporting the open streams failed")
            await asyncio.sleep(every_seconds)


class CountOpenStreams:
    """ASGI middleware that counts a stream from its start (an SSE response's headers, a WebSocket's accept) until the
    app is done with it, however that ends: finished, failed, the client gone, or cancelled at shutdown."""

    def __init__(self, app: ASGIApp, *, streams: OpenStreams) -> None:
        """Count the streams of `app` in `streams`."""
        self.app = app
        self.streams = streams

    # TS: `__call__` makes an instance callable like a function, which is all an ASGI app is.
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request through, counting it while it is an open stream."""
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        counted = False

        async def watch(message: Message) -> None:
            """Send the app's message on, and count the request once it turns out to be a stream."""
            # TS: `nonlocal` lets this inner function assign the enclosing `counted`, as a JS closure always can.
            nonlocal counted
            if not counted and opens_a_stream(message):
                counted = True
                self.streams.count += 1
            await send(message)

        try:
            await self.app(scope, receive, watch)
        finally:
            if counted:
                self.streams.count -= 1


def opens_a_stream(message: Message) -> bool:
    """Whether the app's message opens a stream: the start of an SSE response, or a WebSocket's accept."""
    if message["type"] == "websocket.accept":
        return True
    if message["type"] != "http.response.start":
        return False
    # Header names arrive lowercase from Starlette; checked anyway, since any ASGI app may send a response.
    # TS: any(... for ...) is like headers.some(([name, value]) => ...).
    return any(
        name.lower() == b"content-type" and value.startswith(SSE_TYPE) for name, value in message.get("headers", ())
    )
