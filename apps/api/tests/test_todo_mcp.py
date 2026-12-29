"""The to-do MCP server (ADR-107), served for real on a local port and reached as an agent reaches it."""

import asyncio
import json
import re
import socket
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fakes import use_fakes
from fastapi.testclient import TestClient
from pg import db_rows
from pydantic import ValidationError
from test_approval import in_background, waiting_call
from test_auth import FixedKeys, auth, make_token
from transcript import transcript

from agentspace import todos
from agentspace.ai.messages import ToolCall
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.mcp.client import McpError
from agentspace.mcp.egress import BlockedAddressError, GuardedTransport
from agentspace.mcp.http import HttpClient
from agentspace.rate_limits import RateBudget
from agentspace.session.db import create_engine, session_factory
from agentspace.todo_mcp import keys
from agentspace.todo_mcp.keys import MAX_KEYS, new_key, user_for_key
from agentspace.todo_mcp.server import create_app as create_todo_app
from agentspace.todos import update_todo

SUPABASE_URL = "https://test.supabase.co"


@contextmanager
def serving(**settings: Any) -> Generator[str]:
    """The to-do server on a free port, in a thread with its own event loop; gives its private `/mcp` address.

    `localhost` instead of `127.0.0.1` is its public address, unless `settings` say otherwise.
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        given: dict[str, Any] = {"todo_mcp_url": url, "todo_mcp_public_url": public_url(url), "database_pool_size": 2}
        app = create_todo_app(Settings(_env_file=None, **(given | settings)))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            yield url
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def public_url(todo_url: str) -> str:
    """The address the user's own programs use for the server at `todo_url`."""
    return todo_url.replace("127.0.0.1", "localhost")


@pytest.fixture
def todo_url(database_url: str) -> Iterator[str]:
    """A to-do server with its usual limits; its private address."""
    with serving() as url:
        yield url


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, todo_url: str, fake: FakeProvider) -> Iterator[TestClient]:
    """The API with MCP on and the to-do server offered; no MCP admin token is set, and none is needed."""
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        enable_mcp=True,
        todo_mcp_url=todo_url,
        todo_mcp_public_url=public_url(todo_url),
    )
    app = create_app(settings)
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def signed_in(tmp_path: Path, todo_url: str) -> Iterator[TestClient]:
    """The same API with sign-in, for tests with two users."""
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        enable_mcp=True,
        todo_mcp_url=todo_url,
        todo_mcp_public_url=public_url(todo_url),
        supabase_url=SUPABASE_URL,
    )
    app = create_app(settings)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    use_fakes(app, provider=FakeProvider([]))
    with TestClient(app) as client:
        yield client


