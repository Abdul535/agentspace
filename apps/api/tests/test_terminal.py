"""The in-browser terminal (ADR-062), through the HTTP ticket route and the WebSocket, with real shells.

The local backend's shells are real pseudo-terminals on this machine. The sandbox tests use the fake vendor of
`test_sandboxes`, whose boxes are this machine too. Every test app closes an idle terminal after a few seconds, so
a read that waits for output that never comes ends with an `idle` ending instead of hanging the run.
"""

import asyncio
import json
import os
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator, Iterator, MutableMapping
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from host_box import HostBox, HostTerminal
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_sandboxes import FakeSandboxes
from test_undo import app_client

from agentspace.ai.providers.fake import FakeProvider
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.services import blocking_client, command_client
from agentspace.stream_hub import StreamHub
from agentspace.terminal import hub as hub_module
from agentspace.terminal import relay
from agentspace.terminal.attachment import Attachment, Ended, Output, Ready
from agentspace.terminal.computer import Computer, FindComputer, NoComputer, OpenShell
from agentspace.terminal.hub import OutputRing, TerminalHub
from agentspace.terminal.store import LOG_BYTES, Lifetimes, Piece, TerminalStore, Ticket, Write, Written
from agentspace.workspace.sandbox import OnBytes, TerminalSize
from agentspace.workspace.sandboxes import sandbox_name

PROTOCOL = "agentspace.terminal.v1"
# Short enough that a stuck read ends the test quickly, long enough for a shell to start and answer.
IDLE_SECONDS = 6.0
# The longest one read waits: a guard that breaks makes the test fail, never hang.
READ_SECONDS = 10.0


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    with app_client(tmp_path, fake, enable_bash=True, terminal_idle_seconds=IDLE_SECONDS) as client:
        yield client


def new_chat(client: TestClient) -> str:
    """A new chat's id."""
    return client.post("/sessions", json={}).json()["id"]


def ticket_for(client: TestClient, session_id: str, **body: object) -> dict:
    """The ticket route's answer, which must be a 200."""
    response = client.post(f"/sessions/{session_id}/terminal", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def connect(client: TestClient, ticket: str | None, **headers: str) -> WebSocketTestSession:
    """Open the socket, offering the protocol and (if given) the ticket, the way the web app does."""
    protocols = [PROTOCOL] + ([f"agentspace.ticket.{ticket}"] if ticket else [])
    return client.websocket_connect("/terminal/connect", subprotocols=protocols, headers=headers)


class Screen:
    """What one socket has received: the output bytes, the control messages, and the close code."""

    def __init__(self, ws: WebSocketTestSession) -> None:
        """Reads nothing yet."""
        self.ws = ws
        self.output = b""
        self.messages: list[dict] = []
        self.close_code: int | None = None

    def read_until(self, done: Callable[["Screen"], bool]) -> None:
        """Read until `done(self)` holds or the socket closes."""
        while not done(self) and self.close_code is None:
            event = self._receive()
            if event["type"] == "websocket.close":
                self.close_code = event["code"]
            elif event.get("bytes") is not None:
                self.output += event["bytes"]
            elif event.get("text") is not None:
                self.messages.append(json.loads(event["text"]))

    def _receive(self) -> MutableMapping[str, Any]:
        """The next event, failing the test after `READ_SECONDS` instead of waiting forever."""

        async def next_event() -> MutableMapping[str, Any]:
            with anyio.fail_after(READ_SECONDS):
                return await self.ws._send_rx.receive()

        return self.ws.portal.call(next_event)

    def wait_for(self, text: str) -> None:
        """Read until the output contains `text`; fails if the socket closes first."""
        self.read_until(lambda s: text.encode() in s.output)
        assert text.encode() in self.output, (self.output, self.messages, self.close_code)

    def ending(self) -> dict:
        """Read until the socket closes; the `end` message it sent."""
        self.read_until(lambda s: False)
        ends = [m for m in self.messages if m["type"] == "end"]
        assert ends, (self.output, self.messages)
        return ends[-1]

    def type(self, text: str) -> None:
        """Type `text` as the browser does: a binary frame."""
        self.ws.send_bytes(text.encode())


@contextmanager
def open_shell(client: TestClient, session_id: str, **body: object) -> Generator[tuple[Screen, str]]:
    """A connected shell whose first prompt has arrived, and its terminal id; the socket closes after the block."""
    granted = ticket_for(client, session_id, **body)
    assert granted["status"] == "ready", granted
    with connect(client, granted["ticket"]) as ws:
        screen = Screen(ws)
        screen.read_until(lambda s: bool(s.messages))
        assert screen.messages[0] == {"type": "ready", "terminal_id": granted["terminal_id"], "resumed": False}
        screen.wait_for("$ ")
        yield screen, granted["terminal_id"]


def open_terminals(client: TestClient) -> int:
    """How many terminals this app's server holds that haven't ended."""
    hub: TerminalHub = client.app.state.terminals  # ty: ignore[missing-attribute]
    return sum(1 for live in hub._live.values() if live.ended is None)


def test_the_owner_gets_a_shell_in_the_chats_workspace_without_the_servers_secrets(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVER_SECRET", "s3cret")
    session_id = new_chat(client)
    with open_shell(client, session_id) as (screen, _):
        screen.type('pwd; echo "secret=[${SERVER_SECRET:-none}]"; touch made-here.txt\n')
        screen.wait_for("secret=[none]")

        assert str((tmp_path / "workspaces" / session_id).resolve()).encode() in screen.output
        # A file made in the terminal is a workspace file: the files panel lists it on its next look.
        listing = client.get(f"/sessions/{session_id}/files").json()
        assert "made-here.txt" in [entry["name"] for entry in listing["entries"]]


def test_the_terminal_is_off_on_the_local_backend_unless_local_commands_are_on(
    tmp_path: Path, fake: FakeProvider
) -> None:
    with app_client(tmp_path, fake) as client:
        session_id = new_chat(client)
        answer = ticket_for(client, session_id)
    assert answer["status"] == "off" and "AGENTSPACE_ENABLE_BASH" in answer["message"]
    assert not (tmp_path / "workspaces" / session_id).exists()


def test_another_users_chat_and_terminal_are_refused(tmp_path: Path, fake: FakeProvider) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL, enable_bash=True))
    use_fakes(app, provider=fake)
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    with TestClient(app) as client:
        app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
        alices = client.post("/sessions", json={}, headers=alice).json()["id"]
        bobs = client.post("/sessions", json={}, headers=bob).json()["id"]
        no_token = client.post(f"/sessions/{alices}/terminal", json={})
        bob_asks = client.post(f"/sessions/{alices}/terminal", json={}, headers=bob)
        assert no_token.status_code == 401
        assert bob_asks.status_code == 404 and "alice" not in bob_asks.text

        granted = client.post(f"/sessions/{alices}/terminal", json={}, headers=alice).json()
        with connect(client, granted["ticket"]) as ws:
            screen = Screen(ws)
            screen.wait_for("$ ")
            # Bob names Alice's terminal from his own chat: no such terminal of his.
            resume = {"resume": {"terminal_id": granted["terminal_id"], "cursor": 0}}
            stolen = client.post(f"/sessions/{bobs}/terminal", json=resume, headers=bob).json()
            with connect(client, stolen["ticket"]) as bobs_ws:
                bobs_screen = Screen(bobs_ws)
                assert bobs_screen.ending()["reason"] == "gone"
                assert bobs_screen.close_code == 4404


