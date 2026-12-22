"""Postgres (ADR-027): the migrations build what the models describe, and connections fit Supabase and its poolers."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import SQLModel

from agentspace.config import Settings
from agentspace.services import open_services
from agentspace.session import models  # noqa: F401  (registers the tables on SQLModel.metadata)
from agentspace.session.db import connect_args, create_engine, create_heartbeat_engine


@pytest.mark.anyio
async def test_the_migrations_build_exactly_what_the_models_describe(database_url: str) -> None:
    def diff(connection: Connection) -> list:
        """What `alembic revision --autogenerate` would write: empty when nothing drifted."""
        return compare_metadata(MigrationContext.configure(connection), SQLModel.metadata)

    engine = create_engine(database_url)
    async with engine.connect() as connection:
        assert await connection.run_sync(diff) == []
    await engine.dispose()


def test_supabase_hosts_get_tls_unless_the_url_says_otherwise() -> None:
    assert connect_args("postgresql+asyncpg://u:p@db.abc.supabase.co:5432/postgres")["ssl"] == "require"
    assert "ssl" not in connect_args("postgresql+asyncpg://u:p@db.abc.supabase.co/postgres?ssl=disable")


@pytest.mark.anyio
async def test_a_statement_that_runs_too_long_is_cancelled(database_url: str) -> None:
    engine = create_engine(database_url, statement_timeout_ms=100)
    try:
        async with engine.connect() as connection:
            with pytest.raises(DBAPIError, match="statement timeout"):
                await connection.execute(text("SELECT pg_sleep(2)"))
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("make_engine", "cap"),
    [(lambda url: create_engine(url, statement_timeout_ms=1234), "1234ms"), (create_heartbeat_engine, "5s")],
    ids=["app", "heartbeat"],
)
async def test_each_transaction_sets_its_own_statement_timeout(
    database_url: str, make_engine: Callable[[str], AsyncEngine], cap: str
) -> None:
    # A transaction pooler hands the server connection to other clients after each transaction, and Supavisor drops
    # a timeout sent when connecting: so it is set in every transaction (SET LOCAL), never on the connection.
    plain = await asyncpg.connect(database_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        server_default = await plain.fetchval("SHOW statement_timeout")
    finally:
        await plain.close()
    engine = make_engine(database_url)
    try:
        async with engine.connect() as connection:
            for _ in range(2):
                assert await connection.scalar(text("SHOW statement_timeout")) == cap
                await connection.commit()
            driver = (await connection.get_raw_connection()).driver_connection
            assert driver is not None
            # Outside a transaction the connection still has the server's own value: nothing leaks to the next client.
            assert await driver.fetchval("SHOW statement_timeout") == server_default
    finally:
        await engine.dispose()


def test_the_transaction_pooler_gets_no_cached_or_named_prepared_statements() -> None:
    for args in (
        connect_args("postgresql+asyncpg://u:p@aws-0-eu.pooler.supabase.com:6543/postgres"),
        connect_args("postgresql+asyncpg://u:p@127.0.0.1:56543/postgres", transaction_pooler=True),
    ):
        assert args["statement_cache_size"] == 0 and args["prepared_statement_cache_size"] == 0
        assert "prepared_statement_name_func" not in args
    assert "statement_cache_size" not in connect_args("postgresql+asyncpg://u:p@127.0.0.1:55322/db")


@pytest.mark.anyio
async def test_the_transaction_pooler_leaves_no_prepared_statement_on_a_server_connection(database_url: str) -> None:
    # Through the pooler, the next transaction may be another client's: a named statement left on the server
    # connection piles up, one per statement run, until it closes. An unnamed one is replaced by the next.
    engine = create_engine(database_url, transaction_pooler_port=make_url(database_url).port)
    try:
        async with engine.connect() as connection:
            for n in range(3):
                assert await connection.scalar(text("SELECT CAST(:n AS int)"), {"n": n}) == n
                await connection.commit()
            assert await connection.scalar(text("SELECT count(*) FROM pg_prepared_statements")) == 0
    finally:
        await engine.dispose()


def test_the_transaction_pooler_is_the_same_host_and_user_on_another_port() -> None:
    session_pooler = "postgresql+asyncpg://postgres.ref:pw@aws-0-eu.pooler.supabase.com:5432/postgres"
    url = create_engine(session_pooler, transaction_pooler_port=6543).url
    assert (url.host, url.port, url.username, url.password, url.database) == (
        "aws-0-eu.pooler.supabase.com",
        6543,
        "postgres.ref",
        "pw",
        "postgres",
    )


# TS: @dataclass writes the constructor from the fields.
@dataclass
class StandInPooler:
    """A TCP port that passes each connection on to Postgres, as a transaction pooler's port would."""

    port: int
    connections: int = 0
    # TS: default_factory makes a new bytearray for each instance, as a field initializer `= new Uint8Array()` would.
    sent: bytearray = field(default_factory=bytearray)
    """Every byte the clients sent through it: what the pooler would see."""


