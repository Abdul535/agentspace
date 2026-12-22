"""FastAPI dependencies shared by the routes: settings, database, user, rate limits, store, provider, catalog, runs and
queueing."""

from collections.abc import AsyncIterator, Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.messages import PlaybookStepMessage
from agentspace.ai.catalog import OpenRouterCatalog
from agentspace.ai.messages import UserMessage
from agentspace.ai.provider import Provider
from agentspace.ai.providers import PROVIDER_LABELS, MissingApiKeyError, UnknownProviderError
from agentspace.auth import AuthUser, require_user
from agentspace.config import Settings
from agentspace.encryption import SecretBox, SecretError
from agentspace.rate_limits import BudgetName, RateLimiter
from agentspace.runs import Claim, QueuedRun, Refuse, RunManager, RunRefusedError, SessionBusyError, TooManyRunsError
from agentspace.services import ProviderLookup, Services
from agentspace.session.db import open_db
from agentspace.session.models import LOCAL_USER_ID, RunKind, RunPriority, SessionRow, UserRow
from agentspace.session.store import SessionStore
from agentspace.tasks.manager import TaskManager
from agentspace.workspace.sandboxes import Sandboxes


# TS: FastAPI dependency injection. A route parameter typed `XDep` is filled by calling the function in
# `Depends(...)` on each request, like NestJS providers or a tRPC context.
def get_settings(request: Request) -> Settings:
    """The settings the app was created with."""
    return request.app.state.settings


SettingsDep = Annotated[Settings, Depends(get_settings)]  # TS: the type is Settings; Depends says how to get one


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """A DB session for one request, kept open until the response has been sent."""
    # TS: in a dependency, code after `yield` runs once the response is sent, like a `finally` block.
    async for db in open_db(request.app.state.db_factory):
        yield db


DBDep = Annotated[AsyncSession, Depends(get_db)]


async def get_user(db: DBDep, auth: Annotated[AuthUser | None, Depends(require_user)]) -> UserRow:
    """The caller's user row, saved on their first request; the local user when there is no login (ADR-025)."""
    # TS: `a if cond else b` is `cond ? a : b`; no token (local mode) means the local user.
    user_id, email = (auth.id, auth.email) if auth else (LOCAL_USER_ID, None)
    user = await db.get(UserRow, user_id)
    if user is None:
        user = UserRow(id=user_id, email=email)
        db.add(user)
        try:
            await db.commit()
        except IntegrityError:
            # Two first requests at once: the other one saved the row first.
            await db.rollback()
            user = await db.get(UserRow, user_id)
            assert user is not None
    elif email and user.email != email:
        # The email changed at the provider; keep ours current.
        user.email = email
        db.add(user)
        await db.commit()
    return user


UserDep = Annotated[UserRow, Depends(get_user)]


def get_user_id(auth: Annotated[AuthUser | None, Depends(require_user)]) -> str:
    """The caller's user id from their token alone, with no database read: for routes every tab polls (ADR-076).

    Unlike `get_user` it doesn't save a first-time user's row, so it suits only routes that read the user's data.
    """
    return auth.id if auth else LOCAL_USER_ID


UserIdDep = Annotated[str, Depends(get_user_id)]

SPENDS = "__agentspace_budget__"
"""The attribute `spends` puts on a route's function: the budget its requests spend."""


# TS: a decorator factory: `@spends("runs")` returns the decorator; `[F: ...]` keeps the route function's own type.
def spends[F: Callable[..., object]](budget: BudgetName) -> Callable[[F], F]:
    """Mark a route as spending `budget` instead of `cheap` (ADR-085); put it under the route's own decorator."""

    def mark(endpoint: F) -> F:
        """Note the budget on the route's function, where `rate_limited` reads it."""
        setattr(endpoint, SPENDS, budget)
        return endpoint

    return mark


async def rate_limited(request: Request, user_id: UserIdDep) -> None:
    """Spend a token of the caller's budget for this route (`cheap` unless it `spends` another), or 429 with
    `Retry-After` past it (ADR-085).

    It runs with the sign-in check, before the route's own dependencies: a refused request has touched nothing yet.
    A stream counts once, when it opens.
    """
    limiter: RateLimiter | None = request.app.state.rate_limiter
    if limiter is None:
        return
    # The matched route's function, which the router puts in the scope before any dependency runs.
    budget: BudgetName = getattr(request.scope.get("endpoint"), SPENDS, "cheap")
    refused = await limiter.spend(user_id, budget)
    if refused is None:
        return
    seconds = refused.retry_after
    detail = {
        "code": "rate_limited",
        "message": f"Too many requests: try again in {seconds} s.",
        "retry_after": seconds,
        "budget": budget,
    }
    raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail, headers={"Retry-After": str(seconds)})


def get_store(db: DBDep, user: UserDep) -> SessionStore:
    """The caller's session store on this request's DB session: it only sees their sessions."""
    return SessionStore(db, user.id)


StoreDep = Annotated[SessionStore, Depends(get_store)]


def get_services(request: Request) -> Services:
    """The process's shared services (`services.py`); tests swap fakes into them, which the worker sees too."""
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]


