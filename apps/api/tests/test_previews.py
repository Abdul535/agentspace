"""Live app previews (ADR-061): finding a workspace's apps, signed links, and the local proxy.

Apps are real servers started as child processes in a session's workspace folder, as the agent's `bash` would;
the proxy is reached through the test client with the preview host as its Host header.
"""

import asyncio
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from host_box import HostBox
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_sandboxes import FakeSandboxes
from test_undo import app_client

import agentspace.preview.proxy as proxy
from agentspace.agent.tool import ToolError
from agentspace.ai.providers.fake import FakeProvider
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.preview.links import PreviewGrant, PreviewSigner, preview_host
from agentspace.preview.ports import ListeningPort, app_label, connect_host, parse_sandbox_listing
from agentspace.preview.previews import PortWatch
from agentspace.workspace.sandbox import OnOutput
from agentspace.workspace.sandboxes import sandbox_name

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))
ORIGIN = "http://localhost:8000"


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    with app_client(tmp_path, fake) as client:
        # No port cache, so each request sees an app that just started or stopped.
        client.app.state.preview_watch.ttl = 0  # ty: ignore[missing-attribute]
        yield client


def free_port() -> int:
    """A port nothing listens on right now."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_listening(port: int) -> None:
    """Block until something accepts connections on `port`, or fail after a few seconds."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise AssertionError(f"nothing listened on {port}")


@pytest.fixture
def servers() -> Iterator[list[subprocess.Popen]]:
    """Servers a test starts; all stopped at the end."""
    started: list[subprocess.Popen] = []
    yield started
    for process in started:
        process.kill()
        process.wait()


def serve(servers: list[subprocess.Popen], folder: Path, script: str | None = None) -> int:
    """A server running in `folder` (its cwd), as the agent would start one; `script` replaces http.server."""
    folder.mkdir(parents=True, exist_ok=True)
    port = free_port()
    args = ["-c", script, str(port)] if script else ["-m", "http.server", str(port), "--bind", "127.0.0.1"]
    process = subprocess.Popen([sys.executable, *args], cwd=folder, stderr=subprocess.DEVNULL)
    servers.append(process)
    wait_listening(port)
    return port


def new_session(client: TestClient, **headers: str) -> str:
    """A fresh chat."""
    return client.post("/sessions", json={}, headers=headers).json()["id"]


def workspace(tmp_path: Path, session_id: str) -> Path:
    """The session's local workspace folder."""
    return tmp_path / "workspaces" / session_id


def through_preview(
    client: TestClient, url: str, path: str = "/", headers: dict[str, str] | None = None, **kwargs: object
) -> Any:
    """A browser request to a preview link: the link's host goes in the Host header."""
    host = url.removeprefix("http://").rstrip("/")
    return client.get(path, headers={"host": host} | (headers or {}), **kwargs)  # ty: ignore[invalid-argument-type]


def link(client: TestClient, session_id: str, port: int) -> Any:
    """Ask for a link to `port`."""
    return client.post(f"/sessions/{session_id}/previews/{port}/link")


# --- what's listening -----------------------------------------------------------------------------------------------


def test_an_app_started_in_the_workspace_is_listed_by_port_with_its_name_and_folder(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen]
) -> None:
    session_id = new_session(client)
    port = serve(servers, workspace(tmp_path, session_id) / "site")

    listing = client.get(f"/sessions/{session_id}/previews").json()

    assert listing == {"status": "ready", "apps": [{"port": port, "label": "Python server", "folder": "site"}]}


def test_a_chat_with_no_workspace_lists_no_apps(client: TestClient) -> None:
    session_id = new_session(client)
    assert client.get(f"/sessions/{session_id}/previews").json() == {"status": "ready", "apps": []}


def test_an_app_outside_the_workspace_is_never_listed_or_linked(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen]
) -> None:
    """Another chat's app, and anything else on the machine, isn't this chat's to preview."""
    mine, theirs = new_session(client), new_session(client)
    workspace(tmp_path, mine).mkdir(parents=True)
    other_chat = serve(servers, workspace(tmp_path, theirs))
    elsewhere = serve(servers, tmp_path / "not-a-workspace")

    assert client.get(f"/sessions/{mine}/previews").json()["apps"] == []
    for port in (other_chat, elsewhere):
        refused = link(client, mine, port)
        assert refused.status_code == 409
        assert refused.json()["detail"] == {
            "code": "not_listening",
            "message": f"Port {port} isn't answering. Start the app, or try again.",
        }


