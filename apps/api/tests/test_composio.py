"""The built-in Composio MCP server (ADR-067), against a fake Composio API and a fake MCP server behind it."""

import asyncio
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pg
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from pg import db_rows
from test_agents import READER
from test_egress import FakeDns
from test_mcp import ADMIN_TOKEN
from test_mcp_http import FakeRemoteServer
from test_runs import sse_events

from agentspace.agent.tool import ToolContext
from agentspace.ai.messages import ToolCall
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.mcp.composio import API_BASE, TOOL_NOTES, UNASKED_TOOLS, Composio, key_fingerprint
from agentspace.mcp.egress import GuardedTransport
from agentspace.mcp.manager import HttpServer, McpManager
from agentspace.mcp.tools import McpArgs
from agentspace.session.db import create_engine, session_factory
from agentspace.session.models import ComposioSessionRow, UserRow
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio

KEY = "ak_test_key"
SEARCH = "COMPOSIO_SEARCH_TOOLS"
EXECUTE = "COMPOSIO_MULTI_EXECUTE_TOOL"


async def rows(sql: str) -> list[tuple]:
    """Rows straight from this test's database, from inside an async test."""
    return await pg._run(os.environ["AGENTSPACE_DATABASE_URL"], sql)


def mcp_url(session_id: str) -> str:
    """Where Composio serves a session's MCP, on its API's own host."""
    return f"{API_BASE}/tool_router/{session_id}/mcp"


class FakeComposio:
    """Composio's session API as an httpx handler: makes numbered sessions, or answers what a test scripted."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        """The body of each session create, in order."""
        self.answer: httpx.Response | None = None
        """Given instead of a session, when a test wants Composio to fail."""
        self.mcp_host = API_BASE
        self.gates: dict[int, asyncio.Event] = {}
        """The Nth create waits on `gates[N]` before answering, so a test decides which run's answer comes first."""
        self.toolkits: list[dict[str, Any]] = [toolkit("github", "GitHub"), toolkit("gmail", "Gmail")]
        """The app catalog, most used first."""
        self.accounts: dict[str, str] = {}
        """Connected app slug → its account id."""
        self.requests: list[httpx.Request] = []
        """Every request after the key check, in order."""
        self.link_url = "https://connect.composio.dev/link/lk_1"

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """Handle one request, as Composio would."""
        if request.headers.get("x-api-key") != KEY:
            return httpx.Response(401, json={"error": "invalid api key"})
        self.requests.append(request)
        path = request.url.path
        if path.startswith("/api/v3.1/tool_router/session/") and path.endswith("/toolkits"):
            return self.list_toolkits(request)
        if path.startswith("/api/v3.1/tool_router/session/") and path.endswith("/link"):
            if self.answer is not None:
                return self.answer
            return httpx.Response(201, json={"link_token": "lk_1", "redirect_url": self.link_url})
        if request.method == "DELETE" and path.startswith("/api/v3/connected_accounts/"):
            account = path.rsplit("/", 1)[1]
            if account not in self.accounts.values():
                return httpx.Response(404, json={"error": {"slug": "ConnectedAccount_ResourceNotFound"}})
            self.accounts = {slug: id for slug, id in self.accounts.items() if id != account}
            return httpx.Response(200, json={"success": True})
        assert request.method == "POST" and path == "/api/v3.1/tool_router/session"
        self.created.append(json.loads(request.content))
        number = len(self.created)
        if number in self.gates:
            await self.gates[number].wait()
        if self.answer is not None:
            return self.answer
        session_id = f"trs_{number}"
        url = f"{self.mcp_host}/tool_router/{session_id}/mcp"
        return httpx.Response(201, json={"session_id": session_id, "mcp": {"type": "http", "url": url}})

    def list_toolkits(self, request: httpx.Request) -> httpx.Response:
        """One page of the catalog, filtered as Composio's `search`, `toolkits` and `is_connected` do."""
        if self.answer is not None:
            return self.answer
        params = request.url.params
        items = [
            item | {"connected_account": self.account(item["slug"])}
            for item in self.toolkits
            if params.get("search", "").lower() in item["name"].lower()
            and params.get("toolkits", item["slug"]) == item["slug"]
            and (params.get("is_connected") != "true" or item["slug"] in self.accounts)
        ]
        start = int(params.get("cursor") or 0)
        limit = int(params.get("limit") or 20)
        page = items[start : start + limit]
        next_cursor = str(start + limit) if start + limit < len(items) else None
        return httpx.Response(200, json={"items": page, "next_cursor": next_cursor, "total_items": len(items)})

    def account(self, slug: str) -> dict[str, Any] | None:
        """The connected account Composio shows on an app, or null."""
        account = self.accounts.get(slug)
        return {"id": account, "user_id": "u1", "status": "ACTIVE"} if account else None


