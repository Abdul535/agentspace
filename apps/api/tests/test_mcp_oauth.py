"""Signing in to remote MCP servers with OAuth (ADR-047), against a fake authorization server and MCP server."""

import asyncio
import base64
import hashlib
import itertools
import json
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from pg import db_rows
from sqlalchemy.ext.asyncio import AsyncEngine
from test_egress import FakeDns
from test_mcp import ADMIN_TOKEN
from test_mcp_http import URL, FakeRemoteServer
from transcript import transcript

from agentspace.agent.tool import ToolContext, ToolError
from agentspace.ai.messages import ToolCall
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.config import Settings
from agentspace.encryption import SecretBox
from agentspace.main import create_app
from agentspace.mcp.egress import GuardedTransport
from agentspace.mcp.manager import HttpServer, McpManager
from agentspace.mcp.sign_in import McpSignIn
from agentspace.mcp.tools import McpArgs
from agentspace.session.db import create_engine, session_factory
from agentspace.session.models import McpServerRow, UserRow
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio

AUTH = "https://auth.example.com"
WEB = "https://app.example.com"
REDIRECT_URI = f"{WEB}/api/mcp-oauth/callback"
RESOURCE_METADATA = "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"


class FakeAuthServer:
    """An OAuth 2.1 authorization server, plus the MCP server it guards, as one httpx handler.

    It serves protected resource and authorization server metadata, registers clients, issues codes bound to
    a PKCE challenge, and rotates refresh tokens (an old one is refused once used, as real servers do).
    """

    def __init__(self, mcp: FakeRemoteServer) -> None:
        self.mcp = mcp
        mcp.accepts = lambda authorization: authorization in {f"Bearer {t}" for t in self.access_tokens}
        mcp.challenge = f'Bearer resource_metadata="{RESOURCE_METADATA}"'
        self.counter = itertools.count(1)
        self.clients: dict[str, dict[str, Any]] = {}
        self.codes: dict[str, dict[str, Any]] = {}
        self.access_tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.expires_in: int | None = 3600
        self.refreshes = 0
        self.refresh_delay = 0.0
        """Seconds each refresh takes, so two workers' refreshes overlap in the race test."""
        self.refresh_answer: httpx.Response | None = None
        """A scripted answer to every refresh (e.g. a 503), instead of a new token."""
        self.revoked: list[str] = []
        self.registration = True
        self.metadata_overrides: dict[str, Any] = {}
        self.seen: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """Route the request to the metadata, registration, token or revocation endpoint, or to the MCP server."""
        self.seen.append(request)
        # By the `Host` header: the address guard sends each request to the IP it checked.
        host, path = request.headers["host"], request.url.path
        if host == "mcp.example.com" and path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(200, json={"resource": URL, "authorization_servers": [AUTH]})
        if host == "mcp.example.com":
            return self.mcp(request)
        match path:
            case "/.well-known/oauth-authorization-server":
                return httpx.Response(200, json=self.metadata())
            case "/register" if self.registration:
                return self.register(json.loads(request.content))
            case "/token":
                return await self.token(parse_qs(request.content.decode()))
            case "/revoke":
                self.revoked.append(parse_qs(request.content.decode())["token"][0])
                return httpx.Response(200)
        return httpx.Response(404)

    def metadata(self) -> dict[str, Any]:
        """RFC 8414 metadata."""
        return {
            "issuer": AUTH,
            "authorization_endpoint": f"{AUTH}/authorize",
            "token_endpoint": f"{AUTH}/token",
            "revocation_endpoint": f"{AUTH}/revoke",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            **({"registration_endpoint": f"{AUTH}/register"} if self.registration else {}),
            **self.metadata_overrides,
        }

    def register(self, body: dict[str, Any]) -> httpx.Response:
        """RFC 7591 dynamic registration of a public client."""
        client_id = f"client-{next(self.counter)}"
        self.clients[client_id] = body
        return httpx.Response(201, json={"client_id": client_id, **body})

    def authorize(self, authorization_url: str) -> dict[str, str]:
        """What the user's browser does at the authorization endpoint: sign in, then get the callback's query."""
        query = {key: values[0] for key, values in parse_qs(urlsplit(authorization_url).query).items()}
        assert query["client_id"] in self.clients and query["code_challenge_method"] == "S256"
        assert query["redirect_uri"] in self.clients[query["client_id"]]["redirect_uris"]
        code = f"code-{next(self.counter)}"
        self.codes[code] = query
        return {"code": code, "state": query["state"]}

    async def token(self, form: dict[str, list[str]]) -> httpx.Response:
        """The token endpoint: an authorization code (with its PKCE verifier) or a refresh token."""
        grant = form["grant_type"][0]
        if grant == "authorization_code":
            asked = self.codes.pop(form["code"][0], None)
            verifier = form["code_verifier"][0]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            wrong = asked is None or asked["code_challenge"] != challenge
            if wrong or asked["redirect_uri"] != form["redirect_uri"][0]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            assert form["resource"] == [URL]
            return self.issue()
        self.refreshes += 1
        await asyncio.sleep(self.refresh_delay)
        if self.refresh_answer is not None:
            return self.refresh_answer
        old = form["refresh_token"][0]
        if old not in self.refresh_tokens:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "refresh token reused"})
        self.refresh_tokens.discard(old)
        return self.issue()

    def issue(self) -> httpx.Response:
        """A new access token and a new refresh token."""
        access, refresh = f"access-{next(self.counter)}", f"refresh-{next(self.counter)}"
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        body: dict[str, Any] = {"access_token": access, "token_type": "Bearer", "refresh_token": refresh}
        if self.expires_in is not None:
            body["expires_in"] = self.expires_in
        return httpx.Response(200, json=body)

    def revoke_all(self) -> None:
        """The user revoked our access at the provider: every token stops working."""
        self.access_tokens.clear()
        self.refresh_tokens.clear()


