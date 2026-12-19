"""The model catalog: which models a session can switch to, fetched from OpenRouter (ADR-005)."""

import time

import httpx
from pydantic import BaseModel

from agentspace.ai.provider import Price

CACHE_SECONDS = 3600  # 1 hour
FETCH_TIMEOUT = httpx.Timeout(15)
OFFERED_VENDOR = "anthropic/"
"""The start of every model id the pickers offer: only Anthropic's, for now (ADR-071)."""


# TS: a Pydantic model is a zod schema and its inferred type in one: fields are validated on construction.
class ModelInfo(BaseModel):
    """One model the picker can offer."""

    provider: str
    id: str
    name: str
    context_length: int | None
    input_price: float | None
    """US dollars per million input tokens; None when the price varies, as for routers like `openrouter/auto`."""
    output_price: float | None
    """US dollars per million output tokens; None when the price varies."""
    cache_read_price: float | None = None
    """US dollars per million prompt tokens read from the prompt cache (ADR-053); None when not listed."""
    cache_write_price: float | None = None
    """US dollars per million prompt tokens written to the prompt cache (5-minute TTL); None when not listed."""
    reasoning: bool = False
    """Whether the model takes a thinking level (OpenRouter's `reasoning` parameter, ADR-012)."""
    image_input: bool = False
    """Whether the model can see images (`"image"` in OpenRouter's `architecture.input_modalities`, ADR-015)."""
    created: int = 0
    """When OpenRouter listed it, in Unix seconds; 0 when not given. Orders the pickers, newest first (ADR-071)."""

    def price(self) -> Price | None:
        """Its list price, to estimate what a reply cost; None when either side varies or is missing."""
        if self.input_price is None or self.output_price is None:
            return None
        return Price(
            input=self.input_price,
            output=self.output_price,
            cache_read=self.cache_read_price,
            cache_write=self.cache_write_price,
        )


class CatalogError(Exception):
    """The catalog couldn't be fetched and nothing is cached."""


class OpenRouterCatalog:
    """OpenRouter's tool-capable models, cached in memory for an hour."""

    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.transport = transport
        self._models: list[ModelInfo] = []
        self._fetched_at = 0.0

    async def models(self) -> list[ModelInfo]:
        """The cached list, refetched once it's an hour old; a failed refetch keeps serving the old list."""
        if self._models and time.monotonic() - self._fetched_at < CACHE_SECONDS:
            return self._models
        try:
            self._models = await self._fetch()
            self._fetched_at = time.monotonic()
        # TS: one `except` can catch several error classes, like `catch (e)` + `if (e instanceof A || e instanceof B)`.
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            if not self._models:
                raise CatalogError(f"Couldn't load models from OpenRouter: {exc}") from exc
        return self._models

    async def _fetch(self) -> list[ModelInfo]:
        """GET `/models` (public, no API key) and keep the models that can call tools."""
        # TS: `async with` closes the client on exit, like `await using client = ...`.
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, transport=self.transport) as client:
            response = await client.get(f"{self.base_url}/models")
            response.raise_for_status()
            data = response.json()["data"]
        # The agent loop needs tool calling, so models without it are useless here.
        # TS: a list comprehension, like data.filter(...).map(...) in one expression.
        models = [to_model_info(raw) for raw in data if "tools" in (raw.get("supported_parameters") or [])]
        return sorted(models, key=lambda model: model.name.lower())


def offered_models(models: list[ModelInfo], favorites: list[str]) -> list[str]:
    """The ids a picker offers: Anthropic's models, favourites first in their own order, then newest first (ADR-071)."""
    # A ":" marks a variant such as `:batch`, which answers later, not in a chat. `~anthropic/…-latest` aliases
    # fail the prefix test, which is wanted: each repeats a model already listed by its own name.
    ids = [
        model.id
        for model in sorted(models, key=lambda model: model.created, reverse=True)
        if model.id.startswith(OFFERED_VENDOR) and ":" not in model.id
    ]
    # TS: dict.fromkeys is `[...new Set(list)]`: it drops repeats and keeps the first one's place.
    pinned = [id for id in dict.fromkeys(favorites) if id in ids]
    return pinned + [id for id in ids if id not in pinned]


def to_model_info(raw: dict) -> ModelInfo:
    """One entry of OpenRouter's `/models` response, trimmed to what the picker shows."""
    pricing = raw.get("pricing") or {}
    return ModelInfo(
        provider="openrouter",
        id=raw["id"],
        name=raw.get("name") or raw["id"],
        context_length=raw.get("context_length"),
        input_price=per_million(pricing.get("prompt")),
        output_price=per_million(pricing.get("completion")),
        cache_read_price=per_million(pricing.get("input_cache_read")),
        cache_write_price=per_million(pricing.get("input_cache_write")),
        reasoning="reasoning" in (raw.get("supported_parameters") or []),
        image_input="image" in ((raw.get("architecture") or {}).get("input_modalities") or []),
        created=raw.get("created") or 0,
    )


def per_million(per_token: str | None) -> float | None:
    """OpenRouter's per-token price string as dollars per million tokens; its "-1" means the price varies."""
    if per_token is None:
        return None
    price = float(per_token)
    # round() drops float noise like 3.0000000000000004 from the multiplication.
    return None if price < 0 else round(price * 1_000_000, 6)
