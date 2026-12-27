"""Sentry error reporting for the API and the worker (ADR-096): off unless `SENTRY_DSN` is set.

What reaches Sentry: unhandled errors, `log.error`/`log.exception` lines as issues, warnings and errors as logs,
and a sample of request traces. What never does: request bodies, query strings, cookies, IP addresses, code
variables, SQL parameters, prompts and replies. Only a signed-in user's id is attached, so an issue shows how
many people it hit.
"""

import logging
from collections.abc import Callable
from typing import Any, Literal

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

from agentspace.config import Settings

Service = Literal["api", "worker"]

# The spans that start a trace when a request or a terminal's socket comes in.
REQUEST_OPS = {"http.server", "websocket.server"}


def request_sampler(rate: float) -> Callable[[dict[str, Any]], float]:
    """How likely a trace is kept: `rate` for a request, the caller's choice when the browser sent one, else never."""

    def sample(context: dict[str, Any]) -> float:
        """Called by the SDK as each trace starts, with what it knows of its first span."""
        span = context["transaction_context"]
        if span["op"] not in REQUEST_OPS:
            # The worker's heartbeats, sweeps and runs query the database every few seconds outside any request;
            # each would be a trace of its own (Langfuse traces runs, ADR-018).
            return 0.0
        if span["data"].get("url.path") == "/health":
            # Docker and the load balancer ask every few seconds; a trace of each says nothing and spends the quota.
            return 0.0
        if context["parent_sampled"] is not None:
            # The web app's own trace reached us: keep it whole, or not at all.
            return float(context["parent_sampled"])
        return rate

    return sample


def start_sentry(settings: Settings, service: Service, *, transport: Transport | None = None) -> bool:
    """Start reporting to Sentry once per process, before the app is built; False (nothing done) without a DSN.

    `transport` replaces the network, for tests.
    """
    if not settings.sentry_dsn:
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        # Unset, the SDK reads `SENTRY_RELEASE` or the git commit; the deploy sets it to the image's tag.
        release=settings.sentry_release,
        # Every trace while checking a change locally; a sample where traffic is real, to keep within the quota.
        traces_sampler=request_sampler(1.0 if settings.sentry_environment == "development" else 0.1),
        integrations=[LoggingIntegration(level=logging.WARNING, event_level=logging.ERROR)],
        # Chats, keys and tokens pass through requests, queries and stack frames: none of it is sent.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_bodies": [],
            # An MCP sign-in's `code`, a terminal's `ticket`: the query string can be a credential.
            "url_query_params": {"mode": "off"},
            "stack_frame_variables": False,
            "database_query_data": False,
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
        },
        transport=transport,
        # Tells the SDK its setup checklist was followed, so it stops pointing coding agents at it.
        _experiments={"agent_setup_complete": True},
    )
    # The API and the worker run the same image (ADR-037); the tag tells their issues apart.
    sentry_sdk.set_tag("service", service)
    return True


def report_user(user_id: str) -> None:
    """Attach the signed-in user's id, and nothing else about them, to what this request reports."""
    # A no-op when Sentry is off. TS: like setting it on an AsyncLocalStorage store each request gets its own copy of.
    sentry_sdk.set_user({"id": user_id})
