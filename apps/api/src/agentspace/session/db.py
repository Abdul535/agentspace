"""Database engine and connection setup: Postgres through asyncpg (ADR-027), within the connection budget (ADR-081)."""

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

import asyncpg
from sqlalchemy import event
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

# TS: like `import type`: only the type checker reads it, so `agentspace.blobs` can import this module.
if TYPE_CHECKING:
    from agentspace.blobs import Bucket

TRANSACTION_POOLER_PORT = 6543
"""Supabase's Supavisor in transaction mode: each transaction may run on a different server connection."""

HEARTBEAT_POOL_WAIT_SECONDS = 5.0
"""How long a heartbeat waits for the heartbeat connection, which the run and task heartbeats take turns on."""
HEARTBEAT_CONNECT_SECONDS = 5.0
"""How long a heartbeat waits for Postgres to accept the connection, when it has to be opened again."""
HEARTBEAT_STATEMENT_TIMEOUT_MS = 5_000
"""The longest a heartbeat statement may run. Each reads or updates a few rows through an index, which takes
milliseconds: one that takes this long means the database is in trouble, and the next beat tries again."""


class PoolerConnection(asyncpg.Connection):
    """asyncpg's connection, for a transaction pooler: it never changes a setting for the whole session."""

    # TS: `*args, **kwargs` are rest parameters, passed on as they came, like `constructor(...args) { super(...args) }`.
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Looking up a type it has no codec for (a `varchar[]`, an enum), asyncpg turns JIT off for the session and
        # back on (`set_config(..., false)`), which the pooler would hand to the next client and Supavisor refuses
        # (ESESSIONLEAK, ADR-081). Told the server has no JIT, it skips both; the lookup takes ~4 ms either way.
        self._server_caps = self._server_caps._replace(jit=False)


def connect_args(database_url: str, connect_seconds: float = 10, *, transaction_pooler: bool = False) -> dict[str, Any]:
    """asyncpg options for this URL: TLS to Supabase, and no lasting prepared statements through a transaction pooler.

    `transaction_pooler`: the URL is one, whatever its port; Supabase's (port 6543) is recognised by itself.
    """
    url = make_url(database_url)
    # Gives up on a server that doesn't answer, instead of holding the request.
    args: dict[str, Any] = {"timeout": connect_seconds}
    # Supabase accepts TLS on every host; without this asyncpg may connect in plain text. A URL `ssl=` wins.
    host = url.host or ""
    if host.endswith((".supabase.co", ".supabase.com")) and "ssl" not in url.query and "sslmode" not in url.query:
        args["ssl"] = "require"
    if transaction_pooler or url.port == TRANSACTION_POOLER_PORT:
        # The next transaction may run on another client's server connection, which doesn't know this one's
        # statements, and keeps a named one until it closes: so none is cached, and each is unnamed (replaced by
        # the next). Every statement runs inside a transaction (SQLAlchemy begins one first), so its two round
        # trips, prepare then run, reach the same server connection.
        args["statement_cache_size"] = 0
        args["prepared_statement_cache_size"] = 0
        args["connection_class"] = PoolerConnection
    return args


def cap_statements(engine: AsyncEngine, statement_timeout_ms: int) -> None:
    """Make Postgres cancel any statement on this engine that runs longer than `statement_timeout_ms`."""
    # A stuck query then frees its connection, so it can't starve every other request. Set in each transaction
    # (SET LOCAL), at its BEGIN: a setting on the connection would outlive the transaction and reach whichever
    # client a transaction pooler hands it to next, and Supavisor drops one sent when connecting (ADR-081).
    # TS: like `${ms}` in a template string, but `:d` takes only an int, so nothing but digits reaches the SQL.
    sql = f"SET LOCAL statement_timeout = {statement_timeout_ms:d}"

    def on_begin(connection: Connection) -> None:
        """Runs as each transaction begins, before its first statement."""
        connection.exec_driver_sql(sql)

    # TS: like engine.on("begin", onBegin).
    # shortcut: one statement more per transaction (two round trips on the transaction pooler, a millisecond or two in
    # the same region); fold it into asyncpg's BEGIN if staging shows requests slowed by it.
    event.listen(engine.sync_engine, "begin", on_begin)


