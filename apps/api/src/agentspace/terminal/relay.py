"""A socket's view of a terminal another server runs, through Redis (ADR-080).

A socket that lands on a server other than the one running its terminal's shell follows the terminal's log
(`store.py`) through this server's stream hub (ADR-075), from the browser's cursor: the output it missed, then live
output and events. What the browser sends (keys, sizes, close) goes into the terminal's queue, which the running server
follows.

- **Taking the terminal.** The socket queues `watch` with its own id, and the running server writes it back into the
  log. Seeing it there, the socket is `Ready`; until then the browser shows it is connecting. Another socket's `watch`
  after its own means a later socket took the terminal (`superseded`). A terminal that already ended has nobody to
  write it back: the socket is `Ready` at once, then gets the rest of the output and the ending.
- **A server that stopped.** `moved` in the log (a server handing its shells off as it shuts down), or no lease when
  the socket checks, means no server runs the shell: this server takes it over (`TerminalHub.take_over`), which ends
  it instead when its shell died with that server. A socket checks after `STALL_SECONDS` without an answer it expects
  (its `watch` written back, any output after it typed), and once a lease length when all is quiet, so it never waits
  on a dead server for long.
- **Taken over.** `adopted` in the log: the socket queues its `watch` again, for the server that runs the shell now.
"""

import asyncio
import contextlib
import logging
from contextlib import ExitStack
from typing import TYPE_CHECKING

from redis.exceptions import RedisError

from agentspace.stream_hub import Feed, FeedCut, StreamEntry
from agentspace.terminal.attachment import Ended, Output, Ready, ending, new_screen
from agentspace.terminal.store import Record, Ticket
from agentspace.workspace.sandbox import TerminalSize

# TS: like `import type`: only the type checker reads it, so the two modules don't import each other at run time.
if TYPE_CHECKING:
    from agentspace.terminal.hub import TerminalHub

log = logging.getLogger(__name__)

STALL_SECONDS = 2.0
"""How long a socket waits for an answer it expects (its `watch` written back, output after it typed) before it checks
that a server still runs the shell."""
UNANSWERED_LEASES = 2
"""A socket whose `watch` isn't written back within this many lease lengths, though a server holds the lease, gives up
as `lost`: that server is alive but stuck, and the user can open a new shell."""


