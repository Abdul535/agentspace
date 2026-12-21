"""The load test's maths: percentiles, per-route numbers and server peaks. Run with `uv run pytest loadtest`."""

import pytest

from loadtest.report import (
    Call,
    ServerSample,
    counter,
    gauge,
    logged_errors,
    percentile,
    route_lines,
    route_stats,
    size_text,
)

SEND = "POST /sessions/{id}/messages"


def test_percentile_interpolates_between_the_closest_ranks() -> None:
    """The linear method (numpy's default): p95 of 1..100 sits 5% of the way from 95 to 96."""
    one_to_hundred = [float(n) for n in range(1, 101)]
    assert percentile(one_to_hundred, 50) == pytest.approx(50.5)  # TS: like expect(...).toBeCloseTo(50.5)
    assert percentile(one_to_hundred, 95) == pytest.approx(95.05)
    assert percentile(one_to_hundred, 99) == pytest.approx(99.01)


def test_percentile_sorts_its_input_and_handles_the_edges() -> None:
    """Unsorted values, a single value, the extremes, and nothing at all."""
    assert percentile([4.0, 1.0, 3.0, 2.0], 50) == pytest.approx(2.5)
    assert percentile([4.0, 1.0, 3.0, 2.0], 0) == 1.0
    assert percentile([4.0, 1.0, 3.0, 2.0], 100) == 4.0
    assert percentile([7.0], 99) == 7.0
    assert percentile([], 50) is None


def test_route_stats_count_errors_by_kind_and_time_every_answered_call() -> None:
    """A 500 after 10 s is latency the user felt, so it counts; a refused connection has no latency to count."""
    calls = [
        Call(SEND, marks={"response": 0.1, "first_event": 0.12, "agent_end": 2.0}),
        Call(SEND, marks={"response": 10.0}, error="http 500", detail="Internal Server Error"),
        Call(SEND, marks={"response": 10.2}, error="http 500", detail="a later one"),
        Call(SEND, error="ConnectError", detail="refused"),
        Call("GET /sessions", marks={"response": 0.02}),
    ]

    stats = route_stats(calls)

    assert [s.route for s in stats] == [SEND, "GET /sessions"]
    sends = stats[0]
    assert (sends.count, sends.ok) == (4, 1)
    assert list(sends.errors.items()) == [("http 500", 2), ("ConnectError", 1)]
    assert sends.examples["http 500"] == "Internal Server Error"
    latency = sends.marks["response"]
    assert (latency.count, latency.p50, latency.max) == (3, 10.0, 10.2)
    assert sends.marks["agent_end"].count == 1
    assert "agent_start" not in sends.marks


def test_route_stats_give_the_mean_size_of_plain_answers() -> None:
    """A list's answers average to their mean size, shown in the table; a stream, with no size, shows none."""
    calls = [
        Call("GET /sessions", marks={"response": 0.02}, size=6_000),
        Call("GET /sessions", marks={"response": 0.03}, size=8_000),
        Call(SEND, marks={"response": 0.1}),
    ]

    lists, sends = route_stats(calls)

    assert (lists.size, sends.size) == (7_000, None)
    table = route_lines([lists, sends])
    assert table[3].endswith("7.0 KB")
    assert table[4].endswith("ms")


def test_size_text_picks_a_unit() -> None:
    """Bytes under a kilobyte, then kilobytes, then megabytes."""
    assert [size_text(312), size_text(66_191), size_text(1_250_000)] == ["312 B", "66.2 KB", "1.25 MB"]


def test_gauge_gives_the_baseline_the_peak_and_the_mean() -> None:
    """The first sample is the baseline, taken before the load; a sample without the number is skipped."""
    samples = [
        ServerSample(at=0.0, values={"redis.clients": 3}),
        ServerSample(at=0.5, values={"redis.clients": 40}),
        ServerSample(at=1.0, values={}),
        ServerSample(at=1.5, values={"redis.clients": 11}),
    ]

    clients = gauge(samples, "redis.clients")

    assert (clients.baseline, clients.peak) == (3, 40)
    assert clients.mean == pytest.approx(18.0)
    assert gauge(samples, "pg.total").peak is None


def test_counter_gives_its_growth_and_fastest_rate_without_the_samplers_own_commands() -> None:
    """Each sample's own INFO is one command; 101 commands in half a second is 100 of theirs, 200 a second."""
    samples = [
        ServerSample(at=0.0, values={"redis.commands": 1000}),
        ServerSample(at=0.5, values={"redis.commands": 1101}),
        ServerSample(at=1.0, values={"redis.commands": 1151}),
        ServerSample(at=2.0, values={"redis.commands": 1161}),
    ]

    commands = counter(samples, "redis.commands", own_per_sample=1)

    assert commands.total == 158
    assert commands.peak_per_second == pytest.approx(200.0)


# The end of an API log after a burst: uvicorn's access lines, a plain traceback and one inside an exception group.
API_LOG = """\
INFO:     127.0.0.1:50122 - "POST /sessions/abc/messages HTTP/1.1" 200 OK
ERROR:    Exception in ASGI application
Traceback (most recent call last):
  File "/app/.venv/lib/python3.13/site-packages/sqlalchemy/pool/impl.py", line 177, in _do_get
    raise
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 5 reached, connection timed out, timeout 10.00
INFO:     127.0.0.1:50123 - "GET /sessions/abc/events HTTP/1.1" 200 OK
ERROR:    Exception in ASGI application
  + Exception Group Traceback (most recent call last):
  |   File "/app/.venv/lib/python3.13/site-packages/uvicorn/protocols/http/httptools_impl.py", line 409, in run_asgi
  |     result = await app(  # type: ignore[func-returns-value]
  |              ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  | ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)
  +-+---------------- 1 ----------------
    | Traceback (most recent call last):
    |   File "/app/.venv/lib/python3.13/site-packages/redis/asyncio/connection.py", line 1180, in get_connection
    |     raise MaxConnectionsError("Too many connections")
    | redis.exceptions.MaxConnectionsError: Too many connections
    +------------------------------------
Traceback (most recent call last):
  File "/app/src/agentspace/run_log.py", line 88, in follow
    await self.redis.xread(streams, block=5000)
redis.exceptions.MaxConnectionsError: Too many connections
"""


def test_logged_errors_counts_each_traceback_by_its_exception() -> None:
    """A traceback ends in its exception's line, also inside a group; log levels, code and groups aren't exceptions."""
    errors = logged_errors("api", API_LOG)

    assert [(e.kind, e.count) for e in errors] == [
        ("redis.exceptions.MaxConnectionsError", 2),
        ("sqlalchemy.exc.TimeoutError", 1),
    ]
    assert errors[0].example == "Too many connections"
    assert errors[1].example.startswith("QueuePool limit of size 5 overflow 5 reached")
    assert {e.process for e in errors} == {"api"}
    assert logged_errors("worker", "") == []
