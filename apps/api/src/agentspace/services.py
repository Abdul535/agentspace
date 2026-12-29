"""What a process needs to queue, take and drive runs, opened the same way by the API and the worker (ADR-037)."""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

from asyncer import asyncify
from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.ai.catalog import OpenRouterCatalog
from agentspace.ai.provider import Provider
from agentspace.ai.providers import get_provider
from agentspace.blobs import Bucket
from agentspace.config import Settings
from agentspace.encryption import SecretBox, load_server_secret
from agentspace.mcp.composio import Composio
from agentspace.mcp.egress import GuardedTransport
from agentspace.mcp.manager import McpManager
from agentspace.mcp.sign_in import McpSignIn
from agentspace.metrics import cloudwatch
from agentspace.runs import RunManager
from agentspace.session.db import create_engine, create_heartbeat_engine, session_factory
from agentspace.session.keys import list_keys, read_key, seed_local_key
from agentspace.session.migrate import upgrade_to_head
from agentspace.stream_hub import READ_TIMEOUT_SECONDS, StreamHub
from agentspace.tasks.manager import TaskManager
from agentspace.tracing import Tracer
from agentspace.workspace.daytona import DAYTONA, DaytonaAccounts, DaytonaSandboxes
from agentspace.workspace.docker import DockerSandboxes
from agentspace.workspace.sandboxes import KeylessSandboxes, Sandboxes, SandboxSpec

log = logging.getLogger(__name__)

COMMAND_TIMEOUT_SECONDS = 10.0
"""How long a Redis command may wait for its reply. None of them blocks on Redis, so a slower one means trouble."""
POOL_WAIT_SECONDS = 5.0
"""How long a command waits for a free connection, when `redis_max_connections` are all busy, before it fails."""
BLOCKING_READS = 2
"""Connections of the client for reads that block: the stream hub's, and an idle worker's wait for the doorbell."""

# Builds a provider by name with the user's own key for it (ADR-026).
type ProviderLookup = Callable[[str], Provider]

# The provider lookup of one user, read from their saved keys; tests swap in one that returns a fake.
type ProviderSource = Callable[[AsyncSession, str], Awaitable[ProviderLookup]]

# One user's sandboxes, on their own vendor account (ADR-072); None with the local workspace backend (ADR-035).
type SandboxSource = Callable[[AsyncSession, str], Awaitable[Sandboxes | None]]


def command_client(url: str, max_connections: int) -> Redis:
    """A Redis client for commands, on at most `max_connections`: a burst waits its turn for one (ADR-075)."""
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=POOL_WAIT_SECONDS,
        decode_responses=True,
        socket_timeout=COMMAND_TIMEOUT_SECONDS,
    )
    return Redis.from_pool(pool)


def blocking_client(url: str) -> Redis:
    """A Redis client for reads that block, which hold their connection while they wait; never for a command."""
    # Its timeout is longer than the waits, or a quiet one would fail as a timeout.
    return Redis.from_url(
        url, decode_responses=True, socket_timeout=READ_TIMEOUT_SECONDS, max_connections=BLOCKING_READS
    )


async def local_workspaces(db: AsyncSession, user_id: str) -> Sandboxes | None:
    """The sandbox source of the local backend: nobody has any."""
    return None


def keyed_sandboxes(accounts: DaytonaAccounts, box: SecretBox) -> SandboxSource:
    """The production sandbox source: the user's saved Daytona key opens their own account, never the server's.

    Without a key, every use raises `SandboxKeyError`, so a run that only chats still works.
    """

    async def source(db: AsyncSession, user_id: str) -> Sandboxes:
        """The user's sandboxes; their key is read here, so a new key counts from the next run or request."""
        key = await read_key(db, box, user_id, DAYTONA)
        return accounts.for_key(key) if key else KeylessSandboxes(DaytonaSandboxes.home)

    return source


def docker_sandboxes(docker: DockerSandboxes) -> SandboxSource:
    """The sandbox source of the Docker backend: this machine's containers, for every user, with no key (ADR-106)."""

    async def source(db: AsyncSession, user_id: str) -> Sandboxes:
        """The same for everyone; a session's name tells its container apart."""
        return docker

    return source


