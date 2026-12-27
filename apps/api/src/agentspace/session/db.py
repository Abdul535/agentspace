"""Database engine and connection setup: Postgres through asyncpg (ADR-027), within the connection budget (ADR-081)."""

from collections.abc import AsyncIterator
from itertools import product
from typing import TYPE_CHECKING, Any, ClassVar

import asyncpg
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.engine.interfaces import AdaptedConnection
from sqlalchemy.exc import DisconnectionError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry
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

POOL_CONNECT_SECONDS = 10.0
"""How long the app's pool waits for Postgres to accept a new connection; also how long its ping waits for an answer."""

DEAD_CONNECTION_ERRORS = (
    OSError,  # the socket broke or the ping timed out (TimeoutError is an OSError)
    asyncpg.PostgresConnectionError,  # the server or a pooler closed the connection
    asyncpg.exceptions.AdminShutdownError,  # pg_terminate_backend, or a server shutting down
    asyncpg.exceptions.CrashShutdownError,
    asyncpg.exceptions.CannotConnectNowError,
)
"""Errors after which a connection can't be used again, so the pool replaces it (`ping_before_use`)."""
_FRESH = "agentspace.fresh"
"""Key in a pooled connection's `info` while it hasn't been handed out since it was opened."""


MAX_STATEMENT_TIMEOUT_MS = 2_147_483_647
"""The longest statement timeout Postgres accepts (its int range): a larger one would fail every BEGIN."""

# TS: a comprehension, like `product(...).map(...)`: every BEGIN asyncpg's `Transaction.start` can send, isolation
# level, READ ONLY and DEFERRABLE in that order, each optional.
ASYNCPG_BEGINS = frozenset(
    f"BEGIN{isolation}{readonly}{deferrable};"
    for isolation, readonly, deferrable in product(
        (
            "",
            " ISOLATION LEVEL READ COMMITTED",
            " ISOLATION LEVEL READ UNCOMMITTED",
            " ISOLATION LEVEL REPEATABLE READ",
            " ISOLATION LEVEL SERIALIZABLE",
        ),
        ("", " READ ONLY"),
        ("", " DEFERRABLE"),
    )
)
"""The exact texts `CappedConnection` adds the statement timeout to; any other statement passes through untouched."""


class CappedConnection(asyncpg.Connection):
    """asyncpg's connection, whose every transaction caps how long a statement may run, in the BEGIN's own message."""

    # TS: like a `static` field; each engine gets a subclass with its own value (`capped_connection`).
    statement_timeout_ms: ClassVar[int | None] = None
    """None: no cap (a `PoolerConnection` made without one)."""

    async def execute(self, query: str, *args: Any, timeout: float | None = None) -> str:
        """asyncpg's `execute`; a transaction's BEGIN also sets the statement timeout for that transaction."""
        # asyncpg's `Transaction.start` sends BEGIN through here, as a simple query (no arguments): one message, one
        # round trip. The setting rides in the same message, so it costs no trip of its own, and SET LOCAL ends with
        # the transaction, so nothing stays on the connection for the next client of a pooler (ADR-095).
        if self.statement_timeout_ms is not None and not args and query in ASYNCPG_BEGINS:
            # TS: like `${ms}` in a template string, but `:d` takes only an int, so nothing but digits reaches the SQL.
            query = f"{query} SET LOCAL statement_timeout = {self.statement_timeout_ms:d};"
        return await super().execute(query, *args, timeout=timeout)


class PoolerConnection(CappedConnection):
    """asyncpg's connection, for a transaction pooler: it never changes a setting for the whole session."""

    # TS: `*args, **kwargs` are rest parameters, passed on as they came, like `constructor(...args) { super(...args) }`.
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Looking up a type it has no codec for (a `varchar[]`, an enum), asyncpg turns JIT off for the session and
        # back on (`set_config(..., false)`), which the pooler would hand to the next client and Supavisor refuses
        # (ESESSIONLEAK, ADR-081). Told the server has no JIT, it skips both; the lookup takes ~4 ms either way.
        self._server_caps = self._server_caps._replace(jit=False)


def capped_connection(base: type[CappedConnection], statement_timeout_ms: int) -> type[CappedConnection]:
    """A subclass of `base` whose transactions cancel any statement that runs longer than `statement_timeout_ms`."""
    # Checked here, when the engine is made: past Postgres's range, every transaction's BEGIN would fail.
    # TS: `bool` is a subclass of `int` in Python, so `True` would pass as 1 ms without the first check.
    if isinstance(statement_timeout_ms, bool) or not 0 < statement_timeout_ms <= MAX_STATEMENT_TIMEOUT_MS:
        raise ValueError(f"statement_timeout_ms must be 1 to {MAX_STATEMENT_TIMEOUT_MS}, got {statement_timeout_ms}")
    # TS: `type(name, bases, fields)` makes a class at runtime, like `class extends base { static ms = … }`. Its own
    # name, so a traceback tells it from `base`.
    return type(f"{base.__name__}Capped", (base,), {"statement_timeout_ms": statement_timeout_ms})


