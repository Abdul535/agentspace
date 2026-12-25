"""Postgres (ADR-027): the migrations build what the models describe, and connections fit Supabase and its poolers."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import SQLModel

from agentspace.config import Settings
from agentspace.services import open_services
from agentspace.session import db as db_module
from agentspace.session import models  # noqa: F401  (registers the tables on SQLModel.metadata)
from agentspace.session.db import (
    ASYNCPG_BEGINS,
    CappedConnection,
    PoolerConnection,
    capped_connection,
    connect_args,
    create_engine,
    create_heartbeat_engine,
)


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


def plain_url(database_url: str) -> str:
    """The URL as asyncpg itself takes it, without SQLAlchemy's driver name."""
    return database_url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def server_default_timeout(database_url: str) -> str:
    """`statement_timeout` as the server gives it to a connection that sets nothing."""
    plain = await asyncpg.connect(plain_url(database_url))
    try:
        return await plain.fetchval("SHOW statement_timeout")
    finally:
        await plain.close()


# Each engine straight to Postgres, and the app's as it goes to a transaction pooler (here Postgres's own port): no
# statement cache, unnamed statements, `PoolerConnection`.
CAPPED_ENGINES = {
    "app": (lambda url: create_engine(url, statement_timeout_ms=1234), "1234ms"),
    "app-pooler": (
        lambda url: create_engine(url, statement_timeout_ms=1234, transaction_pooler_port=make_url(url).port),
        "1234ms",
    ),
    "heartbeat": (create_heartbeat_engine, "5s"),
}


@pytest.mark.anyio
@pytest.mark.parametrize("pooler", [False, True], ids=["direct", "pooler"])
async def test_a_statement_that_runs_too_long_is_cancelled(database_url: str, pooler: bool) -> None:
    port = make_url(database_url).port if pooler else None
    engine = create_engine(database_url, statement_timeout_ms=100, transaction_pooler_port=port)
    try:
        async with engine.connect() as connection:
            with pytest.raises(DBAPIError, match="statement timeout") as cancelled:
                await connection.execute(text("SELECT pg_sleep(2)"))
            # Postgres's own cancel, as with the timeout's own statement before (ADR-095).
            driver_error = cancelled.value.orig
            assert driver_error is not None
            assert isinstance(driver_error.__cause__, asyncpg.exceptions.QueryCanceledError)
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(("make_engine", "cap"), CAPPED_ENGINES.values(), ids=CAPPED_ENGINES.keys())
async def test_each_transaction_sets_its_own_statement_timeout(
    database_url: str, make_engine: Callable[[str], AsyncEngine], cap: str
) -> None:
    # A transaction pooler hands the server connection to other clients after each transaction, and Supavisor drops
    # a timeout sent when connecting: so it is set in every transaction (SET LOCAL), never on the connection.
    server_default = await server_default_timeout(database_url)
    engine = make_engine(database_url)
    try:
        async with engine.connect() as connection:
            driver = (await connection.get_raw_connection()).driver_connection
            assert driver is not None
            # Ended either way, the transaction takes its setting with it.
            for end in (connection.commit, connection.rollback, connection.commit):
                assert await connection.scalar(text("SHOW statement_timeout")) == cap
                await end()
                # Outside a transaction the connection has the server's own value: nothing leaks to the next client.
                assert await driver.fetchval("SHOW statement_timeout") == server_default
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_every_begin_asyncpg_sends_carries_the_statement_timeout(database_url: str) -> None:
    # The timeout rides in asyncpg's own BEGIN (`CappedConnection`), which leans on how asyncpg starts a transaction:
    # the exact text, sent through `execute`. If an upgrade changes either, this fails instead of the cap going quiet.
    began: list[str] = []

    # TS: a class inside a function, like a class expression; it records each BEGIN before sending it.
    class Recording(CappedConnection):
        """A capped connection, noting each statement sent with no arguments."""

        statement_timeout_ms = 1234

        async def execute(self, query: str, *args: Any, timeout: float | None = None) -> str:
            """Note it, then send it as the capped connection would."""
            if not args:
                began.append(query)
            return await super().execute(query, *args, timeout=timeout)

    server_default = await server_default_timeout(database_url)
    driver = await asyncpg.connect(plain_url(database_url), connection_class=Recording)
    try:
        isolations = (None, "read_committed", "read_uncommitted", "repeatable_read", "serializable")
        for isolation, readonly, deferrable in product(isolations, (False, True), (False, True)):
            began.clear()
            async with driver.transaction(isolation=isolation, readonly=readonly, deferrable=deferrable):
                assert await driver.fetchval("SHOW statement_timeout") == "1234ms", (isolation, readonly, deferrable)
            [begin, end] = began
            assert begin in ASYNCPG_BEGINS and end == "COMMIT;"
            assert await driver.fetchval("SHOW statement_timeout") == server_default
        # Anything else is sent as it came: a BEGIN written by hand isn't one asyncpg tracks.
        await driver.execute("BEGIN")
        assert await driver.fetchval("SHOW statement_timeout") == server_default
        await driver.execute("ROLLBACK")
    finally:
        await driver.close()


