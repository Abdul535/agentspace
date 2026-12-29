"""The FastAPI app: wires settings, the database and the routers together."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from agentspace.api.agents import router as agents_router
from agentspace.api.branches import router as branches_router
from agentspace.api.composio_apps import router as composio_apps_router
from agentspace.api.deps import rate_limited
from agentspace.api.export import router as export_router
from agentspace.api.files import router as files_router
from agentspace.api.groups import router as groups_router
from agentspace.api.images import router as images_router
from agentspace.api.mcp_servers import callback_router as mcp_callback_router
from agentspace.api.mcp_servers import router as mcp_router
from agentspace.api.memories import router as memories_router
from agentspace.api.models import router as models_router
from agentspace.api.outputs import router as outputs_router
from agentspace.api.playbooks import router as playbooks_router
from agentspace.api.playbooks import runs_router as playbook_runs_router
from agentspace.api.previews import router as previews_router
from agentspace.api.prompt_templates import commands_router, templates_router
from agentspace.api.provider_keys import router as provider_keys_router
from agentspace.api.quicktest import router as quicktest_router
from agentspace.api.schedules import router as schedules_router
from agentspace.api.sessions import router as sessions_router
from agentspace.api.skills import router as skills_router
from agentspace.api.snapshots import router as snapshots_router
from agentspace.api.tasks import router as tasks_router
from agentspace.api.terminal import router as terminal_router
from agentspace.api.terminal import socket_router as terminal_socket_router
from agentspace.api.todo_keys import router as todo_keys_router
from agentspace.api.transfers import Transfers
from agentspace.auth import TokenVerifier, require_user
from agentspace.config import Settings, get_settings
from agentspace.encryption import load_server_secret
from agentspace.metrics import cloudwatch
from agentspace.open_streams import CountOpenStreams, OpenStreams
from agentspace.preview.links import PreviewSigner
from agentspace.preview.previews import PortWatch
from agentspace.preview.proxy import PreviewProxy
from agentspace.rate_limits import RateLimiter, limiter_client
from agentspace.sentry import start_sentry
from agentspace.services import open_services
from agentspace.terminal.computer import Computer, NoComputer, find_computer
from agentspace.terminal.hub import TerminalHub
from agentspace.terminal.store import TerminalStore
from agentspace.worker import Worker

log = logging.getLogger(__name__)


def drop_passing_health_checks(record: logging.LogRecord) -> bool:
    """False for a `/health` access line under 400: Docker and the load balancer ask every few seconds."""
    # uvicorn's access record carries (client, method, path with query, http version, status) as its args.
    args = record.args
    if not isinstance(args, tuple) or len(args) != 5:
        return True
    path, status = args[2], args[4]
    # TS: `str.partition` is like `split("?", 2)`, always giving three parts, so `[0]` is the path without the query.
    return not (
        isinstance(path, str) and path.partition("?")[0] == "/health" and isinstance(status, int) and status < 400
    )


# At import, after uvicorn has configured its loggers and before it serves: a failing health check is still logged.
# TS: a plain function works as a filter here, no class needed: logging calls it and keeps the record when it's truthy.
logging.getLogger("uvicorn.access").addFilter(drop_passing_health_checks)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app; tests pass their own settings, e.g. a temporary data folder."""
    settings = settings or get_settings()

    # TS: code before `yield` runs at startup and code after it at shutdown, like a setup that returns a cleanup.
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        """Startup: the shared services (`services.py`), and the in-process worker in dev. Shutdown: the drain."""
        if app.state.auth is None:
            log.warning("AGENTSPACE_SUPABASE_URL is not set: no login, anyone who reaches the API can use it.")
        # An API server whose runs are left to workers drives none, so it opens no heartbeat connection (ADR-082).
        async with open_services(settings, drives_runs=settings.embedded_worker) as services:
            # TS: app.state is like Express's app.locals: values every request can reach.
            app.state.services = services
            app.state.settings = settings
            app.state.db_factory = services.db_factory
            app.state.secret_box = services.secret_box
            app.state.runs = services.runs
            app.state.tasks = services.tasks
            app.state.mcp = services.mcp
            # Each user's request budgets (ADR-085), counted on a Redis client of their own: a flood of requests waits
            # for its connections, never for the command client's, which run starts, Stop and terminals need (ADR-087).
            limiter_redis = limiter_client(settings.redis_url) if settings.enable_rate_limits else None
            app.state.rate_limiter = (
                RateLimiter(limiter_redis, settings.redis_prefix, settings.rate_budgets, redis_url=settings.redis_url)
                if limiter_redis is not None
                else None
            )
            # Dev runs everything from one command; production's API leaves runs to `agentspace-worker` (ADR-037).
            # The in-browser terminals this server runs or serves (ADR-062, ADR-080); leaving the block hands their
            # sandbox shells to other servers and ends the ones on this machine, before Redis closes.
            store = TerminalStore(services.redis, settings.redis_prefix, max_per_user=settings.max_terminals_per_user)

            async def computer(user_id: str, workspace_id: str) -> Computer | NoComputer:
                """Where a user's terminal runs, found without waking anything."""
                # Closed before the vendor calls: a terminal lives for hours and must not hold a connection.
                async with services.db_factory() as db:
                    sandboxes = await services.sandboxes(db, user_id)
                return await find_computer(workspace_id, settings=settings, sandboxes=sandboxes, start=False)

            hub = TerminalHub(
                store,
                services.hub,
                find=computer,
                idle_seconds=settings.terminal_idle_seconds,
                reconnect_seconds=settings.terminal_reconnect_seconds,
            )
            app.state.terminals = hub
            worker = Worker.from_services(services) if settings.embedded_worker else None
            if worker is not None:
                worker.open()
            # The open streams, which the API's autoscaling reads beside its CPU (ADR-082).
            streams: OpenStreams = app.state.open_streams
            reporting = (
                asyncio.create_task(
                    streams.report(cloudwatch, settings.worker_metrics_namespace, settings.worker_metrics_seconds),
                    name="api:open-streams",
                )
                if settings.worker_metrics == "cloudwatch"
                else None
            )
            try:
                async with hub:
                    yield
            finally:
                if reporting is not None:
                    reporting.cancel()
                    # TS: like Promise.allSettled: waits for it to stop without rethrowing its cancellation.
                    await asyncio.gather(reporting, return_exceptions=True)
                # Stop taking runs first; leaving `open_services` then drains the ones going (ADR-030 §3).
                if worker is not None:
                    await worker.close()
                if limiter_redis is not None:
                    await limiter_redis.aclose()

    app = FastAPI(title="agentspace", lifespan=lifespan)
    # Set here, not in lifespan, so tests can swap in a verifier with their own keys (ADR-024).
    app.state.auth = TokenVerifier(settings.supabase_url) if settings.supabase_url else None
    # Live previews (ADR-061): one port cache for the routes and the local proxy, so the two agree.
    app.state.preview_watch = PortWatch()
    app.state.preview_signer = PreviewSigner(load_server_secret(settings.secret_key, settings.data_dir))
    # The big transfers this server sends at once (ADR-086); set here, so a test can count or lower them.
    app.state.transfers = Transfers(settings.max_transfers, wait=settings.transfer_wait_seconds)

    @app.get("/health", tags=["health"])
    async def health() -> dict[str, str]:
        """For load balancers and uptime checks; the only route open without a sign-in."""
        return {"status": "ok"}

    # Every other route needs a signed-in user (a no-op in local mode), and spends a token of their budget for it
    # (ADR-085): the routes left out work before a sign-in, and none of them can be told apart by address (§3).
    signed_in = [Depends(require_user), Depends(rate_limited)]
    app.include_router(sessions_router, dependencies=signed_in)
    app.include_router(export_router, dependencies=signed_in)
    app.include_router(outputs_router, dependencies=signed_in)
    app.include_router(images_router, dependencies=signed_in)
    app.include_router(snapshots_router, dependencies=signed_in)
    app.include_router(files_router, dependencies=signed_in)
    app.include_router(previews_router, dependencies=signed_in)
    app.include_router(branches_router, dependencies=signed_in)
    app.include_router(tasks_router, dependencies=signed_in)
    app.include_router(models_router, dependencies=signed_in)
    app.include_router(skills_router, dependencies=signed_in)
    app.include_router(mcp_router, dependencies=signed_in)
    app.include_router(mcp_callback_router)
    app.include_router(provider_keys_router, dependencies=signed_in)
    app.include_router(quicktest_router, dependencies=signed_in)
    app.include_router(todo_keys_router, dependencies=signed_in)
    app.include_router(templates_router, dependencies=signed_in)
    app.include_router(commands_router, dependencies=signed_in)
    app.include_router(schedules_router, dependencies=signed_in)
    app.include_router(playbooks_router, dependencies=signed_in)
    app.include_router(playbook_runs_router, dependencies=signed_in)
    app.include_router(agents_router, dependencies=signed_in)
    app.include_router(groups_router, dependencies=signed_in)
    app.include_router(memories_router, dependencies=signed_in)
    app.include_router(composio_apps_router, dependencies=signed_in)
    app.include_router(terminal_router, dependencies=signed_in)
    # Signed in through its one-use ticket: a browser can't send a bearer header on a WebSocket (ADR-062).
    app.include_router(terminal_socket_router)
    if settings.workspace_backend == "local":
        # Signed `*.localhost` hosts are answered by the preview proxy before any route sees them; with
        # Daytona, its own proxy serves previews and no request here is one.
        app.add_middleware(
            PreviewProxy, settings=settings, signer=app.state.preview_signer, watch=app.state.preview_watch
        )
    # Added last, so it wraps everything, the preview proxy too: a stream holds this server whoever answers it.
    app.state.open_streams = OpenStreams()
    app.add_middleware(CountOpenStreams, streams=app.state.open_streams)
    return app


# The app `fastapi dev` / `fastapi run` serve (see `[tool.fastapi]` in pyproject.toml). Sentry starts first, so its
# FastAPI integration sees the app being built; tests call `create_app` themselves and never start it.
start_sentry(get_settings(), "api")
app = create_app()
