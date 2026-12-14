"""Users bring their own key (ADR-026): saved checked and encrypted, used by runs, capped runs at once."""

from collections.abc import Iterator
from pathlib import Path
from typing import cast

import httpx
import pg
import pytest
from fakes import use_fakes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg import db_rows
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token

from agentspace.ai.key_check import KeyVerdict, check_openrouter_key, check_tavily_key
from agentspace.ai.providers import MissingApiKeyError, get_provider
from agentspace.ai.providers.fake import FakeProvider, text_reply
from agentspace.ai.providers.openai_compat import OpenAICompatProvider
from agentspace.api.provider_keys import key_checker
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.session.db import create_engine, session_factory
from agentspace.session.keys import read_key
from agentspace.session.models import UserRow

KEY = "sk-or-v1-0123456789abcdef"
ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))


class Verdicts:
    """A key check that answers what the test set, and remembers what it was asked."""

    def __init__(self) -> None:
        self.verdict: KeyVerdict = "valid"
        self.checked: list[str] = []

    async def __call__(self, provider: str, api_key: str) -> KeyVerdict:
        self.checked.append(api_key)
        return self.verdict


@pytest.fixture
def verdicts() -> Verdicts:
    return Verdicts()


def make_client(settings: Settings, verdicts: Verdicts) -> TestClient:
    """An app whose key check never calls OpenRouter; signed in when the settings name a Supabase project."""
    app = create_app(settings)
    if settings.supabase_url:
        app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    app.dependency_overrides[key_checker] = lambda: verdicts
    return TestClient(app)


@pytest.fixture
def client(tmp_path: Path, verdicts: Verdicts) -> Iterator[TestClient]:
    """Signed-in mode, so two users can be told apart."""
    settings = Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL)
    with make_client(settings, verdicts) as client:
        yield client


def entry(client: TestClient, headers: dict[str, str], provider: str = "openrouter") -> dict:
    """The caller's entry for `provider` on the settings page."""
    entries = {e["provider"]: e for e in client.get("/provider-keys", headers=headers).json()}
    return entries[provider]


def test_a_new_user_has_no_key(client: TestClient) -> None:
    assert [e["provider"] for e in client.get("/provider-keys", headers=ALICE).json()] == ["openrouter", "tavily"]
    assert entry(client, ALICE) == {
        "provider": "openrouter",
        "label": "OpenRouter",
        "purpose": "model",
        "last4": None,
        "updated_at": None,
    }
    assert entry(client, ALICE, "tavily") == {
        "provider": "tavily",
        "label": "Tavily",
        "purpose": "search",
        "last4": None,
        "updated_at": None,
    }


@pytest.mark.anyio
async def test_a_search_key_is_saved_apart_and_read_back_for_runs(client: TestClient) -> None:
    saved = client.put("/provider-keys/tavily", json={"api_key": "tvly-dev-abcd1234"}, headers=ALICE)
    assert saved.status_code == 200 and saved.json()["purpose"] == "search"
    assert entry(client, ALICE)["last4"] is None  # the model key is still missing
    app = cast(FastAPI, client.app)
    engine = create_engine(app.state.settings.database_url)
    async with session_factory(engine)() as db:
        box = app.state.services.secret_box
        assert await read_key(db, box, "alice", "tavily") == "tvly-dev-abcd1234"
        assert await read_key(db, box, "bob", "tavily") is None
    await engine.dispose()


def test_a_saved_key_shows_only_its_last_four_and_is_encrypted(client: TestClient) -> None:
    saved = client.put("/provider-keys/openrouter", json={"api_key": f"  {KEY}\n"}, headers=ALICE)
    assert saved.status_code == 200
    assert saved.json()["last4"] == "cdef" and saved.json()["checked"] is True
    assert entry(client, ALICE)["last4"] == "cdef"
    assert KEY not in saved.text
    [(stored,)] = db_rows("SELECT api_key FROM provider_keys")
    assert stored.startswith("v1:") and KEY not in stored


def test_keys_are_per_user(client: TestClient) -> None:
    client.put("/provider-keys/openrouter", json={"api_key": KEY}, headers=ALICE)
    assert entry(client, BOB)["last4"] is None
    assert client.delete("/provider-keys/openrouter", headers=BOB).status_code == 404
    assert entry(client, ALICE)["last4"] == "cdef"


def test_a_refused_key_is_not_saved(client: TestClient, verdicts: Verdicts) -> None:
    verdicts.verdict = "invalid"
    refused = client.put("/provider-keys/openrouter", json={"api_key": KEY}, headers=ALICE)
    assert refused.status_code == 422 and "refused this key" in refused.json()["detail"]
    assert entry(client, ALICE)["last4"] is None


def test_an_unchecked_key_is_saved_and_says_so(client: TestClient, verdicts: Verdicts) -> None:
    verdicts.verdict = "unknown"
    saved = client.put("/provider-keys/openrouter", json={"api_key": KEY}, headers=ALICE).json()
    assert saved["last4"] == "cdef" and saved["checked"] is False