def test_a_ticket_opens_one_socket_and_nothing_else_opens_any(client: TestClient) -> None:
    session_id = new_chat(client)
    granted = ticket_for(client, session_id)
    with connect(client, granted["ticket"]) as ws:
        Screen(ws).wait_for("$ ")

    for ticket in (granted["ticket"], None, "x" * 43):
        with connect(client, ticket) as ws:
            screen = Screen(ws)
            assert screen.ending()["reason"] == "ticket" and screen.close_code == 4401
    # Offered without our protocol: the ticket isn't even looked at.
    fresh = ticket_for(client, session_id)["ticket"]
    with client.websocket_connect("/terminal/connect", subprotocols=[f"agentspace.ticket.{fresh}"]) as ws:
        screen = Screen(ws)
        assert screen.ending()["reason"] == "ticket"


def test_a_page_from_another_site_is_refused_when_the_web_address_is_known(tmp_path: Path, fake: FakeProvider) -> None:
    with app_client(tmp_path, fake, enable_bash=True, public_web_url="https://app.example.com") as client:
        session_id = new_chat(client)
        with connect(client, ticket_for(client, session_id)["ticket"], origin="https://evil.example") as ws:
            screen = Screen(ws)
            assert screen.ending()["reason"] == "origin" and screen.close_code == 4403
        with connect(client, ticket_for(client, session_id)["ticket"], origin="https://app.example.com") as ws:
            Screen(ws).wait_for("$ ")


def test_a_user_at_the_cap_is_refused_by_the_route_and_by_the_socket(tmp_path: Path, fake: FakeProvider) -> None:
    with app_client(tmp_path, fake, enable_bash=True, max_terminals_per_user=1) as client:
        session_id = new_chat(client)
        first, second = ticket_for(client, session_id), ticket_for(client, session_id)
        with connect(client, first["ticket"]) as ws:
            Screen(ws).wait_for("$ ")

            refused = client.post(f"/sessions/{session_id}/terminal", json={})
            # A ticket taken before the cap was reached: the socket's atomic check is the one that counts.
            with connect(client, second["ticket"]) as late:
                late_screen = Screen(late)
                assert late_screen.ending()["reason"] == "too_many_terminals"
                assert late_screen.close_code == 4429

            assert refused.status_code == 429
            assert refused.json()["detail"]["code"] == "too_many_terminals"
            ws.send_text(json.dumps({"type": "close"}))
            Screen(ws).ending()
        # Closing gave the slot back.
        assert ticket_for(client, session_id)["status"] == "ready"


