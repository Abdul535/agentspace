"""One blocking Redis read per process for every Stream it follows, shared by all its listeners (ADR-075).

Every open chat stream, the server's control Stream (ADR-029) and the test page's number streams used to wait with an
`XREAD BLOCK` of their own, and each such wait holds a Redis connection: past the client's 100, streams were cut and
runs could neither start nor stop (scaling to-do #2). The hub does one `XREAD BLOCK` over every key being followed and
hands each new entry to the listeners that want it, through in-memory queues. However many listeners a process has, it
holds one connection for them.

- **Joining.** A new listener reads what it missed itself, a page at a time, from its own position (its
  `Last-Event-ID`, a snapshot's id). A page that comes back short means it reached the end of the Stream: it joins the
  live feed right there, with no `await` in between, and live entries take over. If the hub had already read past that
  point, the listener reads the gap too, and skips live entries it already has: nothing is missed or sent twice.
- **Waking.** A blocking read lists its keys when it starts. A listener of a key it doesn't list (or the last listener
  leaving one) wakes it by writing to this process's own wake Stream, which every read also lists.
- **Slow listeners.** One that has `QUEUE_SIZE` live entries waiting is cut (`FeedCut`), so it can't hold up the
  others or grow without bound; it follows again from the last entry it got.
- **Failures.** A failed read is tried again after a growing pause, from the same position in every Stream, so
  nothing is lost; the reading task is started again if it ever ends. `close` cuts every listener.
"""

import asyncio
import contextlib
import logging
import random
import re
from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Literal, Self, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from redis.typing import KeyT, StreamIdT

log = logging.getLogger(__name__)

BLOCK_MS = 30_000
"""How long one read waits for a new entry. Long, since an idle server repeats it all day and hosted Redis bills each
read (ADR-030 §6); a new entry, or a listener's wake, ends the wait at once."""
READ_TIMEOUT_SECONDS = BLOCK_MS / 1000 + 10
"""How long the reading client waits on Redis for an answer: well over the block, or a quiet read fails as a timeout."""
COUNT = 500
"""Entries one read takes per Stream at most; the rest come with the next read."""
PAGE = 500
"""Entries a joining listener reads per round while it catches up."""
QUEUE_SIZE = 1_000
"""Live entries a listener may have waiting before it counts as too slow, and is cut."""
MIN_ROUND_SECONDS = 0.02
"""The least time from one read to the next. While entries keep coming, each read takes in what came meanwhile, so
thousands of followed Streams cost at most 50 reads a second (each read lists every key: about 2 ms for 1,000)."""
BACKOFF_SECONDS = (0.1, 5.0)
"""The pause after a failed read: the first one, and the most it doubles up to."""
RESTART_SECONDS = 1.0
"""The pause before the reading task is started again, should it ever end while the hub is open."""
WAKE_KEEP_SECONDS = 3600
"""How long the wake Stream outlives its last wake, so a process that dies leaves it behind for only that long."""

# Stream entry ids: milliseconds, a dash, then a counter, e.g. `1764000000000-0`.
ENTRY_ID = re.compile(r"\d+-\d+")

# One Stream entry as the client returns it (`decode_responses=True`): its id, and its fields as strings.
type StreamEntry = tuple[str, dict[str, str]]

# TS: a Literal type is a union of string literals: `type Ending = "closed" | "cut"`.
# How a feed ends: `closed` on purpose (its Stream will say no more), or `cut` (too slow, or the hub closed).
type Ending = Literal["closed", "cut"]


class FeedCut(Exception):
    """The feed stopped before its Stream ended: its listener fell too far behind, or the server is shutting down.

    Nothing it handed out is lost: follow again from the id of the last entry it gave.
    """


def _order(entry_id: str) -> tuple[int, int]:
    """An entry id as a pair that sorts the way Redis orders ids."""
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)


