"""Big transfers (ADR-086): workspace file reads, shown files and exports, streamed a piece at a time and counted.

Streaming keeps each transfer to a few hundred KB of memory instead of the whole file, but every one still holds a
socket, a sandbox or file-store connection and some CPU. So one server sends at most `max_transfers` at once: past
that, a request waits up to `transfer_wait_seconds` for one to end, then gets a 503 `busy` with `Retry-After`, which
the web app shows and tries again after.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio
from fastapi import HTTPException, Request, status
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

BUSY_RETRY_SECONDS = 3
"""How long a refused transfer is told to wait before trying again: a 25 MB file takes about that long to send."""
CLOSE_SECONDS = 10.0
"""How long closing a transfer's source (a sandbox or file-store stream) may take once its response has ended."""

BUSY_RESPONSE: dict[int | str, dict] = {
    503: {"description": "The server is sending as many files as it can (`code: busy`); try again after `Retry-After`."}
}
"""The refusal every guarded route may answer with, for its OpenAPI `responses`."""


class Transfers:
    """The transfers one server is sending, at most `limit` at once."""

    def __init__(self, limit: int, *, wait: float) -> None:
        """`wait`: how long a transfer past the limit waits for a free slot before it is refused as busy."""
        self.limit = limit
        self.wait = wait
        self._slots = asyncio.Semaphore(limit)

    # TS: turns a generator into an `async with` resource: code before `yield` sets up, code after it cleans up.
    @asynccontextmanager
    async def slot(self) -> AsyncGenerator[None]:
        """Hold a slot while the block runs; a 503 `busy` when none frees up within `wait`."""
        try:
            async with asyncio.timeout(self.wait):
                await self._slots.acquire()
        except TimeoutError:
            raise busy() from None
        try:
            yield
        finally:
            self._slots.release()


def busy() -> HTTPException:
    """The refusal of a transfer past the limit, with when to try again."""
    seconds = BUSY_RETRY_SECONDS
    detail = {
        "code": "busy",
        "message": f"The server is busy sending other files. Try again in {seconds} s.",
        "retry_after": seconds,
    }
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail, headers={"Retry-After": str(seconds)})


async def transfer_slot(request: Request) -> AsyncGenerator[None]:
    """Hold one of the server's transfer slots until the response has been sent, or the browser has gone."""
    transfers: Transfers = request.app.state.transfers
    # TS: in a dependency, code after `yield` runs once the response is sent, like a `finally` block; FastAPI runs it
    # when a streamed body ends too, however it ends.
    async with transfers.slot():
        yield


class ClosingStreamingResponse(StreamingResponse):
    """A `StreamingResponse` that closes its body however the response ends, so a download the browser abandons frees
    its file, sandbox stream or bucket stream at once. Starlette only stops reading it, leaving the rest to the
    garbage collector."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, then close the body's generator."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                # Shielded: a request being cancelled still gets its source closed, within a bound.
                with anyio.CancelScope(shield=True), anyio.move_on_after(CLOSE_SECONDS):
                    await close()