def toolkit(slug: str, name: str, **meta: Any) -> dict[str, Any]:
    """An app as Composio's toolkit list gives it."""
    meta = {"logo": f"https://logos.composio.dev/api/{slug}", "description": f"{name} things"} | meta
    return {"slug": slug, "name": name, "enabled": True, "meta": meta, "is_no_auth": False}


@pytest.fixture
async def db_factory(tmp_path: Path) -> Any:
    """This test's database, with a user `u1`."""
    engine = create_engine(Settings(_env_file=None, data_dir=tmp_path).database_url, pool_size=4)
    factory = session_factory(engine)
    async with factory() as db:
        db.add(UserRow(id="u1"))
        await db.commit()
    yield factory
    await engine.dispose()


def composio(db_factory: Any, fake: FakeComposio, key: str = KEY) -> Composio:
    """The module under test, talking to the fake."""
    return Composio(key, db_factory, transport=httpx.MockTransport(fake))


async def test_a_users_first_run_makes_their_session_and_later_runs_reuse_it(db_factory: Any) -> None:
    fake = FakeComposio()
    first = await composio(db_factory, fake).server_for("u1")
    again = await composio(db_factory, fake).server_for("u1")  # another worker, after a restart
    assert first == again
    assert first is not None and first.url == mcp_url("trs_1") and first.id == first.name == "composio"
    assert first.headers == (("x-api-key", KEY),)
    # Our sandbox does the code running, not Composio's; one session per user.
    assert fake.created == [{"user_id": "u1", "workbench": {"enable": False}}]
    saved = await rows("SELECT session_id, mcp_url, key_fingerprint FROM composio_sessions WHERE user_id = 'u1'")
    # The key itself is never saved, only which key made the session.
    assert saved == [("trs_1", mcp_url("trs_1"), key_fingerprint(KEY))]


async def test_two_first_runs_at_once_both_end_up_on_the_first_saved_session(db_factory: Any) -> None:
    fake = FakeComposio()
    fake.gates = {1: asyncio.Event(), 2: asyncio.Event()}
    runs = {asyncio.create_task(composio(db_factory, fake).server_for("u1")) for _ in range(2)}
    while len(fake.created) < 2:  # both found no row and asked Composio
        await asyncio.sleep(0.01)
    fake.gates[1].set()
    # Whichever run asked first gets its answer, and its session is saved before the other's answer comes.
    [first], [second] = await asyncio.wait(runs, return_when=asyncio.FIRST_COMPLETED)
    saved_first = await first
    fake.gates[2].set()
    later = await second
    assert saved_first is not None and later == saved_first and later.url == mcp_url("trs_1")
    assert await rows("SELECT session_id FROM composio_sessions") == [("trs_1",)]