def test_the_shell_exiting_ends_the_terminal_with_its_code(client: TestClient) -> None:
    with open_shell(client, new_chat(client)) as (screen, _):
        screen.type("exit 3\n")
        assert screen.ending() == {
            "type": "end",
            "reason": "exited",
            "code": 3,
            "message": "The shell exited with code 3.",
        }
        assert screen.close_code == 4000
        assert open_terminals(client) == 0


def test_closing_the_panel_ends_the_shell_and_frees_the_slot(client: TestClient) -> None:
    with open_shell(client, new_chat(client)) as (screen, _):
        screen.ws.send_text(json.dumps({"type": "close"}))
        assert screen.ending()["reason"] == "closed" and screen.close_code == 1000
        assert open_terminals(client) == 0


def test_a_resize_reaches_the_shell(client: TestClient) -> None:
    with open_shell(client, new_chat(client), cols=90, rows=20) as (screen, _):
        screen.type("stty size\n")
        screen.wait_for("20 90")
        screen.ws.send_text(json.dumps({"type": "resize", "cols": 120, "rows": 33}))
        screen.ws.send_text("not json")  # ignored, the terminal carries on
        screen.type("stty size\n")
        screen.wait_for("33 120")


def test_ctrl_c_stops_the_running_program_not_the_shell(client: TestClient) -> None:
    with open_shell(client, new_chat(client)) as (screen, _):
        screen.type("sleep 30\n")
        time.sleep(0.3)
        screen.type("\x03echo still-here\n")
        screen.wait_for("still-here")


def test_a_dropped_connection_resumes_and_gets_what_it_missed(client: TestClient) -> None:
    session_id = new_chat(client)
    with open_shell(client, session_id) as (screen, terminal_id):
        screen.type("echo first-$((40+2))\n")
        screen.wait_for("first-42")
        cursor = len(screen.output)
        # Output that lands while nobody is connected.
        screen.type("sleep 0.5; echo after-$((1+1))\n")
    # The socket closed without saying goodbye, like a network blip.
    time.sleep(1.0)

    resumed = ticket_for(client, session_id, resume={"terminal_id": terminal_id, "cursor": cursor}, cols=100, rows=30)
    with connect(client, resumed["ticket"]) as ws:
        again = Screen(ws)
        again.wait_for("after-2")
        assert again.messages[0] == {"type": "ready", "terminal_id": terminal_id, "resumed": True}
        assert b"first-42" not in again.output  # only what it hadn't seen
        again.type("stty size\n")  # the size it came back with
        again.wait_for("30 100")


def test_a_shell_nobody_comes_back_to_ends_and_frees_its_slot(tmp_path: Path, fake: FakeProvider) -> None:
    with app_client(tmp_path, fake, enable_bash=True, terminal_reconnect_seconds=0.5) as client:
        session_id = new_chat(client)
        with open_shell(client, session_id) as (_, terminal_id):
            pass
        time.sleep(1.2)

        assert open_terminals(client) == 0
        resumed = ticket_for(client, session_id, resume={"terminal_id": terminal_id, "cursor": 0})
        with connect(client, resumed["ticket"]) as ws:
            late = Screen(ws)
            assert late.ending()["reason"] in ("abandoned", "gone") and late.close_code == 4404


def test_a_terminal_nobody_types_into_is_closed(tmp_path: Path, fake: FakeProvider) -> None:
    with app_client(tmp_path, fake, enable_bash=True, terminal_idle_seconds=0.8) as client:
        with open_shell(client, new_chat(client)) as (screen, _):
            assert screen.ending()["reason"] == "idle" and screen.close_code == 4408
            assert open_terminals(client) == 0


def test_opening_the_same_terminal_elsewhere_moves_it_there(client: TestClient) -> None:
    session_id = new_chat(client)
    with open_shell(client, session_id) as (first, terminal_id):
        resumed = ticket_for(client, session_id, resume={"terminal_id": terminal_id, "cursor": len(first.output)})
        with connect(client, resumed["ticket"]) as ws:
            second = Screen(ws)
            second.read_until(lambda s: bool(s.messages))
            assert first.ending()["reason"] == "superseded" and first.close_code == 4409
            second.type("echo moved\n")
            second.wait_for("moved")


def test_an_oversized_input_frame_closes_the_socket(client: TestClient) -> None:
    with open_shell(client, new_chat(client)) as (screen, _):
        screen.ws.send_bytes(b"x" * (64 * 1024 + 1))
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                screen.ws.receive_bytes()
        assert closed.value.code == 1009


# Sandboxes: the fake vendor, whose boxes are this machine.


