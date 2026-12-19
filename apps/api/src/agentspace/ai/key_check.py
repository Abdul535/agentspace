"""Checks a user's API key with one cheap call to its provider before it is saved (ADR-026, ADR-045, ADR-072)."""

from typing import Literal

import httpx

# `unknown`: the provider couldn't be reached or answered oddly, so the key may still be fine.
# `no_permission`: the key works but may not do what we need it for.
type KeyVerdict = Literal["valid", "invalid", "no_permission", "unknown"]

CHECK_TIMEOUT = httpx.Timeout(10)


async def check_openrouter_key(
    base_url: str, api_key: str, transport: httpx.AsyncBaseTransport | None = None
) -> KeyVerdict:
    """Ask OpenRouter about the key (`GET /key`), which costs nothing and runs no model."""
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT, transport=transport) as client:
            response = await client.get(f"{base_url.rstrip('/')}/key", headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError:
        return "unknown"
    if response.status_code in (401, 403):
        return "invalid"
    return "valid" if response.is_success else "unknown"


async def check_tavily_key(api_key: str, transport: httpx.AsyncBaseTransport | None = None) -> KeyVerdict:
    """Ask Tavily for the key's usage (`GET /usage`), which runs no search and spends no credit."""
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT, transport=transport) as client:
            response = await client.get("https://api.tavily.com/usage", headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError:
        return "unknown"
    if response.status_code in (401, 403):
        return "invalid"
    return "valid" if response.is_success else "unknown"


async def check_daytona_key(api_key: str, transport: httpx.AsyncBaseTransport | None = None) -> KeyVerdict:
    """Ask Daytona about the key (`GET /api-keys/current`), which starts no sandbox, and whether it may create one."""
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT, transport=transport) as client:
            response = await client.get(
                "https://app.daytona.io/api/api-keys/current", headers={"Authorization": f"Bearer {api_key}"}
            )
    except httpx.HTTPError:
        return "unknown"
    if response.status_code in (401, 403):
        return "invalid"
    if not response.is_success:
        return "unknown"
    try:
        permissions = response.json()["permissions"]
    except (ValueError, KeyError, TypeError):
        return "unknown"
    if not isinstance(permissions, list):
        return "unknown"
    return "valid" if "write:sandboxes" in permissions else "no_permission"
