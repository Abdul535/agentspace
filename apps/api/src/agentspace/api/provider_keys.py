"""HTTP routes for each user's own API keys: list, save (checked first), remove (ADR-026, ADR-072)."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field

from agentspace.ai.key_check import KeyVerdict, check_daytona_key, check_openrouter_key, check_tavily_key
from agentspace.ai.providers import PROVIDER_LABELS, PROVIDERS
from agentspace.api.deps import DBDep, SecretBoxDep, SettingsDep, UserDep, spends
from agentspace.config import Settings
from agentspace.session.db import release
from agentspace.session.keys import list_keys, save_key
from agentspace.session.models import ProviderKeyRow
from agentspace.tools.web_search import TAVILY, TAVILY_LABEL
from agentspace.workspace.daytona import DAYTONA, DAYTONA_LABEL

router = APIRouter(prefix="/provider-keys", tags=["provider-keys"])

# TS: type KeyPurpose = "model" | "sandbox" | "search"
type KeyPurpose = Literal["model", "sandbox", "search"]

# Every key a user can save, in page order, with what it pays for: each model provider, the sandbox
# vendor (ADR-072), then web search (ADR-045).
KEY_PURPOSES: dict[str, KeyPurpose] = {**dict.fromkeys(PROVIDERS, "model"), DAYTONA: "sandbox", TAVILY: "search"}
KEY_LABELS: dict[str, str] = {**PROVIDER_LABELS, DAYTONA: DAYTONA_LABEL, TAVILY: TAVILY_LABEL}

# Checks a key for a provider: (provider, key) → verdict.
type KeyChecker = Callable[[str, str], Awaitable[KeyVerdict]]


def key_checker(settings: SettingsDep) -> KeyChecker:
    """The real check against each provider. Tests override this dependency, so they never call OpenRouter."""

    async def check(provider: str, api_key: str) -> KeyVerdict:
        """Tavily or Daytona for their own keys; otherwise OpenRouter, the only model provider registered today."""
        if provider == TAVILY:
            return await check_tavily_key(api_key)
        if provider == DAYTONA:
            return await check_daytona_key(api_key)
        return await check_openrouter_key(settings.openrouter_base_url, api_key)

    return check


KeyCheckerDep = Annotated[KeyChecker, Depends(key_checker)]


# TS: a Pydantic model is like a zod schema and its inferred type in one: it validates the body and types it.
class ProviderKeyPublic(BaseModel):
    """A provider and the user's key for it, if any; the key itself never leaves the server."""

    provider: str
    label: str
    """The provider's name to show, e.g. `OpenRouter`."""
    purpose: KeyPurpose
    """What the key pays for: `model` keys are needed to run, the `sandbox` key to run commands and use files,
    and the `search` key only turns on `web_search`."""
    last4: str | None
    """The saved key's last four characters; `None` when no key is saved."""
    updated_at: datetime | None


class ProviderKeySave(BaseModel):
    """The key to save; surrounding spaces from a paste are trimmed."""

    api_key: str = Field(min_length=8, max_length=500)


class ProviderKeySaved(ProviderKeyPublic):
    """The saved key, and whether the provider confirmed it works."""

    checked: bool
    """False when the provider couldn't be reached: the key is saved but unconfirmed."""


def public(provider: str, row: ProviderKeyRow | None) -> ProviderKeyPublic:
    """The provider's entry for the settings page."""
    return ProviderKeyPublic(
        provider=provider,
        label=KEY_LABELS.get(provider, provider),
        purpose=KEY_PURPOSES.get(provider, "model"),
        last4=row.last4 if row else None,
        updated_at=row.updated_at if row else None,
    )


def usable_keys(settings: Settings) -> list[str]:
    """The providers this server has a use for: the local backend runs nothing on Daytona."""
    return [provider for provider in KEY_PURPOSES if provider != DAYTONA or settings.workspace_backend == "daytona"]


def require_known(provider: str, settings: Settings) -> None:
    """A 404 for a provider name that isn't registered, or that this server doesn't use."""
    if provider not in usable_keys(settings):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown provider '{provider}'.")


@router.get("")
async def list_provider_keys(db: DBDep, user: UserDep, settings: SettingsDep) -> list[ProviderKeyPublic]:
    """Every key the caller can save, with the saved one for each or none."""
    rows = {row.provider: row for row in await list_keys(db, user.id)}
    return [public(provider, rows.get(provider)) for provider in usable_keys(settings)]


@router.put("/{provider}")
@spends("sandbox")
async def save_provider_key(
    provider: str,
    body: ProviderKeySave,
    db: DBDep,
    user: UserDep,
    box: SecretBoxDep,
    check: KeyCheckerDep,
    settings: SettingsDep,
) -> ProviderKeySaved:
    """Check the key with the provider, then add or replace it. A key the provider refuses is not saved."""
    require_known(provider, settings)
    api_key = body.api_key.strip()
    # The check calls the provider, seconds at worst: no connection is held meanwhile (ADR-074).
    await release(db)
    verdict = await check(provider, api_key)
    if verdict == "invalid":
        label = KEY_LABELS.get(provider, provider)
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{label} refused this key. Check that you copied all of it and that it isn't disabled.",
        )
    if verdict == "no_permission":
        # Only Daytona's keys have permissions we look at.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "This key can't create sandboxes. Make a new one in Daytona with the write:sandboxes permission.",
        )
    row = await save_key(db, box, user.id, provider, api_key)
    # TS: `**dict` spreads it into keyword arguments, like `{ ...entry, checked }`.
    return ProviderKeySaved(**public(provider, row).model_dump(), checked=verdict == "valid")


@router.delete("/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_provider_key(provider: str, db: DBDep, user: UserDep, settings: SettingsDep) -> Response:
    """Remove the caller's key; what it paid for stops working until they add one again."""
    require_known(provider, settings)
    row = await db.get(ProviderKeyRow, (user.id, provider))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No key is saved for this provider.")
    await db.delete(row)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
