"""Remote MCP servers over streamable HTTP (ADR-017 stage 2, ADR-036 §3), against a fake server and fake DNS."""

import itertools
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from pg import db_rows
from test_egress import FakeDns
from test_mcp import ADMIN_TOKEN
from test_sandboxes import FakeSandboxes

from agentspace.ai.messages import ToolCall
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.mcp.client import McpError
from agentspace.mcp.egress import BlockedAddressError, GuardedTransport
from agentspace.mcp.http import HttpClient, sse_messages
from agentspace.mcp.manager import HttpServer, McpManager
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio

URL = "https://mcp.example.com/mcp"
TOKEN = "Bearer secret-token"
ECHO = {"name": "echo", "description": "Echo the text back.", "inputSchema": {"type": "object"}}


def reply(message_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    """A JSON-RPC success reply."""
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


class FakeRemoteServer:
    """A streamable-HTTP MCP server as an httpx handler: sessions, JSON or SSE replies, and scripted failures."""

    def __init__(self, *, sse: bool = False) -> None:
        self.sse = sse
        """Answer requests as an event stream (with a notification and a ping first) instead of one JSON body."""
        self.sessions: set[str] = set()
        self.ids = itertools.count(1)
        self.seen: list[httpx.Request] = []
        self.posted: list[dict[str, Any]] = []
        self.fail_next: list[httpx.Response] = []
        """Answers to give before handling anything else, one per request (e.g. a 503 or a redirect)."""
        self.accepts: Callable[[str | None], bool] = lambda authorization: authorization == TOKEN
        """Whether a request's `Authorization` header lets it in; an OAuth test swaps in its own check."""
        self.challenge: str | None = None
        """The `WWW-Authenticate` header of a 401, as a server that wants OAuth sends it."""
        self.tools: list[dict[str, Any]] = [ECHO]
        """What `tools/list` answers; each one echoes its `text` argument when called."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Handle one request as a real server would."""
        self.seen.append(request)
        if self.fail_next:
            return self.fail_next.pop(0)
        if not self.accepts(request.headers.get("authorization")):
            headers = {"www-authenticate": self.challenge} if self.challenge else None
            return httpx.Response(401, text="missing or wrong token", headers=headers)
        session = request.headers.get("mcp-session-id")
        if request.method == "DELETE":
            self.sessions.discard(session or "")
            return httpx.Response(200)
        message = json.loads(request.content)
        self.posted.append(message)
        if "method" not in message or "id" not in message:
            return httpx.Response(202)  # a notification, or our answer to the server's ping
        if message["method"] == "initialize":
            session = f"session-{next(self.ids)}"
            self.sessions.add(session)
            result = {
                "protocolVersion": "2025-06-18",
                "serverInfo": {"name": "remote", "version": "2.0"},
                "instructions": "Use echo.",
            }
            return self._answer(reply(message["id"], result), {"mcp-session-id": session})
        if session not in self.sessions:
            return httpx.Response(404, text="unknown session")
        if message["method"] == "tools/list":
            return self._answer(reply(message["id"], {"tools": self.tools}))
        if message["method"] == "tools/call":
            text = message["params"]["arguments"]["text"]
            return self._answer(reply(message["id"], {"content": [{"type": "text", "text": text}]}))
        error = {"code": -32601, "message": "Method not found"}
        return self._answer({"jsonrpc": "2.0", "id": message["id"], "error": error})

    def _answer(self, message: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
        """`message` as JSON, or as the last event of a stream that first sends a progress note and a ping."""
        if not self.sse:
            return httpx.Response(200, json=message, headers=headers)
        note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}
        ping = {"jsonrpc": "2.0", "id": "srv-1", "method": "ping"}
        # A comment, an event split over CRLF lines, and the reply: what real servers send.
        body = (
            f": keep-alive\r\n\r\nevent: message\r\ndata: {json.dumps(note)}\r\n\r\n"
            f"data: {json.dumps(ping)}\n\nid: 7\ndata: {json.dumps(message)}\n\n"
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream", **(headers or {})})

    def requests_to(self, method: str) -> list[dict[str, Any]]:
        """The JSON-RPC messages posted with this method."""
        return [m for m in self.posted if m.get("method") == method]


def public_dns() -> FakeDns:
    """DNS where the fake server's name is a public address."""
    return FakeDns({"mcp.example.com": [["93.184.216.34"]], "other.example.com": [["93.184.216.35"]]})


def client_for(server: FakeRemoteServer, url: str = URL, dns: FakeDns | None = None) -> HttpClient:
    """A client for `server` behind the address guard, sending the right token."""
    transport = GuardedTransport(httpx.MockTransport(server), resolve=dns or public_dns())
    return HttpClient(url, {"Authorization": TOKEN}, "remote", transport)


@pytest.mark.parametrize("sse", [False, True], ids=["json", "sse"])
async def test_client_handshakes_lists_and_calls(sse: bool) -> None:
    server = FakeRemoteServer(sse=sse)
    client = client_for(server)
    await client.start()
    try:
        assert client.server_info == {"name": "remote", "version": "2.0"} and client.instructions == "Use echo."
        assert [tool.name for tool in await client.list_tools()] == ["echo"]
        result = await client.call_tool("echo", {"text": "héllo"}, timeout=5)
        assert result.content == [{"type": "text", "text": "héllo"}]
    finally:
        await client.close()

    first, *rest = server.seen
    assert "mcp-session-id" not in first.headers
    assert all(r.headers["mcp-session-id"] == "session-1" for r in rest)
    # The version is agreed in `initialize`'s reply, so only our answer to a ping inside that reply lacks it.
    after_handshake = [r for r in rest if b'"srv-1"' not in r.content]
    assert all(r.headers["mcp-protocol-version"] == "2025-06-18" for r in after_handshake)
    assert "text/event-stream" in first.headers["accept"] and "application/json" in first.headers["accept"]
    assert server.requests_to("notifications/initialized")
    assert server.seen[-1].method == "DELETE" and server.sessions == set()  # close ends the session
    if sse:
        # The server's ping inside a stream was answered with an empty result.
        assert {"jsonrpc": "2.0", "id": "srv-1", "result": {}} in server.posted


async def test_wrong_credentials_say_to_check_the_headers() -> None:
    server = FakeRemoteServer()
    transport = GuardedTransport(httpx.MockTransport(server), resolve=public_dns())
    client = HttpClient(URL, {"Authorization": "Bearer wrong"}, "remote", transport)
    with pytest.raises(McpError, match=r"401.*headers"):
        await client.start()


async def test_an_expired_session_fails_the_call_and_the_client_reconnects_next_time() -> None:
    server = FakeRemoteServer()
    client = client_for(server)
    await client.start()
    server.sessions.clear()  # The server restarted and forgot us.
    with pytest.raises(McpError, match="ended the session"):
        await client.call_tool("echo", {"text": "x"}, timeout=5)
    assert not client.alive  # so the manager's next call connects again
    await client.close()


async def test_connects_and_lists_retry_a_busy_server_but_calls_never_do() -> None:
    server = FakeRemoteServer()
    server.fail_next = [httpx.Response(503), httpx.Response(429)]
    client = client_for(server)
    await client.start()  # two retries, then it works
    server.fail_next = [httpx.Response(503, text="overloaded")]
    with pytest.raises(McpError, match="503.*overloaded"):
        await client.call_tool("echo", {"text": "x"}, timeout=5)
    # A call may have done its work before the error, so it was sent once only.
    sent = [r for r in server.seen if r.method == "POST" and json.loads(r.content).get("method") == "tools/call"]
    assert len(sent) == 1
    await client.close()


async def test_a_same_site_redirect_is_followed_and_another_site_is_refused() -> None:
    server = FakeRemoteServer()
    server.fail_next = [httpx.Response(307, headers={"location": "/mcp/"})]
    client = client_for(server)
    await client.start()
    assert server.seen[1].url.path == "/mcp/" and server.seen[-1].url.path == "/mcp/"
    await client.close()

    server = FakeRemoteServer()
    server.fail_next = [httpx.Response(308, headers={"location": "https://other.example.com/mcp"})]
    with pytest.raises(McpError, match=r"redirected to https://other\.example\.com"):
        await client_for(server).start()
    # The token never went to the other site.
    assert [r.headers["host"] for r in server.seen] == ["mcp.example.com"]


async def test_a_redirect_to_a_private_address_is_refused() -> None:
    server = FakeRemoteServer()
    server.fail_next = [httpx.Response(307, headers={"location": "/next"})]
    dns = FakeDns({"mcp.example.com": [["93.184.216.34"], ["10.0.0.7"]]})
    with pytest.raises(BlockedAddressError):
        await client_for(server, dns=dns).start()
    assert len(server.seen) == 1


async def test_a_page_that_is_not_an_mcp_server_says_so() -> None:
    server = FakeRemoteServer()
    server.fail_next = [httpx.Response(200, html="<html>Hello</html>")]
    with pytest.raises(McpError, match="not an MCP server.*text/html"):
        await client_for(server).start()


async def test_an_unreachable_server_is_a_clear_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        """A network where nothing answers."""
        raise httpx.ConnectError("Connection refused")

    transport = GuardedTransport(httpx.MockTransport(refuse), resolve=public_dns())
    with pytest.raises(McpError, match=r"Couldn't reach mcp\.example\.com.*refused"):
        await HttpClient(URL, {}, "remote", transport).start()


async def test_the_manager_connects_remote_servers_from_our_server_without_the_workspace(tmp_path: Path) -> None:
    server = FakeRemoteServer()

    class NoSpawn(LocalWorkspace):
        """A workspace that fails any start: a remote server must not need one (nothing reaches the sandbox)."""

        async def spawn(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("a remote server started a process")

    manager = McpManager(make_http_transport=lambda: GuardedTransport(httpx.MockTransport(server), public_dns()))
    config = HttpServer(id="id-remote", name="remote", url=URL, headers=(("Authorization", TOKEN),))
    try:
        [tool] = await manager.tools_for("s1", NoSpawn(tmp_path), [config])
        assert tool.name == "mcp__remote__echo"
    finally:
        await manager.shutdown()


# --- The settings routes (`/mcp-servers`) for remote servers ---


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def remote() -> FakeRemoteServer:
    return FakeRemoteServer()


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider, remote: FakeRemoteServer) -> Iterator[TestClient]:
    """The API with MCP on, its remote servers reached through the fake network and fake DNS."""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, enable_mcp=True, mcp_admin_token=ADMIN_TOKEN))
    use_fakes(app, provider=fake)
    with TestClient(app, headers={"X-MCP-Admin-Token": ADMIN_TOKEN}) as client:
        dns = FakeDns({**public_dns().answers, "internal.example.com": [["169.254.169.254"]]})
        app.state.mcp.make_http_transport = lambda: GuardedTransport(httpx.MockTransport(remote), resolve=dns)
        yield client


