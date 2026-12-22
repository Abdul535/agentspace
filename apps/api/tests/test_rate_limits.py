"""Per-user request budgets (ADR-085): the limiter on the test Redis, and the 429 the API answers with."""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import cast

import pytest
from fakes import use_fakes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from redis.exceptions import ResponseError
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_runs import portal, sse_events
from transcript import transcript

from agentspace.ai.providers.fake import FakeProvider, text_reply
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.rate_limits import (
    GCRA,
    KEY_LOCKING,
    SKIP_SECONDS,
    BudgetName,
    RateBudget,
    RateLimiter,
    Refusal,
    gcra_script,
)
from agentspace.services import command_client
from agentspace.session.models import LOCAL_USER_ID

# Slow enough that no token comes back while a test runs: each request past the burst is refused.
NO_REFILL = RateBudget(per_minute=0.001, burst=1)
GENEROUS = RateBudget(per_minute=6_000, burst=1_000)


class Clock:
    """A clock the test moves by hand, in seconds: wall time for the buckets, or monotonic time for the skip."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        """Starts at `now`."""
        self.now = now

    def __call__(self) -> float:
        """The current time."""
        return self.now


@pytest.fixture
async def redis(redis_server: str) -> AsyncIterator[Redis]:
    """The command client the app uses, on the test Redis."""
    client = command_client(redis_server, max_connections=3)
    yield client
    await client.aclose()


def limiter(redis: Redis, prefix: str, clock: Clock, **budgets: RateBudget) -> RateLimiter:
    """A limiter on `redis` whose budgets are `GENEROUS` unless named, on a clock the test moves."""
    named: dict[BudgetName, RateBudget] = {"cheap": GENEROUS, "sandbox": GENEROUS, "runs": GENEROUS}
    named.update(budgets)  # ty: ignore[no-matching-overload]
    return RateLimiter(redis, prefix, named, clock=clock)


@pytest.mark.anyio
async def test_a_burst_goes_through_then_each_request_waits_for_a_token(redis: Redis, redis_prefix: str) -> None:
    """Two at once, then one more every 10 s: a refusal says exactly how long until the next token."""
    clock = Clock()
    limits = limiter(redis, redis_prefix, clock, runs=RateBudget(per_minute=6, burst=2))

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


@pytest.mark.anyio
async def test_a_redis_that_hangs_lets_requests_through_at_once(caplog: pytest.LogCaptureFixture) -> None:
    """Every budget fails open within a fifth of a second, then stops asking Redis for a while, and says so once."""
    silent = SilentRedis()
    url = await silent.start()
    hung = command_client(url, max_connections=3)
    clock = Clock()
    limits = RateLimiter(hung, "test:", {"cheap": NO_REFILL, "sandbox": NO_REFILL, "runs": NO_REFILL}, monotonic=clock)
    try:
        with caplog.at_level(logging.WARNING, logger="agentspace.rate_limits"):
            started = time.monotonic()
            assert await limits.spend("user-1", "runs") is None
            assert time.monotonic() - started < 0.5
            # Asked no more while it skips: no wait, no new connection, no second warning.
            started = time.monotonic()
            assert [await limits.spend("user-1", budget) for budget in ("runs", "cheap", "sandbox")] == [None] * 3
            assert time.monotonic() - started < 0.05
            assert silent.connections == 1
            clock.now += SKIP_SECONDS
            assert await limits.spend("user-1", "runs") is None
            assert silent.connections == 2  # it tried again
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 2 and "go ahead uncounted" in warnings[0].getMessage()
    finally:
        await hung.aclose()
        await silent.stop()


@pytest.mark.anyio
async def test_a_redis_that_is_down_lets_requests_through(redis_prefix: str) -> None:
    """Nothing listening: the request goes ahead at once, as when Redis hangs."""
    silent = SilentRedis()
    url = await silent.start()
    await silent.stop()  # the port is free again, so nothing answers on it
    down = command_client(url, max_connections=3)
    try:
        started = time.monotonic()
        limits = RateLimiter(down, redis_prefix, {"cheap": NO_REFILL, "sandbox": NO_REFILL, "runs": NO_REFILL})
        assert await limits.spend("user-1", "cheap") is None
        assert time.monotonic() - started < 0.5
    finally:
        await down.aclose()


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
    """The app with a limiter whose Redis is gone (its port closed), and every budget otherwise spent."""
    with app_client(tmp_path, fake, **budgets(cheap=NO_REFILL)) as client:
        dead = command_client("redis://127.0.0.1:1/0", max_connections=1)
        every: dict[BudgetName, RateBudget] = {"cheap": NO_REFILL, "sandbox": NO_REFILL, "runs": NO_REFILL}
        cast(FastAPI, client.app).state.rate_limiter = RateLimiter(dead, "test:", every)
        yield client
        portal(client).call(dead.aclose)


def test_the_api_answers_when_the_limiter_cant_reach_redis(no_redis_limits: TestClient) -> None:
    """A Redis the limiter can't reach costs no request: they all go through, uncounted."""
    assert [no_redis_limits.get("/sessions").status_code for _ in range(3)] == [200, 200, 200]
