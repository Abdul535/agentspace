"""Request budgets per user, counted in Redis, so one person's script can't slow the app for everyone (ADR-085).

Every signed-in request spends a token of one budget: `runs` for a route that starts or steers a model run, `sandbox`
for one that reaches a sandbox or another service on the user's behalf, `cheap` for the rest. A budget is a token
bucket: `burst` requests at once from a full bucket, then one more each time a token comes back, `per_minute` a
minute. Each user's bucket for a budget is one Redis key holding a single number (GCRA), read and written by one
script call per request, and gone once the bucket is full again.

Each server first counts the request in its own memory, the same way: a user over a budget through that server alone
is refused without asking Redis. Redis, asked on the limiter's own connections, then counts what every server let
through. When it can't answer (it failed, or no connection freed up in time), the server's own count stands: the
limit is looser then, never off (ADR-087).
"""

import asyncio
import logging
import math
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

type BudgetName = Literal["cheap", "sandbox", "runs", "todos", "todo_addresses"]
"""What a request spends: see the module's docstring and `spends` in `api/deps.py`. The last two are spent on the to-do
MCP server only, per user and per internet address (`todo_mcp/server.py`, ADR-108)."""

CONNECTIONS = 4
"""The limiter's Redis connections on each server (`limiter_client`), apart from the command client's (ADR-075), so a
flood of requests waits for these and never delays a run's start, Stop or a terminal. Four count about 600 requests a
second from a Redis 6 ms away, more than one API server answers."""
QUEUE_WAIT_SECONDS = 0.1
"""How long a request waits for one of the limiter's connections before it goes ahead on this server's count alone. A
long wait means this server is busy, or a slow Redis holds the connections longer: never that Redis failed."""
REDIS_TIMEOUT_SECONDS = 0.2
"""How long Redis has to count a request once the request holds a connection, before Redis counts as failing. An
answer from Upstash in the same region takes a few milliseconds (ADR-030) and one here about one, so this only runs
out when Redis is in trouble."""
SKIP_SECONDS = 5.0
"""How long a server goes on its own count alone, without asking Redis, after Redis failed to count a request: an
outage costs each server one wait every 5 s, not one per request."""
IN_FLIGHT_PER_USER = 64
"""The most requests of one user a server lets wait for Redis at once; the next is refused at once, asking nothing, so
one user's script can't fill the queue everyone waits in. More than a page sends at once (10-60), so opening a chat
never meets it, however slow Redis is. Measured with Redis 7 ms away: 150 at once from one user (five tabs restored,
over two servers) met none, where a cap of 32 refused 42 of them."""
MEMORY_BUCKETS = 20_000
"""The most buckets a server keeps in memory, about 250 bytes each; past it, the one used longest ago is forgotten,
which gives its user a full bucket on that server."""
REPORT_SECONDS = 60.0
"""The most often refusals, and requests that found no connection free in time, are logged: a count a minute while
they go on, not a line per request."""

# GCRA, a token bucket kept as one number: the moment the user's bucket will be full again. A missing key is a full
# bucket. A request goes through when, with its token taken, the bucket owes at most `burst` tokens; a refusal writes
# nothing. All in whole milliseconds, so the stored number is exact in Lua's doubles.
# KEYS[1]: the user's key for the budget. ARGV: now, the ms one token takes to come back, the burst.
# Returns 0 when the request goes through, else the ms until it would.
GCRA = """
local now = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local burst = tonumber(ARGV[3])
local full_at = math.max(tonumber(redis.call('GET', KEYS[1]) or now), now) + refill
local wait = full_at - now - burst * refill
if wait > 0 then
  return wait
end
redis.call('SET', KEYS[1], full_at, 'PX', full_at - now)
return 0
"""

KEY_LOCKING = "#!lua flags=allow-key-locking\n"
"""Asks Upstash to lock only the script's keys: by default a script there holds one lock over the whole database, so
every request's script would wait for every other's. Redis itself refuses the flag."""


