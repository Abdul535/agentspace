import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient

from agentspace.ai.catalog import (
    CACHE_SECONDS,
    CatalogError,
    ModelInfo,
    OpenRouterCatalog,
    offered_models,
    to_model_info,
)
from agentspace.ai.provider import Price
from agentspace.ai.providers.fake import FakeProvider, text_reply
from agentspace.config import Settings
from agentspace.main import create_app

OPENROUTER_MODELS = {
    "data": [
        {
            "id": "zeta/tools",
            "name": "Zeta: Tools",
            "context_length": 200000,
            "pricing": {"prompt": "0.000003", "completion": "0.000015"},
            "supported_parameters": ["tools", "temperature"],
        },
        {
            "id": "alpha/no-tools",
            "name": "Alpha: No tools",
            "context_length": 8000,
            "pricing": {"prompt": "0", "completion": "0"},
            "supported_parameters": ["temperature"],
        },
        {
            "id": "openrouter/auto",
            "name": "Auto Router",
            "context_length": 2000000,
            "pricing": {"prompt": "-1", "completion": "-1"},
            "supported_parameters": ["tools"],
        },
    ]
}


def catalog_with(handler) -> OpenRouterCatalog:
    """A catalog whose HTTP calls go to `handler` instead of the network."""
    return OpenRouterCatalog("https://openrouter.test/api/v1", transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_keeps_tool_models_sorted_with_prices_per_million() -> None:
    catalog = catalog_with(lambda request: httpx.Response(200, json=OPENROUTER_MODELS))

    models = await catalog.models()

    assert [m.id for m in models] == ["openrouter/auto", "zeta/tools"]
    zeta = models[1]
    assert (zeta.provider, zeta.context_length, zeta.input_price, zeta.output_price) == ("openrouter", 200000, 3, 15)
    assert models[0].input_price is None and models[0].output_price is None


@pytest.mark.anyio
async def test_caches_and_serves_the_old_list_when_a_refetch_fails() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls  # TS: lets the inner function reassign the outer `calls`, which closures do by default in TS
        calls += 1
        return httpx.Response(200, json=OPENROUTER_MODELS) if calls == 1 else httpx.Response(500)

    catalog = catalog_with(handler)
    first = await catalog.models()
    assert await catalog.models() == first and calls == 1

    # Make the cache stale. Not `= 0`: monotonic() counts from boot, so on a just-booted CI machine 0 is still fresh.
    catalog._fetched_at = time.monotonic() - CACHE_SECONDS - 1
    assert await catalog.models() == first and calls == 2


@pytest.mark.anyio
async def test_raises_when_nothing_is_cached() -> None:
    catalog = catalog_with(lambda request: httpx.Response(503))
    with pytest.raises(CatalogError):
        await catalog.models()


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(_env_file=None, data_dir=tmp_path, default_model="zeta/tools", favorite_models=["zeta/tools"])
    app = create_app(settings)
    catalog = catalog_with(lambda request: httpx.Response(200, json=OPENROUTER_MODELS))
    use_fakes(app, catalog=catalog)
    with TestClient(app) as client:
        yield client


def test_models_route_returns_catalog_default_and_offered(client: TestClient) -> None:
    body = client.get("/models").json()
    assert body["default_model"] == "zeta/tools"
    assert body["offered"] == []  # a favourite from another maker is not offered, but `models` still knows it
    assert [m["id"] for m in body["models"]] == ["openrouter/auto", "zeta/tools"]


def test_models_route_is_502_when_openrouter_is_down(client: TestClient) -> None:
    use_fakes(client, catalog=catalog_with(lambda request: httpx.Response(503)))
    assert client.get("/models").status_code == 502


def test_offers_only_anthropic_chat_models_favorites_first_then_newest() -> None:
    def model(id: str, created: int) -> ModelInfo:
        return to_model_info({"id": id, "created": created})

    models = [
        model("anthropic/claude-old", 1),
        model("anthropic/claude-new", 3),
        model("anthropic/claude-new:batch", 3),
        model("anthropic/claude-mid", 2),
        model("openai/gpt", 4),
        model("~anthropic/claude-latest", 5),
    ]

    assert offered_models(models, []) == ["anthropic/claude-new", "anthropic/claude-mid", "anthropic/claude-old"]
    favorites = ["anthropic/claude-old", "openai/gpt", "anthropic/claude-old", "anthropic/gone"]
    assert offered_models(models, favorites) == ["anthropic/claude-old", "anthropic/claude-new", "anthropic/claude-mid"]


@pytest.mark.anyio
async def test_price_is_set_only_when_both_sides_are_known() -> None:
    models = await catalog_with(lambda request: httpx.Response(200, json=OPENROUTER_MODELS)).models()
    auto, zeta = models
    assert zeta.price() == Price(input=3, output=15)
    assert auto.price() is None  # a router's price varies per request


def test_a_run_sends_its_models_catalog_price_with_the_request(client: TestClient) -> None:
    fake = FakeProvider([text_reply("hi")])
    use_fakes(client, provider=fake)
    session_id = client.post("/sessions", json={"model": "zeta/tools"}).json()["id"]
    assert client.post(f"/sessions/{session_id}/messages", json={"content": "hello"}).status_code == 200
    assert fake.contexts[0].price == Price(input=3, output=15)
