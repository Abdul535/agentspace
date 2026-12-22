"""Per-user request budgets (ADR-085, ADR-087): the limiter on the test Redis, its queue for Redis and its buckets in
memory, and the 429 the API answers with."""

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import pytest
from fakes import use_fakes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.exceptions import ResponseError
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_runs import portal, sse_events
from transcript import transcript

from agentspace import rate_limits
from agentspace.ai.providers.fake import FakeProvider, text_reply
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.rate_limits import (
    CONNECTIONS,
    GCRA,
    IN_FLIGHT_PER_USER,
    KEY_LOCKING,
    REDIS_TIMEOUT_SECONDS,
    SKIP_SECONDS,
    BudgetName,
    MemoryBuckets,
    RateBudget,
    RateLimiter,
    Refusal,
    gcra_script,
    limiter_client,
)
from agentspace.session.models import LOCAL_USER_ID

# Slow enough that no token comes back while a test runs: each request past the burst is refused.
NO_REFILL = RateBudget(per_minute=0.001, burst=1)
GENEROUS = RateBudget(per_minute=6_000, burst=1_000)
EVERY_ONE_ONCE: dict[BudgetName, RateBudget] = {"cheap": NO_REFILL, "sandbox": NO_REFILL, "runs": NO_REFILL}


class Clock:
    """A clock the test moves by hand, in seconds: wall time for the buckets, or monotonic time for the skip."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        """Starts at `now`."""
        self.now = now

    def __call__(self) -> float:
        """The current time."""
        return self.now


# TS: a decorator wraps the function below; pytest hands a fixture to every test with a parameter of its name.
@pytest.fixture
async def redis(redis_server: str) -> AsyncIterator[Redis]:
    """The limiter's own client, as the app makes it, on the test Redis."""
    client = limiter_client(redis_server)
    yield client  # TS: the test runs here; what follows is its afterEach
    await client.aclose()


def limiter(redis: Redis, prefix: str, clock: Clock, **budgets: RateBudget) -> RateLimiter:
    """A limiter on `redis` whose budgets are `GENEROUS` unless named, on a clock the test moves: wall time for the
    buckets in Redis and monotonic time for the ones in memory, as both move together."""
    named: dict[BudgetName, RateBudget] = {"cheap": GENEROUS, "sandbox": GENEROUS, "runs": GENEROUS}
    named.update(budgets)  # ty: ignore[no-matching-overload]
    return RateLimiter(redis, prefix, named, clock=clock, monotonic=clock)


@pytest.mark.anyio
async def test_a_burst_goes_through_then_each_request_waits_for_a_token(redis: Redis, redis_prefix: str) -> None:
    """Two at once, then one more every 10 s: a refusal says exactly how long until the next token."""
    clock = Clock()
    limits = limiter(redis, redis_prefix, clock, runs=RateBudget(per_minute=6, burst=2))

    # TS: a list comprehension, like `map`; each `await` ends before the next starts, as in a `for` loop.
    assert [await limits.spend("user-1", "runs") for _ in range(2)] == [None, None]
    assert await limits.spend("user-1", "runs") == Refusal("runs", retry_after=10)
    clock.now += 9.5
    assert await limits.spend("user-1", "runs") == Refusal("runs", retry_after=1)
    clock.now += 0.5
    assert await limits.spend("user-1", "runs") is None
    assert await limits.spend("user-1", "runs") == Refusal("runs", retry_after=10)
    # A full bucket again after the refill time of the whole burst, not just of one token.
    clock.now += 20
    assert [await limits.spend("user-1", "runs") for _ in range(3)] == [None, None, Refusal("runs", 10)]


