"""The stream hub (ADR-075): a process's listeners share one blocking Redis read, and each gets every entry of its
Stream once and in order, whenever it joins, whatever the others do."""

import asyncio
import contextlib
import os
import random
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.typing import KeyT, StreamIdT

import agentspace.stream_hub
from agentspace.services import command_client
from agentspace.stream_hub import READ_TIMEOUT_SECONDS, Feed, FeedCut, StreamHub


class Reader:
    """The hub's blocking client on one connection only; it keeps the keys of each read, and fails reads on cue."""

    def __init__(self, real: Redis) -> None:
        """Wrap the real client; no read fails until told to."""
        self.real = real
        self.reads: list[list[KeyT]] = []
        """The keys each read listed, oldest first."""
        self.failures = 0
        """Reads still to fail, as if Redis went away."""
        self.failed = asyncio.Event()
        self.stray_cancels = 0
        """Reads still to end in a cancellation nobody asked for, which ends the hub's reading task."""

    async def xread(self, streams: dict[KeyT, StreamIdT], **options: Any) -> Any:
        """A real read, unless one is due to fail."""
        self.reads.append(list(streams))
        if self.stray_cancels:
            self.stray_cancels -= 1
            raise asyncio.CancelledError
        if self.failures:
            self.failures -= 1
            self.failed.set()
            raise RedisConnectionError("Connection reset by peer")
        return await self.real.xread(streams, **options)


class SlowReplies:
    """The hub's command client, but each catch-up read's reply takes `delay` seconds longer to arrive."""

    def __init__(self, real: Redis, delay: float) -> None:
        """Wrap the real client."""
        self.real = real
        self.delay = delay

    async def xread(self, streams: dict[KeyT, StreamIdT], **options: Any) -> Any:
        """The real read; the hub may read ahead meanwhile, as when a reply is slow on the network."""
        reply = await self.real.xread(streams, **options)
        await asyncio.sleep(self.delay)
        return reply

    # TS: `__getattr__` runs for attributes the class doesn't have, like a Proxy's `get` trap.
    def __getattr__(self, name: str) -> Any:
        """Every other command as is."""
        return getattr(self.real, name)


# TS: an @asynccontextmanager function is used as `async with running_hub() as (...)`; the code after its `yield`
# runs when the block ends, like a `finally`.
@asynccontextmanager
async def running_hub(catch_up_delay: float = 0) -> AsyncGenerator[tuple[StreamHub, Redis, Reader]]:
    """An open hub on the test Redis, a client to write Streams with, and the hub's reader; all closed at the end."""
    url = os.environ["AGENTSPACE_REDIS_URL"]
    commands = command_client(url, max_connections=3)
    # One connection: a hub that needed a second one to serve its listeners would fail.
    blocking = Redis.from_url(url, decode_responses=True, socket_timeout=READ_TIMEOUT_SECONDS, max_connections=1)
    reader = Reader(blocking)
    # TS: cast() is `as Redis`: the fakes have the methods the hub calls.
    hub_commands = cast(Redis, SlowReplies(commands, catch_up_delay)) if catch_up_delay else commands
    try:
        async with StreamHub(cast(Redis, reader), hub_commands, wake_key=key("wake")) as hub:
            yield hub, commands, reader
    finally:
        await blocking.aclose()
        await commands.aclose()


def key(name: str) -> str:
    """A Redis key of this test's own, deleted after it."""
    return os.environ["AGENTSPACE_REDIS_PREFIX"] + name


async def add(redis: Redis, stream: str, n: int) -> str:
    """Add entry number `n` to the Stream; its id."""
    return cast(str, await redis.xadd(stream, {"n": str(n)}))


async def take(feed: Feed, count: int) -> list[str]:
    """The ids of the feed's next `count` entries; fails if they don't all come within 5 s."""
    async with asyncio.timeout(5):
        return [(await anext(feed))[0] for _ in range(count)]


async def until(condition: Callable[[], bool]) -> None:
    """Wait until the condition holds, failing after 5 s."""
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_a_listener_gets_what_it_missed_then_live_entries_each_once_in_order() -> None:
    async with running_hub() as (hub, redis, _):
        stream = key("events")
        old = [await add(redis, stream, n) for n in range(3)]
        with hub.follow(stream, "0-0") as feed:
            assert await take(feed, 3) == old
            new = [await add(redis, stream, n) for n in range(3, 5)]
            assert await take(feed, 2) == new
        # From an id in the middle, as a client's `Last-Event-ID`: only what came after it.
        with hub.follow(stream, old[1]) as feed:
            assert await take(feed, 3) == [old[2], *new]