def connect_args(
    database_url: str,
    connect_seconds: float = 10,
    *,
    statement_timeout_ms: int | None = None,
    transaction_pooler: bool = False,
) -> dict[str, Any]:
    """asyncpg options for this URL: TLS to Supabase, and no lasting prepared statements through a transaction pooler.

    `statement_timeout_ms`: Postgres cancels any statement that runs longer, set in each transaction (ADR-095).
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
        # trips, prepare then run, reach the same server connection. The pool's ping is the one statement outside
        # a transaction: a simple query, a single message (`ping_before_use`).
        args["statement_cache_size"] = 0
        args["prepared_statement_cache_size"] = 0
        args["connection_class"] = PoolerConnection
    if statement_timeout_ms is not None:
        # A stuck query then frees its connection, so it can't starve every other request. Set in each transaction
        # (SET LOCAL), at its BEGIN: a setting on the connection would outlive the transaction and reach whichever
        # client a transaction pooler hands it to next, and Supavisor drops one sent when connecting (ADR-081).
        args["connection_class"] = capped_connection(
            args.get("connection_class", CappedConnection), statement_timeout_ms
        )
    return args


def ping_before_use(engine: AsyncEngine, timeout_seconds: float) -> None:
    """Check each pooled connection with one round trip as it's handed out, and replace it if it's dead.

    Replaces SQLAlchemy's `pool_pre_ping`, which takes three round trips (BEGIN, a statement, ROLLBACK) and four on a
    transaction pooler, where the statement is prepared then run (ADR-093).
    """

    async def ping(driver: asyncpg.Connection) -> None:
        """One simple query: a single message, its own implicit transaction, so any pooler can take it."""
        try:
            # With no arguments asyncpg sends the SQL as a simple query: nothing is prepared.
            await driver.execute("SELECT 1", timeout=timeout_seconds)
        except Exception as error:
            if not isinstance(error, DEAD_CONNECTION_ERRORS) and not driver.is_closed():
                # Not a dead connection: it fails the request as any database error does, as a SQLAlchemy error
                # (what `pool_pre_ping` raised), so code that catches `SQLAlchemyError` still catches it.
                raise OperationalError("SELECT 1", None, error) from error
            # Closed now, without the graceful goodbye SQLAlchemy would wait up to 2 s for on a silent connection.
            driver.terminate()
            # The pool discards this connection, opens a new one and hands that out instead (tried twice).
            raise DisconnectionError(f"Pooled connection failed its ping: {type(error).__name__}") from error

    def on_connect(dbapi_connection: AdaptedConnection, entry: ConnectionPoolEntry) -> None:
        """A new connection just answered its login: its first checkout needn't ping it."""
        entry.info[_FRESH] = True

    def on_checkout(dbapi_connection: AdaptedConnection, entry: ConnectionPoolEntry, proxy: object) -> None:
        """Runs as a connection leaves the pool, before the caller gets it."""
        # TS: `.pop(key, False)` reads and deletes the key at once, giving False when it's missing.
        if entry.info.pop(_FRESH, False):
            return
        dbapi_connection.run_async(ping)

    pool = engine.sync_engine.pool
    event.listen(pool, "connect", on_connect)
    event.listen(pool, "checkout", on_checkout)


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
        connect_args=connect_args(
            database_url,
            POOL_CONNECT_SECONDS,
            statement_timeout_ms=statement_timeout_ms,
            transaction_pooler=transaction_pooler_port is not None,
        ),
        pool_size=pool_size,
        max_overflow=pool_size,
        # An error's text leaves out the statement's values (chats, names), so logs and Sentry never carry them.
        hide_parameters=True,
        # A request waits this long for a free connection, then fails, instead of queueing forever.
        pool_timeout=10,
        pool_recycle=30 * 60,
    )
    # Replaces connections the server or a pooler dropped while they sat idle.
    ping_before_use(engine, POOL_CONNECT_SECONDS)
    return engine


def create_heartbeat_engine(database_url: str) -> AsyncEngine:
    """One connection of its own for the process's heartbeats and the sweeps that read them (ADR-079).

    A slow database fills the app's pool with requests waiting for answers; heartbeats that waited behind them went
    stale, and another server marked healthy runs interrupted (scaling to-do #7). User traffic never touches this one,
    and its short timeouts bound how late a check-in can come: `run_stale_seconds` is derived from them. It stays on
    `database_url` when the pool goes to the transaction pooler, where it would wait behind every server's
    transactions for a shared Postgres connection (ADR-081).
    """
    engine = create_async_engine(
        database_url,
        connect_args=connect_args(
            database_url, HEARTBEAT_CONNECT_SECONDS, statement_timeout_ms=HEARTBEAT_STATEMENT_TIMEOUT_MS
        ),
        pool_size=1,
        max_overflow=0,
        hide_parameters=True,
        pool_timeout=HEARTBEAT_POOL_WAIT_SECONDS,
        pool_recycle=30 * 60,
    )
    # A connection that went silent while idle fails its ping within 5 s and is replaced, instead of holding the
    # heartbeat until TCP gives up (ADR-093).
    # shortcut: one that goes silent mid-statement still holds it that long, as the statement timeout is the server's
    # (the Redis witness keeps its runs alive meanwhile); add asyncpg's `command_timeout` if seen.
    ping_before_use(engine, HEARTBEAT_CONNECT_SECONDS)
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