class Feed:
    """One listener's entries of one Stream, oldest first and each once: the ones it missed, then live ones.

    Iterate it with `async for`. It ends after the entries it already has: with `StopAsyncIteration` once `close`d,
    or with `FeedCut`. Cancelling a wait for the next entry (a timeout around `anext(feed)`) loses no entry.
    """

    def __init__(self, hub: "StreamHub", key: str, after: str) -> None:
        """A feed of `key`'s entries after entry `after`; it reads nothing until it is first iterated."""
        self.key = key
        self._hub = hub
        self.seen = after
        """The newest entry it has taken in, read or handed: a live entry up to here is one it already has."""
        # TS: a deque is an array built for queue use: `popleft()` is `shift()` without copying the rest.
        self._backlog: deque[StreamEntry] = deque()
        self._joined = False
        self._gap_to: str | None = None
        """Set once it joined behind the hub: it reads the Stream up to here itself, then takes live entries."""
        # TS: an asyncio.Queue is an async channel: `put_nowait` pushes, `await get()` waits for the next item.
        self._live: asyncio.Queue[StreamEntry | Ending] = asyncio.Queue()
        self._ending: Ending | None = None
        self._ended = False

    # TS: `__aiter__`/`__anext__` are `[Symbol.asyncIterator]()` and `next()`: what `async for` calls.
    def __aiter__(self) -> Self:
        """The feed is its own iterator."""
        return self

    async def __anext__(self) -> StreamEntry:
        """The next entry, waiting for it if there is none yet."""
        while True:
            if self._backlog:
                return self._backlog.popleft()
            if self._ended:
                if self._ending == "cut":
                    raise FeedCut(f"Stopped following {self.key}: the listener fell behind, or the server is closing.")
                raise StopAsyncIteration
            if not self._joined or self._gap_to is not None:
                await self._read_page()
                continue
            item = await self._live.get()
            if isinstance(item, str):  # an `Ending`, queued after the last live entry
                self._ended = True
            elif _order(item[0]) > _order(self.seen):
                self.seen = item[0]
                return item

    def close(self) -> None:
        """End the feed once it has handed out what it already has: for a Stream that will say no more."""
        self._hub._leave(self)
        self._end("closed")

    async def _read_page(self) -> None:
        """Read the next page after what it has; at the end of the Stream, join the live feed there."""
        page = await self._hub._page(self.key, self.seen)
        # Taken in only once the read is back, so a cancelled read leaves the feed as it was.
        if page:
            self._backlog.extend(page)
            self.seen = page[-1][0]
        if not self._joined:
            if len(page) < PAGE:
                # The end of the Stream as of this read, and no `await` since: live entries take over from here.
                self._joined = True
                if self._ending is None:
                    self._gap_to = self._hub._join(self)
        elif len(page) < PAGE or (self._gap_to is not None and _order(self.seen) >= _order(self._gap_to)):
            self._gap_to = None

    def _take(self, entry: StreamEntry) -> bool:
        """Queue a live entry from the hub; False, and the feed cut, if `QUEUE_SIZE` are waiting already."""
        if self._live.qsize() >= QUEUE_SIZE:
            self._end("cut")
            return False
        self._live.put_nowait(entry)
        return True

    def _end(self, ending: Ending) -> None:
        """End the feed after what it has queued; only the first ending counts."""
        if self._ending is None:
            self._ending = ending
            self._live.put_nowait(ending)


# TS: @dataclass writes the constructor from the annotated fields, like a class with only a `constructor(...)`.
@dataclass
class _Followed:
    """A Stream key the hub reads: how far it has read it, and the feeds it hands the entries to."""

    position: str
    feeds: set[Feed] = field(default_factory=set)