def create_engine(
    database_url: str,
    *,
    pool_size: int = 5,
    statement_timeout_ms: int = 25_000,
    transaction_pooler_port: int | None = None,
) -> AsyncEngine:
    """An async engine with a bounded pool: at most `2 * pool_size` connections (`Settings.database_connections`).

    With `transaction_pooler_port`, they go to that port on the URL's host, with the same user: Supabase's
    transaction pooler, where many clients share a few Postgres connections (ADR-081).
    """
    url = make_url(database_url)
    if transaction_pooler_port is not None:
        url = url.set(port=transaction_pooler_port)
    engine = create_async_engine(
        url,
        connect_args=connect_args(database_url, transaction_pooler=transaction_pooler_port is not None),
        pool_size=pool_size,
        max_overflow=pool_size,
        # A request waits this long for a free connection, then fails, instead of queueing forever.
        pool_timeout=10,
        # Replaces connections the server or a pooler dropped while they sat idle.
        pool_pre_ping=True,
        pool_recycle=30 * 60,
    )
    cap_statements(engine, statement_timeout_ms)
    return engine


def create_heartbeat_engine(database_url: str) -> AsyncEngine:
    """One connection of its own for the process's heartbeats and the sweeps that read them (ADR-079).

    A slow database fills the app's pool with requests waiting for answers; heartbeats that waited behind them went
    stale, and another server marked healthy runs interrupted (scaling to-do #7). User traffic never touches this one,
    and its short timeouts bound how late a check-in can come: `run_stale_seconds` is derived from them. It stays on
    `database_url` when the pool goes to the transaction pooler, where it would wait behind every server's
    transactions for a shared Postgres connection (ADR-081).
    """
    # shortcut: the statement timeout is the server's, so a connection that gets no answer at all holds the heartbeat
    # until TCP gives up (the Redis witness keeps its runs alive meanwhile); add asyncpg's `command_timeout` if seen.
    engine = create_async_engine(
        database_url,
        connect_args=connect_args(database_url, HEARTBEAT_CONNECT_SECONDS),
        pool_size=1,
        max_overflow=0,
        pool_timeout=HEARTBEAT_POOL_WAIT_SECONDS,
        pool_pre_ping=True,
        pool_recycle=30 * 60,
    )
    cap_statements(engine, HEARTBEAT_STATEMENT_TIMEOUT_MS)
    return engine


BUCKET_INFO = "agentspace.bucket"
"""The `info` key under which every DB session of a factory carries the bucket for big bytes (`agentspace.blobs`)."""


def session_factory(engine: AsyncEngine, *, bucket: "Bucket | None" = None) -> async_sessionmaker[AsyncSession]:
    """Opens DB sessions; objects stay readable after commit, which the streaming route relies on.

    `bucket` holds the bytes of shown files and stored pictures (ADR-086): each session carries it in its `info`, so
    the code that saves or reads those bytes finds it wherever it has a DB session. None keeps the bytes in rows.
    """
    info = {BUCKET_INFO: bucket} if bucket is not None else None
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, info=info)


async def release(db: AsyncSession) -> None:
    """End the session's open read transaction, so its connection goes back to the pool until the next query.

    Call it before waiting on something slow (a model reply, a long stream): reads start a transaction that
    otherwise keeps a Postgres connection checked out until the session closes. Loaded rows stay readable.
    """
    await db.commit()


# TS: an async generator used as setup/teardown: `async with` closes the session after the caller is done.
async def open_db(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """One DB session, closed when the caller is done with it."""
    async with factory() as db:
        yield db