async def test_a_new_project_key_makes_a_new_session(db_factory: Any) -> None:
    fake = FakeComposio()
    await composio(db_factory, fake).server_for("u1")
    async with db_factory() as db:  # as if saved under another project's key
        row = await db.get(ComposioSessionRow, "u1")
        assert row is not None
        row.key_fingerprint = key_fingerprint("ak_old_project")
        db.add(row)
        await db.commit()
    server = await composio(db_factory, fake).server_for("u1")
    assert server is not None and server.url == mcp_url("trs_2")
    assert await rows("SELECT session_id, key_fingerprint FROM composio_sessions") == [("trs_2", key_fingerprint(KEY))]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, text="internal error"),
        httpx.Response(429, text="free plan limit reached"),
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json={"session_id": "trs_1"}),
        httpx.Response(200, json={"session_id": 7, "mcp": {"url": mcp_url("x")}}),
    ],
)
async def test_a_failed_or_strange_answer_leaves_the_run_without_composio_and_saves_nothing(
    db_factory: Any, answer: httpx.Response
) -> None:
    fake = FakeComposio()
    fake.answer = answer
    assert await composio(db_factory, fake).server_for("u1") is None
    assert await rows("SELECT count(*) FROM composio_sessions") == [(0,)]
    fake.answer = None  # Composio is back: the next run gets a session
    assert await composio(db_factory, fake).server_for("u1") is not None


async def test_a_wrong_key_or_no_network_leaves_the_run_without_composio(
    db_factory: Any, caplog: pytest.LogCaptureFixture
) -> None:
    assert await composio(db_factory, FakeComposio(), key="ak_wrong").server_for("u1") is None
    assert "check COMPOSIO_API_KEY" in caplog.text and "ak_wrong" not in caplog.text

    def unreachable(request: httpx.Request) -> httpx.Response:
        """No route to Composio."""
        raise httpx.ConnectError("connection refused", request=request)

    offline = Composio(KEY, db_factory, transport=httpx.MockTransport(unreachable))
    assert await offline.server_for("u1") is None


async def test_an_mcp_address_off_composios_host_is_refused_so_the_key_never_goes_there(db_factory: Any) -> None:
    fake = FakeComposio()
    fake.mcp_host = "https://attacker.example.com"
    assert await composio(db_factory, fake).server_for("u1") is None
    assert await rows("SELECT count(*) FROM composio_sessions") == [(0,)]