def test_a_statement_timeout_postgres_would_refuse_stops_the_engine_being_made() -> None:
    # Past its int range Postgres refuses the setting, so every transaction's BEGIN would fail: said at startup instead.
    for bad in (0, -1, 2**31, True):
        with pytest.raises(ValueError, match="statement_timeout_ms"):
            create_engine("postgresql+asyncpg://u:p@127.0.0.1:55322/db", statement_timeout_ms=bad)
    # Named apart from its base, so a traceback shows which one ran.
    assert capped_connection(PoolerConnection, 1).__name__ == "PoolerConnectionCapped"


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
    silent: set[int] = field(default_factory=set)
    """The connections (numbered from 1 as they came) whose answers it drops: a server that stopped answering."""

    def silence_open_connections(self) -> None:
        """Stop passing answers back on every connection open now; later ones work as before."""
        self.silent.update(range(1, self.connections + 1))


# TS: turns the generator into an `async with` resource: code before `yield` sets up, code after it cleans up.
@asynccontextmanager
async def stand_in_pooler(database_url: str) -> AsyncGenerator[StandInPooler]:
    """Listen on a free port and forward each connection to the database URL's Postgres; counts them."""
    target = make_url(database_url)

    async def pipe(
        source: asyncio.StreamReader, sink: asyncio.StreamWriter, seen: bytearray | None = None, number: int = 0
    ) -> None:
        """Copy bytes one way until that side closes, keeping a copy in `seen`; drops them once `number` is silent."""
        try:
            while data := await source.read(65_536):  # TS: `:=` assigns and tests at once
                if seen is not None:
                    seen += data
                if number in pooler.silent:
                    continue
                sink.write(data)
                await sink.drain()
        finally:
            sink.close()

    async def forward(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """One client connection, passed through both ways."""
        pooler.connections += 1
        number = pooler.connections
        upstream_reader, upstream_writer = await asyncio.open_connection(target.host, target.port)
        to_postgres = pipe(reader, upstream_writer, pooler.sent)
        await asyncio.gather(to_postgres, pipe(upstream_reader, writer, number=number), return_exceptions=True)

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


def frontend_messages(sent: bytes) -> list[tuple[bytes, bytes]]:
    """Split what a client sent after logging in into Postgres protocol messages: (type byte, body)."""
    messages = []
    while sent:
        # Each is one type byte, then a 4-byte big-endian length that counts itself and the body.
        length = int.from_bytes(sent[1:5], "big")
        messages.append((sent[:1], sent[5 : 1 + length]))
        sent = sent[1 + length :]
    return messages


# Each engine, through a stand-in pooler on `port`: the app's pool as it goes to the transaction pooler.
ENGINES_THROUGH = {
    "app": lambda url, port: create_engine(url, transaction_pooler_port=port),
    "heartbeat": lambda url, port: create_heartbeat_engine(make_url(url).set(port=port).render_as_string(False)),
}


# Each engine through a stand-in pooler on `port`, and the statement timeout its transactions begin with.
CAPPED_THROUGH = {
    "app": (lambda url, port: create_engine(url, statement_timeout_ms=1234, transaction_pooler_port=port), 1234),
    "heartbeat": (
        lambda url, port: create_heartbeat_engine(make_url(url).set(port=port).render_as_string(False)),
        5000,
    ),
}


@pytest.mark.anyio
@pytest.mark.parametrize("engine_through", ENGINES_THROUGH.values(), ids=ENGINES_THROUGH.keys())
async def test_a_pooled_connection_is_pinged_with_one_simple_query_and_nothing_prepared(
    database_url: str, engine_through: Callable[[str, int], AsyncEngine]
) -> None:
    # SQLAlchemy's own ping (`pool_pre_ping`) sent BEGIN, a prepared `;` and ROLLBACK: four round trips through the
    # transaction pooler on every checkout, half a second a request where the database is 127 ms away (ADR-093).
    async with stand_in_pooler(database_url) as pooler:
        engine = engine_through(database_url, pooler.port)
        try:
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT 1")) == 1  # opens it: a new connection isn't pinged
            pooler.sent.clear()
            async with engine.connect() as connection:
                pinged = frontend_messages(bytes(pooler.sent))
                assert await connection.scalar(text("SELECT 2")) == 2
        finally:
            await engine.dispose()
    # One simple query ("Q"): one message and one answer, its own transaction on whichever server connection.
    assert pinged == [(b"Q", b"SELECT 1\x00")]


# Each engine straight to Postgres.
ENGINES = {"app": create_engine, "heartbeat": create_heartbeat_engine}


@pytest.mark.anyio
@pytest.mark.parametrize("make_engine", ENGINES.values(), ids=ENGINES.keys())
async def test_a_connection_the_server_closed_while_idle_is_replaced_on_its_next_checkout(
    database_url: str, make_engine: Callable[[str], AsyncEngine]
) -> None:
    # A pooler or Postgres drops idle connections (a restart, an idle timeout): the next request gets a new one.
    engine = make_engine(database_url)
    try:
        async with engine.connect() as connection:
            first = await connection.scalar(text("SELECT pg_backend_pid()"))
        plain = await asyncpg.connect(database_url.replace("postgresql+asyncpg://", "postgresql://", 1))
        try:
            assert await plain.fetchval("SELECT pg_terminate_backend($1, 5000)", first)
        finally:
            await plain.close()
        async with engine.connect() as connection:
            second = await connection.scalar(text("SELECT pg_backend_pid()"))
        assert second != first
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("engine_through", "timeout"),
    [(ENGINES_THROUGH["app"], "POOL_CONNECT_SECONDS"), (ENGINES_THROUGH["heartbeat"], "HEARTBEAT_CONNECT_SECONDS")],
    ids=ENGINES_THROUGH.keys(),
)
async def test_a_connection_that_stops_answering_fails_its_ping_and_is_replaced(
    database_url: str, engine_through: Callable[[str, int], AsyncEngine], timeout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without a timeout the ping waited as long as TCP did, minutes on a link that went quiet, and held the
    # request, or the heartbeat (ADR-079), all that time.
    # 1 s, not 5 or 10: short enough for the test, long enough to open a connection on a busy CI machine.
    monkeypatch.setattr(db_module, timeout, 1.0)
    async with stand_in_pooler(database_url) as pooler:
        engine = engine_through(database_url, pooler.port)
        try:
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT 1")) == 1
            pooler.silence_open_connections()
            # Answered on a new connection: the silent one's ping timed out.
            async with asyncio.timeout(5):
                async with engine.connect() as connection:
                    assert await connection.scalar(text("SELECT 1")) == 1
        finally:
            await engine.dispose()


@pytest.mark.anyio
async def test_a_ping_that_fails_for_another_reason_fails_the_checkout_without_retrying(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only a dead connection is replaced; any other error is the request's to report, not one to retry in a loop,
    # and it comes as a SQLAlchemy error, as `pool_pre_ping`'s did, so code catching `SQLAlchemyError` still does.
    engine = create_engine(database_url)
    calls = 0

    async def refuse(self: asyncpg.Connection, query: str, *args: object, timeout: float | None = None) -> str:
        """Stands in for asyncpg's `execute`: the server refuses the statement."""
        nonlocal calls  # TS: lets the inner function assign the outer `calls`, as a closure in JS does by default
        calls += 1
        raise asyncpg.exceptions.InsufficientPrivilegeError("permission denied")

    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
        monkeypatch.setattr(asyncpg.Connection, "execute", refuse)
        with pytest.raises(OperationalError) as failed:
            async with engine.connect():
                pass
        assert isinstance(failed.value.orig, asyncpg.exceptions.InsufficientPrivilegeError)
        assert calls == 1
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(("engine_through", "cap"), CAPPED_THROUGH.values(), ids=CAPPED_THROUGH.keys())
async def test_a_transaction_begins_and_sets_its_timeout_in_one_simple_query(
    database_url: str, engine_through: Callable[[str, int], AsyncEngine], cap: int
) -> None:
    # The timeout was a statement of its own after BEGIN: prepared then run through the transaction pooler, two round
    # trips in every transaction, a quarter of a run's trips where the database is 127 ms away (ADR-095).
    async with stand_in_pooler(database_url) as pooler:
        engine = engine_through(database_url, pooler.port)
        try:
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT 1")) == 1  # opens and logs in
                await connection.commit()
                pooler.sent.clear()
                # SQLAlchemy still begins only when the first statement comes.
                assert await connection.scalar(text("SELECT 2")) == 2
                sent = frontend_messages(bytes(pooler.sent))
        finally:
            await engine.dispose()
    # One simple query ("Q"): one message, one answer; nothing of it prepared.
    assert sent[0] == (b"Q", f"BEGIN; SET LOCAL statement_timeout = {cap:d};\x00".encode())
    assert not any(b"statement_timeout" in body for _, body in sent[1:])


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