def gcra_script(redis_url: str) -> str:
    """The script for the Redis at `redis_url`: with `KEY_LOCKING` on Upstash, as it is everywhere else."""
    host = urlsplit(redis_url).hostname or ""
    return KEY_LOCKING + GCRA if host.endswith(".upstash.io") else GCRA


def limiter_client(url: str) -> Redis:
    """The limiter's own Redis client, `CONNECTIONS` connections at most, apart from the command client (ADR-087)."""
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=CONNECTIONS,
        # Never waited for in practice: the limiter lets only as many calls at the pool as it has connections.
        timeout=REDIS_TIMEOUT_SECONDS,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    )
    return Redis.from_pool(pool)


# TS: a Pydantic model is like a zod schema and its type in one; `frozen` makes it read-only, like Readonly<T>.
class RateBudget(BaseModel):
    """How fast one user may spend one budget: `burst` requests at once, then `per_minute` a minute."""

    model_config = ConfigDict(frozen=True)

    per_minute: float = Field(gt=0)
    """Requests a minute once the burst is spent: a token comes back every 60 / `per_minute` seconds."""
    burst: int = Field(ge=1)
    """Requests a full bucket lets through at once, such as everything opening a chat asks for."""

    @property  # TS: a getter: `budget.refill_ms`, no call
    def refill_ms(self) -> int:
        """The whole milliseconds a token takes to come back, rounded up so the rate never passes `per_minute`."""
        return max(1, math.ceil(60_000 / self.per_minute))


@dataclass(frozen=True)
class Refusal:
    """A request over its budget: the budget, and the whole seconds until a token is back (at least 1)."""

    budget: BudgetName
    retry_after: int


class MemoryBuckets:
    """Each user's budgets counted in one server's memory, by the same rule as the script in Redis (ADR-087).

    Buckets full again are dropped, longest unused first, and past `limit` the longest unused goes even if not full,
    so memory stays bounded however many users come.
    """

    def __init__(
        self, budgets: Mapping[BudgetName, RateBudget], *, monotonic: Callable[[], float], limit: int = MEMORY_BUCKETS
    ) -> None:
        """Counts `budgets` on the `monotonic` clock, holding at most `limit` buckets."""
        self._budgets = dict(budgets)
        self._monotonic = monotonic
        self._limit = limit
        # TS: a Map that also keeps use order: `move_to_end` puts a bucket last, so the first is the longest unused.
        self._full_at: OrderedDict[tuple[BudgetName, str], int] = OrderedDict()

    def __len__(self) -> int:  # TS: `len(buckets)` calls this, like a `size` getter
        """How many buckets are held: those not full again since their user last took a token."""
        return len(self._full_at)

    def spend(self, user_id: str, budget: BudgetName) -> int:
        """Take a token of the user's `budget`: 0 when the request may go ahead, else the ms until it may."""
        now = int(self._monotonic() * 1000)
        self._forget_full(now)
        rate = self._budgets[budget]
        key = (budget, user_id)
        full_at = max(self._full_at.get(key, now), now) + rate.refill_ms
        wait = full_at - now - rate.burst * rate.refill_ms
        if wait > 0:
            return wait
        self._full_at[key] = full_at
        self._full_at.move_to_end(key)
        if len(self._full_at) > self._limit:
            self._full_at.popitem(last=False)
        return 0

    def give_back(self, user_id: str, budget: BudgetName) -> None:
        """Return the token a request took, when it is refused before Redis counts it."""
        key = (budget, user_id)
        if key in self._full_at:
            self._full_at[key] -= self._budgets[budget].refill_ms

    def _forget_full(self, now: int) -> None:
        """Drop the longest-unused buckets that are full again: an idle user costs no memory."""
        while self._full_at:
            key = next(iter(self._full_at))  # TS: the first key, like `map.keys().next().value`
            if self._full_at[key] > now:
                return
            del self._full_at[key]