def dns() -> FakeDns:
    """Public addresses for the fake servers, and a private one for a name that leads inside."""
    return FakeDns(
        {
            "mcp.example.com": [["93.184.216.34"]],
            "auth.example.com": [["93.184.216.36"]],
            "internal.example.com": [["10.0.0.5"]],
        }
    )


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def auth() -> FakeAuthServer:
    return FakeAuthServer(FakeRemoteServer())


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider, auth: FakeAuthServer) -> Iterator[TestClient]:
    """The API with MCP on, reaching the fake servers through the address guard."""
    settings = Settings(
        _env_file=None, data_dir=tmp_path, enable_mcp=True, mcp_admin_token=ADMIN_TOKEN, public_web_url=WEB
    )
    app = create_app(settings)
    use_fakes(app, provider=fake)
    # https, like the web app: the browser cookie is Secure, so it's only sent over https.
    with TestClient(
        app, base_url="https://testserver", headers={"X-MCP-Admin-Token": ADMIN_TOKEN}, follow_redirects=False
    ) as client:
        app.state.mcp.make_http_transport = lambda: GuardedTransport(httpx.MockTransport(auth), resolve=dns())
        yield client


def add_server(client: TestClient, url: str = URL) -> str:
    """Save a remote server with no headers; it needs a sign-in."""
    return client.post("/mcp-servers", json={"name": "remote", "url": url}).json()["id"]


def sign_in(client: TestClient, auth: FakeAuthServer, server_id: str) -> Any:
    """The whole sign-in: start, the user signs in at the provider, the provider redirects back to us."""
    started = client.post(f"/mcp-servers/{server_id}/sign-in")
    assert started.status_code == 200, started.text
    return client.get("/mcp-oauth/callback", params=auth.authorize(started.json()["authorization_url"]))


def sign_in_state(client: TestClient, server_id: str) -> dict[str, Any] | None:
    """The server's sign-in as the MCP page sees it."""
    [server] = [s for s in client.get("/mcp-servers").json()["servers"] if s["id"] == server_id]
    return server["sign_in"]


