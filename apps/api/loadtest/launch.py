"""Starts the API and the run workers for a load test, the way production runs them, and stops them afterwards.

Each run gets a fresh database (`agentspace_loadtest_<run>` on the local Postgres) and its own Redis key prefix,
both deleted at the end, so it never touches the dev database or another run. The API is one uvicorn process without
reload and without the embedded worker (or several, side by side on that database and Redis, like tasks behind the
load balancer); each worker is a separate process, as in production (ADR-037). They answer with the load-test model
(`fake_model.py`) and accept the tokens this run signs (ADR-066 §2).
"""

import asyncio
import os
import shutil
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import asyncpg
import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.engine import make_url

from agentspace.config import Settings
from agentspace.evals.signin import SignIn
from loadtest.sampler import admin_url
from loadtest.worker import READY

API_DIR = Path(__file__).resolve().parents[1]
"""`apps/api`: the servers run from here, so they read the same `.env` as `pnpm dev:api`."""
START_SECONDS = 60.0
"""How long the API and the worker get to start; a new database migrates in under a second."""
STOP_SECONDS = 20.0
ADMIN_SECONDS = 60.0
"""The longest creating or dropping a database, or deleting a run's Redis keys, may take."""

# Settings that would differ between developers' `.env` files: pinned, so every machine measures the same app.
# `--env` can still change any of them for one run.
PINNED = {
    "AGENTSPACE_EMBEDDED_WORKER": "false",
    # Rereads chats with a model in the background; off, so a run measures only the scenario's load.
    "AGENTSPACE_MEMORY_REFLECTOR_ENABLED": "false",
    "AGENTSPACE_ENABLE_WEB_TOOLS": "false",
    "AGENTSPACE_ENABLE_MCP": "false",
    "AGENTSPACE_ENABLE_BASH": "false",
    # Any page may open a terminal socket, so the load tester's own socket isn't refused for its Origin.
    "AGENTSPACE_PUBLIC_WEB_URL": "",
}


OWNED = {
    # Set for each run by `launch`.
    "AGENTSPACE_DATABASE_URL",
    "AGENTSPACE_REDIS_URL",
    "AGENTSPACE_REDIS_PREFIX",
    "AGENTSPACE_DATA_DIR",
    "AGENTSPACE_WORKER_CONCURRENCY",
    "AGENTSPACE_LOADTEST_PUBLIC_JWK",
    "AGENTSPACE_LOCAL_PREVIEW_ORIGIN",
    # Fixed by `load_test_settings`, so a run never reaches a paid or remote service.
    "AGENTSPACE_SUPABASE_URL",
    "AGENTSPACE_WORKSPACE_BACKEND",
}
"""Settings `--env` can't change, since the run sets them itself."""


class LaunchError(Exception):
    """The servers couldn't be started; says why, with the end of the failing server's log."""


# TS: @dataclass writes the constructor from the fields; frozen=True makes instances read-only, like Readonly<T>.
@dataclass(frozen=True)
class Servers:
    """The servers a scenario runs against."""

    url: str
    database_url: str
    redis_url: str
    processes: dict[str, int]
    """Their pids by label (`api`, `api2`..., `worker`, `worker2`...), for the sampler."""
    logs: dict[str, Path]
    """Their log files, by the same labels."""
    signin: SignIn | None
    """Signs a token for any user id; None for an API without login (one local user)."""
    urls: tuple[str, ...] = ()
    """Every API's address, `url` first; empty for the one at `url`."""
    data_dir: Path | None = None
    """Their data folder (`AGENTSPACE_DATA_DIR`), which holds the chats' workspaces; None for servers at `--api-url`."""

    @property  # TS: a getter: `servers.apis`, no call
    def apis(self) -> tuple[str, ...]:
        """Every API's address, `url` first."""
        return self.urls or (self.url,)