def keyed_providers(settings: Settings, box: SecretBox) -> ProviderSource:
    """The production provider source: each user's saved keys, decrypted when a provider is built.

    The lookup raises `MissingApiKeyError` when no key is saved, `SecretError` when the saved one can't be read.
    """

    async def source(db: AsyncSession, user_id: str) -> ProviderLookup:
        """The user's lookup; their key rows are read once, here."""
        rows = {row.provider: row for row in await list_keys(db, user_id)}

        def lookup(name: str) -> Provider:
            """The provider, built with the user's key for it."""
            row = rows.get(name)
            return get_provider(name, settings, box.decrypt(user_id, row.api_key) if row else None)

        return lookup

    return source


# TS: a plain mutable record (no `frozen=True`): tests swap `providers`, `catalog` or `sandboxes` for fakes.
@dataclass
class Services:
    """The shared parts of one process: database, Redis, runs, MCP, catalog, sandboxes, providers, tracing."""

    settings: Settings
    secret_box: SecretBox
    db_factory: async_sessionmaker[AsyncSession]
    runs: RunManager
    mcp: McpManager
    mcp_sign_in: McpSignIn
    catalog: OpenRouterCatalog
    sandboxes: SandboxSource
    """Each user's sandboxes, on their own Daytona account (ADR-072), or this machine's Docker (ADR-106)."""
    providers: ProviderSource
    redis: Redis
    """The Redis client for commands, at most `redis_max_connections` at once; never for a read that blocks."""
    hub: StreamHub
    """Follows every Stream this process listens to with one Redis connection (ADR-075); run events go through
    `runs`, this is for other Streams (the test page's)."""
    tasks: TaskManager
    """Background tasks started by this process's runs, and the sweep of dead servers' tasks (ADR-055)."""
    composio: Composio | None = None
    """Each user's built-in `composio` MCP server (ADR-067); None without `COMPOSIO_API_KEY`."""


