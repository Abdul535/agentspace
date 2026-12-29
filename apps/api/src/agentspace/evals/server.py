"""The API the eval runner starts (ADR-066 §2): the real app, signing in with the runner's key, plus the oracle model.

Served with `uvicorn --factory agentspace.evals.server:create_eval_app`; the production app never imports this.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.evals.oracle import OracleScripts, with_oracle
from agentspace.evals.signin import ISSUER_BASE, PublicKey
from agentspace.main import create_app
from agentspace.todo_mcp.server import create_app as create_todo_app


class EvalServerSettings(BaseSettings):
    """What the runner passes the eval API on top of the usual `AGENTSPACE_` settings."""

    model_config = SettingsConfigDict(env_prefix="AGENTSPACE_EVAL_", extra="ignore")

    public_jwk: str = Field(min_length=1)
    """The runner's public key as a JWK: the only key whose tokens this API accepts."""
    oracle_dir: Path
    """Where the runner writes each trial's oracle script (`oracle.OracleScripts`)."""


def create_eval_app() -> FastAPI:
    """The app with the runner's sign-in and the oracle model; fails at startup when the runner's settings are bad."""
    # Its required fields come from the environment; it raises at startup when the runner didn't set them.
    evals = EvalServerSettings()
    settings = Settings(supabase_url=ISSUER_BASE)
    app = create_app(settings)
    # Tokens are checked exactly as Supabase's are; only where the public key comes from differs (ADR-066 §2).
    app.state.auth = TokenVerifier(ISSUER_BASE, keys=PublicKey(evals.public_jwk))
    scripts = OracleScripts(evals.oracle_dir)
    # The to-do MCP server (ADR-107) in the same process, so a run starts and stops one server; the agent still reaches
    # it over HTTP with its key.
    todo_app = create_todo_app(settings)
    app.mount(httpx.URL(settings.todo_mcp_url).path.removesuffix("/mcp"), todo_app)
    started = app.router.lifespan_context

    # Wraps the app's startup so the oracle is in place before the first request or worker take.
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[Any]:
        """The app's own startup, then the oracle model added to every user's providers."""
        # A mounted app's own startup never runs by itself. TS: like nesting two `await using` in one line.
        async with started(app) as state, todo_app.router.lifespan_context(todo_app):
            services = app.state.services
            services.providers = with_oracle(services.providers, scripts)
            yield state

    app.router.lifespan_context = lifespan
    return app