def test_replace_and_remove_a_key(client: TestClient) -> None:
    client.put("/provider-keys/openrouter", json={"api_key": KEY}, headers=ALICE)
    client.put("/provider-keys/openrouter", json={"api_key": "sk-or-v1-newkey9876"}, headers=ALICE)
    assert entry(client, ALICE)["last4"] == "9876"
    assert client.delete("/provider-keys/openrouter", headers=ALICE).status_code == 204
    assert entry(client, ALICE)["last4"] is None


def test_unknown_provider_is_a_404(client: TestClient) -> None:
    assert client.put("/provider-keys/nope", json={"api_key": KEY}, headers=ALICE).status_code == 404
    assert client.delete("/provider-keys/nope", headers=ALICE).status_code == 404


def test_a_run_without_a_key_says_where_to_add_one(client: TestClient) -> None:
    session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
    response = client.post(f"/sessions/{session_id}/messages", json={"content": "hi"}, headers=ALICE)
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "no_api_key",
        "message": "Add your OpenRouter API key in Settings → API keys to start.",
    }
    # The refused prompt never claimed the run slot.
    assert client.get(f"/sessions/{session_id}", headers=ALICE).json()["running"] is False


@pytest.mark.anyio
async def test_runs_are_built_with_the_owners_key(client: TestClient) -> None:
    client.put("/provider-keys/openrouter", json={"api_key": KEY}, headers=ALICE)
    app = cast(FastAPI, client.app)
    # Its own engine: asyncpg connections belong to the event loop that opened them, and the app's run on the client's.
    engine = create_engine(app.state.settings.database_url)
    async with session_factory(engine)() as db:
        alice = await db.get(UserRow, "alice")
        assert alice is not None
        lookup = await app.state.services.providers(db, alice.id)
    await engine.dispose()
    provider = lookup("openrouter")
    assert isinstance(provider, OpenAICompatProvider) and provider.api_key == KEY


def test_get_provider_needs_a_key(tmp_path: Path) -> None:
    with pytest.raises(MissingApiKeyError):
        get_provider("openrouter", Settings(_env_file=None, data_dir=tmp_path), None)


def test_local_mode_seeds_the_env_key_once(tmp_path: Path, verdicts: Verdicts) -> None:
    def local(key: str) -> Settings:
        # TS: `**{...}` passes the env var's name as the keyword, since the field reads it by that alias.
        return Settings(_env_file=None, data_dir=tmp_path, **{"OPENROUTER_API_KEY": key})

    with make_client(local(KEY), verdicts) as client:
        assert entry(client, {})["last4"] == "cdef"
    # A later `.env` change doesn't overwrite the key the local user now owns (and may have changed).
    with make_client(local("sk-or-v1-other0000"), verdicts) as client:
        assert entry(client, {})["last4"] == "cdef"


def test_signed_in_mode_never_seeds_the_env_key(tmp_path: Path, verdicts: Verdicts) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL, **{"OPENROUTER_API_KEY": KEY})
    with make_client(settings, verdicts) as client:
        assert entry(client, ALICE)["last4"] is None


def test_one_run_too_many_is_a_429(tmp_path: Path, verdicts: Verdicts) -> None:
    fake = FakeProvider([text_reply("hi")])
    settings = Settings(_env_file=None, data_dir=tmp_path, max_runs_per_user=1)
    with make_client(settings, verdicts) as client:
        use_fakes(client, provider=fake)
        busy, other = (client.post("/sessions", json={}).json()["id"] for _ in range(2))
        run_id = pg.mark_running(busy)
        response = client.post(f"/sessions/{other}/messages", json={"content": "hi"})
        assert response.status_code == 429 and response.json()["detail"]["code"] == "too_many_runs"
        pg.mark_done(run_id)
        assert client.post(f"/sessions/{other}/messages", json={"content": "hi"}).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(("status", "verdict"), [(200, "valid"), (401, "invalid"), (403, "invalid"), (500, "unknown")])
async def test_openrouter_key_check(status: int, verdict: KeyVerdict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/key" and request.headers["authorization"] == f"Bearer {KEY}"
        return httpx.Response(status, json={})

    transport = httpx.MockTransport(handler)
    assert await check_openrouter_key("https://openrouter.ai/api/v1", KEY, transport) == verdict


@pytest.mark.anyio
async def test_openrouter_key_check_offline_is_unknown() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    assert await check_openrouter_key("https://openrouter.ai/api/v1", KEY, httpx.MockTransport(handler)) == "unknown"


@pytest.mark.anyio
@pytest.mark.parametrize(("status", "verdict"), [(200, "valid"), (401, "invalid"), (403, "invalid"), (404, "unknown")])
async def test_tavily_key_check(status: int, verdict: KeyVerdict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.tavily.com/usage" and request.headers["authorization"] == "Bearer tvly-k"
        return httpx.Response(status, json={})

    assert await check_tavily_key("tvly-k", httpx.MockTransport(handler)) == verdict
