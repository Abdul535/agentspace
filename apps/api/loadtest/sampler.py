"""Server-side numbers, read straight from their source every few hundred milliseconds while the load runs.

- Postgres: connections to the database under test by state, from `pg_stat_activity`, and to the whole server.
- Redis: connected and blocked clients and commands processed, from `INFO`; per-command counts from `commandstats`.
- Each server process (the API, the worker): its open Postgres and Redis sockets, CPU and memory, from the operating
  system. Redis's own client count covers everyone on a shared Redis; the API's sockets are the API's alone.
- The load tester's own CPU, so a report shows when the client, not the server, was the bottleneck.
- What the server processes logged meanwhile, for the exceptions behind the errors the client saw.
"""

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

import asyncpg
import psutil
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.engine import make_url

from loadtest.report import LoggedError, ServerSample, logged_errors

log = logging.getLogger(__name__)

READ_SECONDS = 5.0
"""The longest one reading of Postgres or Redis may take; a server too busy to answer is left out of that sample."""

# One row: the database under test's connections by state, and the whole server's; the sampler's own left out.
CONNECTIONS = """
SELECT
  count(*) FILTER (WHERE datname = $1) AS total,
  count(*) FILTER (WHERE datname = $1 AND state <> 'idle') AS in_use,
  count(*) FILTER (WHERE datname = $1 AND state LIKE 'idle in transaction%') AS idle_in_transaction,
  count(*) FILTER (WHERE datname = $1 AND wait_event_type = 'Lock') AS waiting_on_lock,
  count(*) AS server_total
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
"""


# TS: @dataclass writes the constructor from the fields; frozen=True makes instances read-only, like Readonly<T>.
@dataclass(frozen=True)
class Probe:
    """Where the numbers come from."""

    database_url: str
    """The database under test (a SQLAlchemy URL); the sampler connects to its server's `postgres` database."""
    redis_url: str
    processes: dict[str, int]
    """Server processes to watch, by label (`api`, `worker`) to pid; empty when they weren't started by us."""
    logs: dict[str, Path] = field(default_factory=dict)
    """Their log files, by the same labels; what they log while sampling is searched for exceptions."""
    pooler_port: int | None = None
    """The transaction pooler's port when the servers' pools go through one (ADR-081), on the database's host: a
    process's connections to it count as Postgres connections too."""


def admin_url(database_url: str) -> str:
    """An asyncpg URL for the `postgres` database on the server of `database_url`."""
    url = make_url(database_url).set(drivername="postgresql", database="postgres")
    return url.render_as_string(hide_password=False)