def test_a_port_nothing_listens_on_gets_no_link(client: TestClient, tmp_path: Path) -> None:
    session_id = new_session(client)
    workspace(tmp_path, session_id).mkdir(parents=True)

    refused = link(client, session_id, free_port())

    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "not_listening"
    assert link(client, session_id, 0).status_code == 422
    assert link(client, session_id, 70000).status_code == 422


def test_another_users_session_is_a_404_on_every_preview_route(tmp_path: Path, fake: FakeProvider) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
        session_id = new_session(client, **ALICE)

        assert client.get(f"/sessions/{session_id}/previews", headers=ALICE).status_code == 200
        routes = [
            client.get(f"/sessions/{session_id}/previews", headers=BOB),
            client.post(f"/sessions/{session_id}/previews/3000/link", headers=BOB),
            client.get(f"/sessions/{session_id}/previews"),  # nobody signed in
        ]
        assert [r.status_code for r in routes] == [404, 404, 401]


def test_app_names_come_from_their_command_lines() -> None:
    assert app_label(["node", "/w/app/node_modules/.bin/vite", "--port", "3000"]) == "Vite app"
    assert app_label(["next-server (v15.1.0)"]) == "Next.js app"
    assert app_label(["node", "/w/node_modules/next/dist/bin/next", "dev"]) == "Next.js app"
    assert app_label(["python3", "-m", "http.server", "8000"]) == "Python server"
    assert app_label(["/usr/bin/python3.12", "app.py"]) == "Python app"
    assert app_label(["uvicorn", "main:app"]) == "FastAPI app"
    assert app_label(["node", "server.js"]) == "Node app"
    assert app_label(["/opt/bin/caddy", "run"]) == "caddy"
    assert app_label([]) == "App"


def test_a_wildcard_listener_is_reached_on_loopback() -> None:
    assert connect_host("0.0.0.0") == "127.0.0.1"
    assert connect_host("::") == "::1"
    assert connect_host("::ffff:127.0.0.1") == "127.0.0.1"
    assert connect_host("127.0.0.1") == "127.0.0.1"
    assert connect_host("::1") == "::1"


# The spike's /proc listing (ADR-061): two apps in the workspace, Daytona's daemons in the home folder.
SANDBOX_LISTING = """c 156 /home/daytona/workspace/app
a 156 python3 -m http.server 3000 --bind 0.0.0.0
s 156 765135457
c 164 /home/daytona/workspace/b
a 164 python3 -m http.server 3001 --bind 127.0.0.1
s 164 765154691
c 170 /home/daytona/workspace
a 170 node /home/daytona/workspace/node_modules/.bin/vite
s 170 900001
s 170 900002
c 171 /home/daytona/workspace-evil
a 171 python3 -m http.server 4000
s 171 900003
l 0100007F:0BB9 765154691
l 00000000:0BB8 765135457
l 00000000000000000000000000000000:56CE 765129407
l 00000000000000000000000000000000:1388 900001
l 0100007F:1388 900002
l 00000000:0FA0 900003
"""


def test_a_sandbox_listing_keeps_only_the_workspaces_own_listeners() -> None:
    apps = parse_sandbox_listing(SANDBOX_LISTING, "/home/daytona/workspace")

    assert apps == [
        ListeningPort(3000, "Python server", "app", "127.0.0.1"),
        ListeningPort(3001, "Python server", "b", "127.0.0.1"),
        # Listening on IPv6 and IPv4: one entry, reached over IPv4.
        ListeningPort(5000, "Vite app", "", "127.0.0.1"),
    ]


def test_a_malformed_sandbox_listing_is_skipped_not_fatal() -> None:
    garbage = "x\nl zz:qq 1\nl 0100007F 2\ns\nc 1\nl 0100007F:0BB8\n"
    assert parse_sandbox_listing(garbage, "/home/daytona/workspace") == []


# --- signed links -----------------------------------------------------------------------------------------------------