def remote_body(**changes: Any) -> dict[str, Any]:
    """A remote server as the settings page sends it."""
    return {"name": "remote", "url": URL, "headers": {"Authorization": TOKEN}} | changes


def test_a_remote_server_is_saved_encrypted_and_its_header_values_never_come_back(client: TestClient) -> None:
    created = client.post("/mcp-servers", json=remote_body())
    assert created.status_code == 201
    server = created.json()
    assert server["transport"] == "http" and server["url"] == URL and server["header_names"] == ["Authorization"]
    assert server["command"] is None
    listed = client.get("/mcp-servers").text
    assert "secret-token" not in created.text and "secret-token" not in listed

    # In the database, the URL and the header's value are both encrypted; only the header's name is readable.
    [(url, headers)] = db_rows("SELECT url, headers FROM mcp_servers")
    assert url.startswith("v1:") and "mcp.example.com" not in url
    assert '"Authorization": "v1:' in headers and "secret-token" not in headers


def test_editing_keeps_a_header_left_blank_and_drops_one_removed(client: TestClient, remote: FakeRemoteServer) -> None:
    server = client.post("/mcp-servers", json=remote_body(headers={"Authorization": TOKEN, "X-Old": "1"})).json()
    url = f"/mcp-servers/{server['id']}"
    # `null` keeps the saved value; a name left out is removed; a new name is added.
    changed = client.patch(url, json={"headers": {"Authorization": None, "X-New": "2"}}).json()
    assert changed["header_names"] == ["Authorization", "X-New"]
    assert client.post(f"{url}/test").json()["ok"] is True  # still sends the saved token
    assert remote.seen[0].headers["x-new"] == "2" and "x-old" not in remote.seen[0].headers

    # A server's kind can't change in place: a command and a URL need different fields.
    assert client.patch(url, json={"command": "npx"}).status_code == 422


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"url": "http://mcp.example.com/mcp"}, "https"),
        ({"url": "https://user:pass@mcp.example.com/mcp"}, "password"),
        ({"url": "not a url"}, "https"),
        ({"command": "npx"}, "either"),
        ({"url": None}, "either"),
        ({"headers": {"Bad Name": "x"}}, "header name"),
        ({"headers": {"X-Ok": "line\nbreak"}}, "line break"),
        ({"headers": {"Mcp-Session-Id": "x"}}, "set by"),
    ],
)
def test_a_remote_server_with_a_bad_url_or_header_is_refused(
    client: TestClient, changes: dict[str, Any], problem: str
) -> None:
    response = client.post("/mcp-servers", json=remote_body(**changes))
    assert response.status_code == 422 and problem in response.text


