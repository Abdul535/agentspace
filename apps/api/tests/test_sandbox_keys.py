"""Sandboxes run on each user's own Daytona account (ADR-072): their key, never the server's, or a clear ask for one."""

from collections.abc import Iterator
from pathlib import Path
from typing import cast

import httpx
import pytest
from daytona import DaytonaAuthenticationError, DaytonaError, DaytonaFileAccessDeniedError, DaytonaForbiddenError
from fakes import use_fakes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_auth import SUPABASE_URL, FixedKeys
from test_provider_keys import ALICE, BOB, Verdicts, entry

from agentspace.agent.tool import ToolError
from agentspace.ai.key_check import KeyVerdict, check_daytona_key
from agentspace.ai.messages import ToolCall
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.api.provider_keys import key_checker
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.workspace.daytona import DaytonaAccounts, DaytonaSandboxes, _vendor_call
from agentspace.workspace.sandboxes import KeylessSandboxes, Sandboxes, SandboxKeyError, SandboxSpec

KEY = "dtn_0123456789abcdef"
SPEC = SandboxSpec(auto_stop_minutes=15, auto_archive_minutes=60, network="vendor_default")


@pytest.fixture
def verdicts() -> Verdicts:
    return Verdicts()


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, verdicts: Verdicts, fake: FakeProvider) -> Iterator[TestClient]:
    """Signed-in mode with sandboxes on, and a Daytona key in the server's environment that nobody may be given."""
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        supabase_url=SUPABASE_URL,
        workspace_backend="daytona",
        **{"DAYTONA_API_KEY": "dtn_the_servers_own"},
    )
    app = create_app(settings)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    app.dependency_overrides[key_checker] = lambda: verdicts
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


def sandboxes_of(client: TestClient, user_id: str) -> Sandboxes | None:
    """What a run of `user_id` would get, asked on the app's own event loop."""
    services = cast(FastAPI, client.app).state.services

    async def ask() -> Sandboxes | None:
        async with services.db_factory() as db:
            return await services.sandboxes(db, user_id)

    assert client.portal is not None
    return client.portal.call(ask)


def key_used(sandboxes: Sandboxes | None) -> str | None:
    """The key a user's sandboxes are opened with."""
    assert isinstance(sandboxes, DaytonaSandboxes)
    return sandboxes._client._api_key


def test_each_user_gets_sandboxes_on_their_own_account_and_never_the_servers(client: TestClient) -> None:
    saved = client.put("/provider-keys/daytona", json={"api_key": KEY}, headers=ALICE)
    assert saved.status_code == 200 and saved.json()["purpose"] == "sandbox"
    client.get("/provider-keys", headers=BOB)

    assert key_used(sandboxes_of(client, "alice")) == KEY
    assert isinstance(sandboxes_of(client, "bob"), KeylessSandboxes)


def test_a_replaced_or_removed_key_counts_from_the_next_run(client: TestClient) -> None:
    client.put("/provider-keys/daytona", json={"api_key": KEY}, headers=ALICE)
    client.put("/provider-keys/daytona", json={"api_key": "dtn_another_account"}, headers=ALICE)
    assert key_used(sandboxes_of(client, "alice")) == "dtn_another_account"
    client.delete("/provider-keys/daytona", headers=ALICE)
    assert isinstance(sandboxes_of(client, "alice"), KeylessSandboxes)


def test_without_a_key_chatting_works_and_a_tool_call_says_where_to_add_one(
    client: TestClient, fake: FakeProvider
) -> None:
    session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
    fake.replies = [
        tool_reply(ToolCall(id="c1", name="read", arguments={"path": "a.txt"})),
        text_reply("You need a key."),
    ]
    with client.stream(
        "POST", f"/sessions/{session_id}/messages", json={"content": "read a.txt"}, headers=ALICE
    ) as response:
        assert response.status_code == 200
        events = response.read().decode()
    assert "Add a Daytona API key in Settings" in events and "You need a key." in events


def test_without_a_key_the_panels_ask_for_one_instead_of_failing(client: TestClient) -> None:
    session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
    path = f"/sessions/{session_id}"
    assert client.get(f"{path}/files", headers=ALICE).json()["status"] == "no_key"
    content = client.get(f"{path}/files/content", params={"path": "a"}, headers=ALICE)
    assert content.status_code == 409 and content.json()["detail"]["code"] == "no_key"
    terminal = client.post(f"{path}/terminal", json={"cols": 80, "rows": 24, "start": True}, headers=ALICE)
    assert terminal.json()["status"] == "no_key"
    assert client.get(f"{path}/previews", headers=ALICE).json()["apps"] == []


def test_a_key_that_cant_create_sandboxes_is_not_saved(client: TestClient, verdicts: Verdicts) -> None:
    verdicts.verdict = "no_permission"
    refused = client.put("/provider-keys/daytona", json={"api_key": KEY}, headers=ALICE)
    assert refused.status_code == 422 and "write:sandboxes" in refused.json()["detail"]
    assert entry(client, ALICE, "daytona")["last4"] is None


def test_local_mode_seeds_the_env_key_once(tmp_path: Path, verdicts: Verdicts) -> None:
    for env_key in (KEY, "dtn_changed_later"):
        settings = Settings(
            _env_file=None, data_dir=tmp_path, workspace_backend="daytona", **{"DAYTONA_API_KEY": env_key}
        )
        with TestClient(create_app(settings)) as client:
            assert entry(client, {}, "daytona")["last4"] == "cdef"


@pytest.mark.anyio
async def test_one_client_per_key_shared_until_closed() -> None:
    accounts = DaytonaAccounts(SPEC)
    first, again, other = accounts.for_key("k1"), accounts.for_key("k1"), accounts.for_key("k2")
    assert first._client is again._client and first._client is not other._client
    await accounts.close()


@pytest.mark.anyio
async def test_a_user_without_a_key_never_reaches_the_vendor() -> None:
    keyless = KeylessSandboxes(DaytonaSandboxes.home)
    for call in (keyless.find("n"), keyless.create("n", {}), keyless.start("n")):
        with pytest.raises(SandboxKeyError, match="API keys"):
            await call


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "said"),
    [
        (DaytonaAuthenticationError("x"), "refused your API key"),
        (DaytonaForbiddenError("x"), "account has credit"),
        (DaytonaFileAccessDeniedError("x"), "Try again"),  # a file's permissions, not the account's
        (DaytonaError("x"), "Try again"),
    ],
)
async def test_a_vendor_refusal_says_what_the_user_can_fix(error: DaytonaError, said: str) -> None:
    with pytest.raises(ToolError, match=said):
        async with _vendor_call("create sandbox"):
            raise error


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "body", "verdict"),
    [
        (200, {"permissions": ["write:sandboxes", "delete:sandboxes"]}, "valid"),
        (200, {"permissions": ["write:snapshots"]}, "no_permission"),
        (200, {"permissions": []}, "no_permission"),
        (200, {}, "unknown"),
        (200, [], "unknown"),
        (401, {}, "invalid"),
        (403, {}, "invalid"),
        (500, {}, "unknown"),
    ],
)
async def test_daytona_key_check(status: int, body: object, verdict: KeyVerdict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://app.daytona.io/api/api-keys/current"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        return httpx.Response(status, json=body)

    assert await check_daytona_key(KEY, httpx.MockTransport(handler)) == verdict