def test_a_link_label_is_dns_safe_and_carries_its_grant() -> None:
    signer = PreviewSigner("a server secret")
    grant = PreviewGrant("0123456789abcdef0123456789abcdef", 5173, int(time.time()) + 60)

    label = signer.label(grant)

    assert len(label) == 52 and label.isalnum() and label == label.lower()
    assert signer.check(label) == grant
    assert preview_host(label, "http://localhost:8360") == f"http://{label}.localhost:8360"


def test_a_forged_expired_or_foreign_label_grants_nothing() -> None:
    signer = PreviewSigner("a server secret")
    grant = PreviewGrant("0123456789abcdef0123456789abcdef", 5173, int(time.time()) + 60)
    label = signer.label(grant)
    flipped = label[:30] + ("a" if label[30] != "a" else "b") + label[31:]

    assert signer.check(flipped) is None
    assert signer.check(label, now=grant.expires_at) is None
    assert PreviewSigner("another server's secret").check(label) is None
    assert signer.check("not-a-label") is None


# --- the local proxy ------------------------------------------------------------------------------------------------


def test_a_link_opens_the_app_on_its_own_origin(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen]
) -> None:
    session_id = new_session(client)
    folder = workspace(tmp_path, session_id)
    port = serve(servers, folder)
    (folder / "index.html").write_text("<h1>hello from the app</h1>")

    made = link(client, session_id, port)
    url = made.json()["url"]
    page = through_preview(client, url)

    assert made.status_code == 200 and made.json()["app"]["port"] == port
    assert made.json()["expires_at"] > time.time() + 3600
    assert url.startswith("http://") and url.endswith(".localhost:8000/")
    assert page.status_code == 200 and page.text == "<h1>hello from the app</h1>"
    assert page.headers["referrer-policy"] == "no-referrer"
    # The API's own routes aren't reachable on a preview host: the app answers, not FastAPI.
    assert through_preview(client, url, "/health").status_code == 404


def test_an_app_that_stopped_shows_the_not_answering_page(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen]
) -> None:
    session_id = new_session(client)
    port = serve(servers, workspace(tmp_path, session_id))
    url = link(client, session_id, port).json()["url"]
    servers[0].kill()
    servers[0].wait()

    page = through_preview(client, url)

    assert page.status_code == 502 and page.headers["x-preview-state"] == "not_listening"
    assert f"Port {port} isn" in page.text and "Try again" in page.text
    assert client.get(f"/sessions/{session_id}/previews").json()["apps"] == []


def test_a_forged_or_expired_preview_host_gets_the_expired_page(client: TestClient) -> None:
    page = client.get("/", headers={"host": "a" * 52 + ".localhost:8000"})
    assert page.status_code == 403 and page.headers["x-preview-state"] == "expired"


def test_a_signed_link_to_a_port_outside_the_workspace_reaches_nothing(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen]
) -> None:
    """Even a correctly signed label only reaches its own workspace's listener."""
    session_id = new_session(client)
    workspace(tmp_path, session_id).mkdir(parents=True)
    outside = serve(servers, tmp_path / "elsewhere")
    signer: PreviewSigner = client.app.state.preview_signer  # ty: ignore[missing-attribute]
    label = signer.label(PreviewGrant(session_id, outside, int(time.time()) + 60))

    page = client.get("/", headers={"host": f"{label}.localhost:8000"})

    assert page.status_code == 502 and page.headers["x-preview-state"] == "not_listening"


def test_other_hosts_reach_the_api_as_before(client: TestClient) -> None:
    for host in ("localhost:8000", "127.0.0.1:8000", "evil.example.com", "foo.localhost:8000", "[::1]:8000"):
        assert client.get("/health", headers={"host": host}).json() == {"status": "ok"}