class ComposioMcp:
    """The MCP server behind a session: it takes our project key as `x-api-key`, and offers Composio's tools."""

    def __init__(self) -> None:
        self.server = FakeRemoteServer()
        self.server.accepts = lambda authorization: True
        self.server.tools = [
            {"name": name, "description": f"{name} (fake)", "inputSchema": {"type": "object"}}
            for name in (SEARCH, "COMPOSIO_MANAGE_CONNECTIONS", EXECUTE, "COMPOSIO_SOMETHING_NEW")
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Refuse a request without our key, else answer as the MCP server."""
        if request.headers.get("x-api-key") != KEY:
            return httpx.Response(401, text="missing api key")
        return self.server(request)


def composio_network(server: ComposioMcp) -> GuardedTransport:
    """Composio's MCP host behind the address guard, with public DNS."""
    return GuardedTransport(httpx.MockTransport(server), resolve=FakeDns({"backend.composio.dev": [["34.120.1.1"]]}))


async def test_only_catalog_tools_run_unasked_and_connecting_or_acting_asks(tmp_path: Path) -> None:
    manager = McpManager(make_http_transport=lambda: composio_network(ComposioMcp()))
    config = HttpServer(
        id="composio",
        name="composio",
        url=mcp_url("trs_1"),
        headers=(("x-api-key", KEY),),
        unasked_tools=UNASKED_TOOLS,
    )
    try:
        tools = await manager.tools_for("s1", LocalWorkspace(tmp_path), [config])
    finally:
        await manager.shutdown()
    asking = {tool.name: tool.needs_approval for tool in tools}
    assert asking == {
        f"mcp__composio__{SEARCH}": False,
        # With `reinitiate_all` it replaces a working connection, so it asks too.
        "mcp__composio__COMPOSIO_MANAGE_CONNECTIONS": True,
        f"mcp__composio__{EXECUTE}": True,
        "mcp__composio__COMPOSIO_SOMETHING_NEW": True,  # a tool Composio adds later asks
    }


async def test_our_sign_in_rules_come_after_composios_own_words(db_factory: Any, tmp_path: Path) -> None:
    config = await composio(db_factory, FakeComposio()).server_for("u1")
    assert config is not None
    manager = McpManager(make_http_transport=lambda: composio_network(ComposioMcp()))
    try:
        tools = await manager.tools_for("s1", LocalWorkspace(tmp_path), [config])
    finally:
        await manager.shutdown()
    described = {tool.name.removeprefix("mcp__composio__"): tool.spec().description for tool in tools}
    notes = dict(TOOL_NOTES)
    assert set(notes) == {SEARCH, "COMPOSIO_MANAGE_CONNECTIONS"}
    for name, description in described.items():
        # A tool without a note keeps Composio's description as it is.
        assert description == f"{name} (fake)" + (f"\n\n{notes[name]}" if name in notes else "")


class GatedMcp(ComposioMcp):
    """The MCP server, answering only while its gate is open, or not at all while `down`."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.gate.set()
        self.down = False

    async def answer(self, request: httpx.Request) -> httpx.Response:
        """Wait for the gate, then answer (404, which is never retried, while down)."""
        await self.gate.wait()
        return httpx.Response(404, text="down") if self.down else self(request)


def gated_manager(server: GatedMcp, wait_timeout: float = 5) -> McpManager:
    """A manager whose remote servers are all `server`."""
    return McpManager(
        wait_timeout=wait_timeout,
        make_http_transport=lambda: GuardedTransport(
            httpx.MockTransport(server.answer), resolve=FakeDns({"backend.composio.dev": [["34.120.1.1"]]})
        ),
    )


def remembered(session_id: str = "trs_1") -> HttpServer:
    """A Composio session's server, whose tools are remembered between chats (ADR-071)."""
    return HttpServer(
        id="composio",
        name="composio",
        url=mcp_url(session_id),
        headers=(("x-api-key", KEY),),
        remember_tools=True,
    )


async def test_the_next_chat_gets_remembered_tools_without_waiting_and_can_call_them(tmp_path: Path) -> None:
    server = GatedMcp()
    manager = gated_manager(server)
    workspace = LocalWorkspace(tmp_path)
    try:
        first = await manager.tools_for("s1", workspace, [remembered()])
        server.gate.clear()
        # The server answers nothing now: waiting for it would hit this timeout.
        second = await asyncio.wait_for(manager.tools_for("s2", workspace, [remembered()]), timeout=1)
        assert [t.name for t in second] == [t.name for t in first] != []
        search = next(t for t in second if t.name.endswith(SEARCH))
        # A call made before the background connect is done waits for that same connect.
        call = asyncio.create_task(
            search.execute(McpArgs.model_validate({"text": "hello"}), ToolContext(workspace=workspace))
        )
        await asyncio.sleep(0)
        assert not call.done()
        server.gate.set()
        result = await asyncio.wait_for(call, timeout=5)
        assert "hello" in str(result.content)
    finally:
        await manager.shutdown()


async def test_another_users_session_is_asked_and_never_gets_the_remembered_tools(tmp_path: Path) -> None:
    server = GatedMcp()
    manager = gated_manager(server, wait_timeout=0.1)
    workspace = LocalWorkspace(tmp_path)
    try:
        assert await manager.tools_for("s1", workspace, [remembered("trs_1")])
        server.gate.clear()
        assert await manager.tools_for("s2", workspace, [remembered("trs_2")]) == []
    finally:
        await manager.shutdown()


async def test_a_changed_tool_list_joins_the_run_after_and_a_failed_refresh_forgets_it(tmp_path: Path) -> None:
    server = GatedMcp()
    manager = gated_manager(server)
    workspace = LocalWorkspace(tmp_path)

    async def offered(session_id: str) -> int:
        """How many tools a new chat gets, once its background refresh has ended too."""
        tools = await manager.tools_for(session_id, workspace, [remembered()])
        await asyncio.gather(*manager.refreshing)
        return len(tools)

    try:
        assert await offered("s1") == 4
        server.server.tools = server.server.tools[:1]
        assert await offered("s2") == 4  # still the remembered list; this run's refresh hears the new one
        assert await offered("s3") == 1
        server.down = True
        assert await offered("s4") == 1
        assert await offered("s5") == 0  # forgotten: asked again, and the server is down
    finally:
        await manager.shutdown()


async def test_an_old_list_is_not_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = GatedMcp()
    manager = gated_manager(server, wait_timeout=0.1)
    workspace = LocalWorkspace(tmp_path)
    try:
        assert await manager.tools_for("s1", workspace, [remembered()])
        monkeypatch.setattr("agentspace.mcp.manager.TOOL_LIST_MAX_AGE_S", -1)
        server.gate.clear()
        assert await manager.tools_for("s2", workspace, [remembered()]) == []
    finally:
        await manager.shutdown()


# --- Through the API and the worker ---


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def composio_api() -> FakeComposio:
    """Composio's API as the app under test sees it."""
    return FakeComposio()


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider, composio_api: FakeComposio) -> Iterator[TestClient]:
    """The API with MCP on and Composio configured, Composio's API and MCP host both faked."""
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        enable_mcp=True,
        mcp_admin_token=ADMIN_TOKEN,
        COMPOSIO_API_KEY=KEY,
        approval_timeout_seconds=0.5,
    )
    app = create_app(settings)
    use_fakes(app, provider=fake)
    with TestClient(app, headers={"X-MCP-Admin-Token": ADMIN_TOKEN}) as client:
        services = app.state.services
        services.composio.transport = httpx.MockTransport(composio_api)
        services.mcp.make_http_transport = lambda: composio_network(ComposioMcp())
        yield client