def test_testing_a_remote_server_lists_its_tools_from_our_server(client: TestClient) -> None:
    server = client.post("/mcp-servers", json=remote_body()).json()
    test = client.post(f"/mcp-servers/{server['id']}/test").json()
    assert test["ok"] is True and test["server_name"] == "remote" and [t["name"] for t in test["tools"]] == ["echo"]
    assert test["blocked"] is False


def test_testing_a_url_that_leads_to_a_private_address_says_it_was_refused(client: TestClient) -> None:
    body = remote_body(name="internal", url="https://internal.example.com/mcp")
    server = client.post("/mcp-servers", json=body).json()
    test = client.post(f"/mcp-servers/{server['id']}/test").json()
    assert test["ok"] is False and test["blocked"] is True and "private address" in test["error"]


def test_testing_with_a_wrong_token_says_to_check_the_headers(client: TestClient) -> None:
    server = client.post("/mcp-servers", json=remote_body(headers={"Authorization": "Bearer nope"})).json()
    test = client.post(f"/mcp-servers/{server['id']}/test").json()
    assert test["ok"] is False and test["blocked"] is False and "401" in test["error"]


def test_a_run_offers_remote_tools_and_calls_them(client: TestClient, fake: FakeProvider) -> None:
    client.post("/mcp-servers", json=remote_body())
    session_id = client.post("/sessions", json={"tool_set": "coding"}).json()["id"]
    # Allowed up front, as the user's "always": MCP tools ask first otherwise (ADR-039).
    client.patch(f"/sessions/{session_id}", json={"allowed_tools": ["mcp__remote__echo"]})
    fake.replies = [
        tool_reply(ToolCall(id="c1", name="mcp__remote__echo", arguments={"text": "from afar"})),
        text_reply("Done."),
    ]
    client.post(f"/sessions/{session_id}/messages", json={"content": "echo"})
    saved = client.get(f"/sessions/{session_id}").json()["messages"]
    result = next(m for m in saved if m["role"] == "tool_result")
    assert result["content"][0]["text"] == "from afar" and not result["is_error"]