# TS: turns the generator into an `async with` resource: code before `yield` sets up, code after it cleans up.
@asynccontextmanager
async def stand_in_pooler(database_url: str) -> AsyncGenerator[StandInPooler]:
    """Listen on a free port and forward each connection to the database URL's Postgres; counts them."""
    target = make_url(database_url)

    async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter, seen: bytearray | None = None) -> None:
        """Copy bytes one way until that side closes, keeping a copy in `seen`."""
        try:
            while data := await source.read(65_536):  # TS: `:=` assigns and tests at once
                if seen is not None:
                    seen += data
                sink.write(data)
                await sink.drain()
        finally:
            sink.close()

    async def forward(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """One client connection, passed through both ways."""
        pooler.connections += 1
        upstream_reader, upstream_writer = await asyncio.open_connection(target.host, target.port)
        to_postgres = pipe(reader, upstream_writer, pooler.sent)
        await asyncio.gather(to_postgres, pipe(upstream_reader, writer), return_exceptions=True)

    server = await asyncio.start_server(forward, "127.0.0.1", 0)
    pooler = StandInPooler(server.sockets[0].getsockname()[1])
    async with server:
        yield pooler


@pytest.mark.anyio
async def test_nothing_reaches_the_transaction_pooler_that_would_outlast_a_transaction(database_url: str) -> None:
    # A setting made for the session stays on the server connection the pooler hands to the next client, and
    # Supavisor drops the client for it (ESESSIONLEAK). asyncpg made one when it looked up a type it has no codec for,
    # such as the `varchar[]` the chat list's status poll reads: it turned JIT off for the session, then back on.
    async with stand_in_pooler(database_url) as pooler:
        engine = create_engine(database_url, transaction_pooler_port=pooler.port)
        try:
            async with engine.connect() as connection:
                names = text("SELECT array_agg(CAST(name AS varchar)) FROM (VALUES ('a'), ('b')) AS chats (name)")
                assert await connection.scalar(names) == ["a", "b"]
        finally:
            await engine.dispose()
    assert b"SET LOCAL statement_timeout" in pooler.sent  # what the pooler saw: the SQL text
    assert b"set_config" not in pooler.sent


@pytest.mark.anyio
async def test_requests_and_runs_go_through_the_transaction_pooler_but_heartbeats_dont(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No provider keys from the environment: local mode would save them through the pool at startup.
    for name in ("OPENROUTER_API_KEY", "DAYTONA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    async with stand_in_pooler(database_url) as pooler:
        settings = Settings(_env_file=None, data_dir=tmp_path, database_transaction_pooler_port=pooler.port)
        async with open_services(settings) as services:
            # The heartbeat keeps a connection of its own (ADR-079): a pool waiting on the pooler can't delay it.
            await services.runs.beat()
            assert pooler.connections == 0
            async with services.db_factory() as db:
                assert await db.scalar(text("SELECT 1")) == 1
            assert pooler.connections == 1


@pytest.mark.anyio
async def test_an_api_server_that_drives_no_runs_opens_nothing_on_the_session_pooler(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each API task held a heartbeat connection on the session pooler, whose Pool Size (15) every task shares, though
    # it checks in for no run: so few API tasks fitted the budget that the API couldn't scale (ADR-082). Its sweeps
    # now go through its pool; a worker, which drives runs, keeps the connection ADR-079 gave it.
    for name in ("OPENROUTER_API_KEY", "DAYTONA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    async with stand_in_pooler(database_url) as session_pooler, stand_in_pooler(database_url) as transaction_pooler:
        settings = Settings(
            _env_file=None,
            data_dir=tmp_path,
            auto_migrate=False,
            database_url=make_url(database_url).set(port=session_pooler.port).render_as_string(hide_password=False),
            database_transaction_pooler_port=transaction_pooler.port,
        )
        async with open_services(settings, drives_runs=False) as api:
            # Beats of a server that drives nothing: the sweeps of silent servers' runs and tasks.
            await api.runs.beat()
            await api.tasks.beat()
            assert session_pooler.connections == 0 and transaction_pooler.connections > 0
        async with open_services(settings) as worker:
            await worker.runs.beat()
            assert session_pooler.connections == 1


def test_pool_settings_over_the_connection_budget_stop_the_server_starting() -> None:
    def settings(budget: int, pooler_port: int | None = None) -> Settings:
        """A pool of 5 with this budget, through the transaction pooler on `pooler_port` if given."""
        return Settings(
            _env_file=None,
            database_pool_size=5,
            database_connection_budget=budget,
            database_transaction_pooler_port=pooler_port,
        )

    # The pool, as many again in overflow, and the heartbeat's one: 11 connections to the database URL.
    assert settings(11).database_connections == 11
    with pytest.raises(ValidationError, match="over this process's budget of 10"):
        settings(10)
    # Through the transaction pooler, only the heartbeat's one is a session pooler client.
    assert settings(1, pooler_port=6543).database_connections == 1