def test_a_run_gets_composio_tools_searches_unasked_and_asks_before_running_an_action(
    client: TestClient, fake: FakeProvider
) -> None:
    session_id = client.post("/sessions", json={"tool_set": "coding"}).json()["id"]
    fake.replies = [
        tool_reply(ToolCall(id="find", name=f"mcp__composio__{SEARCH}", arguments={"text": "send an email"})),
        tool_reply(ToolCall(id="act", name=f"mcp__composio__{EXECUTE}", arguments={"text": "sent"})),
        text_reply("Done."),
    ]
    events = sse_events(client.post(f"/sessions/{session_id}/messages", json={"content": "email Sam"}).text)
    offered = {tool.name for tool in fake.contexts[0].tools or []}
    assert {f"mcp__composio__{SEARCH}", f"mcp__composio__{EXECUTE}"} <= offered
    asked = [e["tool_call_id"] for e in events if e["type"] == "tool_approval_request"]
    assert asked == ["act"]  # nobody answered, so it timed out and never ran
    ended = {e["result"]["tool_call_id"]: e["result"] for e in events if e["type"] == "tool_execution_end"}
    assert ended["find"]["content"][0]["text"] == "send an email" and not ended["find"]["is_error"]
    assert ended["act"]["is_error"]


def test_a_custom_agents_chat_gets_no_composio(client: TestClient, fake: FakeProvider) -> None:
    agent = client.post("/agents", json=READER | {"tools": ["read", "write"]}).json()
    session_id = client.post("/sessions", json={"agent_id": agent["id"]}).json()["id"]
    fake.replies = [text_reply("Hi.")]
    client.post(f"/sessions/{session_id}/messages", json={"content": "hi"})
    offered = {tool.name for tool in fake.contexts[0].tools or []}
    assert not any(name.startswith("mcp__composio__") for name in offered)
    # Not even made and hidden: the chat never waits on Composio for a server it can't use.
    assert db_rows("SELECT count(*) FROM composio_sessions") == [(0,)]


def test_a_user_server_cant_take_the_composio_name(client: TestClient) -> None:
    for name in ("composio", "Composio"):
        body = {"name": name, "url": "https://mcp.example.com/mcp", "headers": {}}
        answer = client.post("/mcp-servers", json=body)
        assert answer.status_code == 409 and "reserved" in answer.json()["detail"]


# The Apps page (ADR-068).


def test_the_apps_page_lists_apps_with_the_callers_connections(client: TestClient, composio_api: FakeComposio) -> None:
    composio_api.toolkits.append(toolkit("evil", "Evil", logo="javascript:alert(1)"))
    composio_api.accounts["github"] = "ca_gh"
    answer = client.get("/composio/apps").json()
    assert answer["status"] == "ready" and answer["mcp_enabled"] and answer["total"] == 3
    assert [(app["slug"], app["connected"]) for app in answer["apps"]] == [
        ("github", True),
        ("gmail", False),
        ("evil", False),
    ]
    assert answer["apps"][0]["logo"] == "https://logos.composio.dev/api/github"
    assert answer["apps"][2]["logo"] is None  # only https images reach the page
    # Through the caller's own session, made on first use.
    assert composio_api.requests[-1].url.path == "/api/v3.1/tool_router/session/trs_1/toolkits"