@pytest.mark.anyio
async def test_listeners_joining_while_entries_pour_in_miss_none_and_get_none_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Small pages that come back late, so the hub reads ahead while listeners catch up: the gaps a join must close.
    monkeypatch.setattr(agentspace.stream_hub, "PAGE", 20)
    pick = random.Random(7)
    total = 400
    async with running_hub(catch_up_delay=0.03) as (hub, redis, _):
        stream = key("events")
        written: list[str] = []

        async def write() -> None:
            """Add the entries one by one, as a run does."""
            for n in range(total):
                written.append(await add(redis, stream, n))
                await asyncio.sleep(0.001)

        async def listen(delay: float, from_start: bool) -> tuple[str, list[str]]:
            """Join after `delay` from the start or from the newest entry, and read until the last one."""
            await asyncio.sleep(delay)
            after = written[-1] if written and not from_start else "0-0"
            got: list[str] = []
            with hub.follow(stream, after) as feed:
                async for entry_id, fields in feed:
                    got.append(entry_id)
                    if fields["n"] == str(total - 1):
                        return after, got
            raise AssertionError("the feed ended early")

        writer = asyncio.create_task(write())
        listeners = [listen(pick.uniform(0, 0.5), n % 2 == 0) for n in range(40)]
        async with asyncio.timeout(20):
            results = await asyncio.gather(*listeners)
        await writer

    for after, got in results:
        start = 0 if after == "0-0" else written.index(after) + 1
        assert got == written[start:]


@pytest.mark.anyio
async def test_a_listener_of_a_new_stream_gets_its_entries_at_once_though_a_read_is_waiting() -> None:
    # The hub's read waits up to `BLOCK_MS` (30 s) on the Streams it listed when it started: a new one wakes it.
    async with running_hub() as (hub, redis, reader):
        with hub.follow(key("first"), "0-0") as first:
            waiting = asyncio.create_task(take(first, 1))
            await until(lambda: hub.listeners == 1 and len(reader.reads) > 0)
            second = key("second")
            with hub.follow(second, "0-0") as feed:
                reading = asyncio.create_task(take(feed, 1))
                await until(lambda: hub.listeners == 2)
                written = await add(redis, second, 1)
                async with asyncio.timeout(1):
                    assert await reading == [written]
            waiting.cancel()


@pytest.mark.anyio
async def test_a_stream_nobody_follows_any_more_leaves_the_read() -> None:
    async with running_hub() as (hub, _, reader):
        kept, gone = key("kept"), key("gone")
        with hub.follow(kept, "0-0") as feed:
            reading = asyncio.create_task(take(feed, 1))
            with hub.follow(gone, "0-0") as leaving:
                waiting = asyncio.create_task(take(leaving, 1))
                await until(lambda: bool(reader.reads) and gone in reader.reads[-1])
                waiting.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiting
            # Its last listener left: the waiting read is woken, and the next one lists only the Stream still followed.
            await until(lambda: gone not in reader.reads[-1])
            assert kept in reader.reads[-1] and hub.listeners == 1
            reading.cancel()


@pytest.mark.anyio
async def test_a_listener_that_falls_behind_is_cut_without_holding_up_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agentspace.stream_hub, "QUEUE_SIZE", 5)
    async with running_hub() as (hub, redis, _):
        stream = key("events")
        with hub.follow(stream, "0-0") as slow, hub.follow(stream, "0-0") as fast:
            first = await add(redis, stream, 0)
            assert await take(slow, 1) == [first] and await take(fast, 1) == [first]
            # The slow one stops reading; the fast one keeps up, one entry per read.
            keeping_up = asyncio.create_task(take(fast, 20))
            later = []
            for n in range(1, 21):
                later.append(await add(redis, stream, n))
                await asyncio.sleep(0.03)
            assert await keeping_up == later
            assert hub.listeners == 1  # the slow one was dropped

            got: list[str] = []
            with pytest.raises(FeedCut):
                async for entry_id, _ in slow:
                    got.append(entry_id)
            assert got == later[:5]  # what it had waiting, then the cut
        # It follows again from the last entry it got, and misses nothing.
        with hub.follow(stream, got[-1]) as again:
            assert await take(again, 15) == later[5:]