# TS: parameters after `*` must be passed by name (`drives_runs=False`), like a field of an options object.
@asynccontextmanager
async def open_services(settings: Settings, *, drives_runs: bool = True) -> AsyncGenerator[Services]:
    """Open everything, and on exit let runs finish for the grace period, interrupt the rest, and close it all.

    `drives_runs` is False for an API server that leaves runs to workers: it checks in for none, so it opens no
    heartbeat connection of its own (ADR-082). Fails at once, with how to fix it, when Redis can't be reached.
    """
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    # Before migrating: a migration encrypts the MCP env values saved before ADR-025.
    box = SecretBox(load_server_secret(settings.secret_key, settings.data_dir))
    if settings.auto_migrate:
        await asyncify(upgrade_to_head)(settings.database_url, box)
    engine = create_engine(
        settings.database_url,
        pool_size=settings.database_pool_size,
        statement_timeout_ms=settings.database_statement_timeout_ms,
        # Requests and runs through the transaction pooler when one is set (ADR-081); the migrations above and the
        # heartbeat below keep `database_url`.
        transaction_pooler_port=settings.database_transaction_pooler_port,
    )
    # Where shown files and stored pictures keep their bytes (ADR-086): every DB session carries it. None keeps them in
    # their rows, as locally.
    db_factory = session_factory(engine, bucket=Bucket.from_settings(settings))
    # One more connection, for heartbeats alone: a slow database that fills the pool above can't make this
    # process's runs look dead to the others (ADR-079). A process that drives none only sweeps other servers' runs,
    # which can wait for the pool: its share of the session pooler, where connections are scarcest, stays free.
    beat_engine = create_heartbeat_engine(settings.database_url) if drives_runs else None
    if not settings.supabase_url:
        # Local mode pays with the local user's own keys like everyone else; `.env` only fills them once (ADR-026).
        for provider, env_key in (("openrouter", settings.openrouter_api_key), (DAYTONA, settings.daytona_api_key)):
            if not env_key:
                continue
            async with db_factory() as db:
                if await seed_local_key(db, box, provider, env_key):
                    log.info("Saved the %s key from the environment as the local user's.", provider)
    # Langfuse traces of each run (ADR-018); a no-op without keys.
    tracer = Tracer.from_settings(settings)
    # Run events, stop/steer requests and the queue's doorbell, shared by every process (ADR-029, ADR-037), on two
    # clients (ADR-075): a few connections for commands, and one for the hub's read of every Stream (plus a worker's
    # doorbell), so reads that wait never take the connections commands need.
    redis = command_client(settings.redis_url, settings.redis_max_connections)
    reader = blocking_client(settings.redis_url)
    try:
        await redis.ping()
    except RedisConnectionError as exc:
        # Host and port only: a production URL carries the password.
        url = urlsplit(settings.redis_url)
        where = f"{url.hostname}:{url.port or 6379}"
        raise RuntimeError(
            f"No Redis at {where}. Locally, `bash scripts/db.sh` (or `pnpm dev:api`) starts it."
        ) from exc
    # The wake Stream is this process's alone: a random name, so a restart or a second process never shares it.
    hub = StreamHub(reader, redis, wake_key=f"{settings.redis_prefix}hub:{uuid.uuid4().hex}:wake")
    hub.open()
    runs = RunManager(
        db_factory,
        redis,
        hub=hub,
        reader=reader,
        beat_db=session_factory(beat_engine) if beat_engine is not None else None,
        prefix=settings.redis_prefix,
        tracer=tracer,
        max_per_user=settings.max_runs_per_user,
        heartbeat_seconds=settings.run_heartbeat_seconds,
        stale_seconds=settings.run_stale_seconds,
        metrics=cloudwatch if settings.worker_metrics == "cloudwatch" else None,
        metrics_namespace=settings.worker_metrics_namespace,
    )
    runs.open()
    tasks = TaskManager(runs, settings)
    tasks.open()
    # Each session's MCP server processes (ADR-017); a running session's are never stopped as idle.
    mcp = McpManager(
        wait_timeout=settings.mcp_wait_seconds,
        call_timeout=settings.mcp_call_timeout_seconds,
        idle_timeout=settings.mcp_idle_seconds,
        is_busy=runs.owns,
        # Our own to-do server is on a private address (ADR-107); every other URL must be public.
        make_http_transport=lambda: GuardedTransport(our_own=settings.todo_mcp_url),
    )
    mcp.start()
    # Sign-ins to remote MCP servers (ADR-047); through the manager's network, so a test's fake covers both.
    mcp_sign_in = McpSignIn(db_factory, box, make_transport=lambda: mcp.make_http_transport())
    mcp.auth_for = mcp_sign_in.auth_for
    # A Daytona client per user's key, the unused ones closed past a bound (ADR-072, ADR-083); None keeps workspaces on
    # this machine.
    daytona: DaytonaAccounts | None = None
    sandboxes: SandboxSource = local_workspaces
    if settings.workspace_backend != "local":
        spec = SandboxSpec(
            memory_gib=settings.sandbox_memory_gib,
            auto_stop_minutes=settings.sandbox_auto_stop_minutes,
            auto_archive_minutes=settings.sandbox_auto_archive_minutes,
            network=settings.sandbox_network,
            allowed_domains=tuple(settings.sandbox_allowed_domains),
        )
        if settings.workspace_backend == "daytona":
            daytona = DaytonaAccounts(spec)
            sandboxes = keyed_sandboxes(daytona, box)
        else:
            sandboxes = docker_sandboxes(DockerSandboxes(spec))
    try:
        yield Services(
            settings=settings,
            secret_box=box,
            db_factory=db_factory,
            runs=runs,
            mcp=mcp,
            mcp_sign_in=mcp_sign_in,
            catalog=OpenRouterCatalog(settings.openrouter_base_url),
            sandboxes=sandboxes,
            providers=keyed_providers(settings, box),
            redis=redis,
            hub=hub,
            tasks=tasks,
            composio=Composio(settings.composio_api_key, db_factory) if settings.composio_api_key else None,
        )
    finally:
        # The drain (ADR-030 §3): runs finish for the grace period, then the rest end as interrupted.
        # Tasks too (ADR-055), at the same time, so the grace period isn't spent twice.
        await asyncio.gather(
            runs.shutdown(settings.shutdown_grace_seconds), tasks.shutdown(settings.shutdown_grace_seconds)
        )
        await mcp.shutdown()
        if daytona is not None:
            await daytona.close()  # after the runs, which use it until they stop
        # After the runs stop, so their last observations are sent too; off the event loop, since it blocks.
        await asyncify(tracer.shutdown)()
        # After the runs too, which follow Streams until they stop; streams still open are cut, and resume elsewhere.
        await hub.close()
        await reader.aclose()
        await redis.aclose()
        await engine.dispose()
        if beat_engine is not None:
            await beat_engine.dispose()
