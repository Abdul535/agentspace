"""Open streams (ADR-082): each API server counts the SSE responses and WebSockets it holds open, from their start until
the app is done with them however that ends, and reports the count as the metric its autoscaling reads."""

import asyncio
import json
from pathlib import Path

import pytest
from starlette.types import Message, Receive, Scope, Send
from test_runs import GatedProvider, in_background, make_client, portal, sse_events, wait_for

from agentspace.open_streams import CountOpenStreams, OpenStreams


@pytest.fixture
def provider() -> GatedProvider:
    return GatedProvider()


SSE_START: Message = {
    "type": "http.response.start",
    "status": 200,
    "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
}
JSON_START: Message = {
    "type": "http.response.start",
    "status": 200,
    "headers": [(b"content-type", b"application/json")],
}
SOCKET_ACCEPT: Message = {"type": "websocket.accept"}
SOCKET_REFUSED: Message = {"type": "websocket.close", "code": 1008}


class Held:
    """An ASGI app that sends one opening message, then holds the request until `release` is set or it is cancelled."""

    def __init__(self, opening: Message, *, fail: bool = False) -> None:
        self.opening = opening
        self.fail = fail
        self.opened = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Open, hold, then end the way the request should: finished, or failed."""
        await send(self.opening)
        self.opened.set()
        await self.release.wait()
        if self.fail:
            raise RuntimeError("the stream broke")
        if self.opening["type"] == "http.response.start":
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        elif self.opening["type"] == "websocket.accept":
            await send({"type": "websocket.close", "code": 1000})


async def silent_client() -> Message:
    """A server's `receive` for a client that says nothing more."""
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


async def sent(message: Message) -> None:
    """A server's `send` that delivers every message."""


def serve(app: Held, streams: OpenStreams, kind: str) -> asyncio.Task[None]:
    """Serve one request of `kind` ("http" or "websocket") to `app` through the counter, in the background."""
    counted = CountOpenStreams(app, streams=streams)
    # TS: create_task starts the coroutine now and returns a handle to await later, like keeping a Promise.
    return asyncio.create_task(counted({"type": kind}, silent_client, sent))


# TS: parametrize runs the test once per tuple, like Jest's test.each.
@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "opening"), [("http", SSE_START), ("websocket", SOCKET_ACCEPT)], ids=["sse", "ws"])
async def test_a_stream_counts_from_its_start_until_it_ends(kind: str, opening: Message) -> None:
    streams = OpenStreams()
    app = Held(opening)
    serving = serve(app, streams, kind)
    await app.opened.wait()
    assert streams.count == 1

    app.release.set()
    await serving
    assert streams.count == 0


@pytest.mark.anyio
async def test_a_stream_that_fails_or_is_cancelled_stops_counting() -> None:
    streams = OpenStreams()
    broken, cut = Held(SSE_START, fail=True), Held(SSE_START)
    failing, cancelled = serve(broken, streams, "http"), serve(cut, streams, "http")
    await broken.opened.wait()
    await cut.opened.wait()
    assert streams.count == 2

    broken.release.set()
    with pytest.raises(RuntimeError):
        await failing
    # As a server's shutdown cancels the streams still open when its grace period ends.
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert streams.count == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "opening"), [("http", JSON_START), ("websocket", SOCKET_REFUSED)], ids=["json", "refused-ws"]
)
async def test_a_plain_response_or_a_refused_socket_is_not_a_stream(kind: str, opening: Message) -> None:
    streams = OpenStreams()
    app = Held(opening)
    serving = serve(app, streams, kind)
    await app.opened.wait()
    assert streams.count == 0

    app.release.set()
    await serving
    assert streams.count == 0


def test_an_api_server_reports_how_many_streams_it_holds_open(
    tmp_path: Path, provider: GatedProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    # The server reports as production does, but every 50 ms instead of every minute.
    with make_client(
        tmp_path,
        provider,
        worker_metrics="cloudwatch",
        worker_metrics_namespace="agentspace-staging",
        worker_metrics_seconds=0.05,
    ) as client:
        records: list[dict] = []

        def reported() -> int | None:
            """The open streams the server reported last, from the metric records it wrote to stdout."""
            lines = capsys.readouterr().out.splitlines()
            # TS: `x for line in lines if ...` is lines.filter(...).map(...), computed as it is read.
            records.extend(json.loads(line) for line in lines if line.startswith("{"))
            counts = [record["OpenStreams"] for record in records if "OpenStreams" in record]
            return counts[-1] if counts else None

        wait_for(lambda: reported() == 0)
        session_id = client.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
        wait_for(lambda: reported() == 1)

        # The reply finishes, and its stream ends with it.
        portal(client).call(provider.gate.set)
        post["thread"].join(5)
        assert sse_events(post["result"].text)[-1]["type"] == "agent_end"
        wait_for(lambda: reported() == 0)

    # TS: next(... for ...) is records.find(...).
    record = next(record for record in records if "OpenStreams" in record)
    # One dimension, the service: the scaling policy reads the average over the API's tasks.
    assert record["Service"] == "api"
    assert record["_aws"]["CloudWatchMetrics"] == [
        {
            "Namespace": "agentspace-staging",
            "Dimensions": [["Service"]],
            "Metrics": [{"Name": "OpenStreams", "Unit": "Count"}],
        }
    ]
