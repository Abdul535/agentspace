"""Sentry error reporting for the API and the worker (ADR-096): off unless `SENTRY_DSN` is set.

What reaches Sentry: unhandled errors, `log.error`/`log.exception` lines as issues, warnings and errors as logs,
and a sample of request traces. What never does: request bodies, query strings, cookies, IP addresses, code
variables, SQL parameters and the values Postgres quotes back, the commands and outgoing URLs the server runs,
preview links, prompts and replies. Only a signed-in user's id is attached, so an issue shows how many people it hit.
"""

import logging
import re
from collections.abc import Callable
from typing import Any, Literal

import sentry_sdk
from sentry_sdk.integrations.aiohttp import AioHttpIntegration
from sentry_sdk.integrations.httpx import HttpxIntegration
from sentry_sdk.integrations.httpx2 import Httpx2Integration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.stdlib import StdlibIntegration
from sentry_sdk.transport import Transport

from agentspace.config import Settings
from agentspace.preview.links import LABEL

Service = Literal["api", "worker", "todo-mcp"]

# Breadcrumbs and spans of what the server runs and calls. Stdlib records each subprocess's full command line (the
# agent's `bash` commands with the local backend) and http.client URLs; the HTTP clients record outgoing URLs, whose
# paths can hold a key (an MCP server's URL). None of it is worth that risk.
LEAKY_INTEGRATIONS = [StdlibIntegration, HttpxIntegration, Httpx2Integration, AioHttpIntegration]

FILTERED = "[Filtered]"
# Postgres quotes the offending row's values on a constraint error, with or without the `DETAIL:` the driver adds:
# "Key (name)=(…) already exists.", "Failing row contains (…)." Each pattern with a replacement that keeps the columns.
POSTGRES_VALUES = [
    (
        re.compile(r"Key \(([^)]*)\)=\(.*?\)( already exists| is not present| is still referenced)"),
        rf"Key (\1)=({FILTERED})\2",
    ),
    (re.compile(r"Failing row contains \(.*\)"), f"Failing row contains ({FILTERED})"),
]


def scrub(value: Any) -> Any:
    """`value` with every preview link's signed label and every row value Postgres quotes replaced, at any depth."""
    if isinstance(value, str):
        # A preview host is `<signed label>.localhost` (ADR-061): the label is the credential.
        value = LABEL.sub(FILTERED, value)
        for pattern, replacement in POSTGRES_VALUES:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        # TS: a dict comprehension, like Object.fromEntries(Object.entries(value).map(...)).
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


def scrub_event(event: Any, hint: Any) -> Any:
    """`before_send` and `before_send_log`: what is about to be sent, scrubbed."""
    return scrub(event)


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
        if LABEL.search(str(span["data"].get("url.full", ""))):
            # A request to a preview (ADR-061): its URL is the credential, and it's the user's app, not ours.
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
        disabled_integrations=LEAKY_INTEGRATIONS,
        before_send=scrub_event,
        before_send_log=scrub_event,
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
    # The API, the worker and the to-do server run the same image (ADR-037, ADR-107); the tag tells their issues apart.
    sentry_sdk.set_tag("service", service)
    return True


def report_user(user_id: str) -> None:
    """Attach the signed-in user's id, and nothing else about them, to what this request reports."""
    # A no-op when Sentry is off. TS: like setting it on an AsyncLocalStorage store each request gets its own copy of.
    sentry_sdk.set_user({"id": user_id})