@pytest.mark.anyio
async def test_budgets_and_users_count_apart(redis: Redis, redis_prefix: str) -> None:
    """One user's spent `runs` leaves their other budgets and everyone else's `runs` alone."""
    limits = limiter(redis, redis_prefix, Clock(), runs=NO_REFILL, cheap=NO_REFILL, sandbox=NO_REFILL)

    assert await limits.spend("user-1", "runs") is None
    assert await limits.spend("user-1", "runs") is not None
    assert await limits.spend("user-1", "cheap") is None
    assert await limits.spend("user-1", "sandbox") is None
    assert await limits.spend("user-2", "runs") is None


@pytest.mark.anyio
async def test_a_bucket_key_lasts_until_the_bucket_is_full_again(redis: Redis, redis_prefix: str) -> None:
    """Each user's key expires on its own once its tokens are all back, so idle users cost no memory."""
    limits = limiter(redis, redis_prefix, Clock(), runs=RateBudget(per_minute=6, burst=3))

    await limits.spend("user-1", "runs")
    await limits.spend("user-1", "runs")
    ttl = await redis.pttl(f"{redis_prefix}rate:runs:user-1")
    assert 19_000 < ttl <= 20_000  # two tokens out, each 10 s to come back
    await limits.spend("user-1", "runs")
    await limits.spend("user-1", "runs")  # refused: it changes nothing
    assert 29_000 < await redis.pttl(f"{redis_prefix}rate:runs:user-1") <= 30_000