@pytest.mark.anyio
async def test_a_failed_read_is_tried_again_from_where_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    # A pause long enough that the entries below are written while the hub waits to try again.
    monkeypatch.setattr(agentspace.stream_hub, "BACKOFF_SECONDS", (0.2, 0.5))
    async with running_hub() as (hub, redis, reader):
        stream = key("events")
        with hub.follow(stream, "0-0") as feed:
            reading = asyncio.create_task(take(feed, 3))
            await until(lambda: hub.listeners == 1)
            reader.failures = 1  # the read after the one waiting now
            written = [await add(redis, stream, 1)]
            await asyncio.wait_for(reader.failed.wait(), 5)
            written += [await add(redis, stream, n) for n in (2, 3)]
            assert await reading == written


@pytest.mark.anyio
async def test_the_hub_reads_again_if_its_reading_task_dies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agentspace.stream_hub, "RESTART_SECONDS", 0.01)
    async with running_hub() as (hub, redis, reader):
        stream = key("events")
        with hub.follow(stream, "0-0") as feed:
            reading = asyncio.create_task(take(feed, 2))
            await until(lambda: hub.listeners == 1)
            reader.stray_cancels = 1  # the read after the one waiting now ends the reading task
            written = [await add(redis, stream, 1)]
            await until(lambda: reader.stray_cancels == 0)
            written.append(await add(redis, stream, 2))
            assert await reading == written


@pytest.mark.anyio
async def test_closing_the_hub_cuts_every_listener_so_it_follows_again_elsewhere() -> None:
    async with running_hub() as (hub, redis, _):
        stream = key("events")
        first = await add(redis, stream, 0)
        with hub.follow(stream, "0-0") as feed:
            assert await take(feed, 1) == [first]
            waiting = asyncio.create_task(take(feed, 1))
            await asyncio.sleep(0.05)
            await hub.close()
            with pytest.raises(FeedCut):
                await waiting
        # One that starts afterwards gets what the Stream already has, then is cut too.
        with hub.follow(stream, "0-0") as late:
            assert await take(late, 1) == [first]
            with pytest.raises(FeedCut):
                await take(late, 1)


@pytest.mark.anyio
async def test_a_closed_feed_ends_after_the_entries_it_already_has() -> None:
    async with running_hub() as (hub, redis, _):
        stream = key("events")
        written = [await add(redis, stream, n) for n in range(3)]
        with hub.follow(stream, "0-0") as feed:
            assert await take(feed, 1) == written[:1]
            feed.close()
            await add(redis, stream, 3)
            # TS: an `async for` inside brackets collects an async iterator, like `await Array.fromAsync(feed)`.
            assert [entry_id async for entry_id, _ in feed] == written[1:]


@pytest.mark.anyio
async def test_a_wait_cut_short_by_a_timeout_loses_no_entry() -> None:
    # Servers wait for the next entry with a timeout (to renew a key, to check a Stream still exists).
    async with running_hub() as (hub, redis, _):
        stream = key("events")

        async def write() -> list[str]:
            """Thirty entries, a little apart."""
            ids = []
            for n in range(30):
                ids.append(await add(redis, stream, n))
                await asyncio.sleep(0.005)
            return ids

        with hub.follow(stream, "0-0") as feed:
            writer = asyncio.create_task(write())
            got: list[str] = []
            async with asyncio.timeout(10):
                while len(got) < 30:
                    # Shorter than the gap between entries, so many waits end in the timeout.
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(0.002):
                            got.append((await anext(feed))[0])
            assert got == await writer


@pytest.mark.anyio
async def test_hundreds_of_listeners_share_one_connection() -> None:
    # `running_hub`'s reader has one connection: the hub reads every Stream of all 300 listeners with it.
    async with running_hub() as (hub, redis, _):
        streams = [key(f"stream:{n}") for n in range(300)]
        # TS: ExitStack enters several `with` blocks and exits them all, like a list of disposables.
        with contextlib.ExitStack() as stack:
            feeds = [stack.enter_context(hub.follow(stream, "0-0")) for stream in streams]
            readers = [asyncio.create_task(take(feed, 1)) for feed in feeds]
            await until(lambda: hub.listeners == 300)
            written = [await add(redis, stream, 1) for stream in streams]
            assert await asyncio.gather(*readers) == [[entry_id] for entry_id in written]