class StreamHub:
    """Follows every Stream key this process listens to with one blocking `XREAD`, and hands out the entries.

    `follow` gives a `Feed`. Open the hub before feeds need live entries, and close it last: closing cuts them all.
    """

    def __init__(self, reader: Redis, commands: Redis, wake_key: str) -> None:
        """`reader` holds the one blocking read (never a client that runs commands, which would wait behind it);
        `commands` reads what joining listeners missed and wakes the read; `wake_key` is a key only this hub uses."""
        self._reader = reader
        self._commands = commands
        self._wake_key = wake_key
        self._wake_seen = "0-0"
        self._followed: dict[str, _Followed] = {}
        self._keys_changed = asyncio.Event()
        self._reading = False
        """A read is waiting on Redis with the keys it listed when it started."""
        self._waking = False
        self._last_read = 0.0
        self.closed = False
        self._task: asyncio.Task[None] | None = None
        self._wakes: set[asyncio.Task[None]] = set()

    @property  # TS: a getter: `hub.listeners`, no call
    def listeners(self) -> int:
        """Feeds getting live entries now."""
        return sum(len(followed.feeds) for followed in self._followed.values())

    def open(self) -> None:
        """Start reading."""
        self._task = asyncio.create_task(self._serve(), name="stream-hub")
        self._task.add_done_callback(self._restart)

    async def close(self) -> None:
        """Stop reading and cut every feed, so its listener follows again on another server; drop the wake Stream."""
        self.closed = True
        tasks = [task for task in (self._task, *self._wakes) if task is not None]
        for task in tasks:
            task.cancel()
        # TS: gather is Promise.all; return_exceptions makes it allSettled, so the cancellations aren't raised.
        await asyncio.gather(*tasks, return_exceptions=True)
        for followed in self._followed.values():
            for feed in followed.feeds:
                feed._end("cut")
        self._followed.clear()
        with contextlib.suppress(RedisError):  # it expires by itself anyway
            await self._commands.delete(self._wake_key)

    # TS: `async with hub:` calls these two, like `await using`: open on the way in, close on the way out.
    async def __aenter__(self) -> Self:
        """Open the hub for the length of an `async with` block."""
        self.open()
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        """Close it when the block ends."""
        await self.close()

    # TS: a @contextmanager function is used as `with hub.follow(...) as feed:`, like `using`: its code after `yield`
    # runs when the block ends, even on an error.
    @contextmanager
    def follow(self, key: str, after: str) -> Generator[Feed]:
        """A feed of the Stream `key`'s entries after entry `after`, for the length of the `with` block.

        Raises `ValueError` if `after` isn't a Stream entry id (`0-0` is the start).
        """
        if not ENTRY_ID.fullmatch(after):
            raise ValueError(f"Not a Stream entry id: {after!r}")
        feed = Feed(self, key, after)
        try:
            yield feed
        finally:
            self._leave(feed)

    async def _page(self, key: str, after: str) -> list[StreamEntry]:
        """Up to `PAGE` entries of `key` after entry `after`, without waiting for new ones."""
        # TS: cast() is `as`: redis-py types replies loosely, since it can't see `decode_responses`.
        reply = cast(list[tuple[str, list[StreamEntry]]], await self._commands.xread({key: after}, count=PAGE))
        return reply[0][1] if reply else []

    def _join(self, feed: Feed) -> str | None:
        """Hand `feed` its key's live entries from now on; where the hub had read up to, if that is past the feed."""
        if self.closed:
            feed._end("cut")
            return None
        followed = self._followed.get(feed.key)
        if followed is None:
            # A key the read doesn't list yet: read it from where the feed is, and wake the read to list it.
            self._followed[feed.key] = _Followed(position=feed.seen, feeds={feed})
            self._changed()
            return None
        followed.feeds.add(feed)
        return followed.position if _order(followed.position) > _order(feed.seen) else None

    def _leave(self, feed: Feed) -> None:
        """Stop handing `feed` entries; a key nobody follows any more leaves the read."""
        followed = self._followed.get(feed.key)
        if followed is None or feed not in followed.feeds:
            return
        followed.feeds.discard(feed)
        if not followed.feeds:
            del self._followed[feed.key]
            self._changed()

    def _changed(self) -> None:
        """The followed keys changed: the next read lists them, and a read already waiting is woken to start over."""
        self._keys_changed.set()
        if self._reading and not self._waking and not self.closed:
            self._waking = True  # one wake per read is enough, however many keys change meanwhile
            task = asyncio.create_task(self._wake(), name="stream-hub:wake")
            self._wakes.add(task)
            task.add_done_callback(self._wakes.discard)

    async def _wake(self) -> None:
        """Write to the wake Stream, which ends the read waiting on it."""
        try:
            async with self._commands.pipeline(transaction=False) as pipe:
                pipe.xadd(self._wake_key, {"wake": "1"}, maxlen=1, approximate=False)
                pipe.expire(self._wake_key, WAKE_KEEP_SECONDS)
                await pipe.execute()
        except RedisError:
            # The read still ends within `BLOCK_MS`; until then, a new listener gets no live entries.
            log.warning("Couldn't wake the stream hub's read; new listeners wait for it to end", exc_info=True)

    async def _serve(self) -> None:
        """Read until cancelled; after a failure, pause (longer each time) and read again from the same positions."""
        failures = 0
        while True:
            try:
                await self._read()
                failures = 0
            except RedisError as exc:
                failures += 1
                log.warning("The stream hub's read failed (%s); trying again", exc)
                await asyncio.sleep(self._pause(failures))
            except Exception:
                # A bug, or a reply it couldn't take: logged in full, then the same as a Redis failure.
                failures += 1
                log.exception("The stream hub's read failed; trying again")
                await asyncio.sleep(self._pause(failures))

    @staticmethod  # TS: a `static` method: it uses nothing of the hub
    def _pause(failures: int) -> float:
        """The pause before the next read after `failures` failed ones in a row: doubling, capped, with jitter."""
        first, most = BACKOFF_SECONDS
        return min(first * 2 ** (failures - 1), most) * random.uniform(0.5, 1)

    def _restart(self, task: asyncio.Task[None]) -> None:
        """The reading task ended while the hub is open (it never returns, so it was cancelled): start it again."""
        if self.closed:
            return
        error = None if task.cancelled() else task.exception()
        log.error("The stream hub stopped reading; starting it again in %ss", RESTART_SECONDS, exc_info=error)
        asyncio.get_running_loop().call_later(RESTART_SECONDS, self._reopen)

    def _reopen(self) -> None:
        """Start reading again after `_restart`'s pause, unless the hub was closed meanwhile."""
        if not self.closed:
            self.open()

    async def _read(self) -> None:
        """One read of every followed Stream, its entries handed out."""
        if not self._followed:
            # Nothing to follow: wait for a listener without asking Redis, so a server with no streams costs nothing.
            self._keys_changed.clear()
            await self._keys_changed.wait()
            return
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0.0, self._last_read + MIN_ROUND_SECONDS - loop.time()))
        if not self._followed:
            return  # everyone left during the pause
        # shortcut: one read lists every followed key, about 2 ms per 1,000 keys; past a few thousand per server,
        # split them over several reading tasks.
        # TS: a dict comprehension is `Object.fromEntries(...)` over a map: each key, and where to read it from.
        positions = {key: followed.position for key, followed in self._followed.items()}
        request: dict[KeyT, StreamIdT] = {**positions, self._wake_key: self._wake_seen}
        self._last_read = loop.time()
        self._reading = True
        try:
            reply = await self._reader.xread(request, count=COUNT, block=BLOCK_MS)
        finally:
            self._reading = self._waking = False
        for key, found in cast(list[tuple[str, list[StreamEntry]]], reply or []):
            if key == self._wake_key:
                self._wake_seen = found[-1][0]
            else:
                self._hand_out(key, positions[key], found)

    def _hand_out(self, key: str, read_from: str, found: list[StreamEntry]) -> None:
        """Give `key`'s feeds the entries read after `read_from`; a feed too far behind is cut and leaves."""
        followed = self._followed.get(key)
        # Left (or left and joined again elsewhere) while the read was out: the next read starts where it is now.
        if followed is None or followed.position != read_from:
            return
        followed.position = found[-1][0]
        for feed in list(followed.feeds):  # a copy: cutting a feed changes the set
            # TS: all(...) over a generator is `every()`: it stops at the first entry the feed couldn't take.
            if not all(feed._take(entry) for entry in found):
                log.info("A listener of %s fell %d entries behind and was cut; it follows again", key, QUEUE_SIZE)
                self._leave(feed)