def sandbox_app(tmp_path: Path, fake: FakeProvider) -> tuple[TestClient, FakeSandboxes]:
    """A daytona-backend app with the fake vendor; the caller enters the client."""
    vendor = FakeSandboxes(str(tmp_path / "box"))
    client = app_client(tmp_path, fake, workspace_backend="daytona", terminal_idle_seconds=IDLE_SECONDS)
    use_fakes(client, sandboxes=vendor)
    return client, vendor


def test_a_sleeping_sandbox_is_never_woken_by_looking_only_by_the_users_click(
    tmp_path: Path, fake: FakeProvider
) -> None:
    client, vendor = sandbox_app(tmp_path, fake)
    with client:
        session_id = new_chat(client)
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        vendor._add(name, {}, running=False)
        (tmp_path / "box" / "workspace").mkdir(parents=True)

        asleep = ticket_for(client, session_id)
        assert asleep["status"] == "asleep" and "sleep" in asleep["message"]
        assert vendor.starts == 0

        woken = ticket_for(client, session_id, start=True)
        assert woken["status"] == "ready" and vendor.starts == 1 and vendor.creates == 0
        with connect(client, woken["ticket"]) as ws:
            screen = Screen(ws)
            screen.wait_for("$ ")
            screen.type("pwd\n")
            screen.wait_for(str(tmp_path / "box" / "workspace"))


def test_a_chat_without_a_sandbox_gets_one_only_when_the_user_starts_it(tmp_path: Path, fake: FakeProvider) -> None:
    client, vendor = sandbox_app(tmp_path, fake)
    with client:
        session_id = new_chat(client)

        empty = ticket_for(client, session_id)
        assert empty["status"] == "empty" and vendor.creates == 0

        started = ticket_for(client, session_id, start=True)
        assert started["status"] == "ready" and vendor.creates == 1
        assert (tmp_path / "box" / "workspace").is_dir()  # the shell's folder was made
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        assert vendor.labels[name]["agentspace.session"] == session_id


def test_a_sandbox_that_fell_asleep_after_the_ticket_says_so_on_the_socket(tmp_path: Path, fake: FakeProvider) -> None:
    client, vendor = sandbox_app(tmp_path, fake)
    with client:
        session_id = new_chat(client)
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        vendor._add(name, {}, running=True)
        granted = ticket_for(client, session_id)
        vendor.running[name] = False
        with connect(client, granted["ticket"]) as ws:
            screen = Screen(ws)
            assert screen.ending()["reason"] == "asleep" and screen.close_code == 4410


# The hub and the store directly, for what is hard to provoke through a socket.


class FakeShell:
    """A `Terminal` whose end is decided by the test."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.pings = 0
        self.killed = False
        self.detached = False
        self.result: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def wait(self) -> int | None:
        return await self.result

    async def keep_awake(self) -> None:
        self.pings += 1

    async def resize(self, size: TerminalSize) -> None:
        pass

    async def kill(self) -> None:
        self.killed = True
        if not self.result.done():
            self.result.set_result(None)

    async def detach(self) -> None:
        """Leave it running for another connection, which for this fake means it is over."""
        self.detached = True
        if not self.result.done():
            self.result.set_result(None)


def a_ticket(terminal_id: str = "term_aaaaaaaaaaaa", user_id: str = "u1", **changes: Any) -> Ticket:
    """A ticket for a new terminal of user `u1`; `changes` change it (`mode="resume"` to come back to it)."""
    ticket = Ticket(
        user_id=user_id,
        session_id="s1",
        workspace_id="s1",
        terminal_id=terminal_id,
        mode="new",
        cols=80,
        rows=24,
    )
    # TS: like `{ ...ticket, ...changes }`, still a Ticket.
    return ticket.model_copy(update=changes)


def on_this_machine(open_shell: OpenShell) -> FindComputer:
    """Every user's computer: shells opened with `open_shell`, which no other server can reach."""

    async def find(user_id: str, workspace_id: str) -> Computer:
        """The same computer for everyone."""
        return Computer(open_shell)

    return find


def fake_shell(shell: FakeShell, fed: list[OnBytes] | None = None) -> FindComputer:
    """Computers whose one shell is `shell`; what it prints is fed through the callbacks put in `fed`."""

    async def open_shell(name: str, size: TerminalSize, on_output: OnBytes) -> FakeShell:
        """`shell`, its output callback kept for the test."""
        if fed is not None:
            fed.append(on_output)
        return shell

    return on_this_machine(open_shell)


@pytest.fixture
async def store(redis_prefix: str) -> AsyncIterator[TerminalStore]:
    """A store on the test Redis that allows one terminal per user."""
    redis = Redis.from_url(Settings(_env_file=None).redis_url, decode_responses=True)
    yield TerminalStore(redis, redis_prefix, max_per_user=1)
    await redis.aclose()


