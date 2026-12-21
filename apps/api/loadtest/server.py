"""The API a load test talks to: the real app (`create_app`), answering every run with the load-test model.

Served from `apps/api` with `uv run uvicorn --factory loadtest.server:create_app`. With `AGENTSPACE_LOADTEST_PUBLIC_JWK`
set, it accepts tokens the load tester signs for any user id, checked exactly as Supabase's are (the eval API's
mechanism, ADR-066 §2); without it there is no login and every request is the one local user.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from pydantic_settings import BaseSettings, SettingsConfigDict

from agentspace.auth import TokenVerifier
from agentspace.evals.signin import ISSUER_BASE, PublicKey
from agentspace.main import create_app as create_agentspace_app
from loadtest.fake_model import load_test_settings, use_fake_model


# TS: like parsing process.env with a zod schema: each field is read from `AGENTSPACE_LOADTEST_<NAME>`.
class LoadTestServerSettings(BaseSettings):
    """What the load tester passes the API on top of the usual `AGENTSPACE_` settings."""

    model_config = SettingsConfigDict(env_prefix="AGENTSPACE_LOADTEST_", extra="ignore")

    public_jwk: str | None = None
    """The load tester's public key as a JWK: set, the only key whose tokens the API accepts; unset, no login."""


def create_app() -> FastAPI:
    """The app with the load-test model and, when given a key, the load tester's sign-in."""
    jwk = LoadTestServerSettings().public_jwk
    app = create_agentspace_app(load_test_settings(signed=jwk is not None))
    if jwk is not None:
        # The production verifier with a fixed public key in place of a JWKS fetch: no load-test switch in auth.
        app.state.auth = TokenVerifier(ISSUER_BASE, keys=PublicKey(jwk))
    started = app.router.lifespan_context

    # TS: wraps the app's startup, like decorating a setup function that returns its cleanup.
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[Any]:
        """The app's own startup, then the fake model, before the first request."""
        async with started(app) as state:
            use_fake_model(app.state.services)
            yield state

    app.router.lifespan_context = lifespan
    return app