class RateLimiter:
    """Counts each user's requests against their budgets: first in this server's memory, then in Redis, which every
    server shares, a script call each on the limiter's own client (ADR-085, ADR-087).

    A request over a budget through this server alone is refused without asking Redis. When Redis can't answer, for
    `SKIP_SECONDS` after it failed or when no connection freed up within `QUEUE_WAIT_SECONDS`, this server's count
    stands. A user with `IN_FLIGHT_PER_USER` requests waiting for Redis has the next one refused at once.
    """

    def __init__(
        self,
        redis: Redis,
        prefix: str,
        budgets: Mapping[BudgetName, RateBudget],
        *,
        redis_url: str = "",
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Counts on `redis`, a client of the limiter's own (`limiter_client`), under `prefix`; `redis_url` says
        whether it is Upstash.

        `clock` is wall time, which every server shares, for the buckets in Redis; `monotonic` times the buckets in
        memory, the skip after a failure and the logs.
        """
        self._redis = redis
        self._prefix = prefix
        self._budgets = dict(budgets)
        self._clock = clock
        self._monotonic = monotonic
        # Sent by its SHA, and loaded again if Redis has forgotten it (a restart): one round trip a request.
        self._gcra = redis.register_script(gcra_script(redis_url))
        # A permit for each of the client's connections: a call holding one finds a connection free at once, so the
        # wait for a permit is the whole wait for the pool, and the time after it is Redis's own.
        self._connection_count = redis.connection_pool.max_connections
        self._permits = asyncio.Semaphore(self._connection_count)
        # TS: like a Map<string, number> of tallies, where a missing key reads as 0 (and isn't added).
        self._in_flight: Counter[str] = Counter()
        self._memory = MemoryBuckets(budgets, monotonic=monotonic)
        self._skip_until = 0.0
        self._refused: Counter[BudgetName] = Counter()
        self._refused_users: Counter[str] = Counter()
        self._refused_at_once = 0
        self._reported_at: float | None = None
        self._full_queue = 0
        self._full_queue_reported_at: float | None = None

    async def spend(self, user_id: str, budget: BudgetName) -> Refusal | None:
        """Take a token of the user's `budget`: None when the request may go ahead, a `Refusal` when it may not."""
        # This server's own count first: whoever is over a budget through this server alone is over it in Redis too.
        wait_ms = self._memory.spend(user_id, budget)
        if wait_ms > 0:
            return self._refuse(user_id, budget, wait_ms)
        if self._skipping():
            return None
        if self._in_flight[user_id] >= IN_FLIGHT_PER_USER:
            self._memory.give_back(user_id, budget)
            self._note(user_id, budget, at_once=True)
            return Refusal(budget, retry_after=1)
        self._in_flight[user_id] += 1
        try:
            redis_wait_ms = await self._ask_redis(user_id, budget)
        finally:
            # Also when the request is cancelled (its browser left), so a user's count never creeps up.
            self._in_flight[user_id] -= 1
            if self._in_flight[user_id] <= 0:
                del self._in_flight[user_id]
        if redis_wait_ms is None or redis_wait_ms <= 0:
            return None  # Redis agrees, or couldn't answer in time: this server's count stands
        # Over the budget with what other servers let through. The token taken here stays taken, so a user Redis was
        # refusing gets no new burst here if Redis goes down; this count is then at most one token ahead of Redis's.
        return self._refuse(user_id, budget, redis_wait_ms)

    async def _ask_redis(self, user_id: str, budget: BudgetName) -> int | None:
        """Take the token in Redis too: 0 when it may go ahead, else the ms until it may; None when Redis couldn't
        answer, because no connection freed up in time or Redis failed."""
        try:
            # TS: `async with` is like `await using`: the timeout lasts the block, and cancels what it awaits.
            async with asyncio.timeout(QUEUE_WAIT_SECONDS):
                await self._permits.acquire()
        except TimeoutError:
            # This server is busy, or a slow Redis holds the connections longer: never a reason to stop asking.
            self._note_full_queue()
            return None
        try:
            # Redis failed while this request waited: don't wait on it again.
            if self._skipping():
                return None
            rate = self._budgets[budget]
            key = f"{self._prefix}rate:{budget}:{user_id}"
            now_ms = int(self._clock() * 1000)
            try:
                # Timed from here, with a connection free: only Redis being slow or down runs it out. A cancelled call
                # drops its connection, so no late answer is read by the next command.
                async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                    return int(await self._gcra(keys=[key], args=[now_ms, rate.refill_ms, rate.burst]))
            except (RedisError, OSError, TimeoutError) as exc:
                self._skip(exc)
                return None
        finally:
            self._permits.release()

    def _refuse(self, user_id: str, budget: BudgetName, wait_ms: int) -> Refusal:
        """The refusal of a request over its budget, counted for the log."""
        self._note(user_id, budget)
        return Refusal(budget, retry_after=max(1, math.ceil(wait_ms / 1000)))

    def _skipping(self) -> bool:
        """Whether Redis failed to count a request within the last `SKIP_SECONDS`."""
        return self._monotonic() < self._skip_until

    def _skip(self, exc: BaseException) -> None:
        """Go on this server's count alone for `SKIP_SECONDS`, and say so once, not for every request already waiting
        on Redis."""
        skipping = self._skipping()
        self._skip_until = self._monotonic() + SKIP_SECONDS
        if not skipping:
            # asyncio's own timeout raises a TimeoutError with no text: say what it means.
            # TS: `isinstance(x, T)` is `x instanceof T`.
            why = f"no answer in {REDIS_TIMEOUT_SECONDS} s" if isinstance(exc, TimeoutError) else type(exc).__name__
            log.warning(
                "Redis couldn't count a request (%s%s): requests go on this server's own count for %.0f s.",
                why,
                f": {exc}" if str(exc) else "",
                SKIP_SECONDS,
            )

    def _note_full_queue(self) -> None:
        """Count a request no connection freed up for in time, logging the count at most once a minute."""
        self._full_queue += 1
        now = self._monotonic()
        if self._full_queue_reported_at is not None and now - self._full_queue_reported_at < REPORT_SECONDS:
            return
        log.warning(
            "%s waited over %.1f s for one of the rate limiter's %d Redis connections%s, so they went on this server's "
            "own count: this server is busy, or Redis is slow.",
            counted(self._full_queue, "request"),
            QUEUE_WAIT_SECONDS,
            self._connection_count,
            since(self._full_queue_reported_at, now),
        )
        self._full_queue = 0
        self._full_queue_reported_at = now

    def _note(self, user_id: str, budget: BudgetName, *, at_once: bool = False) -> None:
        """Count a refusal, logging the count at most once a minute: where a too-tight budget or a flood shows up."""
        self._refused[budget] += 1
        self._refused_users[user_id] += 1
        if at_once:
            self._refused_at_once += 1
        now = self._monotonic()
        # The first refusal after a quiet minute is logged at once, the ones after it with the next minute's.
        if self._reported_at is not None and now - self._reported_at < REPORT_SECONDS:
            return
        by_budget = ", ".join(f"{name} {count:,}" for name, count in self._refused.most_common())
        user, most = self._refused_users.most_common(1)[0]
        at_once_note = (
            f" {self._refused_at_once:,} of them came while {IN_FLIGHT_PER_USER} of their user's waited for Redis."
            if self._refused_at_once
            else ""
        )
        log.warning(
            "Refused %s over a rate limit%s (%s), from %s; the most, %s, from user %s.%s",
            counted(self._refused.total(), "request"),
            since(self._reported_at, now),
            by_budget,
            counted(len(self._refused_users), "user"),
            f"{most:,}",
            user,
            at_once_note,
        )
        self._refused.clear()
        self._refused_users.clear()
        self._refused_at_once = 0
        self._reported_at = now


def since(reported_at: float | None, now: float) -> str:
    """The words for the time since a count was last logged, such as " in the 60 s since the last count"; none for the
    first count."""
    return f" in the {now - reported_at:.0f} s since the last count" if reported_at is not None else ""


def counted(count: int, noun: str) -> str:
    """`count` and `noun`, plural unless the count is one: "1 user", "1,204 users"."""
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"