class Sampler:
    """Reads the numbers every `every` seconds between entering and leaving; the first sample is the baseline."""

    def __init__(self, probe: Probe, every: float) -> None:
        """A sampler of `probe`'s sources; it connects only when entered."""
        self.probe = probe
        self.every = every
        self.database = make_url(probe.database_url).database or ""
        self.samples: list[ServerSample] = []
        self.commands: dict[str, int] = {}
        """Redis commands run while sampling, by command, most first; the sampler's own `INFO` left out."""
        self.max_connections: int | None = None
        """The Postgres server's connection limit, for scale."""
        self.logged: list[LoggedError] = []
        """The exceptions the server processes logged while sampling, by process, most first."""
        self._log_starts: dict[str, int] = {}
        self._started = 0.0
        self._task: asyncio.Task[None] | None = None
        self._postgres: asyncpg.Connection | None = None
        self._redis: Redis | None = None
        self._processes: dict[str, psutil.Process] = {}
        database_port = make_url(probe.database_url).port or 5432
        self._postgres_ports = {database_port} if probe.pooler_port is None else {database_port, probe.pooler_port}
        self._redis_port = make_url(probe.redis_url).port or 6379
        self._commands_before: dict[str, int] = {}
        self._failed: set[str] = set()

    # TS: `async with sampler:` calls __aenter__ and __aexit__, like a disposable with an async setup and cleanup.
    async def __aenter__(self) -> Self:
        """Connect, take the baseline sample, then keep sampling in the background."""
        try:
            await self._start()
        except BaseException:
            await self._close()  # a failed start leaves nothing connected
            raise
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        """Take a last sample, count the commands run meanwhile, read what the servers logged, and disconnect."""
        try:
            if self._task is not None:
                self._task.cancel()
                # TS: gather is Promise.all; return_exceptions makes it allSettled, so the cancellation isn't raised.
                await asyncio.gather(self._task, return_exceptions=True)
            if error is None:  # a load that failed gets no report
                await self._finish()
        finally:
            await self._close()

    async def _start(self) -> None:
        """Connect to the sources, read the baseline, and start the background sampling."""
        self._postgres = await asyncpg.connect(admin_url(self.probe.database_url), timeout=10)
        self.max_connections = int(await self._postgres.fetchval("SHOW max_connections", timeout=READ_SECONDS))
        self._redis = Redis.from_url(
            self.probe.redis_url,
            decode_responses=True,
            socket_timeout=READ_SECONDS,
            socket_connect_timeout=READ_SECONDS,
        )
        for label, pid in self.probe.processes.items():
            # TS: like try { ... } catch (e) { if (!(e instanceof psutil.Error)) throw e }: a gone process is skipped.
            with contextlib.suppress(psutil.Error):
                self._processes[label] = psutil.Process(pid)
        self._processes["client"] = psutil.Process()
        await asyncio.to_thread(self._process_numbers)  # starts each CPU counter; the first reading is always 0
        self._commands_before = await self._command_counts()
        self._log_starts = {label: log.stat().st_size for label, log in self.probe.logs.items() if log.exists()}
        self._started = time.monotonic()
        self.samples.append(await self._sample())
        self._task = asyncio.create_task(self._keep_sampling(), name="loadtest:sampler")

    async def _finish(self) -> None:
        """The last sample, the Redis commands run since the baseline, and the exceptions logged meanwhile."""
        self.samples.append(await self._sample())
        after = await self._command_counts()
        grown = {name: after[name] - self._commands_before.get(name, 0) for name in after if name != "info"}
        self.commands = dict(sorted(((n, c) for n, c in grown.items() if c > 0), key=lambda item: -item[1]))
        for label, start in self._log_starts.items():
            logged = await asyncio.to_thread(read_from, self.probe.logs[label], start)
            self.logged += logged_errors(label, logged)

    async def _close(self) -> None:
        """Disconnect from Postgres and Redis."""
        if self._postgres is not None:
            await self._postgres.close()
        if self._redis is not None:
            await self._redis.aclose()

    async def _keep_sampling(self) -> None:
        """Sample every `every` seconds until cancelled."""
        while True:
            await asyncio.sleep(self.every)
            self.samples.append(await self._sample())

    async def _sample(self) -> ServerSample:
        """One reading of every number; a source that fails is left out of it, and logged once."""
        values: dict[str, float] = {}
        # TS: asyncio.gather is Promise.all; the process numbers run on a thread, since the OS calls block.
        postgres, redis, processes = await asyncio.gather(
            self._postgres_numbers(), self._redis_numbers(), asyncio.to_thread(self._process_numbers)
        )
        for part in (postgres, redis, processes):
            values |= part  # TS: Object.assign(values, part)
        return ServerSample(at=time.monotonic() - self._started, values=values)

    async def _postgres_numbers(self) -> dict[str, float]:
        """Connections to the database under test, by state, and to the whole server."""
        assert self._postgres is not None
        try:
            row = await self._postgres.fetchrow(CONNECTIONS, self.database, timeout=READ_SECONDS)
        except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            self._warn_once("postgres", exc)
            return {}
        assert row is not None  # an aggregate always returns its one row
        return {f"pg.{name}": float(value) for name, value in row.items()}

    async def _redis_numbers(self) -> dict[str, float]:
        """Redis's clients and its command counter (`INFO clients stats`, one command)."""
        assert self._redis is not None
        try:
            # TS: cast is `as`: it tells the type checker, and checks nothing at runtime.
            info = cast(dict[str, Any], await self._redis.execute_command("INFO", "clients", "stats"))
        except RedisError as exc:
            self._warn_once("redis", exc)
            return {}
        return {
            "redis.clients": float(info["connected_clients"]),
            "redis.blocked": float(info["blocked_clients"]),
            "redis.commands": float(info["total_commands_processed"]),
            "redis.rejected": float(info["rejected_connections"]),
        }

    async def _command_counts(self) -> dict[str, int]:
        """How many times Redis ran each command since it started, by command name."""
        assert self._redis is not None
        try:
            stats = cast(dict[str, dict[str, Any]], await self._redis.info("commandstats"))
        except RedisError as exc:
            self._warn_once("redis", exc)
            return {}
        return {name.removeprefix("cmdstat_"): int(stat["calls"]) for name, stat in stats.items()}

    def _process_numbers(self) -> dict[str, float]:
        """Each watched process's Postgres and Redis sockets, CPU (100 = one core) and memory (MB), and the servers'
        Postgres sockets together (`servers.pg`), what the connection budget counts (ADR-081)."""
        values: dict[str, float] = {}
        for label, process in self._processes.items():
            try:
                with process.oneshot():
                    values[f"{label}.cpu"] = process.cpu_percent()
                    values[f"{label}.mem_mb"] = process.memory_info().rss / 1_000_000
                    if label == "client":
                        continue
                    ports = [c.raddr.port for c in process.net_connections(kind="tcp") if c.raddr]
                values[f"{label}.pg"] = float(sum(port in self._postgres_ports for port in ports))
                values[f"{label}.redis"] = float(ports.count(self._redis_port))
            except psutil.Error as exc:
                self._warn_once(label, exc)
        servers = [values[f"{label}.pg"] for label in self._processes if f"{label}.pg" in values]
        if servers:
            values["servers.pg"] = sum(servers)
        return values

    def cpu_seconds(self, label: str) -> float | None:
        """The CPU time the process labelled `label` has used so far (user and system); None when it isn't watched."""
        process = self._processes.get(label)
        if process is None:
            return None
        try:
            used = process.cpu_times()
        except psutil.Error as exc:
            self._warn_once(label, exc)
            return None
        return used.user + used.system

    def _warn_once(self, source: str, exc: Exception) -> None:
        """Say once that a source can't be read, instead of once per sample."""
        if source not in self._failed:
            self._failed.add(source)
            log.warning("Can't read %s numbers (%s); they are left out of the report.", source, exc)


def read_from(path: Path, start: int) -> str:
    """What was written to the file at `path` from byte `start` on."""
    with path.open("rb") as file:
        file.seek(start)
        return file.read().decode(errors="replace")