# TS: a generator as a context manager: the code before `yield` is the setup, after it the cleanup (`await using`).
@asynccontextmanager
async def server(
    store: TerminalStore, find: FindComputer, *, idle_seconds: float = 60, reconnect_seconds: float = 60, **options: Any
) -> AsyncGenerator[TerminalHub]:
    """One API server's terminals: a hub with a stream hub of its own on the test Redis, like `main.py` makes."""
    url = Settings(_env_file=None).redis_url
    commands, reader = command_client(url, max_connections=3), blocking_client(url)
    wake = f"{os.environ['AGENTSPACE_REDIS_PREFIX']}wake:{uuid.uuid4().hex}"
    try:
        async with (
            StreamHub(reader, commands, wake_key=wake) as streams,
            TerminalHub(
                store, streams, find=find, idle_seconds=idle_seconds, reconnect_seconds=reconnect_seconds, **options
            ) as hub,
        ):
            yield hub
    finally:
        await reader.aclose()
        await commands.aclose()


async def opened(hub: TerminalHub, ticket: Ticket) -> Attachment:
    """A new terminal's attachment, past its `ready`."""
    attachment = await hub.open(ticket)
    assert not isinstance(attachment, NoComputer)
    assert await attachment.next() == Ready(resumed=False)
    return attachment


@pytest.mark.anyio
async def test_two_servers_racing_for_the_last_slot_get_one_between_them(store: TerminalStore) -> None:
    taken = await asyncio.gather(*(store.take_slot("u1", f"term_{i}") for i in range(10)))
    assert taken.count(True) == 1
    assert await store.count("u1") == 1


@pytest.mark.anyio
async def test_a_lost_sandbox_connection_ends_the_terminal_as_lost(store: TerminalStore) -> None:
    shell = FakeShell()
    async with server(store, fake_shell(shell)) as hub:
        attachment = await opened(hub, a_ticket())
        shell.result.set_result(None)  # the socket to the sandbox closed with no exit code
        assert await attachment.next() == Ended("lost")
        assert await store.count("u1") == 0


@pytest.mark.anyio
async def test_typing_pings_the_sandbox_at_most_once_a_minute(store: TerminalStore) -> None:
    shell = FakeShell()
    now = [0.0]
    async with server(store, fake_shell(shell), idle_seconds=600, clock=lambda: now[0]) as hub:
        attachment = await opened(hub, a_ticket())
        for t in (10.0, 30.0, 61.0, 62.0, 125.0):
            now[0] = t
            await attachment.send(b"x")
        await asyncio.sleep(0)
        assert shell.pings == 2 and len(shell.sent) == 5


@pytest.mark.anyio
async def test_a_failed_shell_start_gives_the_slot_back(store: TerminalStore) -> None:
    async def broken(name: str, size: TerminalSize, on_output: OnBytes) -> FakeShell:
        raise RuntimeError("the sandbox refused the terminal")

    async with server(store, on_this_machine(broken)) as hub:
        with pytest.raises(RuntimeError):
            await hub.open(a_ticket())
        assert await store.count("u1") == 0 and hub.count() == 0
        assert await store.load("term_aaaaaaaaaaaa") is None  # no other server finds a terminal that never was


def test_output_older_than_the_buffer_is_dropped_and_reported() -> None:
    ring = OutputRing(limit=10)
    ring.append(b"0123456789")
    ring.append(b"abcde")
    assert (ring.start, ring.end) == (5, 15)
    assert ring.since(0) == (b"56789abcde", 5, True)
    assert ring.since(12) == (b"cde", 12, False)
    assert ring.since(99) == (b"", 15, False)


@pytest.mark.anyio
async def test_a_watcher_reads_output_in_order_then_the_ending(store: TerminalStore) -> None:
    shell = FakeShell()
    fed: list[OnBytes] = []
    async with server(store, fake_shell(shell, fed)) as hub:
        attachment = await opened(hub, a_ticket())
        fed[0](b"hello ")
        fed[0](b"world")
        shell.result.set_result(0)
        assert await attachment.next() == Output(b"hello world", skipped=False)
        assert await attachment.next() == Ended("exited", 0)


# Several servers: any of them serves any terminal, whichever one runs its shell (ADR-080).


@contextmanager
def two_servers(tmp_path: Path, fake: FakeProvider, **settings: object) -> Generator[tuple[TestClient, TestClient]]:
    """Two API servers on the same database and Redis, like two tasks behind the load balancer."""
    options: dict[str, object] = {"enable_bash": True, "terminal_idle_seconds": IDLE_SECONDS, **settings}
    with app_client(tmp_path, fake, **options) as one, app_client(tmp_path, fake, **options) as two:
        yield one, two


def shell_pid(screen: Screen) -> str:
    """Ask the shell for its process id, which says which shell this is."""
    screen.type("echo PID=$$\n")
    screen.read_until(lambda s: re.search(rb"PID=(\d+)", s.output) is not None)
    found = re.search(rb"PID=(\d+)", screen.output)
    assert found, (screen.output, screen.messages, screen.close_code)
    return found.group(1).decode()