# An app that redirects home, sets a cookie for every localhost, forbids framing, and echoes what it was sent.
ECHO_APP = r"""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/go":
            self.send_response(302); self.send_header("Location", f"http://localhost:{sys.argv[1]}/home")
            self.end_headers(); return
        body = json.dumps({"path": self.path, "headers": dict(self.headers)}).encode()
        self.send_response(200)
        self.send_header("Set-Cookie", "sid=1; Domain=localhost; Path=/; HttpOnly")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    do_POST = do_GET
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


def test_the_app_sees_itself_at_home_and_the_browser_gets_safe_headers(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen]
) -> None:
    session_id = new_session(client)
    port = serve(servers, workspace(tmp_path, session_id), ECHO_APP)
    url = link(client, session_id, port).json()["url"]
    preview = url.rstrip("/")

    page = through_preview(client, url, "/a?b=1", headers={"origin": preview, "connection": "x"})
    sent = {name.lower(): value for name, value in page.json()["headers"].items()}
    redirect = through_preview(client, url, "/go", follow_redirects=False)

    assert page.json()["path"] == "/a?b=1"
    assert sent["host"] == f"localhost:{port}" and sent["origin"] == f"http://localhost:{port}"
    assert "connection" not in sent or sent["connection"] != "x"  # hop-by-hop: not passed on
    assert page.headers["set-cookie"] == "sid=1; Path=/; HttpOnly"
    assert "x-frame-options" not in page.headers
    assert page.headers["content-security-policy"] == "default-src 'self'"
    assert redirect.status_code == 302 and redirect.headers["location"] == f"{preview}/home"


def test_request_and_response_sizes_are_capped(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen], monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = new_session(client)
    folder = workspace(tmp_path, session_id)
    port = serve(servers, folder, ECHO_APP)
    url = link(client, session_id, port).json()["url"]
    host = url.removeprefix("http://").rstrip("/")
    monkeypatch.setattr(proxy, "MAX_REQUEST_BYTES", 1000)
    monkeypatch.setattr(proxy, "MAX_RESPONSE_BYTES", 100)

    big_post = client.post("/", content=b"x" * 2000, headers={"host": host})
    big_page = client.get("/", headers={"host": host})

    assert big_post.status_code == 413 and big_post.headers["x-preview-state"] == "too_big_request"
    assert big_page.status_code == 502 and big_page.headers["x-preview-state"] == "too_big_response"


# An app that speaks WebSocket (like a dev server's hot reload): echoes each message, upper-cased.
WS_APP = r"""
import asyncio, sys
from websockets.asyncio.server import serve
async def echo(ws):
    async for message in ws:
        await ws.send(message.upper())
async def main():
    async with serve(echo, "127.0.0.1", int(sys.argv[1]), subprotocols=["vite-hmr"]):
        await asyncio.Future()