# TS: turns a generator into an `async with` resource: code before `yield` sets up, code after it cleans up.
@asynccontextmanager
async def launch(
    run_dir: Path,
    settings: Settings,
    *,
    worker_slots: int,
    extra_env: dict[str, str],
    keep: bool,
    apis: int = 1,
    workers: int = 1,
) -> AsyncGenerator[Servers]:
    """Start `apis` APIs and `workers` workers for one run and yield them; stopped at the end, their database and data
    deleted unless `keep`."""
    run_id = run_dir.name.replace("-", "_")
    database = f"agentspace_loadtest_{run_id}"[:63]
    redis_prefix = f"agentspace-loadtest:{run_id}:"
    database_url = make_url(settings.database_url).set(database=database).render_as_string(hide_password=False)
    signin = SignIn()
    ports = free_ports(apis)
    data_dir = run_dir / "data"
    env = {
        **os.environ,
        "AGENTSPACE_DATABASE_URL": database_url,
        "AGENTSPACE_REDIS_URL": settings.redis_url,
        "AGENTSPACE_REDIS_PREFIX": redis_prefix,
        "AGENTSPACE_DATA_DIR": str(data_dir),
        "AGENTSPACE_WORKER_CONCURRENCY": str(worker_slots),
        "AGENTSPACE_LOADTEST_PUBLIC_JWK": signin.public_jwk(),
        "AGENTSPACE_LOCAL_PREVIEW_ORIGIN": f"http://localhost:{ports[0]}",
        **PINNED,
        **extra_env,
    }
    urls = tuple(f"http://127.0.0.1:{each}" for each in ports)
    # TS: like a stack of `finally` blocks: each cleanup pushed runs when the block ends, the last pushed first.
    async with AsyncExitStack() as cleanup:
        await create_database(settings.database_url, database)
        if not keep:
            cleanup.push_async_callback(drop_database, settings.database_url, database)
            cleanup.push_async_callback(delete_keys, settings.redis_url, redis_prefix)
            # The chats' workspace folders; pushed before the servers' stops, so it runs after both have exited.
            cleanup.callback(shutil.rmtree, data_dir, ignore_errors=True)
        # As the production image runs it (apps/api/Dockerfile): one process, no reload, a short graceful shutdown.
        command = [sys.executable, "-m", "uvicorn", "--factory", "loadtest.server:create_app", "--host", "127.0.0.1"]
        processes: dict[str, int] = {}
        logs: dict[str, Path] = {}
        for index, (port, url) in enumerate(zip(ports, urls, strict=True)):
            label = "api" if index == 0 else f"api{index + 1}"
            # The first API migrates the new database; the others start on it as it is, like the worker.
            api_env = env if index == 0 else {**env, "AGENTSPACE_AUTO_MIGRATE": "false"}
            logs[label] = run_dir / f"{label}.log"
            api_command = [*command, "--port", str(port), "--timeout-graceful-shutdown", "5"]
            api = await start(api_command, api_env, logs[label])
            cleanup.push_async_callback(stop, api)
            await wait_until_healthy(url, api, logs[label])
            processes[label] = api.pid
        worker_env = {**env, "AGENTSPACE_AUTO_MIGRATE": "false"}
        for index in range(workers):
            label = "worker" if index == 0 else f"worker{index + 1}"
            logs[label] = run_dir / f"{label}.log"
            worker = await start([sys.executable, "-m", "loadtest.worker"], worker_env, logs[label])
            cleanup.push_async_callback(stop, worker)
            await wait_for_line(worker, logs[label], READY)
            processes[label] = worker.pid
        yield Servers(urls[0], database_url, settings.redis_url, processes, logs, signin, urls, data_dir)


async def create_database(server_url: str, name: str) -> None:
    """Create database `name` on the server of `server_url`, empty (the API migrates it)."""
    connection = await connect_admin(server_url)
    try:
        # A database name can't be a query parameter; `name` is built by `launch`, never from input.
        await connection.execute(f'CREATE DATABASE "{name}"', timeout=ADMIN_SECONDS)
    finally:
        await connection.close()