def resume_on(server: TestClient, session_id: str, terminal_id: str, cursor: int = 0) -> dict:
    """A ticket to reattach, as a reloaded page asks for one (it starts from byte 0)."""
    return ticket_for(server, session_id, resume={"terminal_id": terminal_id, "cursor": cursor})


def until_ready(screen: Screen) -> dict:
    """Read until the server says the socket is attached; its `ready` message."""
    screen.read_until(lambda s: any(m["type"] == "ready" for m in s.messages))
    ready = [m for m in screen.messages if m["type"] == "ready"]
    assert ready, (screen.output, screen.messages, screen.close_code)
    return ready[0]


def test_reloading_gets_back_the_same_shell_whichever_server_the_page_lands_on(
    tmp_path: Path, fake: FakeProvider
) -> None:
    with two_servers(tmp_path, fake) as (one, two):
        session_id = new_chat(one)
        with open_shell(one, session_id) as (screen, terminal_id):
            pid = shell_pid(screen)

        for reload in range(20):
            server = (two, one)[reload % 2]
            with connect(server, resume_on(server, session_id, terminal_id)["ticket"]) as ws:
                page = Screen(ws)
                assert until_ready(page) == {"type": "ready", "terminal_id": terminal_id, "resumed": True}
                page.type(f"echo again-{reload}-$$\n")
                page.wait_for(f"again-{reload}-{pid}")
                # A reloaded page starts empty: it gets the shell's earlier output back too.
                assert f"PID={pid}".encode() in page.output


def test_a_page_on_another_server_takes_the_terminal_and_the_page_it_replaced_is_told(
    tmp_path: Path, fake: FakeProvider
) -> None:
    with two_servers(tmp_path, fake) as (one, two):
        session_id = new_chat(one)
        with open_shell(one, session_id) as (first, terminal_id):
            with connect(two, resume_on(two, session_id, terminal_id, len(first.output))["ticket"]) as ws:
                second = Screen(ws)
                until_ready(second)
                assert first.ending()["reason"] == "superseded" and first.close_code == 4409
                # And back: a page on the server that runs the shell takes it from the page on the other one.
                with connect(one, resume_on(one, session_id, terminal_id, len(second.output))["ticket"]) as ws:
                    third = Screen(ws)
                    until_ready(third)
                    assert second.ending()["reason"] == "superseded" and second.close_code == 4409
                    third.type("echo still-$((2+3))\n")
                    third.wait_for("still-5")


def test_a_page_on_another_server_gets_what_it_missed_types_resizes_and_hears_the_exit(
    tmp_path: Path, fake: FakeProvider
) -> None:
    with two_servers(tmp_path, fake) as (one, two):
        session_id = new_chat(one)
        with open_shell(one, session_id) as (screen, terminal_id):
            screen.type("echo first-$((40+2))\n")
            screen.wait_for("first-42")
            cursor = len(screen.output)
            # Output that lands while nobody is connected.
            screen.type("sleep 0.5; echo after-$((1+1))\n")
        time.sleep(1.0)

        resume = {"terminal_id": terminal_id, "cursor": cursor}
        with connect(two, ticket_for(two, session_id, resume=resume, cols=100, rows=30)["ticket"]) as ws:
            page = Screen(ws)
            page.wait_for("after-2")
            assert until_ready(page) == {"type": "ready", "terminal_id": terminal_id, "resumed": True}
            assert b"first-42" not in page.output  # only what it hadn't seen
            page.type("stty size\n")  # the size it came back with, through the other server
            page.wait_for("30 100")
            page.type("exit 3\n")
            assert page.ending()["reason"] == "exited" and page.close_code == 4000
            assert page.messages[-1]["code"] == 3


def test_closing_the_panel_on_another_server_ends_the_shell_and_frees_the_slot(
    tmp_path: Path, fake: FakeProvider
) -> None:
    with two_servers(tmp_path, fake, max_terminals_per_user=1) as (one, two):
        session_id = new_chat(one)
        with open_shell(one, session_id) as (_, terminal_id):
            pass
        with connect(two, resume_on(two, session_id, terminal_id)["ticket"]) as ws:
            page = Screen(ws)
            until_ready(page)
            page.ws.send_text(json.dumps({"type": "close"}))
            assert page.ending()["reason"] == "closed" and page.close_code == 1000
        assert open_terminals(one) == 0
        assert ticket_for(two, session_id)["status"] == "ready"


