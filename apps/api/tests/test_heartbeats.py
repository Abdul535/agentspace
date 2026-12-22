"""Heartbeats and the sweep (ADR-029 §1, ADR-079): a server's runs are marked interrupted only once it has gone
silent, never because the database was slow to answer it."""

import asyncio
import json
import os
import threading
import time
from collections.abc import Collection
from pathlib import Path
from typing import cast

import pg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import AsyncEngine
from test_runs import (
    GatedProvider,
    in_background,
    make_client,
    portal,
    run_statuses,
    runs_of,
    sse_events,
    stop_checking_in,
    stop_saying_alive,
    wait_for,
)

from agentspace.config import Settings


@pytest.fixture
def provider() -> GatedProvider:
    return GatedProvider()


FREEZE_SECONDS = 40.0
"""How long the database answers a server nothing in the "done when" of scaling to-do #7."""
TIME_SCALE = float(os.environ.get("AGENTSPACE_TEST_TIME_SCALE", "0.05"))
"""The freeze test runs at this fraction of production's time: its freeze, heartbeat and stale window shrink alike, so
it takes seconds. `AGENTSPACE_TEST_TIME_SCALE=1` runs it as production would see it, in about 40 s."""


def hold_connections(client: TestClient, seconds: float, *, heartbeat: bool = False) -> None:
    """Take every connection of the app's pool for `seconds`, as requests stuck on a slow database would, and with
    `heartbeat` the heartbeat's own one too: then nothing the app sends reaches the database. Returns once they are
    given back."""
    app = cast(FastAPI, client.app)
    settings: Settings = app.state.settings
    # The pool and as many again of overflow (`create_engine`); the heartbeat's one (`create_heartbeat_engine`).
    pools: list[tuple[AsyncEngine, int]] = [(app.state.db_factory.kw["bind"], 2 * settings.database_pool_size)]
    if heartbeat:
        pools.append((runs_of(client).beat_db.kw["bind"], 1))

    async def hold_one(engine: AsyncEngine) -> None:
        """One connection, used once so it is really checked out, then kept."""
        async with engine.connect() as connection:
            await connection.exec_driver_sql("SELECT 1")
            await asyncio.sleep(seconds)

    async def hold_all() -> None:
        """Each in a task of its own, as each request would hold its one connection."""
        await asyncio.gather(*(hold_one(engine) for engine, size in pools for _ in range(size)))

    portal(client).call(hold_all)


def test_a_server_whose_connections_are_all_taken_still_checks_in_for_its_runs(
    tmp_path: Path, provider: GatedProvider
) -> None:
    # A drives the run. B takes no runs and gives up on a silent server after 1 s; A's pool stays taken for 2 s.
    with (
        make_client(tmp_path, provider, run_heartbeat_seconds=0.05) as a,
        make_client(tmp_path, provider, embedded_worker=False, run_heartbeat_seconds=0.05, run_stale_seconds=1),
    ):
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
        # Only its check-ins can keep the run now: A's word in Redis would keep it however late they came.
        stop_saying_alive(a)

        hold_connections(a, 2)

        portal(a).call(provider.gate.set)
        post["thread"].join(5)
        assert sse_events(post["result"].text)[-1]["reason"] == "done"
        assert run_statuses(session_id) == ["done"]


def test_a_database_that_answers_a_server_nothing_for_40_seconds_interrupts_none_of_its_runs(
    tmp_path: Path, provider: GatedProvider
) -> None:
    # Production's heartbeat and stale window, at `TIME_SCALE`. A drives the run; B takes no runs, and sweeps.
    names = ("run_heartbeat_seconds", "run_stale_seconds")
    timing = {name: cast(float, Settings.model_fields[name].default) * TIME_SCALE for name in names}
    with (
        make_client(tmp_path, provider, **timing) as a,
        make_client(tmp_path, provider, embedded_worker=False, **timing),
    ):
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)
        # The stale window alone must carry the run through, as if Redis had lost A's word too.
        stop_saying_alive(a)

        # Not even A's heartbeat gets a connection: as far as A can tell, the database is gone.
        hold_connections(a, FREEZE_SECONDS * TIME_SCALE, heartbeat=True)

        portal(a).call(provider.gate.set)
        post["thread"].join(5)
        assert sse_events(post["result"].text)[-1]["reason"] == "done"
        assert run_statuses(session_id) == ["done"]