def add_server(client: TestClient, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Click Add: the user's to-do server as the API shows it."""
    response = client.post("/mcp-servers/todo", headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def key_of(client: TestClient, server_id: str) -> str:
    """The key saved with a server, decrypted as the worker does to send it."""
    ((user_id, headers),) = db_rows("SELECT user_id, headers::text FROM mcp_servers WHERE id = $1", server_id)
    box = client.app.state.services.secret_box  # ty: ignore[missing-attribute]
    return box.decrypt_dict(user_id, json.loads(headers))["Authorization"].removeprefix("Bearer ")


def call(url: str, key: str, tool: str, **arguments: Any) -> tuple[bool, Any]:
    """Call one tool with our own MCP client: whether it failed, and its text (parsed when it is JSON)."""

    async def run() -> tuple[bool, Any]:
        """Connect, call and close."""
        mcp = HttpClient(url, {"Authorization": f"Bearer {key}"}, "todos", GuardedTransport(our_own=url))
        try:
            await mcp.start()
            result = await mcp.call_tool(tool, arguments, timeout=10)
        finally:
            await mcp.close()
        text = result.content[0]["text"]
        try:
            return result.is_error, json.loads(text)
        except ValueError:
            return result.is_error, text

    return asyncio.run(run())


def test_the_agent_can_create_read_update_and_delete(client: TestClient, todo_url: str) -> None:
    key = key_of(client, add_server(client)["id"])

    failed, todo = call(todo_url, key, "add_todo", title="  buy milk ")
    assert not failed and todo["title"] == "buy milk" and todo["done"] is False
    # Saved in the user's own database, where the rest of the app sees it.
    assert client.get("/quicktest/todos").json() == [{"id": todo["id"], "title": "buy milk", "done": False}]

    assert call(todo_url, key, "get_todo", todo_id=todo["id"]) == (False, todo)
    assert call(todo_url, key, "update_todo", todo_id=todo["id"], done=True) == (False, {**todo, "done": True})
    renamed = {**todo, "title": "buy oat milk", "done": True}
    assert call(todo_url, key, "update_todo", todo_id=todo["id"], title="buy oat milk") == (False, renamed)
    assert call(todo_url, key, "list_todos") == (False, {"todos": [renamed], "next_cursor": None})

    failed, text = call(todo_url, key, "delete_todo", todo_id=todo["id"])
    assert not failed and todo["id"] in text
    assert client.get("/quicktest/todos").json() == []


@pytest.mark.parametrize(
    ("tool", "arguments", "says"),
    [
        ("get_todo", {"todo_id": "nope"}, "Call list_todos"),
        ("update_todo", {"todo_id": "nope", "done": True}, "Call list_todos"),
        ("delete_todo", {"todo_id": "nope"}, "Call list_todos"),
        ("update_todo", {"todo_id": "nope"}, "Nothing to change"),
        ("list_todos", {"cursor": "made-up"}, "start over"),
        ("list_todos", {"cursor": "2026-01-01T00:00:00_x"}, "start over"),
        ("list_todos", {"limit": 0}, "limit"),
        ("add_todo", {"title": "   "}, "title"),
        ("add_todo", {"title": "x" * 201}, "title"),
        ("add_todo", {"title": "a\0b"}, "NUL"),
    ],
)
def test_a_wrong_call_tells_the_agent_what_to_do(
    client: TestClient, todo_url: str, tool: str, arguments: dict[str, Any], says: str
) -> None:
    failed, text = call(todo_url, key_of(client, add_server(client)["id"]), tool, **arguments)
    assert failed and says in text
    assert client.get("/quicktest/todos").json() == []


def test_pages_go_on_after_their_last_todo_is_deleted(client: TestClient, todo_url: str) -> None:
    key = key_of(client, add_server(client)["id"])
    for title in ("one", "two", "three", "four"):
        client.post("/quicktest/todos", json={"title": title})

    _, first = call(todo_url, key, "list_todos", limit=2)
    assert [todo["title"] for todo in first["todos"]] == ["one", "two"]
    call(todo_url, key, "delete_todo", todo_id=first["todos"][1]["id"])
    _, second = call(todo_url, key, "list_todos", limit=2, cursor=first["next_cursor"])
    assert [todo["title"] for todo in second["todos"]] == ["three", "four"]
    assert second["next_cursor"] is None

    call(todo_url, key, "update_todo", todo_id=first["todos"][0]["id"], done=True)
    assert [t["title"] for t in call(todo_url, key, "list_todos", done=True)[1]["todos"]] == ["one"]
    assert [t["title"] for t in call(todo_url, key, "list_todos", done=False)[1]["todos"]] == ["three", "four"]


@pytest.mark.parametrize("authorization", [None, "Bearer", "Bearer todo_wrong", "Basic dXNlcjpwYXNz"])
def test_no_key_or_a_wrong_one_is_refused(client: TestClient, todo_url: str, authorization: str | None) -> None:
    add_server(client)
    headers = {"Accept": "application/json"} | ({"Authorization": authorization} if authorization else {})
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = httpx.post(todo_url, json=message, headers=headers)
    assert response.status_code == 401
    # Not a `Bearer` challenge: the MCP page would offer an OAuth sign-in that doesn't exist.
    assert response.headers["www-authenticate"].startswith("ApiKey")
    assert "tools" not in response.text


def test_only_health_is_open_without_a_key(todo_url: str) -> None:
    base = todo_url.removesuffix("/mcp")
    assert httpx.get(f"{base}/health").json() == {"status": "ok"}
    for path in ("/", "/mcp", "/health/mcp", "/mcp/health"):
        assert httpx.get(base + path).status_code == 401


def test_a_request_under_another_host_name_is_refused(client: TestClient, todo_url: str) -> None:
    key = key_of(client, add_server(client)["id"])
    headers = {"Authorization": f"Bearer {key}", "Host": "evil.example", "Accept": "application/json"}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert httpx.post(todo_url, json=message, headers=headers).status_code == 421


def test_one_user_never_reaches_another_users_todos(signed_in: TestClient, todo_url: str) -> None:
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    alices_key = key_of(signed_in, add_server(signed_in, alice)["id"])
    bobs_key = key_of(signed_in, add_server(signed_in, bob)["id"])
    assert alices_key != bobs_key
    _, todo = call(todo_url, alices_key, "add_todo", title="alice's")

    assert call(todo_url, bobs_key, "list_todos")[1]["todos"] == []
    for tool, change in (("get_todo", {}), ("update_todo", {"done": True}), ("delete_todo", {})):
        failed, text = call(todo_url, bobs_key, tool, todo_id=todo["id"], **change)
        assert failed and "There is no to-do" in text
    assert call(todo_url, alices_key, "get_todo", todo_id=todo["id"]) == (False, todo)


def test_the_key_is_never_shown_nor_saved_in_plain(client: TestClient) -> None:
    server = add_server(client)
    key = key_of(client, server["id"])
    assert server["is_todo"] and server["header_names"] == ["Authorization"]
    listed = client.get("/mcp-servers")
    assert listed.json()["todo_offered"] is True and listed.json()["servers"] == [server]
    assert key not in listed.text and "todo_key_hash" not in listed.text
    assert key not in str(db_rows("SELECT * FROM mcp_servers"))


def test_deleting_the_server_ends_its_key_and_adding_it_again_makes_a_new_one(
    client: TestClient, todo_url: str
) -> None:
    server = add_server(client)
    old = key_of(client, server["id"])
    call(todo_url, old, "add_todo", title="kept")
    assert client.delete(f"/mcp-servers/{server['id']}").status_code == 204
    with pytest.raises(McpError, match="401"):
        call(todo_url, old, "list_todos")

    new = key_of(client, add_server(client)["id"])
    assert new != old
    # The to-dos are the user's, not the key's.
    assert [todo["title"] for todo in call(todo_url, new, "list_todos")[1]["todos"]] == ["kept"]


def test_adding_twice_at_once_gives_one_server(client: TestClient) -> None:
    # Several clicks at the same moment, each its own request; a lost race must not be an error.
    results: list[tuple[int, str]] = []

    def click() -> None:
        """One click on Add."""
        response = client.post("/mcp-servers/todo")
        results.append((response.status_code, response.json().get("id")))

    threads = [threading.Thread(target=click) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 6 and len(set(results)) == 1 and results[0][0] == 201
    assert db_rows("SELECT count(*) FROM mcp_servers") == [(1,)]


def test_a_name_already_taken_says_so(client: TestClient) -> None:
    db_rows(
        "INSERT INTO mcp_servers (id, user_id, name, command, args, env, headers, enabled, created_at, updated_at)"
        " VALUES ('mine', 'local', 'todos', 'npx', '[]', '{}', '{}', true, now(), now())"
    )
    response = client.post("/mcp-servers/todo")
    assert response.status_code == 409 and "'todos' already exists" in response.json()["detail"]


def test_only_its_switch_can_change_and_no_admin_token_is_needed(client: TestClient) -> None:
    server = add_server(client)
    url = f"/mcp-servers/{server['id']}"
    for change in ({"url": "https://evil.example/mcp"}, {"headers": {"Authorization": "x"}}):
        assert client.patch(url, json=change).status_code == 422
    assert client.patch(url, json={"enabled": False}).json()["enabled"] is False
    # Any other server still needs the token with the local backend, where it runs commands on this machine.
    assert client.post("/mcp-servers", json={"name": "x", "command": "npx"}).status_code == 403


def test_the_mcp_page_can_test_it(client: TestClient) -> None:
    result = client.post(f"/mcp-servers/{add_server(client)['id']}/test").json()
    assert result["ok"] and result["server_name"] == "agentspace to-dos"
    names = {tool["name"] for tool in result["tools"]}
    assert names == {"add_todo", "list_todos", "get_todo", "update_todo", "delete_todo"}


def test_an_agent_reads_without_asking_and_asks_before_a_change(client: TestClient, fake: FakeProvider) -> None:
    add_server(client)
    session_id = client.post("/sessions", json={}).json()["id"]
    fake.replies = [
        tool_reply(ToolCall(id="read", name="mcp__todos__list_todos", arguments={})),
        tool_reply(ToolCall(id="write", name="mcp__todos__add_todo", arguments={"title": "buy milk"})),
        text_reply("Added."),
    ]
    post = in_background(lambda: client.post(f"/sessions/{session_id}/messages", json={"content": "add milk"}))
    # The read already ran; the change waits for the user, and nothing is saved until they allow it.
    assert waiting_call(client, session_id) == "write"
    assert client.get("/quicktest/todos").json() == []
    client.post(f"/sessions/{session_id}/approvals/write", json={"decision": "once"})
    post["thread"].join(10)

    results = {m["tool_call_id"]: m for m in transcript(client, session_id) if m["role"] == "tool_result"}
    assert not results["read"]["is_error"] and not results["write"]["is_error"]
    assert [todo["title"] for todo in client.get("/quicktest/todos").json()] == ["buy milk"]


def test_without_the_setting_it_is_not_offered(tmp_path: Path) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, enable_mcp=True))
    use_fakes(app, provider=FakeProvider([]))
    with TestClient(app) as client:
        assert client.get("/mcp-servers").json()["todo_offered"] is False
        assert client.post("/mcp-servers/todo").status_code == 404
    with pytest.raises(RuntimeError, match="AGENTSPACE_TODO_MCP_URL"):
        create_todo_app(Settings(_env_file=None))


def test_only_the_exact_address_passes_the_guard() -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Note where a request that got through went."""
        sent.append(str(request.url))
        return httpx.Response(200)

    ours = "http://10.0.0.5:8000/mcp"
    others = ["http://10.0.0.5:8000/", "http://10.0.0.5:8001/mcp", "https://10.0.0.5:8000/mcp", ours + "?a=1"]

    async def run() -> None:
        """Our address goes through; anything else on that machine is still refused."""
        async with httpx.AsyncClient(transport=GuardedTransport(httpx.MockTransport(answer), our_own=ours)) as http:
            await http.post(ours)
            for url in others:
                with pytest.raises(BlockedAddressError):
                    await http.post(url)

    asyncio.run(run())
    assert sent == [ours]


def test_a_rename_and_a_tick_at_the_same_moment_both_stay(client: TestClient, database_url: str) -> None:
    todo_id = client.post("/quicktest/todos", json={"title": "old"}).json()["id"]

    async def run() -> None:
        """Both changes at once, each on its own connection."""
        engine = create_engine(database_url)
        factory = session_factory(engine)

        async def change(**fields: Any) -> None:
            """One change in its own DB session."""
            async with factory() as db:
                await update_todo(db, "local", todo_id, **fields)

        try:
            for n in range(10):
                await asyncio.gather(change(title=f"new {n}"), change(done=n % 2 == 0))
                async with factory() as db:
                    row = await update_todo(db, "local", todo_id)
                assert row is not None and (row.title, row.done) == (f"new {n}", n % 2 == 0)
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_a_made_up_key_belongs_to_nobody(client: TestClient, database_url: str) -> None:
    # Servers without a key have a NULL hash, which must never match anything.
    async def run() -> str | None:
        """Look the key up as the server does."""
        engine = create_engine(database_url)
        try:
            async with session_factory(engine)() as db:
                return await user_for_key(db, new_key())
        finally:
            await engine.dispose()

    assert asyncio.run(run()) is None


# --- Keys for the user's own programs, from outside (ADR-108) ---------------------------------------------------------


def make_key(client: TestClient, name: str = "Claude Code", headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Make a key as the MCP page does; its answer is the only one with the key in it."""
    response = client.post("/todo-keys", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def ask(url: str, key: str, sender: str = "203.0.113.7", method: str = "tools/list", **params: Any) -> httpx.Response:
    """One MCP request with `key`, as Caddy passes it on from `sender`."""
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", "X-Forwarded-For": sender}
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return httpx.post(url, json=message, headers=headers)


def at_once(count: int, action: Callable[[int], int]) -> list[int]:
    """What `count` calls of `action` return, a status code each, made at the same moment, sorted."""
    codes: list[int] = []
    threads = [threading.Thread(target=lambda n=n: codes.append(action(n))) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return sorted(codes)


def test_a_coding_agent_shares_the_list_with_the_users_own_agents(client: TestClient, todo_url: str) -> None:
    listed = client.get("/todo-keys").json()
    assert listed == {"url": public_url(todo_url), "keys": []}
    made = make_key(client)
    assert made["last_used_at"] is None and made["key"].endswith(made["hint"])

    failed, todo = call(listed["url"], made["key"], "add_todo", title="from my editor")
    assert not failed
    assert call(todo_url, key_of(client, add_server(client)["id"]), "list_todos")[1]["todos"] == [todo]
    assert client.get("/todo-keys").json()["keys"][0]["last_used_at"] is not None


def test_a_made_key_is_shown_once_and_saved_only_as_a_hash(client: TestClient) -> None:
    made = make_key(client)
    listed = client.get("/todo-keys")
    assert listed.json()["keys"] == [{name: value for name, value in made.items() if name != "key"}]
    assert made["key"] not in listed.text and "key_hash" not in listed.text
    assert made["key"] not in str(db_rows("SELECT * FROM todo_keys"))


def test_deleting_a_key_ends_that_key_only(client: TestClient, todo_url: str) -> None:
    lost, kept = make_key(client, "Lost laptop"), make_key(client, "Desktop")
    call(todo_url, lost["key"], "add_todo", title="stays")
    assert client.delete(f"/todo-keys/{lost['id']}").status_code == 204
    assert ask(public_url(todo_url), lost["key"]).status_code == 401
    assert [todo["title"] for todo in call(todo_url, kept["key"], "list_todos")[1]["todos"]] == ["stays"]
    assert client.delete(f"/todo-keys/{lost['id']}").status_code == 404


def test_keys_are_each_users_own(signed_in: TestClient, todo_url: str) -> None:
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    # The same name for both: a name is only taken for its own user.
    alices, bobs = make_key(signed_in, headers=alice), make_key(signed_in, headers=bob)
    call(todo_url, alices["key"], "add_todo", title="alice's")
    assert call(todo_url, bobs["key"], "list_todos")[1]["todos"] == []

    assert [key["id"] for key in signed_in.get("/todo-keys", headers=bob).json()["keys"]] == [bobs["id"]]
    assert signed_in.delete(f"/todo-keys/{alices['id']}", headers=bob).status_code == 404
    assert ask(public_url(todo_url), alices["key"]).status_code == 200
    assert signed_in.get("/todo-keys").status_code == 401


@pytest.mark.parametrize("name", ["", "   ", "x" * 61, "two\nlines", "nul\0"])
def test_a_key_needs_a_short_name_on_one_line(client: TestClient, name: str) -> None:
    assert client.post("/todo-keys", json={"name": name}).status_code == 422


def test_a_double_click_makes_one_key(client: TestClient) -> None:
    codes = at_once(6, lambda _: client.post("/todo-keys", json={"name": " Claude Code "}).status_code)
    assert codes == [201] + [409] * 5
    assert [key["name"] for key in client.get("/todo-keys").json()["keys"]] == ["Claude Code"]


def test_the_last_place_goes_to_one_of_two_at_once(
    client: TestClient, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(MAX_KEYS - 1):
        make_key(client, f"key {n}")

    def slow_key() -> str:
        """Hold the first call between its count and its insert, long enough for the second to count too."""
        time.sleep(0.3)
        return new_key()

    monkeypatch.setattr(keys, "new_key", slow_key)

    def take(n: int) -> int:
        """One call on its own connection, in its own thread and event loop: 201, or 409 when there is no place."""

        async def run() -> int:
            """Make the key, then close the connection."""
            engine = create_engine(database_url)
            try:
                async with session_factory(engine)() as db:
                    await keys.create_key(db, "local", f"last {n}")
                return 201
            except keys.TooManyKeysError:
                return 409
            finally:
                await engine.dispose()

        return asyncio.run(run())

    assert at_once(2, take) == [201, 409]
    refused = client.post("/todo-keys", json={"name": "more"})
    assert refused.status_code == 409 and "Delete one first" in refused.json()["detail"]


def test_a_busy_key_notes_its_use_once_a_minute(client: TestClient, todo_url: str) -> None:
    key = make_key(client)["key"]
    ask(todo_url, key)
    first = client.get("/todo-keys").json()["keys"][0]["last_used_at"]
    ask(todo_url, key)
    assert client.get("/todo-keys").json()["keys"][0]["last_used_at"] == first
    db_rows("UPDATE todo_keys SET last_used_at = last_used_at - interval '2 minutes'")
    ask(todo_url, key)
    assert client.get("/todo-keys").json()["keys"][0]["last_used_at"] > first


def test_guessing_keys_is_stopped_per_address(client: TestClient) -> None:
    key = make_key(client)["key"]
    with serving(rate_limit_todo_addresses=RateBudget(per_minute=1, burst=3)) as url:
        outside = public_url(url)
        assert [ask(outside, new_key()).status_code for _ in range(4)] == [401, 401, 401, 429]
        # Also with the right key now, so a guesser can't tell when they hit one.
        refused = ask(outside, key)
        assert refused.status_code == 429 and int(refused.headers["retry-after"]) > 0
        assert ask(outside, key, sender="198.51.100.9").status_code == 200
        # agentspace's own processes come from one address for everyone, so they are never counted.
        assert {ask(url, key).status_code for _ in range(6)} == {200}


def test_one_ipv6_network_counts_as_one_address(client: TestClient) -> None:
    key = make_key(client)["key"]
    with serving(rate_limit_todo_addresses=RateBudget(per_minute=1, burst=2)) as url:
        codes = [ask(public_url(url), key, sender=f"2001:db8:0:1::{n}").status_code for n in range(1, 4)]
        assert codes == [200, 200, 429]
        assert ask(public_url(url), key, sender="2001:db8:0:2::1").status_code == 200


def test_all_of_a_users_keys_share_one_budget(signed_in: TestClient) -> None:
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    one, two = make_key(signed_in, "one", alice)["key"], make_key(signed_in, "two", alice)["key"]
    bobs = make_key(signed_in, headers=bob)["key"]
    with serving(rate_limit_todos=RateBudget(per_minute=1, burst=2)) as url:
        # From other addresses each time, so only the user is the same.
        senders = [one, two, one, bobs]
        codes = [ask(public_url(url), key, sender=f"203.0.113.{n}").status_code for n, key in enumerate(senders)]
        assert codes == [200, 200, 429, 200]


def test_without_a_public_address_nothing_opens(tmp_path: Path, database_url: str) -> None:
    with serving(todo_mcp_public_url="") as url:
        app = create_app(Settings(_env_file=None, data_dir=tmp_path, todo_mcp_url=url))
        use_fakes(app, provider=FakeProvider([]))
        with TestClient(app) as client:
            assert client.get("/todo-keys").json() == {"url": None, "keys": []}
            assert client.post("/todo-keys", json={"name": "Claude Code"}).status_code == 404
            key = key_of(client, add_server(client)["id"])
        assert ask(public_url(url), key).status_code == 421


@pytest.mark.parametrize("url", ["http://api.example.com/mcp", "https://api.example.com/", "ftp://x/mcp"])
def test_a_public_address_that_would_send_keys_unencrypted_is_refused(url: str) -> None:
    with pytest.raises(ValidationError, match="todo_mcp_public_url"):
        Settings(_env_file=None, todo_mcp_public_url=url)


def test_a_full_list_says_so(client: TestClient, todo_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(todos, "MAX_TODOS", 2)
    key = make_key(client)["key"]
    for title in ("one", "two"):
        assert not call(todo_url, key, "add_todo", title=title)[0]
    failed, text = call(todo_url, key, "add_todo", title="three")
    assert failed and "full" in text
    assert client.post("/quicktest/todos", json={"title": "three"}).status_code == 409


# --- Resources and prompts, for the user's own programs (ADR-109) -----------------------------------------------------


def read(url: str, key: str, uri: str) -> Any:
    """What the resource at `uri` holds."""
    (content,) = ask(url, key, method="resources/read", uri=uri).json()["result"]["contents"]
    assert content["uri"] == uri and content["mimeType"] == "application/json"
    return json.loads(content["text"])


def refusal(response: httpx.Response) -> str:
    """The message of a request refused as the caller's mistake (JSON-RPC "invalid params")."""
    error = response.json()["error"]
    assert error["code"] == -32602, error
    return error["message"]


def test_the_open_and_the_finished_list_can_be_attached(client: TestClient) -> None:
    url, key = client.get("/todo-keys").json()["url"], make_key(client)["key"]
    _, milk = call(url, key, "add_todo", title="buy milk")
    _, bread = call(url, key, "add_todo", title="buy bread")
    _, bread = call(url, key, "update_todo", todo_id=bread["id"], done=True)

    listed = ask(url, key, method="resources/list").json()["result"]["resources"]
    assert [resource["uri"] for resource in listed] == ["todos://open", "todos://done"]
    assert read(url, key, "todos://open") == {"todos": [milk], "next_cursor": None}
    assert read(url, key, "todos://done") == {"todos": [bread], "next_cursor": None}


def test_a_long_list_is_cut_and_says_where_to_read_on(
    client: TestClient, todo_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agentspace.todo_mcp.server.MAX_ATTACHED", 2)
    key = make_key(client)["key"]
    for title in ("one", "two", "three"):
        call(todo_url, key, "add_todo", title=title)
    attached = read(todo_url, key, "todos://open")
    assert [todo["title"] for todo in attached["todos"]] == ["one", "two"]
    _, rest = call(todo_url, key, "list_todos", done=False, cursor=attached["next_cursor"])
    assert [todo["title"] for todo in rest["todos"]] == ["three"]


def test_attaching_never_reaches_another_users_todos(signed_in: TestClient, todo_url: str) -> None:
    alice, bob = (make_key(signed_in, headers=auth(make_token(sub=name)))["key"] for name in ("alice", "bob"))
    _, todo = call(todo_url, alice, "add_todo", title="alice's")
    assert read(todo_url, alice, "todos://open")["todos"] == [todo]
    assert read(todo_url, bob, "todos://open")["todos"] == []


@pytest.mark.parametrize("uri", ["todos://nope", "todos://open/", "todos://a%00b", "file:///etc/passwd"])
def test_a_resource_that_is_not_there_is_the_callers_mistake(client: TestClient, todo_url: str, uri: str) -> None:
    refusal(ask(todo_url, make_key(client)["key"], method="resources/read", uri=uri))


def test_the_prompts_name_only_tools_the_server_has(client: TestClient, todo_url: str) -> None:
    key = make_key(client)["key"]
    tools = {tool["name"] for tool in ask(todo_url, key).json()["result"]["tools"]}
    prompts = ask(todo_url, key, method="prompts/list").json()["result"]["prompts"]
    assert {prompt["name"] for prompt in prompts} == {"plan_my_day", "save_open_points", "tidy_list"}
    for prompt in prompts:
        # Each can be picked as it is: a program may offer no way to fill in an argument.
        assert not any(argument["required"] for argument in prompt.get("arguments") or [])
        (message,) = ask(todo_url, key, method="prompts/get", name=prompt["name"]).json()["result"]["messages"]
        named = set(re.findall(r"\b[a-z]+_todos?\b", message["content"]["text"]))
        assert message["role"] == "user" and named and named <= tools


def test_plan_my_day_takes_how_many(client: TestClient, todo_url: str) -> None:
    key = make_key(client)["key"]

    def plan(how_many: str) -> httpx.Response:
        """The prompt for that many."""
        return ask(todo_url, key, method="prompts/get", name="plan_my_day", arguments={"how_many": how_many})

    assert "at most 10 " in plan("10").json()["result"]["messages"][0]["content"]["text"]
    for wrong in ("0", "11", "-1", "two", "", "\u00b2", "9" * 5000):
        assert "from 1 to 10" in refusal(plan(wrong))


@pytest.mark.parametrize("method", ["resources/list", "resources/read", "prompts/list", "prompts/get"])
def test_resources_and_prompts_need_a_key_too(todo_url: str, method: str) -> None:
    refused = ask(todo_url, new_key(), method=method, uri="todos://open", name="tidy_list")
    assert refused.status_code == 401 and "result" not in refused.text