@pytest.mark.anyio
async def test_refusals_are_logged_once_a_minute_at_most(
    redis: Redis, redis_prefix: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The first refusal is logged at once; the ones after it come as one count a minute, with the busiest user."""
    since_start = Clock()
    every: dict[BudgetName, RateBudget] = {"cheap": NO_REFILL, "sandbox": NO_REFILL, "runs": NO_REFILL}
    limits = RateLimiter(redis, redis_prefix, every, monotonic=since_start)

    async def spend(user: str, budget: BudgetName, times: int) -> None:
        """Spend `times` tokens of the user's budget; each past the first is refused."""
        for _ in range(times):
            await limits.spend(user, budget)

    with caplog.at_level(logging.WARNING, logger="agentspace.rate_limits"):
        await spend("user-1", "runs", 2)
        # Within the minute: counted, not logged.
        await spend("user-1", "runs", 2)
        await spend("user-2", "runs", 2)
        await spend("user-1", "cheap", 2)
        since_start.now += 60
        await spend("user-1", "runs", 1)
    assert [record.getMessage() for record in caplog.records] == [
        "Refused 1 request over a rate limit (runs 1), from 1 user; the most, 1, from user user-1.",
        "Refused 5 requests over a rate limit in the 60 s since the last count (runs 4, cheap 1), from 2 users; the "
        "most, 4, from user user-1.",
    ]


class SilentRedis:
    """A TCP server that takes connections and never answers: a Redis that hangs."""

    def __init__(self) -> None:
        """Not listening until `start`."""
        self.connections = 0
        self.server: asyncio.Server | None = None
        self.held: list[asyncio.StreamWriter] = []

    async def start(self) -> str:
        """Listen on a free local port; the Redis URL that reaches it."""

        async def hold(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """Count the connection and keep it open, unanswered."""
            self.connections += 1
            self.held.append(writer)

        self.server = await asyncio.start_server(hold, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        return f"redis://127.0.0.1:{port}/0"

    async def stop(self) -> None:
        """Close the held connections and stop listening."""
        for writer in self.held:
            writer.close()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


class SlowRedis:
    """A relay to the test Redis that holds each answer back for `delay` seconds: a Redis far away, or a slow one.
    Stopping it cuts every connection and stops listening: a Redis that went down."""

    def __init__(self, redis_url: str, delay: float) -> None:
        """Not listening until `start`."""
        target = urlsplit(redis_url)
        self._host, self._port = target.hostname or "127.0.0.1", target.port or 6379
        self.delay = delay
        self.connections = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> str:
        """Listen on a free local port; the Redis URL that reaches it."""

        async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """Pass the client's commands on to Redis at once, and Redis's answers back `delay` later."""
            self.connections += 1
            upstream_reader, upstream_writer = await asyncio.open_connection(self._host, self._port)
            self._writers += [writer, upstream_writer]
            # TS: `asyncio.gather` is `Promise.all`.
            await asyncio.gather(copy(reader, upstream_writer, lambda: 0.0), copy(upstream_reader, writer, self.later))

        self._server = await asyncio.start_server(relay, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        return f"redis://127.0.0.1:{port}/0"

    def later(self) -> float:
        """How long an answer is held back now: a test may change `delay` while connections are open."""
        return self.delay

    async def stop(self) -> None:
        """Cut every connection and stop listening."""
        if self._server is not None:
            self._server.close()
        for writer in self._writers:
            writer.close()
        if self._server is not None:
            await self._server.wait_closed()


# TS: `Callable[[], float]` is `() => number`.
async def copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, delay: Callable[[], float]) -> None:
    """Write what `reader` gets to `writer`, each piece `delay()` seconds after it came and in order, until it
    closes."""
    loop = asyncio.get_running_loop()
    pieces: asyncio.Queue[tuple[float, bytes]] = asyncio.Queue()

    async def deliver() -> None:
        """Write each piece once it is due."""
        while True:
            due, piece = await pieces.get()
            await asyncio.sleep(max(0.0, due - loop.time()))
            writer.write(piece)

    # TS: `create_task` starts it now, as calling an async function does; a coroutine alone waits to be awaited.
    delivering = asyncio.create_task(deliver())
    try:
        # TS: `:=` assigns and gives the value, like `while ((piece = await reader.read(n)).length)`.
        while piece := await reader.read(65536):
            pieces.put_nowait((loop.time() + delay(), piece))
    except OSError:
        pass  # the other side cut the connection
    finally:
        delivering.cancel()
        # TS: like `try { await delivering } catch (e) { if (!(e instanceof CancelledError)) throw e }`.
        with contextlib.suppress(asyncio.CancelledError):
            await delivering
        writer.close()


async def open_every_connection(limits: RateLimiter, relay: SlowRedis) -> None:
    """Open all the limiter's connections while the relay answers at once: a new connection's handshake (HELLO,
    maintenance notices, client info) is three round trips before its first command, which a test's delay would
    otherwise time out."""
    delay, relay.delay = relay.delay, 0.0
    await asyncio.gather(*(limits.spend(f"warm-{n}", "cheap") for n in range(2 * CONNECTIONS)))
    assert relay.connections == CONNECTIONS
    relay.delay = delay


def skips(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The warnings that Redis failed and the limiter stopped asking it."""
    return [record.getMessage() for record in caplog.records if "couldn't count" in record.getMessage()]


@pytest.mark.anyio
async def test_a_redis_that_hangs_is_left_alone_while_each_server_counts(caplog: pytest.LogCaptureFixture) -> None:
    """Redis taking a request and never answering: within a fifth of a second the request goes on this server's own
    count, as do the next ones for a while, without asking Redis, which the server says once."""
    silent = SilentRedis()
    url = await silent.start()
    hung = limiter_client(url)
    clock = Clock()
    limits = RateLimiter(hung, "test:", EVERY_ONE_ONCE, monotonic=clock)
    try:
        with caplog.at_level(logging.WARNING, logger="agentspace.rate_limits"):
            started = time.monotonic()
            assert await limits.spend("user-1", "runs") is None  # the bucket in memory starts full
            assert time.monotonic() - started < 0.5
            # Asked no more while it skips: no wait, no new connection, no second warning; memory still counts.
            started = time.monotonic()
            runs, cheap, sandbox = [await limits.spend("user-1", budget) for budget in ("runs", "cheap", "sandbox")]
            assert isinstance(runs, Refusal) and cheap is None and sandbox is None
            assert time.monotonic() - started < 0.05
            assert silent.connections == 1
            clock.now += SKIP_SECONDS
            assert await limits.spend("user-2", "cheap") is None
            assert silent.connections == 2  # it tried Redis again
        said = (
            f"Redis couldn't count a request (no answer in {REDIS_TIMEOUT_SECONDS} s): requests go on this server's "
            f"own count for {SKIP_SECONDS:.0f} s."
        )
        assert skips(caplog) == [said, said]
    finally:
        await hung.aclose()
        await silent.stop()


@pytest.mark.anyio
async def test_a_redis_that_is_down_is_left_alone_at_once(redis_prefix: str) -> None:
    """Nothing listening: the request goes on this server's own count at once, as when Redis hangs."""
    silent = SilentRedis()
    url = await silent.start()
    await silent.stop()  # the port is free again, so nothing answers on it
    down = limiter_client(url)
    try:
        started = time.monotonic()
        limits = RateLimiter(down, redis_prefix, EVERY_ONE_ONCE)
        assert await limits.spend("user-1", "cheap") is None
        assert isinstance(await limits.spend("user-1", "cheap"), Refusal)
        assert time.monotonic() - started < 0.5
    finally:
        await down.aclose()


@pytest.mark.anyio
async def test_once_redis_is_down_memory_goes_on_from_where_redis_left_off(
    redis_server: str, redis_prefix: str
) -> None:
    """Redis gone mid-way: every budget is counted in this server's memory, which already holds the tokens this server
    handed out while Redis counted, so a user who spent their burst gets no new one, and tokens still come back."""
    relay = SlowRedis(redis_server, delay=0.0)
    client = limiter_client(await relay.start())
    clock = Clock()
    limits = limiter(client, redis_prefix, clock, runs=RateBudget(per_minute=6, burst=2))
    try:
        assert [await limits.spend("user-1", "runs") for _ in range(2)] == [None, None]  # counted in Redis
        await relay.stop()
        assert await limits.spend("user-1", "runs") == Refusal("runs", retry_after=10)
        assert await limits.spend("user-2", "runs") is None
        assert await limits.spend("user-1", "cheap") is None
        clock.now += 10
        assert await limits.spend("user-1", "runs") is None  # a token came back
        assert await limits.spend("user-1", "runs") == Refusal("runs", retry_after=10)
    finally:
        await client.aclose()
        await relay.stop()


@pytest.mark.anyio
async def test_a_user_redis_refuses_gets_no_new_burst_once_redis_is_down(
    redis: Redis, redis_server: str, redis_prefix: str
) -> None:
    """A user who spent their burst through another server is refused here by Redis, and those requests still took
    their tokens here: once Redis goes down, this server goes on refusing them, then lets one through per token."""
    relay = SlowRedis(redis_server, delay=0.0)
    client = limiter_client(await relay.start())
    clock = Clock()
    limits = limiter(client, redis_prefix, clock, runs=RateBudget(per_minute=6, burst=3))
    other_server = limiter(redis, redis_prefix, clock, runs=RateBudget(per_minute=6, burst=3))
    try:
        assert [await other_server.spend("user-1", "runs") for _ in range(3)] == [None] * 3
        assert [await limits.spend("user-1", "runs") for _ in range(3)] == [Refusal("runs", retry_after=10)] * 3
        await relay.stop()
        assert await limits.spend("user-1", "runs") == Refusal("runs", retry_after=10)
        clock.now += 10
        assert await limits.spend("user-1", "runs") is None
        assert await limits.spend("user-1", "runs") == Refusal("runs", retry_after=10)
    finally:
        await client.aclose()
        await relay.stop()


@pytest.mark.anyio
async def test_a_flood_queued_for_a_slow_redis_never_switches_the_limits_off(
    redis: Redis, redis_server: str, redis_prefix: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Redis 30 ms away and one user's 100 requests at once: past `IN_FLIGHT_PER_USER` they are refused at once, the
    rest wait their turn, and those that wait too long go on this server's count. Redis is still asked for everyone,
    as a token spent through another server shows."""
    slow = SlowRedis(redis_server, delay=0.03)
    client = limiter_client(await slow.start())
    budgets: dict[BudgetName, RateBudget] = {"cheap": GENEROUS, "sandbox": GENEROUS, "runs": NO_REFILL}
    limits = RateLimiter(client, redis_prefix, budgets)
    other_server = RateLimiter(redis, redis_prefix, budgets)
    try:
        await open_every_connection(limits, slow)
        with caplog.at_level(logging.WARNING, logger="agentspace.rate_limits"):
            flood = await asyncio.gather(*(limits.spend("flooder", "cheap") for _ in range(100)))
            assert await other_server.spend("person", "runs") is None
            # This server never saw the person's token: only Redis can refuse their next request.
            assert isinstance(await limits.spend("person", "runs"), Refusal)
        assert flood.count(Refusal("cheap", retry_after=1)) == 100 - IN_FLIGHT_PER_USER
        assert flood.count(None) == IN_FLIGHT_PER_USER
        assert slow.connections == CONNECTIONS
        assert skips(caplog) == []
        [queue_full] = [record.getMessage() for record in caplog.records if "waited over" in record.getMessage()]
        assert queue_full.endswith("so they went on this server's own count: this server is busy, or Redis is slow.")
    finally:
        await client.aclose()
        await slow.stop()


@pytest.mark.anyio
async def test_redis_is_timed_from_when_a_request_holds_a_connection(
    redis: Redis,
    redis_server: str,
    redis_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Twice as many requests at once as connections, each answer 120 ms away: the second half waits a whole answer for
    a connection, then takes another, more than `REDIS_TIMEOUT_SECONDS` in all. Only the answer counts against Redis,
    so none is taken for Redis failing, and every one is counted there."""
    monkeypatch.setattr(rate_limits, "QUEUE_WAIT_SECONDS", 1.0)  # long enough that every request waits its turn
    slow = SlowRedis(redis_server, delay=0.12)
    client = limiter_client(await slow.start())
    limits = RateLimiter(client, redis_prefix, EVERY_ONE_ONCE)
    other_server = RateLimiter(redis, redis_prefix, EVERY_ONE_ONCE)
    users = [f"user-{n}" for n in range(2 * CONNECTIONS)]
    try:
        await open_every_connection(limits, slow)
        with caplog.at_level(logging.WARNING, logger="agentspace.rate_limits"):
            started = time.monotonic()
            assert await asyncio.gather(*(limits.spend(user, "runs") for user in users)) == [None] * len(users)
            assert time.monotonic() - started > REDIS_TIMEOUT_SECONDS
        assert skips(caplog) == []
        # Every token was taken in Redis, where any server sees it.
        for user in users:
            assert isinstance(await other_server.spend(user, "runs"), Refusal), user
    finally:
        await client.aclose()
        await slow.stop()


@pytest.mark.anyio
async def test_a_user_past_their_requests_at_once_is_refused_without_asking_redis(
    redis_server: str, redis_prefix: str, caplog: pytest.LogCaptureFixture
) -> None:
    """With `IN_FLIGHT_PER_USER` of a user's requests waiting for Redis, their next is refused before anything is sent,
    while another user's goes ahead; the count frees up as theirs end, cancelled ones too."""
    slow = SlowRedis(redis_server, delay=0.05)
    client = limiter_client(await slow.start())
    every: dict[BudgetName, RateBudget] = {"cheap": GENEROUS, "sandbox": GENEROUS, "runs": GENEROUS}
    limits = RateLimiter(client, redis_prefix, every)
    try:
        await open_every_connection(limits, slow)
        with caplog.at_level(logging.WARNING, logger="agentspace.rate_limits"):
            waiting = [asyncio.create_task(limits.spend("flooder", "cheap")) for _ in range(IN_FLIGHT_PER_USER)]
            await asyncio.sleep(0)  # each has started, and waits for a connection or an answer
            started = time.monotonic()
            assert await limits.spend("flooder", "cheap") == Refusal("cheap", retry_after=1)
            assert time.monotonic() - started < slow.delay  # refused before any answer could come
            person = asyncio.create_task(limits.spend("person", "cheap"))
            assert await asyncio.gather(*waiting) == [None] * IN_FLIGHT_PER_USER
            assert await person is None
            assert await limits.spend("flooder", "cheap") is None  # theirs ended: room again
            # Requests cancelled while they wait (their browser left) give their places back too.
            waiting = [asyncio.create_task(limits.spend("flooder", "cheap")) for _ in range(IN_FLIGHT_PER_USER)]
            await asyncio.sleep(0.01)
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
            assert all(task.cancelled() for task in waiting)
            slow.delay = 0.0  # those cancelled mid-answer dropped their connections: the new ones handshake at once
            assert await limits.spend("flooder", "cheap") is None
        assert skips(caplog) == []
        refused = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Refused")]
        assert refused == [
            "Refused 1 request over a rate limit (cheap 1), from 1 user; the most, 1, from user flooder. 1 of them "
            f"came while {IN_FLIGHT_PER_USER} of their user's waited for Redis."
        ]
    finally:
        await client.aclose()
        await slow.stop()


def test_memory_buckets_forget_idle_users_and_stay_bounded() -> None:
    """A bucket is dropped once it is full again, and past the limit the longest unused goes first: memory stays
    bounded however many users come and go."""
    clock = Clock()
    every: dict[BudgetName, RateBudget] = {"cheap": RateBudget(per_minute=60, burst=10), "sandbox": GENEROUS}
    buckets = MemoryBuckets(every, monotonic=clock, limit=1_000)
    for n in range(500):
        assert buckets.spend(f"user-{n}", "cheap") == 0
    assert len(buckets) == 500
    clock.now += 1  # each took one token, back after a second
    assert buckets.spend("user-new", "cheap") == 0
    assert len(buckets) == 1
    for n in range(5_000):
        buckets.spend(f"user-{n}", "cheap")
    assert len(buckets) == 1_000
    # The longest unused went: the newest user still owes the token they took, the oldest has a full bucket again.
    assert [buckets.spend("user-4999", "cheap") for _ in range(10)][-1] > 0
    assert [buckets.spend("user-0", "cheap") for _ in range(10)][-1] == 0


@pytest.mark.anyio
async def test_only_upstash_gets_the_key_locking_flag(redis: Redis, redis_prefix: str) -> None:
    """Upstash runs a script under one lock for the whole database unless it asks for its keys' locks only; Redis
    itself refuses that flag, so only an Upstash URL gets it."""
    upstash = gcra_script("rediss://default:secret@eu1-tidy-owl-12345.upstash.io:6379")
    assert upstash == KEY_LOCKING + GCRA and upstash.startswith("#!lua flags=allow-key-locking\n")
    assert gcra_script("redis://127.0.0.1:55379/0") == GCRA
    assert gcra_script("rediss://redis.example.com:6380") == GCRA
    with pytest.raises(ResponseError):
        await redis.eval(upstash, 1, f"{redis_prefix}rate:check", 0, 1000, 1)


def budgets(**named: RateBudget) -> dict[str, RateBudget]:
    """Settings for each budget named, `GENEROUS` for the others."""
    return {f"rate_limit_{name}": named.get(name, GENEROUS) for name in ("cheap", "sandbox", "runs")}


@pytest.fixture
def fake() -> FakeProvider:
    """Replies `ok` to as many prompts as a test sends."""
    return FakeProvider([text_reply("ok") for _ in range(10)])


def app_client(tmp_path: Path, fake: FakeProvider, **settings: object) -> TestClient:
    """The app in local mode with these settings and the fake model."""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, **settings))  # ty: ignore[invalid-argument-type]
    use_fakes(app, provider=fake)
    return TestClient(app)


def test_a_spent_budget_is_a_429_with_retry_after_and_nothing_queued(tmp_path: Path, fake: FakeProvider) -> None:
    """The prompt over the `runs` budget is refused before it is saved or queued; Stop, a cheap route, still works."""
    with app_client(tmp_path, fake, **budgets(runs=RateBudget(per_minute=1, burst=1))) as client:
        first, second = (client.post("/sessions", json={}).json()["id"] for _ in range(2))
        sent = client.post(f"/sessions/{first}/messages", json={"content": "hi"})
        assert sent.status_code == 200 and sse_events(sent.text)[-1]["type"] == "agent_end"

        refused = client.post(f"/sessions/{second}/messages", json={"content": "hi again"})

        assert refused.status_code == 429
        wait = int(refused.headers["retry-after"])
        assert 55 <= wait <= 60
        assert refused.json()["detail"] == {
            "code": "rate_limited",
            "message": f"Too many requests: try again in {wait} s.",
            "retry_after": wait,
            "budget": "runs",
        }
        assert transcript(client, second) == []
        assert client.post(f"/sessions/{second}/abort").status_code == 409  # nothing to stop, but not refused


def test_a_refused_request_goes_through_once_its_token_is_back(tmp_path: Path, fake: FakeProvider) -> None:
    """One token every half second: the next request after the wait goes through."""
    with app_client(tmp_path, fake, **budgets(cheap=RateBudget(per_minute=120, burst=1))) as client:
        assert client.get("/sessions").status_code == 200
        refused = client.get("/sessions")
        assert refused.status_code == 429 and refused.headers["retry-after"] == "1"  # whole seconds, rounded up
        time.sleep(0.6)
        assert client.get("/sessions").status_code == 200


def test_a_stream_spends_one_token_however_long_it_streams(tmp_path: Path, fake: FakeProvider) -> None:
    """A run's many events come over one request: it counts once, on the way in."""
    with app_client(tmp_path, fake, **budgets(runs=RateBudget(per_minute=0.001, burst=2))) as client:
        chats = [client.post("/sessions", json={}).json()["id"] for _ in range(3)]
        streamed = client.post(f"/sessions/{chats[0]}/messages", json={"content": "hi"})
        assert len(sse_events(streamed.text)) > 2
        assert client.post(f"/sessions/{chats[1]}/messages", json={"content": "hi"}).status_code == 200
        assert client.post(f"/sessions/{chats[2]}/messages", json={"content": "hi"}).status_code == 429


def test_one_users_spent_budget_leaves_another_user_alone(tmp_path: Path, fake: FakeProvider) -> None:
    """Budgets go by the signed-in user, never by address: two people behind the same proxy count apart."""
    settings = Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL, rate_limit_cheap=NO_REFILL)
    app = create_app(settings)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    use_fakes(app, provider=fake)
    one, two = auth(make_token(sub="user-1")), auth(make_token(sub="user-2"))
    with TestClient(app) as client:
        assert client.get("/sessions", headers=one).status_code == 200
        assert client.get("/sessions", headers=one).status_code == 429
        assert client.get("/sessions", headers=two).status_code == 200
        # No token is no user: the sign-in check answers first, and spends nothing.
        assert client.get("/sessions").status_code == 401


def test_a_full_command_pool_never_switches_the_limits_off(
    tmp_path: Path, fake: FakeProvider, redis_server: str, redis_prefix: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Every command connection busy (a burst of run starts, Stops, terminals): one user's requests are still counted
    in Redis, on the limiter's own connections, one burst and then refused. Before, the limiter waited for a command
    connection, took the wait for Redis failing and let every request through uncounted."""
    with app_client(tmp_path, fake, **budgets(cheap=NO_REFILL)) as client, caplog.at_level(logging.WARNING):
        app = cast(FastAPI, client.app)
        commands: Redis = app.state.services.redis
        hold = f"{redis_prefix}hold"
        # Each blocking pop holds one of the command client's connections until something is pushed.
        held = [
            portal(client).start_task_soon(commands.blpop, [hold], 5)
            for _ in range(commands.connection_pool.max_connections)
        ]
        try:
            while portal(client).call(commands.connection_pool.can_get_connection):
                time.sleep(0.01)
            answers = [client.get("/sessions").status_code for _ in range(5)]
        finally:
            SyncRedis.from_url(redis_server).lpush(hold, *["go"] * len(held))
            for pop in held:
                pop.result(timeout=5)
        assert answers == [200, 429, 429, 429, 429]
        assert SyncRedis.from_url(redis_server).exists(f"{redis_prefix}rate:cheap:{LOCAL_USER_ID}")
        assert skips(caplog) == []


def test_rate_limits_can_be_turned_off(tmp_path: Path, fake: FakeProvider) -> None:
    """With them off, nothing counts and nothing is refused."""
    with app_client(tmp_path, fake, enable_rate_limits=False, **budgets(cheap=NO_REFILL)) as client:
        assert [client.get("/sessions").status_code for _ in range(3)] == [200, 200, 200]


# The one route in the schema open without a sign-in; the sign-in callback and the terminal socket aren't in it.
OPEN = {"/health"}


def test_every_signed_in_route_spends_a_budget(tmp_path: Path, fake: FakeProvider) -> None:
    """With every budget spent, every route the schema lists is refused, before its own checks run (a made-up id, a
    missing body), each with the budget it spends: a route added without a budget fails here."""
    with app_client(tmp_path, fake, **budgets(cheap=NO_REFILL, sandbox=NO_REFILL, runs=NO_REFILL)) as client:
        app = cast(FastAPI, client.app)
        limits: RateLimiter = app.state.rate_limiter
        for budget in ("cheap", "sandbox", "runs"):
            assert portal(client).call(limits.spend, LOCAL_USER_ID, budget) is None
        spent: dict[str, str] = {}
        for path, operations in app.openapi()["paths"].items():
            if path in OPEN:
                continue
            url = re.sub(r"\{[^}]+\}", "x", path)
            for method in operations:
                answer = client.request(method.upper(), url, json={})
                assert answer.status_code == 429, f"{method.upper()} {path}: {answer.status_code} {answer.text}"
                spent[f"{method.upper()} {path}"] = answer.json()["detail"]["budget"]
        assert client.get("/health").status_code == 200
    # Stop must work while runs are refused; what starts a run, or reaches a sandbox, spends its own budget.
    assert spent["POST /sessions/{session_id}/abort"] == "cheap"
    assert spent["POST /sessions/{session_id}/tasks/{task_id}/stop"] == "cheap"
    assert spent["GET /sessions/status"] == "cheap"
    for route in (
        "POST /sessions/{session_id}/messages",
        "POST /sessions/{session_id}/steer",
        "POST /sessions/{session_id}/approvals/{tool_call_id}",
        "POST /sessions/{session_id}/branches",
        "POST /sessions/{session_id}/snapshots/{snapshot_id}/undo",
    ):
        assert spent[route] == "runs", route
    for route in ("GET /sessions/{session_id}/files", "POST /sessions/{session_id}/terminal"):
        assert spent[route] == "sandbox", route


@pytest.fixture
def no_redis_limits(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    """The app with a limiter whose Redis is gone (its port closed), each budget one request."""
    with app_client(tmp_path, fake, **budgets(cheap=NO_REFILL)) as client:
        dead = limiter_client("redis://127.0.0.1:1/0")
        cast(FastAPI, client.app).state.rate_limiter = RateLimiter(dead, "test:", EVERY_ONE_ONCE)
        yield client
        portal(client).call(dead.aclose)


def test_the_api_answers_and_still_limits_when_the_limiter_cant_reach_redis(no_redis_limits: TestClient) -> None:
    """A Redis the limiter can't reach costs no request its budget allows: the server counts them in its memory, and
    refuses past the budget there."""
    assert [no_redis_limits.get("/sessions").status_code for _ in range(3)] == [200, 429, 429]