def test_a_run_its_server_no_longer_drives_is_not_kept_alive_by_that_servers_heartbeat(
    tmp_path: Path, provider: GatedProvider
) -> None:
    # A run whose end its server couldn't save (the database timed out) is over there but `running` in Postgres.
    # Checking in for it would keep it so for as long as that server lives: its chat busy, Stop unable to end it.
    with make_client(tmp_path, provider, run_heartbeat_seconds=0.05, run_stale_seconds=1) as a:
        session_id = a.post("/sessions", json={}).json()["id"]
        pg.mark_running(session_id, owner=runs_of(a).owner)

        wait_for(lambda: run_statuses(session_id) == ["interrupted"])
        assert a.get(f"/sessions/{session_id}").json()["running"] is False


def test_a_server_that_still_says_it_lives_keeps_its_runs_however_late_its_check_ins(
    tmp_path: Path, provider: GatedProvider
) -> None:
    # A's check-ins stop, as if its heartbeat couldn't reach the database, but A still says in Redis that it lives
    # (each word lasting 3 s, so a slow machine can't let one lapse). B, which gives up on a silent server after
    # 0.3 s, leaves A's run alone until A goes quiet there too.
    with (
        make_client(tmp_path, provider, run_heartbeat_seconds=0.05, run_stale_seconds=3) as a,
        make_client(tmp_path, provider, embedded_worker=False, run_heartbeat_seconds=0.05, run_stale_seconds=0.3),
    ):
        session_id = a.post("/sessions", json={}).json()["id"]
        post = in_background(lambda: a.post(f"/sessions/{session_id}/messages", json={"content": "hi"}))
        assert provider.waiting.wait(5)

        stop_checking_in(a)
        time.sleep(1)  # over three of B's stale windows
        assert run_statuses(session_id) == ["running"]

        stop_saying_alive(a)
        wait_for(lambda: run_statuses(session_id) == ["interrupted"])
        post["thread"].join(5)
        assert sse_events(post["result"].text)[-1]["reason"] == "interrupted"
        portal(a).call(provider.gate.set)  # let A's parked loop end, so its app can shut down


def test_a_sweep_that_cannot_ask_redis_ends_nothing(
    tmp_path: Path, provider: GatedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B gives up on a silent server after 0.3 s, but can't reach Redis to ask whether this one is still alive.
    with make_client(tmp_path, provider, embedded_worker=False, run_heartbeat_seconds=0.05, run_stale_seconds=0.3) as b:
        runs = runs_of(b)
        reachable = threading.Event()
        ask = runs.log.still_alive

        async def still_alive(owners: Collection[str]) -> set[str]:
            """Redis, down until the test brings it back."""
            if not reachable.is_set():
                raise RedisConnectionError("Redis is down")
            return await ask(owners)

        monkeypatch.setattr(runs.log, "still_alive", still_alive)
        session_id = b.post("/sessions", json={}).json()["id"]
        pg.mark_running(session_id)  # its server checked in once, then went quiet in Postgres

        time.sleep(1)  # over three of B's stale windows
        assert run_statuses(session_id) == ["running"]

        reachable.set()
        wait_for(lambda: run_statuses(session_id) == ["interrupted"])


def test_a_sweep_says_what_it_ended_in_the_log_and_as_a_metric(
    tmp_path: Path, provider: GatedProvider, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    # B reports metrics as production does, and gives up on a silent server after 0.3 s.
    with make_client(
        tmp_path,
        provider,
        embedded_worker=False,
        run_heartbeat_seconds=0.05,
        run_stale_seconds=0.3,
        worker_metrics="cloudwatch",
        worker_metrics_namespace="agentspace-staging",
    ) as b:
        session_id = b.post("/sessions", json={}).json()["id"]
        run_id = pg.mark_running(session_id, owner="gone:1:dead")  # a server that died: it says nothing in Redis
        records: list[dict] = []

        def swept() -> int:
            """How many swept runs B has reported so far, in the metric records it wrote to stdout."""
            lines = capsys.readouterr().out.splitlines()
            records.extend(json.loads(line) for line in lines if line.startswith("{"))
            return sum(record.get("RunsSwept", 0) for record in records)

        wait_for(lambda: swept() == 1)
    assert run_statuses(session_id) == ["interrupted"]
    said = f"Run {run_id} of session {session_id} ended as interrupted: its server gone:1:dead was silent"
    assert said in caplog.text
    [record] = [record for record in records if "RunsSwept" in record]
    # No dimensions: whichever server sweeps, the alarm reads one metric.
    assert record["_aws"]["CloudWatchMetrics"] == [
        {"Namespace": "agentspace-staging", "Dimensions": [[]], "Metrics": [{"Name": "RunsSwept", "Unit": "Count"}]}
    ]