def test_with_sandboxes_a_remote_server_is_tested_from_our_server_and_no_sandbox_is_made(
    tmp_path: Path, remote: FakeRemoteServer
) -> None:
    vendor = FakeSandboxes(str(tmp_path / "box"))
    settings = Settings(  # ty: ignore[pydantic-discarded-extra-argument]
        _env_file=None, data_dir=tmp_path, workspace_backend="daytona", daytona_api_key="test"
    )
    app = create_app(settings)
    use_fakes(app, sandboxes=vendor)
    with TestClient(app) as client:
        app.state.mcp.make_http_transport = lambda: GuardedTransport(httpx.MockTransport(remote), public_dns())
        server = client.post("/mcp-servers", json=remote_body()).json()
        assert client.post(f"/mcp-servers/{server['id']}/test").json()["ok"] is True
    # The URL and token stayed here: no test sandbox was created to reach it.
    assert vendor.boxes == {} and vendor.creates == 0


@pytest.mark.parametrize("status", [404, 405])
async def test_a_web_page_that_refuses_the_post_says_the_url_is_not_an_mcp_address(status: int) -> None:
    server = FakeRemoteServer()
    page = "<!doctype html><html>" + "x" * 20_000 + "</html>"  # a big page: cut, never an error of its own
    server.fail_next = [httpx.Response(status, html=page)]
    with pytest.raises(McpError, match=rf"HTTP {status}.*not an MCP address") as caught:
        await client_for(server).start()
    assert "<html" not in str(caught.value)


async def test_a_long_plain_error_body_is_cut_short() -> None:
    server = FakeRemoteServer()
    server.fail_next = [httpx.Response(400, text="bad request " * 2000)]
    with pytest.raises(McpError, match="HTTP 400: bad request") as caught:
        await client_for(server).start()
    assert len(str(caught.value)) < 500


async def test_errors_never_quote_the_urls_query_where_a_key_may_be() -> None:
    server = FakeRemoteServer()
    server.fail_next = [httpx.Response(405, text="nope")]
    with pytest.raises(McpError) as caught:
        await client_for(server, url=f"{URL}?api_key=sk-SECRET").start()
    assert "mcp.example.com/mcp" in str(caught.value) and "SECRET" not in str(caught.value)


async def test_an_event_of_many_empty_data_lines_still_counts_toward_the_cap() -> None:
    response = httpx.Response(200, content=b"data:\n" * 1000 + b"\n")
    with pytest.raises(McpError, match="over"):
        [message async for message in sse_messages(response, limit=100)]


def test_moving_a_server_to_another_site_needs_its_header_values_again(client: TestClient) -> None:
    server = client.post("/mcp-servers", json=remote_body()).json()
    url = f"/mcp-servers/{server['id']}"
    # Otherwise the saved token, which the owner can't read back, would be sent to the new site.
    elsewhere = "https://other.example.com/mcp"
    assert client.patch(url, json={"url": elsewhere}).status_code == 422
    assert client.patch(url, json={"url": elsewhere, "headers": {"Authorization": None}}).status_code == 422
    moved = client.patch(url, json={"url": elsewhere, "headers": {"Authorization": "Bearer new"}})
    assert moved.status_code == 200
    # A new path on the same site keeps them.
    assert client.patch(url, json={"url": "https://other.example.com/v2/mcp"}).status_code == 200
