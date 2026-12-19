"""Swap fakes into an app's services, so the routes and the in-process worker that drives runs both use them."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.ai.catalog import OpenRouterCatalog
from agentspace.ai.provider import Provider
from agentspace.services import ProviderLookup, ProviderSource, SandboxSource, Services
from agentspace.workspace.sandboxes import Sandboxes

UNSET = object()


def fixed(provider: Provider) -> ProviderSource:
    """A provider source that gives every user `provider`, whatever its name."""

    async def source(db: AsyncSession, user_id: str) -> ProviderLookup:
        """The same fake for everyone."""
        return lambda name: provider

    return source


def fixed_sandboxes(sandboxes: Sandboxes | None) -> SandboxSource:
    """A sandbox source that gives every user the same `sandboxes`."""

    async def source(db: AsyncSession, user_id: str) -> Sandboxes | None:
        """The same fake for everyone."""
        return sandboxes

    return source


def apply(services: Services, providers: ProviderSource | None, catalog: object, sandboxes: object) -> None:
    """Set the given fakes on the services."""
    if providers is not None:
        services.providers = providers
    if catalog is not UNSET:
        services.catalog = cast(OpenRouterCatalog, catalog)
    if sandboxes is not UNSET:
        services.sandboxes = fixed_sandboxes(cast(Sandboxes | None, sandboxes))


def use_fakes(
    target: FastAPI | TestClient,
    *,
    provider: Provider | None = None,
    providers: ProviderSource | None = None,
    catalog: object = UNSET,
    sandboxes: object = UNSET,
) -> None:
    """Give the app these fakes: now if it is running, else as soon as it starts.

    `provider` gives everyone that one provider; `providers` is a whole provider source, for when the lookup fails.
    """
    if provider is not None:
        providers = fixed(provider)
    app = cast(FastAPI, target.app) if isinstance(target, TestClient) else target
    services = getattr(app.state, "services", None)
    if services is not None:
        apply(services, providers, catalog, sandboxes)
        return
    started = app.router.lifespan_context

    # TS: wraps the app's startup, like decorating a setup function that returns its cleanup.
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[Any]:
        """The app's own startup, then the fakes, before any request or worker take."""
        async with started(app) as state:
            apply(app.state.services, providers, catalog, sandboxes)
            yield state

    app.router.lifespan_context = lifespan