def test_a_server_that_stops_ends_the_shells_on_its_own_machine_and_another_server_says_so(
    tmp_path: Path, fake: FakeProvider
) -> None:
    options: dict[str, object] = {"enable_bash": True, "terminal_idle_seconds": IDLE_SECONDS}
    with app_client(tmp_path, fake, max_terminals_per_user=1, **options) as two:
        with app_client(tmp_path, fake, max_terminals_per_user=1, **options) as one:
            session_id = new_chat(one)
            with open_shell(one, session_id) as (screen, terminal_id):
                screen.type("echo before-$((6*7))\n")
                screen.wait_for("before-42")
        # Server one stopped (a deploy): its shell, a process on its machine, ended with it.
        with connect(two, resume_on(two, session_id, terminal_id)["ticket"]) as ws:
            page = Screen(ws)
            assert page.ending()["reason"] == "shutdown" and page.close_code == 1012
            assert b"before-42" in page.output  # what it printed is still there to read
        assert ticket_for(two, session_id)["status"] == "ready"  # and its slot was given back


def test_a_sandbox_shell_outlives_its_server_and_the_next_server_takes_it_over(
    tmp_path: Path, fake: FakeProvider
) -> None:
    vendor = FakeSandboxes(str(tmp_path / "box"))
    options: dict[str, object] = {"workspace_backend": "daytona", "terminal_idle_seconds": IDLE_SECONDS}
    one, two = app_client(tmp_path, fake, **options), app_client(tmp_path, fake, **options)
    for each in (one, two):
        use_fakes(each, sandboxes=vendor)
    with two:
        session_id = new_chat(two)
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        vendor._add(name, {}, running=True)
        (tmp_path / "box" / "workspace").mkdir(parents=True)
        try:
            with one, open_shell(one, session_id) as (screen, terminal_id):
                pid = shell_pid(screen)
            # Server one stopped (a deploy) and left the shell running in the sandbox.
            with connect(two, resume_on(two, session_id, terminal_id)["ticket"]) as ws:
                page = Screen(ws)
                assert until_ready(page)["resumed"] is True
                page.wait_for("Reconnected to this shell")
                page.type("echo again-$$\n")
                page.wait_for(f"again-{pid}")
                assert f"PID={pid}".encode() in page.output  # and what it printed before
        finally:
            vendor.boxes[name].kill_shells()


# The same, a server at a time, for what is hard to provoke through sockets: a server that dies or stalls.

TERMINAL = "term_aaaaaaaaaaaa"


@pytest.fixture
def sweeps_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hubs (with timers of an hour) renew their leases only when the test calls `sweep()`."""
    # TS: like jest.replaceProperty: the constant is swapped for this test only.
    monkeypatch.setattr(hub_module, "SWEEP_SECONDS", 3600.0)


def in_sandbox(box: HostBox, folder: Path) -> FindComputer:
    """Every user's computer: a sandbox (`box`), whose shells any server can connect to again by name."""

    async def find(user_id: str, workspace_id: str) -> Computer:
        """The sandbox, for everyone."""

        async def open_shell(name: str, size: TerminalSize, on_output: OnBytes) -> HostTerminal:
            """A new shell in the box, under `name`."""
            return await box.terminal(cwd=str(folder), env={}, on_output=on_output, size=size, name=name)

        async def attach_shell(name: str, on_output: OnBytes) -> HostTerminal:
            """The box's running shell `name`, from now on."""
            return await box.attach_terminal(name, on_output=on_output)

        return Computer(open_shell, attach_shell)

    return find


async def lapse(store: TerminalStore, terminal_id: str) -> None:
    """The terminal's lease lapses, as when its server dies or stalls past it (without waiting for it)."""
    await store._redis.delete(store._keys(terminal_id)[1])


async def read_until(attachment: Attachment, pattern: bytes) -> re.Match[bytes]:
    """Read an attachment's output until `pattern` (a regex) matches it; fails on an ending, or after `READ_SECONDS`."""
    seen = b""
    async with asyncio.timeout(READ_SECONDS):
        while (found := re.search(pattern, seen)) is None:
            item = await attachment.next()
            assert not isinstance(item, Ended), (item, seen)
            if isinstance(item, Output):
                seen += item.data
    return found


async def ending_of(attachment: Attachment) -> Ended:
    """How an attachment ends, skipping the output before; fails after `READ_SECONDS`."""
    async with asyncio.timeout(READ_SECONDS):
        while not isinstance(item := await attachment.next(), Ended):
            pass
    return item


@pytest.mark.anyio
@pytest.mark.usefixtures("sweeps_only_when_asked")
async def test_a_sandbox_shell_whose_server_stopped_renewing_is_taken_over_and_that_server_lets_go(
    store: TerminalStore, tmp_path: Path
) -> None:
    box = HostBox()
    timers = {"idle_seconds": 3600, "reconnect_seconds": 3600}
    try:
        async with (
            server(store, in_sandbox(box, tmp_path), **timers) as one,
            server(store, in_sandbox(box, tmp_path), **timers) as two,
        ):
            first = await opened(one, a_ticket())
            await first.send(b"echo PID=$$\n")
            pid = (await read_until(first, rb"PID=(\d+)")).group(1)
            await lapse(store, TERMINAL)

            second = await two.attach(a_ticket(mode="resume"))
            assert second is not None
            await read_until(second, b"Reconnected to this shell")
            await second.send(b"echo again-$$\n")
            await read_until(second, b"again-" + pid)
            # The server that stalled learns it at its next renewal: its page moves, the shell runs on.
            await one.sweep()
            assert await ending_of(first) == Ended("moved")
            await second.send(b"echo still-here\n")
            await read_until(second, b"still-here")
    finally:
        box.kill_shells()