def get_catalog(services: ServicesDep) -> OpenRouterCatalog:
    """The app-wide model catalog, so its cache is shared by every request."""
    return services.catalog


CatalogDep = Annotated[OpenRouterCatalog, Depends(get_catalog)]


async def get_sandboxes(services: ServicesDep, db: DBDep, user: UserDep) -> Sandboxes | None:
    """The caller's sandboxes, on their own Daytona account (ADR-072); None with the local workspace backend."""
    return await services.sandboxes(db, user.id)


SandboxesDep = Annotated[Sandboxes | None, Depends(get_sandboxes)]


async def get_session_row(session_id: str, store: StoreDep) -> SessionRow:
    """The caller's session named in the path, or a 404, also when it is someone else's, so that leaks nothing."""
    session = await store.get(session_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {session_id} not found.")
    return session


SessionRowDep = Annotated[SessionRow, Depends(get_session_row)]


def get_secret_box(request: Request) -> SecretBox:
    """Encrypts and decrypts users' MCP env values (ADR-025)."""
    return request.app.state.secret_box


SecretBoxDep = Annotated[SecretBox, Depends(get_secret_box)]


async def provider_lookup(services: ServicesDep, db: DBDep, user: UserDep) -> ProviderLookup:
    """Builds a provider by name with the caller's own key for it (ADR-026), from the services' provider source.

    Raises `MissingApiKeyError` when no key is saved, `SecretError` when the saved one can't be decrypted.
    """
    return await services.providers(db, user.id)


ProviderLookupDep = Annotated[ProviderLookup, Depends(provider_lookup)]


def refusal(code: str, message: str) -> dict[str, str]:
    """An error body with a code the web app can act on (e.g. link to the key settings) and the text to show."""
    return {"code": code, "message": message}


def get_runs(request: Request) -> RunManager:
    """The app-wide run manager (ADR-007, ADR-029)."""
    return request.app.state.runs


RunsDep = Annotated[RunManager, Depends(get_runs)]


def get_tasks(request: Request) -> TaskManager:
    """The app-wide background task manager (ADR-055)."""
    return request.app.state.tasks


TasksDep = Annotated[TaskManager, Depends(get_tasks)]


def provider_or_refusal(lookup: ProviderLookup, provider: str) -> Provider:
    """The named provider with the caller's key; 422 for an unknown one, 409 `no_api_key` when the key is missing."""
    try:
        return lookup(provider)
    except UnknownProviderError as exc:
        # TS: `raise ... from exc` is `throw new Error(msg, { cause: exc })`.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except MissingApiKeyError as exc:
        label = PROVIDER_LABELS.get(provider, provider)
        detail = refusal("no_api_key", f"Add your {label} API key in Settings → API keys to start.")
        raise HTTPException(status.HTTP_409_CONFLICT, detail) from exc
    except SecretError as exc:
        label = PROVIDER_LABELS.get(provider, provider)
        detail = refusal(
            "no_api_key", f"Your saved {label} key can't be read any more. Add it again in Settings → API keys."
        )
        raise HTTPException(status.HTTP_409_CONFLICT, detail) from exc


def runnable_session(session: SessionRowDep, lookup: ProviderLookupDep) -> SessionRow:
    """The caller's session, if a run of it can get its provider; 422/409 otherwise, before anything is queued.

    The worker builds the provider again when it takes the run (ADR-037); this check gives the error while the
    request can still answer with it.
    """
    provider_or_refusal(lookup, session.provider)
    return session


RunnableSessionDep = Annotated[SessionRow, Depends(runnable_session)]


async def queue_run(
    runs: RunManager,
    session: SessionRow,
    store: SessionStore,
    kind: RunKind,
    *,
    prompt: UserMessage | PlaybookStepMessage | None = None,
    refuse: Refuse | None = None,
    claim: Claim | None = None,
) -> QueuedRun:
    """Queue a run of the session for a worker (ADR-037), or say why not: 409 busy or agent deleted, 429 at the cap,
    422 no work. A request's run is a person's: they wait for it, so it goes ahead of background work (ADR-084)."""
    if session.agent_deleted and kind != "undo":
        # Running it as the default agent would quietly give it every tool (ADR-059 §2). Undo only puts files back.
        detail = refusal(
            "agent_deleted",
            f"This chat's agent ({session.agent_name}) was deleted, so it can't run. Start a new chat to keep going.",
        )
        raise HTTPException(status.HTTP_409_CONFLICT, detail)
    try:
        return await runs.enqueue(
            session, store, kind, priority=RunPriority.PERSON, prompt=prompt, refuse=refuse, claim=claim
        )
    except SessionBusyError as exc:
        # TS: raising HTTPException ends the request with that status, like `throw new HTTPException(409)` in Hono.
        raise HTTPException(status.HTTP_409_CONFLICT, "This session is already running a prompt.") from exc
    except TooManyRunsError as exc:
        detail = refusal(
            "too_many_runs",
            f"You already have {exc.limit} sessions running, the most at once. "
            "Wait for one to finish or stop one, then send again.",
        )
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail) from exc
    except RunRefusedError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