def test_a_server_that_wants_oauth_is_signed_in_and_its_tools_work(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    test = client.post(f"/mcp-servers/{server_id}/test").json()
    assert test["ok"] is False and test["needs_sign_in"] is True, test
    assert sign_in_state(client, server_id) == {"status": "needs_sign_in", "error": None}

    started = client.post(f"/mcp-servers/{server_id}/sign-in").json()
    query = parse_qs(urlsplit(started["authorization_url"]).query)
    assert started["authorization_url"].startswith(f"{AUTH}/authorize?")
    assert query["redirect_uri"] == [REDIRECT_URI] and query["resource"] == [URL] and query["state"][0]
    # Registered once, dynamically, as a public client with our callback.
    [registration] = auth.clients.values()
    assert registration["redirect_uris"] == [REDIRECT_URI] and registration["token_endpoint_auth_method"] == "none"

    back = client.get("/mcp-oauth/callback", params=auth.authorize(started["authorization_url"]))
    assert back.status_code == 303 and back.headers["location"] == f"/mcp?server={server_id}&sign_in=signed_in"
    assert sign_in_state(client, server_id) == {"status": "connected", "error": None}
    assert client.post(f"/mcp-servers/{server_id}/test").json()["ok"] is True

    # Tokens are encrypted at rest, and never sent to the browser.
    [(access, refresh)] = db_rows("SELECT access_token, refresh_token FROM mcp_oauth")
    assert access.startswith("v1:") and refresh.startswith("v1:")
    assert "access-" not in client.get("/mcp-servers").text


def test_a_run_calls_a_signed_in_servers_tools(client: TestClient, auth: FakeAuthServer, fake: FakeProvider) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    reply = run_echo(client, fake)
    assert reply["content"][0]["text"] == "hi" and not reply["is_error"]


def run_echo(client: TestClient, fake: FakeProvider, session_id: str | None = None) -> dict[str, Any]:
    """A run whose model calls the remote server's `echo` tool once; the tool's result as saved."""
    if session_id is None:
        session_id = client.post("/sessions", json={"tool_set": "coding"}).json()["id"]
        client.patch(f"/sessions/{session_id}", json={"allowed_tools": ["mcp__remote__echo"]})
    fake.replies = [
        tool_reply(ToolCall(id=secrets.token_hex(4), name="mcp__remote__echo", arguments={"text": "hi"})),
        text_reply("Done."),
    ]
    client.post(f"/sessions/{session_id}/messages", json={"content": "echo"})
    saved = transcript(client, session_id)
    return [m for m in saved if m["role"] == "tool_result"][-1]


# --- The callback's sad paths ---


def test_cancelling_at_the_provider_leaves_the_server_as_it_was(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    started = client.post(f"/mcp-servers/{server_id}/sign-in").json()
    state = auth.authorize(started["authorization_url"])["state"]
    back = client.get("/mcp-oauth/callback", params={"error": "access_denied", "state": state})
    assert back.headers["location"] == f"/mcp?server={server_id}&sign_in=cancelled"
    assert sign_in_state(client, server_id) is None  # it never asked for a sign-in, and still has none


def test_a_callback_with_an_unknown_or_used_state_is_refused(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    started = client.post(f"/mcp-servers/{server_id}/sign-in").json()
    query = auth.authorize(started["authorization_url"])
    forged = client.get("/mcp-oauth/callback", params={**query, "state": "made-up"})
    assert forged.headers["location"] == "/mcp?sign_in=expired_link"
    assert client.get("/mcp-oauth/callback").headers["location"] == "/mcp?sign_in=expired_link"

    assert client.get("/mcp-oauth/callback", params=query).headers["location"].endswith("sign_in=signed_in")
    # The same callback again (a reload, or a replay): its pending sign-in was taken the first time.
    replay = client.get("/mcp-oauth/callback", params=query)
    assert replay.headers["location"] == "/mcp?sign_in=expired_link"
    # The state is stored only as its hash.
    assert db_rows("SELECT count(*) FROM mcp_oauth_pending") == [(0,)]


def test_a_sign_in_left_too_long_expires(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    started = client.post(f"/mcp-servers/{server_id}/sign-in").json()
    query = auth.authorize(started["authorization_url"])
    db_rows("UPDATE mcp_oauth_pending SET expires_at = now() - interval '1 second'")
    back = client.get("/mcp-oauth/callback", params=query)
    assert back.headers["location"] == f"/mcp?server={server_id}&sign_in=expired_link"


def test_a_code_from_another_issuer_is_never_exchanged(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    started = client.post(f"/mcp-servers/{server_id}/sign-in").json()
    query = auth.authorize(started["authorization_url"]) | {"iss": "https://evil.example.com"}
    assert client.get("/mcp-oauth/callback", params=query).headers["location"].endswith("sign_in=failed")
    assert not [r for r in auth.seen if r.url.path == "/token"]
    assert sign_in_state(client, server_id) == {
        "status": "error",
        "error": "The sign-in answer came from another server than the one asked.",
    }


# --- Starting a sign-in: what can't be signed in to ---


def test_a_server_without_dynamic_registration_says_so(client: TestClient, auth: FakeAuthServer) -> None:
    auth.registration = False
    server_id = add_server(client)
    started = client.post(f"/mcp-servers/{server_id}/sign-in")
    assert started.status_code == 502 and "client id" in started.json()["detail"]
    state = sign_in_state(client, server_id)
    assert state is not None and state["status"] == "error" and "client id" in state["error"]


def test_a_token_endpoint_at_a_private_address_is_refused(client: TestClient, auth: FakeAuthServer) -> None:
    auth.metadata_overrides = {"token_endpoint": "https://internal.example.com/token"}
    server_id = add_server(client)
    started = client.post(f"/mcp-servers/{server_id}/sign-in").json()
    back = client.get("/mcp-oauth/callback", params=auth.authorize(started["authorization_url"]))
    assert back.headers["location"].endswith("sign_in=failed")
    state = sign_in_state(client, server_id)
    assert state is not None and "private address" in state["error"]


def test_a_sign_in_page_that_is_not_https_is_never_sent_to_the_browser(
    client: TestClient, auth: FakeAuthServer
) -> None:
    auth.metadata_overrides = {"authorization_endpoint": "javascript:alert(1)"}
    started = client.post(f"/mcp-servers/{add_server(client)}/sign-in")
    assert started.status_code == 502 and "https" in started.json()["detail"]


def test_a_stdio_server_has_no_sign_in(client: TestClient) -> None:
    server = client.post("/mcp-servers", json={"name": "local", "command": "echo"}).json()
    assert client.post(f"/mcp-servers/{server['id']}/sign-in").status_code == 422


# --- Tokens during runs: refresh, expiry and revocation ---


def test_an_expired_token_is_refreshed_without_the_run_noticing(
    client: TestClient, auth: FakeAuthServer, fake: FakeProvider
) -> None:
    auth.expires_in = 30  # inside the refresh-ahead window: refreshed before it's sent
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    reply = run_echo(client, fake)
    assert reply["content"][0]["text"] == "hi" and not reply["is_error"]
    assert auth.refreshes >= 1
    assert sign_in_state(client, server_id) == {"status": "connected", "error": None}


def test_a_token_rejected_mid_run_is_refreshed_and_the_call_sent_again(
    client: TestClient, auth: FakeAuthServer, fake: FakeProvider
) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    auth.access_tokens.clear()  # the provider let the access token go early; the refresh token still works
    reply = run_echo(client, fake)
    assert reply["content"][0]["text"] == "hi" and not reply["is_error"]
    assert auth.refreshes == 1


def test_a_revoked_sign_in_makes_a_runs_tools_go_away_and_the_page_says_why(
    client: TestClient, auth: FakeAuthServer, fake: FakeProvider
) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    session_id = client.post("/sessions", json={"tool_set": "coding"}).json()["id"]
    client.patch(f"/sessions/{session_id}", json={"allowed_tools": ["mcp__remote__echo"]})
    assert not run_echo(client, fake, session_id)["is_error"]

    auth.revoke_all()  # the user removed our access at the provider, between two runs
    reply = run_echo(client, fake, session_id)
    assert reply["is_error"]  # the next run lists no tools for that server
    state = sign_in_state(client, server_id)
    assert state is not None and state["status"] == "expired" and "invalid_grant" in state["error"]
    assert db_rows("SELECT access_token, refresh_token FROM mcp_oauth") == [(None, None)]


def test_a_fresh_token_the_server_still_refuses_counts_as_revoked(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    auth.access_tokens.clear()
    auth.mcp.accepts = lambda authorization: False  # refreshes work, but the MCP server refuses every token
    test = client.post(f"/mcp-servers/{server_id}/test").json()
    assert test["needs_sign_in"] is True and "expired or was revoked" in test["error"]
    assert auth.refreshes == 1  # once, not in a loop
    state = sign_in_state(client, server_id)
    assert state is not None and state["status"] == "expired" and "revoked" in state["error"]


def test_a_refresh_that_fails_for_a_passing_reason_keeps_the_sign_in(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    auth.access_tokens.clear()
    auth.refresh_answer = httpx.Response(503, text="down for maintenance")
    test = client.post(f"/mcp-servers/{server_id}/test").json()
    assert test["ok"] is False and test["needs_sign_in"] is False and "Try again" in test["error"]
    assert sign_in_state(client, server_id) == {"status": "connected", "error": None}

    auth.refresh_answer = None  # the provider is back: the next call refreshes and works
    assert client.post(f"/mcp-servers/{server_id}/test").json()["ok"] is True


async def save_server(sign_in: McpSignIn) -> None:
    """A user `u1` with a remote server `srv`, saved straight to the database."""
    async with sign_in.db_factory() as db:
        db.add(UserRow(id="u1"))
        await db.commit()
        db.add(McpServerRow(id="srv", user_id="u1", name="remote", url="unused here"))
        await db.commit()


def workers_for(auth: FakeAuthServer, engine: AsyncEngine, count: int) -> list[McpSignIn]:
    """`count` separate sign-in modules, as on separate machines: each its own connections, sharing Postgres."""

    def network() -> httpx.AsyncBaseTransport:
        """The fake servers behind the guard."""
        return GuardedTransport(httpx.MockTransport(auth), resolve=dns())

    return [McpSignIn(session_factory(engine), SecretBox("test-secret-" * 3), network) for _ in range(count)]


async def test_a_revoked_sign_in_mid_run_fails_the_call_and_says_to_sign_in_again(tmp_path: Path) -> None:
    auth = FakeAuthServer(FakeRemoteServer())
    engine = create_engine(Settings(_env_file=None, data_dir=tmp_path).database_url)
    [sign_in] = workers_for(auth, engine, 1)
    manager = McpManager(make_http_transport=lambda: GuardedTransport(httpx.MockTransport(auth), resolve=dns()))
    manager.auth_for = sign_in.auth_for
    try:
        await save_server(sign_in)
        started = await sign_in.start("u1", "srv", URL, WEB, "b1")
        done = await sign_in.finish(**auth.authorize(started), error=None, iss=None, browser="b1")
        assert done.result == "signed_in"
        config = HttpServer(id="srv", name="remote", url=URL, headers=())
        [tool] = await manager.tools_for("s1", LocalWorkspace(tmp_path), [config])

        auth.revoke_all()  # after the run listed the tools, before the model called one
        with pytest.raises(ToolError, match="Sign in again on the MCP page"):
            await tool.execute(McpArgs(text="hi"), ToolContext(workspace=LocalWorkspace(tmp_path)))
    finally:
        await manager.shutdown()
        await engine.dispose()
    assert auth.refreshes == 1


async def test_two_workers_refreshing_at_once_spend_the_refresh_token_once(tmp_path: Path) -> None:
    auth = FakeAuthServer(FakeRemoteServer())
    engine = create_engine(Settings(_env_file=None, data_dir=tmp_path).database_url, pool_size=4)
    workers = workers_for(auth, engine, 2)
    try:
        await save_server(workers[0])
        authorization_url = await workers[0].start("u1", "srv", URL, WEB, "b1")
        done = await workers[0].finish(**auth.authorize(authorization_url), error=None, iss=None, browser="b1")
        assert done.result == "signed_in"
        auth.access_tokens.clear()
        auth.refresh_delay = 0.3  # the first refresh is still in flight when the second worker asks
        token = await workers[0].auth_for("srv").token()
        fresh = await asyncio.gather(*(w.auth_for("srv").rejected(token, None) for w in workers))
    finally:
        await engine.dispose()
    # One refresh; the second worker waited for the lock and took its result (a rotating provider would have
    # refused the reused refresh token and ended the sign-in).
    assert auth.refreshes == 1 and fresh[0] == fresh[1] and fresh[0] in auth.access_tokens


# --- Disconnect and edits ---


def test_disconnecting_revokes_and_forgets_the_tokens(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    refresh_token = next(iter(auth.refresh_tokens))
    assert client.delete(f"/mcp-servers/{server_id}/sign-in").status_code == 204
    assert refresh_token in auth.revoked and len(auth.revoked) == 2
    assert sign_in_state(client, server_id) == {"status": "needs_sign_in", "error": None}
    assert db_rows("SELECT access_token, refresh_token FROM mcp_oauth") == [(None, None)]
    assert client.post(f"/mcp-servers/{server_id}/test").json()["needs_sign_in"] is True


def test_disconnect_works_even_when_the_provider_is_down(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    auth.metadata_overrides = {}
    original = auth.__call__

    async def down(request: httpx.Request) -> httpx.Response:
        """The provider's revocation endpoint is failing."""
        return httpx.Response(500) if request.url.path == "/revoke" else await original(request)

    client.app.state.mcp.make_http_transport = lambda: GuardedTransport(httpx.MockTransport(down), resolve=dns())  # ty: ignore[missing-attribute]
    assert client.delete(f"/mcp-servers/{server_id}/sign-in").status_code == 204
    assert sign_in_state(client, server_id) == {"status": "needs_sign_in", "error": None}


def test_moving_a_server_to_another_url_drops_its_sign_in(client: TestClient, auth: FakeAuthServer) -> None:
    server_id = add_server(client)
    sign_in(client, auth, server_id)
    client.patch(f"/mcp-servers/{server_id}", json={"url": "https://mcp.example.com/v2/mcp"})
    assert sign_in_state(client, server_id) is None
    assert db_rows("SELECT count(*) FROM mcp_oauth") == [(0,)]


def test_a_sign_in_link_finished_in_another_browser_is_refused(client: TestClient, auth: FakeAuthServer) -> None:
    # An attacker starts a sign-in to their own server and gets a victim to approve it with the victim's account:
    # the callback arrives without the starting browser's cookie, so the victim's tokens never land on that server.
    server_id = add_server(client)
    started = client.post(f"/mcp-servers/{server_id}/sign-in").json()
    query = auth.authorize(started["authorization_url"])
    client.cookies.clear()  # the victim's browser
    back = client.get("/mcp-oauth/callback", params=query)
    assert back.headers["location"] == f"/mcp?server={server_id}&sign_in=wrong_browser"
    assert not [r for r in auth.seen if r.url.path == "/token"]
    assert db_rows("SELECT count(*) FROM mcp_oauth WHERE access_token IS NOT NULL") == [(0,)]


def test_the_browser_cookie_is_http_only_and_kept_across_sign_ins(client: TestClient) -> None:
    server_id = add_server(client)
    first = client.post(f"/mcp-servers/{server_id}/sign-in")
    cookie = first.headers["set-cookie"]
    assert "mcp_oauth_browser=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" in cookie
    # A second sign-in (another tab) reuses the same browser id, so the first tab's link still works.
    value = client.cookies["mcp_oauth_browser"]
    client.post(f"/mcp-servers/{server_id}/sign-in")
    assert client.cookies["mcp_oauth_browser"] == value