class RelayedAttachment:
    """A socket's view of a terminal another server runs: output from the terminal's log, keys through its queue."""

    def __init__(self, hub: "TerminalHub", record: Record, ticket: Ticket) -> None:
        """Starts reading at the ticket's cursor (a cursor past the terminal's output counts from its end)."""
        self._hub = hub
        self._terminal_id = ticket.terminal_id
        self._user_id = record.user_id
        self.cursor = min(ticket.cursor, record.end)
        self.screen = new_screen()
        self._seen = f"{self.cursor}-0"
        """The newest log entry taken in; a feed that was cut follows again from here."""
        # TS: an ExitStack is a DisposableStack: closing it closes what was entered on it (the log's feed).
        self._following = ExitStack()
        self._feed: Feed | None = None
        self._watched = False
        self._ready = False
        self._confirmed = False
        """The running server wrote this socket's `watch` back: a later `watch` of another socket supersedes it."""
        self._closing = False
        self._unconfirmed_since: float | None = None
        """When this socket queued a `watch` not written back yet."""
        self._watch_due = False
        """Queuing its `watch` failed (Redis): the next check queues it again."""
        self._typed_at: float | None = None
        """When it queued keys (or a close) with nothing in the log since."""

    @property
    def terminal_id(self) -> str:
        """The terminal's id, which a reconnect names."""
        return self._terminal_id

    async def next(self) -> Ready | Output | Ended:
        """`Ready` once the running server wrote this socket's `watch` back; the shell's output after the cursor; or
        how the terminal ended once everything was read."""
        if not self._watched:
            self._watched = True
            if not await self._watch():
                # It ended: nobody to confirm this socket, and the rest of its output and its ending follow.
                self._ready = True
                return Ready(resumed=True)
        while True:
            entry = await self._next_entry()
            if isinstance(entry, Ended):
                return entry
            entry_id, fields = entry
            self._seen = entry_id
            self._typed_at = None
            # TS: `:=` assigns and tests in one, like `(item = await take()) !== null`.
            if (item := await self._take(entry_id, fields)) is not None:
                return item

    async def send(self, data: bytes) -> None:
        """Queue keys for the shell; the shell's echo (or a check of its server) answers them."""
        # Latin-1 maps each byte to one character, so any bytes survive a Redis client that decodes to text.
        if await self._queue({"k": "keys", "d": data.decode("latin-1")}) and self._typed_at is None:
            self._typed_at = self._hub.clock()

    async def resize(self, size: TerminalSize) -> None:
        """Queue the terminal's new size."""
        await self._queue({"k": "size", "c": str(size.cols), "r": str(size.rows)})

    async def close(self) -> None:
        """Ask the running server to end the terminal; its `end` in the log answers."""
        self._closing = True
        if await self._queue({"k": "close"}):
            self._typed_at = self._hub.clock()

    async def detach(self) -> None:
        """The socket is gone: stop following the log, and tell the running server, whose reconnect timer starts."""
        self._unfollow()
        await self._queue({"k": "leave", "s": self.screen})

    async def _take(self, entry_id: str, fields: dict[str, str]) -> Ready | Output | Ended | None:
        """What one log entry means for this socket: something to tell it, or nothing."""
        match fields.get("k"):  # TS: like a switch on the entry's kind
            case None:
                return self._output(entry_id, fields.get("d", ""))
            case "watch" if fields.get("s") == self.screen:
                self._confirmed = True
                self._unconfirmed_since = None
                if not self._ready:
                    self._ready = True
                    return Ready(resumed=True)
            case "watch" if self._confirmed:
                return Ended("superseded")
            case "end":
                code = fields.get("c")
                return ending(fields.get("r", ""), int(code) if code else None)
            case "moved":
                # Its server stopped and left the shell running: this server takes it over, unless another did.
                await self._hub.take_over(self._terminal_id, self._user_id)
            case "adopted":
                # Another server runs the shell now: tell it which socket has the terminal (or that it should end).
                self._confirmed = False
                self._unconfirmed_since = None
                if self._closing:
                    await self._queue({"k": "close"})
                else:
                    await self._watch()
        return None

    def _output(self, entry_id: str, text: str) -> Output | None:
        """The part of an output entry this socket doesn't have yet; skipped output shows as a gap before it."""
        stop = int(entry_id.partition("-")[0])
        if stop <= self.cursor:
            return None
        data = text.encode("latin-1")
        start = stop - len(data)
        skipped = start > self.cursor
        if start < self.cursor:
            data = data[self.cursor - start :]
        self.cursor = stop
        return Output(data, skipped)

    async def _next_entry(self) -> StreamEntry | Ended:
        """The next log entry, checking on the running server whenever one is late; or how this socket's view ends."""
        while True:
            if self._feed is None:
                key = self._hub.store.log_key(self._terminal_id)
                self._following = ExitStack()
                self._feed = self._following.enter_context(self._hub.streams.follow(key, self._seen))
            waiting = self._unconfirmed_since is not None or self._typed_at is not None
            try:
                # TS: like racing the read against a timer: the block raises TimeoutError when the time is up.
                async with asyncio.timeout(STALL_SECONDS if waiting else self._hub.lease_seconds):
                    return await anext(self._feed)
            except TimeoutError:
                if (ended := await self._check()) is not None:
                    return ended
            except (FeedCut, StopAsyncIteration):
                self._unfollow()
                if self._hub.streams.closed:
                    # This server is stopping: the browser reconnects, and lands on another.
                    return Ended("moved")

    async def _check(self) -> Ended | None:
        """No answer for a while: make sure a server still runs the shell, and take it over if none does."""
        try:
            record = await self._hub.store.load(self._terminal_id)
        except RedisError as exc:
            log.warning("Checking on terminal %s's server failed: %s", self._terminal_id, exc)
            return None
        if record is None:
            # Gone with no ending in its log: its server stopped so long ago that everything expired.
            return Ended("orphaned")
        if record.reason is not None:
            return None  # its ending is in the log, after whatever output comes first
        if not record.running:
            await self._hub.take_over(self._terminal_id, self._user_id)
            return None
        # A server runs it: keys without an echo are a program that doesn't print, not a dead server.
        self._typed_at = None
        if self._watch_due:
            await self._watch()
        late = self._unconfirmed_since is not None and (
            self._hub.clock() - self._unconfirmed_since > UNANSWERED_LEASES * self._hub.lease_seconds
        )
        if late:
            log.warning("Terminal %s's server holds its lease but doesn't answer; giving up", self._terminal_id)
            return Ended("lost")
        return None

    async def _watch(self) -> bool:
        """Tell the running server this socket has the terminal now; False when the terminal ended (or is gone), so
        there is nobody to tell."""
        if self._unconfirmed_since is None:
            self._unconfirmed_since = self._hub.clock()
        try:
            queued = await self._hub.store.send(self._terminal_id, {"k": "watch", "s": self.screen})
        except RedisError as exc:
            log.warning("Telling terminal %s's server about a new socket failed: %s", self._terminal_id, exc)
            self._watch_due = True
            return True
        self._watch_due = False
        if not queued:
            self._unconfirmed_since = None
        return queued

    async def _queue(self, fields: dict[str, str]) -> bool:
        """Queue an entry for the running server; False when the terminal ended or is gone, or Redis failed."""
        try:
            return await self._hub.store.send(self._terminal_id, fields)
        except RedisError as exc:
            log.warning("Sending to terminal %s's server failed: %s", self._terminal_id, exc)
            return False

    def _unfollow(self) -> None:
        """Stop following the log; the next read follows again from the newest entry taken in."""
        self._feed = None
        with contextlib.suppress(RuntimeError):
            self._following.close()