@pytest.mark.anyio
@pytest.mark.usefixtures("sweeps_only_when_asked")
async def test_a_shell_on_the_machine_of_a_server_that_died_ends_as_orphaned_and_frees_the_slot(
    store: TerminalStore,
) -> None:
    shell = FakeShell()
    timers = {"idle_seconds": 3600, "reconnect_seconds": 3600}
    async with (
        server(store, fake_shell(shell), **timers) as one,
        server(store, fake_shell(FakeShell()), **timers) as two,
    ):
        first = await opened(one, a_ticket())
        await lapse(store, TERMINAL)

        second = await two.attach(a_ticket(mode="resume"))
        assert second is not None
        assert await ending_of(second) == Ended("orphaned")
        assert await store.count("u1") == 0
        # Had it only stalled, it learns at its next renewal and kills the shell nobody can reach.
        await one.sweep()
        assert await ending_of(first) == Ended("orphaned")
        # The page hears of the end just before the shell is killed.
        async with asyncio.timeout(READ_SECONDS):
            while not shell.killed:
                await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_a_page_whose_shells_server_holds_its_lease_but_never_answers_gives_up_as_lost(
    store: TerminalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(relay, "STALL_SECONDS", 0.05)
    # A server that took the terminal and hung: its lease lives on, and nothing reads the terminal's queue.
    hung = Lifetimes(lease_ms=60_000, live_ms=60_000, ended_ms=60_000)
    assert await store.create(a_ticket(), shell="agentspace-hung", server="hung", lifetimes=hung)
    async with server(store, fake_shell(FakeShell()), idle_seconds=0.3, reconnect_seconds=0.3) as two:
        page = await two.attach(a_ticket(mode="resume"))
        assert page is not None
        assert await ending_of(page) == Ended("lost")


@pytest.mark.anyio
async def test_a_page_on_another_server_gets_the_newest_output_and_hears_the_rest_was_skipped(
    store: TerminalStore,
) -> None:
    shell = FakeShell()
    fed: list[OnBytes] = []
    async with server(store, fake_shell(shell, fed)) as one, server(store, fake_shell(FakeShell())) as two:
        await opened(one, a_ticket())
        flood = bytes(range(256)) * 1200  # 300 KB, every byte value
        fed[0](flood)
        shell.result.set_result(0)

        page = await two.attach(a_ticket(mode="resume"))
        assert page is not None
        got: list[Output] = []
        async with asyncio.timeout(READ_SECONDS):
            while not isinstance(item := await page.next(), Ended):
                if isinstance(item, Output):
                    got.append(item)
        assert item == Ended("exited", 0)
        replayed = b"".join(output.data for output in got)
        assert got[0].skipped and not any(output.skipped for output in got[1:])
        assert len(replayed) == LOG_BYTES and flood.endswith(replayed)


class LosesAnAnswer(TerminalStore):
    """A store whose first output write reaches Redis, but whose answer is lost on the way back."""

    lost = False

    async def write(self, terminal_id: str, fence: int, writes: list[Write], *, lifetimes: Lifetimes) -> list[Written]:
        """Write; the first time output is among the writes, lose the answer."""
        answers = await super().write(terminal_id, fence, writes, lifetimes=lifetimes)
        if not self.lost and any(isinstance(write, Piece) for write in writes):
            self.lost = True
            raise RedisError("Connection reset by peer")
        return answers


@pytest.mark.anyio
async def test_output_written_again_after_a_lost_answer_is_logged_once(store: TerminalStore) -> None:
    flaky = LosesAnAnswer(store._redis, store._prefix, max_per_user=1)
    shell = FakeShell()
    fed: list[OnBytes] = []
    async with server(flaky, fake_shell(shell, fed)) as one, server(store, fake_shell(FakeShell())) as two:
        await opened(one, a_ticket())
        fed[0](b"hello ")
        await asyncio.sleep(0.3)  # its round was sent again after the lost answer
        fed[0](b"world")
        shell.result.set_result(0)

        page = await two.attach(a_ticket(mode="resume"))
        assert page is not None
        replayed = b""
        async with asyncio.timeout(READ_SECONDS):
            while not isinstance(item := await page.next(), Ended):
                if isinstance(item, Output):
                    replayed += item.data
        assert flaky.lost and replayed == b"hello world"