def test_the_apps_page_searches_pages_and_filters_to_connected(client: TestClient, composio_api: FakeComposio) -> None:
    composio_api.toolkits += [toolkit(f"app{n}", f"App {n}") for n in range(40)]
    composio_api.accounts["gmail"] = "ca_gm"
    first = client.get("/composio/apps").json()
    assert len(first["apps"]) == 30 and first["next_cursor"] == "30" and first["total"] == 42
    second = client.get("/composio/apps", params={"cursor": first["next_cursor"]}).json()
    assert len(second["apps"]) == 12 and second["next_cursor"] is None
    assert [app["slug"] for app in client.get("/composio/apps", params={"search": " Gmai "}).json()["apps"]] == [
        "gmail"
    ]
    connected = client.get("/composio/apps", params={"connected": True}).json()
    assert [app["slug"] for app in connected["apps"]] == ["gmail"]


def test_connect_returns_composios_sign_in_page_and_refuses_a_non_https_one(
    client: TestClient, composio_api: FakeComposio
) -> None:
    answer = client.post("/composio/apps/notion/connect")
    assert answer.status_code == 200 and answer.json() == {"url": "https://connect.composio.dev/link/lk_1"}
    assert json.loads(composio_api.requests[-1].content) == {"toolkit": "notion"}
    composio_api.link_url = "javascript:alert(1)"
    assert client.post("/composio/apps/notion/connect").status_code == 502


def test_disconnect_removes_the_callers_sign_in_and_404s_without_one(
    client: TestClient, composio_api: FakeComposio
) -> None:
    composio_api.accounts["github"] = "ca_gh"
    assert client.delete("/composio/apps/github/connection").status_code == 204
    assert composio_api.accounts == {}
    assert composio_api.requests[-1].method == "DELETE" and composio_api.requests[-1].url.path.endswith("/ca_gh")
    answer = client.delete("/composio/apps/github/connection")
    assert answer.status_code == 404 and "aren't connected" in answer.json()["detail"]


def test_disconnecting_an_account_another_tab_already_removed_counts_as_done(
    client: TestClient, composio_api: FakeComposio
) -> None:
    # Listed as connected, but gone by the time we delete it.
    composio_api.toolkits[0] |= {"slug": "github"}
    composio_api.account = lambda slug: {"id": "ca_gone", "status": "ACTIVE"} if slug == "github" else None  # type: ignore[method-assign]
    assert client.delete("/composio/apps/github/connection").status_code == 204


def test_an_app_name_that_isnt_a_slug_is_refused_before_composio(
    client: TestClient, composio_api: FakeComposio
) -> None:
    for slug in ("GitHub", "a%2Fb", "x" * 65):
        assert client.post(f"/composio/apps/{slug}/connect").status_code in (404, 422)
    assert composio_api.requests == []


def test_composio_failing_is_a_502_that_never_names_the_key(client: TestClient, composio_api: FakeComposio) -> None:
    client.get("/composio/apps")  # makes the session
    composio_api.answer = httpx.Response(500, text="boom")
    for answer in (client.get("/composio/apps"), client.post("/composio/apps/notion/connect")):
        assert answer.status_code == 502 and "500" in answer.json()["detail"] and KEY not in answer.text


def test_without_a_key_the_page_says_composio_isnt_set_up(tmp_path: Path) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    with TestClient(app) as client:
        answer = client.get("/composio/apps").json()
        assert answer["status"] == "not_configured" and answer["apps"] == []
        refused = client.post("/composio/apps/github/connect")
        assert refused.status_code == 503 and "COMPOSIO_API_KEY" in refused.json()["detail"]
        assert client.delete("/composio/apps/github/connection").status_code == 503