asyncio.run(main())
"""


def test_a_websocket_is_tunnelled_to_the_app_with_its_subprotocol(
    client: TestClient, tmp_path: Path, servers: list[subprocess.Popen]
) -> None:
    session_id = new_session(client)
    port = serve(servers, workspace(tmp_path, session_id), WS_APP)
    host = link(client, session_id, port).json()["url"].removeprefix("http://").rstrip("/")

    with client.websocket_connect("/hmr", headers={"host": host}, subprotocols=["vite-hmr"]) as ws:
        ws.send_text("hot update")
        assert ws.receive_text() == "HOT UPDATE"
        assert ws.accepted_subprotocol == "vite-hmr"


def test_a_websocket_to_a_bad_link_is_refused(client: TestClient) -> None:
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/", headers={"host": "a" * 52 + ".localhost"}):
        pass


# --- Daytona: the vendor's own preview URLs ---------------------------------------------------------------------------


class ListingBox(HostBox):
    """A fake sandbox whose port scan prints a canned /proc listing."""

    listing = SANDBOX_LISTING

    async def run(self, command: str, *, cwd: str, on_stdout: OnOutput, on_stderr: OnOutput) -> int:
        """The canned listing for the port scan; anything else runs on this machine."""
        if "/proc/net/tcp" in command:
            on_stdout(self.listing)
            return 0
        return await super().run(command, cwd=cwd, on_stdout=on_stdout, on_stderr=on_stderr)


def test_with_daytona_the_link_is_the_vendors_signed_url(tmp_path: Path, fake: FakeProvider) -> None:
    vendor = FakeSandboxes("/home/daytona")
    with app_client(tmp_path, fake, workspace_backend="daytona", daytona_api_key="test") as client:
        use_fakes(client, sandboxes=vendor)
        session_id = new_session(client)
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        vendor.boxes[name], vendor.running[name] = ListingBox(name), True

        listing = client.get(f"/sessions/{session_id}/previews").json()
        made = link(client, session_id, 3000).json()

        assert [a["port"] for a in listing["apps"]] == [3000, 3001, 5000]
        assert made["url"] == f"https://3000-{name}-{8 * 3600}.preview.test"
        assert link(client, session_id, 4000).json()["detail"]["code"] == "not_listening"


def test_a_sleeping_sandbox_is_asleep_and_never_woken_by_previews(tmp_path: Path, fake: FakeProvider) -> None:
    vendor = FakeSandboxes("/home/daytona")
    with app_client(tmp_path, fake, workspace_backend="daytona", daytona_api_key="test") as client:
        use_fakes(client, sandboxes=vendor)
        session_id = new_session(client)
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        vendor.boxes[name], vendor.running[name] = ListingBox(name), False

        listing = client.get(f"/sessions/{session_id}/previews").json()
        refused = link(client, session_id, 3000)

        assert listing["status"] == "asleep" and "Wake it, then ask the agent" in listing["message"]
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == "asleep"
        assert vendor.starts == 0
        # No sandbox at all (the chat never ran a command): nothing to preview, and none is made.
        other = new_session(client)
        assert client.get(f"/sessions/{other}/previews").json() == {"status": "ready", "apps": []}
        assert vendor.creates == 0


def test_a_sandbox_that_fails_to_list_its_ports_is_a_502_with_the_reason(tmp_path: Path, fake: FakeProvider) -> None:
    class BrokenBox(ListingBox):
        async def run(self, command: str, *, cwd: str, on_stdout: OnOutput, on_stderr: OnOutput) -> int:
            raise ToolError("The sandbox failed (start command): DaytonaError. Try again.")

    vendor = FakeSandboxes("/home/daytona")
    with app_client(tmp_path, fake, workspace_backend="daytona", daytona_api_key="test") as client:
        use_fakes(client, sandboxes=vendor)
        session_id = new_session(client)
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        vendor.boxes[name], vendor.running[name] = BrokenBox(name), True

        response = client.get(f"/sessions/{session_id}/previews")

        assert response.status_code == 502 and "DaytonaError" in response.json()["detail"]


# --- the port cache ---------------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_callers_at_once_share_one_scan_and_a_leaving_caller_doesnt_cancel_it() -> None:
    watch = PortWatch(ttl=60)
    scans = 0
    gate = asyncio.Event()

    async def scan() -> list[ListeningPort]:
        nonlocal scans
        scans += 1
        await gate.wait()
        return [ListeningPort(3000, "Vite app", "", "127.0.0.1")]

    leaving = asyncio.create_task(watch.ports("w", scan))
    staying = asyncio.create_task(watch.ports("w", scan))
    await asyncio.sleep(0)
    leaving.cancel()
    gate.set()

    assert [a.port for a in await staying] == [3000]
    assert scans == 1
    assert [a.port for a in await watch.ports("w", scan)] == [3000] and scans == 1  # kept for the ttl


@pytest.mark.anyio
async def test_a_failed_scan_is_not_kept() -> None:
    watch = PortWatch(ttl=60)
    calls = 0

    async def flaky() -> list[ListeningPort]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ToolError("The sandbox didn't answer in time (start command). Try again.")
        return []

    with pytest.raises(ToolError):
        await watch.ports("w", flaky)
    assert await watch.ports("w", flaky) == [] and calls == 2


@pytest.mark.anyio
@pytest.mark.parametrize("target", [b"http://169.254.169.254/latest", b"//evil.example.com/x", b"evil"])
async def test_a_request_target_that_isnt_a_plain_path_is_refused(target: bytes) -> None:
    """The app's address comes from the scan; a request can't name another host through its target."""
    sent: list[dict] = []

    async def receive() -> Any:
        raise AssertionError("the body is never read")

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/", "raw_path": target, "query_string": b"", "headers": []}
    await proxy.forward(scope, receive, send, ListeningPort(1, "App", "", "127.0.0.1"))

    assert sent[0]["status"] == 400 and (b"x-preview-state", b"bad_request") in sent[0]["headers"]