async def drop_database(server_url: str, name: str) -> None:
    """Drop database `name`, closing any connection a server left behind; a failure only warns, never hides a result."""
    try:
        connection = await connect_admin(server_url)
        try:
            await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)', timeout=ADMIN_SECONDS)
        finally:
            await connection.close()
    except (LaunchError, OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
        print(f"Couldn't drop the load-test database {name} ({exc}); drop it by hand.", file=sys.stderr)


async def delete_keys(redis_url: str, prefix: str) -> None:
    """Delete the keys under `prefix` (the runs' event streams would expire within the hour); a failure only warns."""
    redis = Redis.from_url(redis_url, socket_timeout=ADMIN_SECONDS, socket_connect_timeout=10)
    try:
        keys = [key async for key in redis.scan_iter(match=f"{prefix}*", count=1000)]
        for start in range(0, len(keys), 1000):
            await redis.unlink(*keys[start : start + 1000])
    except RedisError as exc:
        print(f"Couldn't delete the load-test keys {prefix}* ({exc}); they expire within the hour.", file=sys.stderr)
    finally:
        await redis.aclose()


async def connect_admin(server_url: str) -> asyncpg.Connection:
    """A connection to the server's `postgres` database, or a `LaunchError` saying how to start Postgres."""
    url = make_url(server_url)
    try:
        return await asyncpg.connect(admin_url(server_url), timeout=10)
    except (OSError, asyncpg.PostgresError) as exc:
        raise LaunchError(
            f"Can't reach Postgres at {url.host}:{url.port} ({exc}). Start it with `bash scripts/db.sh --server`."
        ) from exc


def free_ports(count: int) -> list[int]:
    """`count` different ports nothing listens on right now."""
    # shortcut: another process could take one before uvicorn binds; the health wait then shows the log. Fine locally.
    # TS: an ExitStack closes everything entered into it when the block ends; here, every socket held meanwhile.
    with ExitStack() as held:
        ports = []
        for _ in range(count):
            # Each socket stays bound until all are picked, so the system can't hand out the same port twice.
            sock = held.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
        return ports


async def start(command: list[str], env: dict[str, str], log_path: Path) -> asyncio.subprocess.Process:
    """Start a server from `apps/api`, its output going to `log_path`."""
    with log_path.open("wb") as log:
        # The child gets its own copy of the file handle, so ours can close right away.
        return await asyncio.create_subprocess_exec(*command, cwd=API_DIR, env=env, stdout=log, stderr=log)


async def stop(process: asyncio.subprocess.Process) -> None:
    """Ask the server to shut down (it drains like a deploy), and kill it if it takes too long."""
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), STOP_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()


async def wait_until_healthy(url: str, process: asyncio.subprocess.Process, log_path: Path) -> None:
    """Return once `GET /health` answers; `LaunchError` with the log's end if the API exits or never answers."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + START_SECONDS
    async with httpx.AsyncClient(timeout=2) as http:
        while loop.time() < deadline:
            if process.returncode is not None:
                raise LaunchError(f"The API exited at startup. Its log ends:\n{tail(log_path)}")
            try:
                if (await http.get(f"{url}/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass  # not listening yet
            await asyncio.sleep(0.25)
    raise LaunchError(f"The API didn't answer within {START_SECONDS:.0f} s. Its log ends:\n{tail(log_path)}")


async def wait_for_line(process: asyncio.subprocess.Process, log_path: Path, line: str) -> None:
    """Return once `line` shows in the log; `LaunchError` with the log's end if the process exits or never says it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + START_SECONDS
    while loop.time() < deadline:
        if line in log_path.read_text(errors="replace"):
            return
        if process.returncode is not None:
            raise LaunchError(f"The worker exited at startup. Its log ends:\n{tail(log_path)}")
        await asyncio.sleep(0.25)
    raise LaunchError(f"The worker didn't start within {START_SECONDS:.0f} s. Its log ends:\n{tail(log_path)}")


def tail(path: Path, lines: int = 30) -> str:
    """The last lines of a log file."""
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
