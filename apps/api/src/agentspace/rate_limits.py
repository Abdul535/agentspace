"""Request budgets per user, counted in Redis, so one person's script can't slow the app for everyone (ADR-085).

Every signed-in request spends a token of one budget: `runs` for a route that starts or steers a model run, `sandbox`
for one that reaches a sandbox or another service on the user's behalf, `cheap` for the rest. A budget is a token
bucket: `burst` requests at once from a full bucket, then one more each time a token comes back, `per_minute` a
minute. Each user's bucket for a budget is one Redis key holding a single number (GCRA), read and written by one
script call per request, and gone once the bucket is full again.
"""

import asyncio
import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

type BudgetName = Literal["cheap", "sandbox", "runs"]
"""What a request spends: see the module's docstring and `spends` in `api/deps.py`."""

REDIS_TIMEOUT_SECONDS = 0.2
"""How long a request waits for Redis to count it before going ahead uncounted. An answer from Upstash in the same
region takes a few milliseconds (ADR-030) and one here about one, so this only runs out when Redis is in trouble, and a
request never feels it."""
SKIP_SECONDS = 5.0
"""How long requests go ahead uncounted, without asking Redis, after it failed to count one: an outage costs each
server one wait every 5 s, not one per request."""
REPORT_SECONDS = 60.0
"""The most often refusals are logged: a count a minute while they go on, not a line per refused request."""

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


class RateLimiter:
    """Counts each user's requests against their budgets in Redis, a script call each.

    Every budget fails open: a request Redis can't count within `REDIS_TIMEOUT_SECONDS` goes ahead, and so do the
    requests of the next `SKIP_SECONDS`, uncounted (ADR-085 §4).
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
        """Counts on `redis` (the command client, ADR-075) under `prefix`; `redis_url` says whether it is Upstash.

        `clock` is wall time, which every server shares, for the buckets; `monotonic` times the skip after a failure.
        """
        self._redis = redis
        self._prefix = prefix
        self._budgets = dict(budgets)
        self._clock = clock
        self._monotonic = monotonic
        # Sent by its SHA, and loaded again if Redis has forgotten it (a restart): one round trip a request.
        self._gcra = redis.register_script(gcra_script(redis_url))
        self._skip_until = 0.0
        self._refused: Counter[BudgetName] = Counter()  # TS: like a Map<BudgetName, number> of tallies
        self._refused_users: Counter[str] = Counter()
        self._reported_at: float | None = None

    async def spend(self, user_id: str, budget: BudgetName) -> Refusal | None:
        """Take a token of the user's `budget`: None when the request may go ahead, a `Refusal` when it may not."""
        if self._monotonic() < self._skip_until:
            return None
        rate = self._budgets[budget]
        key = f"{self._prefix}rate:{budget}:{user_id}"
        now_ms = int(self._clock() * 1000)
        try:
            # TS: `async with` is like `await using`; leaving the block early cancels the call and drops its connection,
            # so no late answer is read by the next command.
            async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                wait_ms = await self._gcra(keys=[key], args=[now_ms, rate.refill_ms, rate.burst])
        except (RedisError, OSError, TimeoutError) as exc:
            self._skip(exc)
            return None
        if wait_ms <= 0:
            return None
        self._note(user_id, budget)
        return Refusal(budget, retry_after=max(1, math.ceil(wait_ms / 1000)))

    def _skip(self, exc: BaseException) -> None:
        """Stop asking Redis for `SKIP_SECONDS`, and say so once, not for every request already waiting on it."""
        skipping = self._monotonic() < self._skip_until
        self._skip_until = self._monotonic() + SKIP_SECONDS
        if not skipping:
            log.warning(
                "Redis didn't count a request within %.1f s (%s: %s): requests go ahead uncounted for %.0f s.",
                REDIS_TIMEOUT_SECONDS,
                type(exc).__name__,
                exc,
                SKIP_SECONDS,
            )

    def _note(self, user_id: str, budget: BudgetName) -> None:
        """Count a refusal, logging the count at most once a minute: where a too-tight budget or a flood shows up."""
        self._refused[budget] += 1
        self._refused_users[user_id] += 1
        now = self._monotonic()
        # The first refusal after a quiet minute is logged at once, the ones after it with the next minute's.
        if self._reported_at is not None and now - self._reported_at < REPORT_SECONDS:
            return
        since = f" in the {now - self._reported_at:.0f} s since the last count" if self._reported_at is not None else ""
        by_budget = ", ".join(f"{name} {count:,}" for name, count in self._refused.most_common())
        user, most = self._refused_users.most_common(1)[0]
        log.warning(
            "Refused %s over a rate limit%s (%s), from %s; the most, %s, from user %s.",
            counted(self._refused.total(), "request"),
            since,
            by_budget,
            counted(len(self._refused_users), "user"),
            f"{most:,}",
            user,
        )
        self._refused.clear()
        self._refused_users.clear()
        self._reported_at = now


def counted(count: int, noun: str) -> str:
    """`count` and `noun`, plural unless the count is one: "1 user", "1,204 users"."""
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"
