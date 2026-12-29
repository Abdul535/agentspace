"""MCP (ADR-017): our stdio client, tool wrapping, per-session connections and the settings routes."""

import asyncio
import contextlib
import gc
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from host_box import HostBox
from test_sandboxes import FakeSandboxes
from transcript import transcript

from agentspace.agent.tool import ToolContext, ToolError
from agentspace.ai.messages import ImageContent, TextContent, ToolCall
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.mcp.client import CallToolResult, McpError, StdioClient
from agentspace.mcp.manager import McpManager, StdioServer, connect
from agentspace.mcp.tools import McpArgs, McpTool, convert_result, cut_middle, mcp_tool_name
from agentspace.workspace import Workspace
from agentspace.workspace.local import LocalWorkspace
from agentspace.workspace.sandbox import Box, SandboxWorkspace

ADMIN_TOKEN = "test-admin-token"
FAKE_SERVER = str(Path(__file__).parent / "fixtures" / "fake_mcp_server.py")
# The test's own Python runs the fake server, so it works without anything installed.
PYTHON = sys.executable

pytestmark = pytest.mark.anyio


def fake_config(name: str = "fake", env: dict[str, str] | None = None) -> StdioServer:
    """The fake server as a saved config."""
    return StdioServer(id=f"id-{name}", name=name, command=PYTHON, args=(FAKE_SERVER,), env=tuple((env or {}).items()))


@dataclass
class Where:
    """Where a test's servers run: a workspace, and the fake sandbox behind it (None on this server)."""

    workspace: Workspace
    box: HostBox | None
    root: Path


def sandbox_workspace(box: HostBox, root: Path, keepalive: float = 300) -> SandboxWorkspace:
    """A `SandboxWorkspace` over an already-running fake sandbox, its root at `root`."""

    async def open_box() -> Box:
        """The box, already running."""
        return box

    return SandboxWorkspace(open_box, root=str(root), default_timeout=30, keepalive_seconds=keepalive)


# TS: a fixture with `params` runs each test that asks for it once per value, like `describe.each`.
@pytest.fixture(params=["local", "sandbox"])
def where(request: pytest.FixtureRequest, tmp_path: Path) -> Where:
    """The server runs here (`LocalWorkspace`), or in a terminal in a fake sandbox (`SandboxWorkspace`, ADR-036)."""
    root = tmp_path / "ws"
    root.mkdir()
    if request.param == "local":
        return Where(LocalWorkspace(root), None, root)
    box = HostBox()
    return Where(sandbox_workspace(box, root), box, root)


async def test_client_handshakes_lists_and_calls(where: Where) -> None:
    client = await connect(where.workspace, fake_config())
    try:
        assert client.server_info["name"] == "fake" and client.instructions == "A fake server."
        tools = await client.list_tools()
        assert [t.name for t in tools][:2] == ["echo", "cwd"]
        assert tools[0].input_schema["required"] == ["text"]
        # Concurrent calls are matched to their replies by id.
        one, two = await asyncio.gather(
            client.call_tool("echo", {"text": "one"}, timeout=5), client.call_tool("echo", {"text": "two"}, timeout=5)
        )
        assert one.content[0]["text"] == "one" and two.content[0]["text"] == "two"
        cwd = await client.call_tool("cwd", {}, timeout=5)
        assert Path(cwd.content[0]["text"]).resolve() == where.root.resolve()
    finally:
        await client.close()
    assert not client.alive


async def test_long_lines_and_unicode_cross_intact(where: Where) -> None:
    # A terminal in cooked mode cuts a line at 4,095 bytes (step 60 spike); raw mode must carry both ways whole.
    text = "héllo 👋 — ünïcode\ttab " + "x" * 100_000
    client = await connect(where.workspace, fake_config())
    try:
        assert (await client.call_tool("echo", {"text": text}, timeout=10)).content[0]["text"] == text
    finally:
        await client.close()


async def test_a_crash_fails_the_call_with_the_servers_last_output(where: Where) -> None:
    client = await connect(where.workspace, fake_config())
    with pytest.raises(McpError, match="exited with code 3") as exc:
        await client.call_tool("crash", {}, timeout=10)
    assert "crashing on purpose" in str(exc.value)  # in a sandbox, read back from the server's stderr log
    await client.close()


async def test_a_command_that_does_not_exist_is_an_mcp_error(where: Where) -> None:
    missing = StdioServer(id="id-missing", name="missing", command="definitely-not-a-command-xyz", args=(), env=())
    # Here the start fails at once; in a sandbox the shell's `exec` fails, and its stderr says why.
    with pytest.raises(McpError, match=r"Could not start|exited with code 127[^$]*not found"):
        await connect(where.workspace, missing)


class ExitedProcess:
    """A `Process` that exited before anything was written to it."""

    def __init__(self, code: int | None, stdout_closed: bool) -> None:
        """`code` is its exit code; None when its sandbox stopped. `stdout_closed`: the reader sees the end first."""
        self._code = code
        self._stdout_closed = asyncio.Event()
        if stdout_closed:
            self._stdout_closed.set()

    async def lines(self) -> AsyncIterator[bytes]:
        """Nothing, until its stdout closes."""
        await self._stdout_closed.wait()
        for line in ():
            yield line

    async def write(self, data: bytes) -> None:
        """Refused a moment later, as by a pipe whose other end is gone."""
        await asyncio.sleep(0.01)
        raise ConnectionError("The program's terminal is closed.")

    async def wait(self) -> int | None:
        """The exit code."""
        return self._code

    async def stderr_tail(self) -> str:
        """What a shell says of a command it can't find."""
        return "exec: nope: not found"

    def keep_awake(self) -> contextlib.AbstractAsyncContextManager[None]:
        """Nothing to keep awake."""
        return contextlib.nullcontext()

    async def kill(self) -> None:
        """Close its stdout."""
        self._stdout_closed.set()


@pytest.mark.parametrize(
    ("code", "reason"), [(127, "exited with code 127[^$]*not found"), (None, "computer stopped or restarted")]
)
@pytest.mark.parametrize("stdout_closed", [False, True])
async def test_a_server_gone_before_the_first_message_says_why(
    code: int | None, reason: str, stdout_closed: bool
) -> None:
    # The write and the reader can each be the first to notice. Either way the exit code is told, and told once: an
    # error left on a future nobody awaits would reach asyncio's handler, which fails the test.
    with pytest.raises(McpError, match=reason):
        await StdioClient(ExitedProcess(code, stdout_closed), "gone").start()
    gc.collect()


async def test_the_server_gets_only_safe_variables_plus_its_own_env(
    where: Where, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    client = await connect(where.workspace, fake_config(env={"MY_TOKEN": "abc"}))
    try:
        assert (await client.call_tool("env", {"key": "MY_TOKEN"}, timeout=5)).content[0]["text"] == "abc"
        assert (await client.call_tool("env", {"key": "OPENROUTER_API_KEY"}, timeout=5)).content[0]["text"] == "<unset>"
    finally:
        await client.close()


async def test_the_sandbox_terminal_gets_the_env_out_of_band_and_stderr_goes_to_a_log(tmp_path: Path) -> None:
    box = HostBox()
    (tmp_path / "ws").mkdir()
    client = await connect(sandbox_workspace(box, tmp_path / "ws"), fake_config(env={"MY_TOKEN": "s3cret"}))
    try:
        # The secret is never typed into the terminal (where a shell's history or `ps` would see it).
        typed = box.terminals[0]
        assert typed.sent and all(b"s3cret" not in chunk for chunk in typed.sent)
        log = tmp_path / ".agentspace" / "mcp" / "id-fake.log"
        assert "fake server starting" in log.read_text()
    finally:
        await client.close()


async def test_a_call_in_flight_keeps_the_sandbox_awake_and_an_idle_server_does_not(tmp_path: Path) -> None:
    box = HostBox()
    (tmp_path / "ws").mkdir()
    client = await connect(sandbox_workspace(box, tmp_path / "ws", keepalive=0.2), fake_config())
    try:
        terminal = box.terminals[0]
        await asyncio.sleep(0.5)
        assert terminal.pings == 0  # connected but idle: the sandbox may stop (ADR-036)
        await client.call_tool("slow", {}, timeout=10)  # sleeps 5 s
        assert terminal.pings >= 10
        pings = terminal.pings
        await asyncio.sleep(0.5)
        assert terminal.pings == pings  # the call is over, so is the pinging
    finally:
        await client.close()


async def test_a_sandbox_that_stops_mid_call_is_a_tool_error_and_the_next_call_reconnects(tmp_path: Path) -> None:
    box = HostBox()
    (tmp_path / "ws").mkdir()
    manager = McpManager()
    try:
        tools = {
            t.name: t for t in await manager.tools_for("s1", sandbox_workspace(box, tmp_path / "ws"), [fake_config()])
        }
        ctx = ToolContext(workspace=LocalWorkspace(tmp_path))
        slow = asyncio.create_task(tools["mcp__fake__slow"].execute(McpArgs(), ctx))
        await asyncio.sleep(0.5)
        box.terminals[0].lose()
        # Never retried: the server may already have done the work.
        with pytest.raises(ToolError, match="computer stopped or restarted"):
            await slow
        echo = await tools["mcp__fake__echo"].execute(McpArgs.model_validate({"text": "back"}), ctx)
        assert echo.content == [TextContent(text="back")] and len(box.terminals) == 2
    finally:
        await manager.shutdown()


async def test_a_refused_terminal_reopens_the_sandbox_once_and_then_gives_the_vendors_reason(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    refused = ToolError("The sandbox failed (open a terminal): DaytonaBadRequestError. Try again.")
    opened: list[HostBox] = []

    async def open_box() -> Box:
        """A sandbox that stopped after the first open: its terminal is refused until it is opened (woken) again."""
        box = HostBox(f"box-{len(opened)}")
        if not opened:
            box.terminal_error = refused
        opened.append(box)
        return box

    ws = SandboxWorkspace(open_box, root=str(tmp_path / "ws"), default_timeout=30)
    client = await connect(ws, fake_config())
    await client.close()
    assert len(opened) == 2  # reopened once, and the server started in the woken sandbox

    # Refused again after reopening: one retry only, then the vendor's reason.
    broken = HostBox()
    broken.terminal_error = refused

    async def always_refused() -> Box:
        """A sandbox whose terminal never opens."""
        broken.terminal_error = refused
        return broken

    with pytest.raises(McpError, match="open a terminal"):
        await connect(SandboxWorkspace(always_refused, root=str(tmp_path / "ws"), default_timeout=30), fake_config())


def test_tool_names_are_sanitized_and_hashed_when_long_or_taken() -> None:
    assert mcp_tool_name("my-server", "get.item", set()) == "mcp__my_server__get_item"
    # `a-b` and `a_b` sanitize alike; the second gets a hash suffix.
    first = mcp_tool_name("s", "a-b", set())
    second = mcp_tool_name("s", "a_b", {first})
    assert first == "mcp__s__a_b" and second != first and second.startswith("mcp__s__a_b_")
    long = mcp_tool_name("server", "x" * 100, set())
    assert len(long) == 64


def test_results_become_text_and_images() -> None:
    result = CallToolResult.model_validate(
        {
            "content": [
                {"type": "text", "text": "a"},
                {"type": "text", "text": "b"},
                {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"},
                {"type": "resource_link", "uri": "file:///x"},
            ]
        }
    )
    content = convert_result(result)
    assert content[0] == TextContent(text="a\nb")
    assert content[1] == ImageContent(data="AAAA", mime_type="image/png")
    assert content[2] == TextContent(text="[audio content omitted]\n[Resource link: file:///x]")
    # Structured output alone is shown as JSON.
    structured = convert_result(CallToolResult.model_validate({"content": [], "structuredContent": {"n": 1}}))
    assert structured == [TextContent(text='{\n  "n": 1\n}')]


def test_long_text_keeps_its_start_and_end() -> None:
    text = "S" + "x" * 1000 + "E"
    cut = cut_middle(text, limit=100)
    assert cut.startswith("S") and cut.endswith("E") and "bytes truncated" in cut


async def test_manager_gives_tools_reconnects_after_a_crash_and_drops_removed_servers(tmp_path: Path) -> None:
    manager = McpManager(wait_timeout=10)
    try:
        tools = await manager.tools_for("s1", LocalWorkspace(tmp_path), [fake_config()])
        by_name = {t.name: t for t in tools}
        assert "mcp__fake__echo" in by_name
        echo, crash = by_name["mcp__fake__echo"], by_name["mcp__fake__crash"]
        assert echo.spec().parameters["required"] == ["text"]
        ctx = ToolContext(workspace=LocalWorkspace(tmp_path))

        result = await echo.execute(McpArgs.model_validate({"text": "hi"}), ctx)
        assert result.content == [TextContent(text="hi")] and result.details == {"server": "fake", "tool": "echo"}
        # The server dying is a tool error, not a crash of the run...
        with pytest.raises(ToolError, match="exited with code 3"):
            await crash.execute(McpArgs(), ctx)
        # ...and the next call starts it again.
        assert (await echo.execute(McpArgs.model_validate({"text": "back"}), ctx)).content[0] == TextContent(
            text="back"
        )

        # A server no longer configured is stopped; a tool still holding it can't start it again.
        assert await manager.tools_for("s1", LocalWorkspace(tmp_path), []) == []
        with pytest.raises(ToolError, match="changed or removed"):
            await echo.execute(McpArgs.model_validate({"text": "x"}), ctx)
    finally:
        await manager.shutdown()


async def test_a_server_error_result_and_a_timeout_are_tool_errors(tmp_path: Path) -> None:
    manager = McpManager(call_timeout=0.3)
    try:
        tools = {t.name: t for t in await manager.tools_for("s1", LocalWorkspace(tmp_path), [fake_config()])}
        assert isinstance(tools["mcp__fake__fail"], McpTool)
        failed = await tools["mcp__fake__fail"].execute(McpArgs(), ToolContext(workspace=LocalWorkspace(tmp_path)))
        assert failed.is_error and failed.content == [TextContent(text="it broke")]
        with pytest.raises(ToolError, match="timed out"):
            await tools["mcp__fake__slow"].execute(McpArgs(), ToolContext(workspace=LocalWorkspace(tmp_path)))
    finally:
        await manager.shutdown()


async def test_a_broken_server_is_skipped_and_the_others_still_work(tmp_path: Path) -> None:
    manager = McpManager()
    broken = StdioServer(id="id-broken", name="broken", command="definitely-not-a-command-xyz", args=(), env=())
    try:
        tools = await manager.tools_for("s1", LocalWorkspace(tmp_path), [broken, fake_config()])
        assert tools and all(t.name.startswith("mcp__fake__") for t in tools)
    finally:
        await manager.shutdown()


async def test_tools_come_in_the_configs_order_whichever_server_connected_first(tmp_path: Path) -> None:
    # Two workers that met the servers in a different order list the same tools in the same order,
    # so a provider's prompt cache over the tool list keeps hitting (ADR-053).
    manager = McpManager(wait_timeout=10)
    ws = LocalWorkspace(tmp_path)
    alpha, beta = fake_config("alpha"), fake_config("beta")
    try:
        await manager.tools_for("s1", ws, [beta])
        servers = [t.name.split("__")[1] for t in await manager.tools_for("s1", ws, [alpha, beta])]
        assert servers == sorted(servers) and set(servers) == {"alpha", "beta"}
    finally:
        await manager.shutdown()


async def test_a_slow_server_is_not_waited_for(tmp_path: Path) -> None:
    manager = McpManager(wait_timeout=0.2)
    slow = StdioServer(id="id-slow", name="slow", command=PYTHON, args=("-c", "import time; time.sleep(30)"), env=())
    try:
        assert await manager.tools_for("s1", LocalWorkspace(tmp_path), [slow]) == []
    finally:
        await manager.shutdown()


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, enable_mcp=True, mcp_admin_token=ADMIN_TOKEN))
    use_fakes(app, provider=fake)
    # The settings page sends the admin token on every change; these tests act as that page.
    with TestClient(app, headers={"X-MCP-Admin-Token": ADMIN_TOKEN}) as client:
        yield client


def test_servers_can_be_added_changed_tested_and_deleted(client: TestClient) -> None:
    body = {"name": "fake", "command": PYTHON, "args": [FAKE_SERVER], "env": {"A": "1"}}
    created = client.post("/mcp-servers", json=body)
    assert created.status_code == 201
    server = created.json()
    assert client.post("/mcp-servers", json={**body, "name": "fake"}).status_code == 409
    # `-` and `_` would give the same tool names, so they count as the same name.
    client.post("/mcp-servers", json={**body, "name": "my-server"})
    assert client.post("/mcp-servers", json={**body, "name": "my_server"}).status_code == 409
    assert client.post("/mcp-servers", json={**body, "name": "bad name"}).status_code == 422

    listed = client.get("/mcp-servers").json()
    assert listed["mcp_enabled"] is True and [s["name"] for s in listed["servers"]] == ["fake", "my-server"]

    test = client.post(f"/mcp-servers/{server['id']}/test").json()
    assert test["ok"] is True and test["server_name"] == "fake" and "echo" in [t["name"] for t in test["tools"]]

    updated = client.patch(f"/mcp-servers/{server['id']}", json={"enabled": False})
    assert updated.json()["enabled"] is False and updated.json()["command"] == PYTHON

    broken = client.patch(f"/mcp-servers/{server['id']}", json={"command": "definitely-not-a-command-xyz"}).json()
    failed = client.post(f"/mcp-servers/{broken['id']}/test").json()
    assert failed["ok"] is False and "Could not start" in failed["error"]

    assert client.delete(f"/mcp-servers/{server['id']}").status_code == 204
    assert client.post(f"/mcp-servers/{server['id']}/test").status_code == 404


def test_testing_a_server_is_refused_while_mcp_is_off(tmp_path: Path) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, mcp_admin_token=ADMIN_TOKEN))
    with TestClient(app, headers={"X-MCP-Admin-Token": ADMIN_TOKEN}) as client:
        server = client.post("/mcp-servers", json={"name": "fake", "command": PYTHON, "args": [FAKE_SERVER]}).json()
        assert client.get("/mcp-servers").json()["mcp_enabled"] is False
        assert client.post(f"/mcp-servers/{server['id']}/test").status_code == 403


def test_a_run_offers_mcp_tools_and_calls_them(client: TestClient, fake: FakeProvider) -> None:
    client.post("/mcp-servers", json={"name": "fake", "command": PYTHON, "args": [FAKE_SERVER]})
    off = client.post("/mcp-servers", json={"name": "off", "command": PYTHON, "args": [FAKE_SERVER], "enabled": False})
    assert off.status_code == 201
    session_id = client.post("/sessions", json={"tool_set": "coding"}).json()["id"]
    # Allowed up front, as the user's "always": MCP tools ask first otherwise (ADR-039).
    client.patch(f"/sessions/{session_id}", json={"allowed_tools": ["mcp__fake__echo"]})
    fake.replies = [
        tool_reply(ToolCall(id="c1", name="mcp__fake__echo", arguments={"text": "from mcp"})),
        text_reply("Done."),
    ]
    client.post(f"/sessions/{session_id}/messages", json={"content": "echo"})

    names = [t.name for t in fake.contexts[0].tools]
    assert names[:3] == ["read", "edit", "write"] and "mcp__fake__echo" in names
    assert not any(n.startswith("mcp__off__") for n in names)  # disabled servers stay out
    assert "- mcp__fake__echo: [fake] Echo the text back." in fake.contexts[0].system_prompt
    saved = transcript(client, session_id)
    result = next(m for m in saved if m["role"] == "tool_result")
    assert result["content"][0]["text"] == "from mcp" and not result["is_error"]


def test_a_read_only_session_gets_no_mcp_tools(client: TestClient, fake: FakeProvider) -> None:
    client.post("/mcp-servers", json={"name": "fake", "command": PYTHON, "args": [FAKE_SERVER]})
    session_id = client.post("/sessions", json={"tool_set": "read_only"}).json()["id"]
    fake.replies = [text_reply("ok")]
    client.post(f"/sessions/{session_id}/messages", json={"content": "hi"})
    assert [t.name for t in fake.contexts[0].tools] == [
        *("read", "grep", "find", "ls", "todo", "subagent", "task", "show_file")
    ]


def test_saving_or_starting_a_command_needs_the_admin_token(tmp_path: Path) -> None:
    body = {"name": "fake", "command": PYTHON, "args": [FAKE_SERVER]}
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, enable_mcp=True, mcp_admin_token=ADMIN_TOKEN))
    with TestClient(app) as client:
        # No token, or a wrong one: nothing is saved and nothing starts.
        assert client.post("/mcp-servers", json=body).status_code == 401
        wrong = {"X-MCP-Admin-Token": "guess"}
        assert client.post("/mcp-servers", json=body, headers=wrong).status_code == 401
        assert client.get("/mcp-servers").json()["servers"] == []

        admin = {"X-MCP-Admin-Token": ADMIN_TOKEN}
        server_id = client.post("/mcp-servers", json=body, headers=admin).json()["id"]
        url = f"/mcp-servers/{server_id}"
        assert client.post(f"{url}/test").status_code == 401
        assert client.patch(url, json={"command": "sh"}, headers=wrong).status_code == 401
        assert client.delete(url).status_code == 401
        assert client.post(f"{url}/test", headers=admin).json()["ok"] is True


def test_without_an_admin_token_configured_no_one_can_change_servers(tmp_path: Path) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, enable_mcp=True))
    with TestClient(app, headers={"X-MCP-Admin-Token": ""}) as client:
        created = client.post("/mcp-servers", json={"name": "fake", "command": PYTHON, "args": [FAKE_SERVER]})
        assert created.status_code == 403 and "AGENTSPACE_MCP_ADMIN_TOKEN" in created.json()["detail"]
        assert client.get("/mcp-servers").json()["admin_token_set"] is False


def test_in_a_sandbox_mcp_is_on_needs_no_admin_token_and_tests_in_the_users_test_sandbox(tmp_path: Path) -> None:
    vendor = FakeSandboxes(str(tmp_path / "box"))
    settings = Settings(_env_file=None, data_dir=tmp_path, workspace_backend="daytona")
    app = create_app(settings)
    use_fakes(app, sandboxes=vendor)
    # No admin token header, and AGENTSPACE_ENABLE_MCP unset: a server reaches only the user's own sandbox.
    with TestClient(app) as client:
        listed = client.get("/mcp-servers").json()
        assert listed["mcp_enabled"] is True and listed["runs_in_sandbox"] is True
        server = client.post("/mcp-servers", json={"name": "fake", "command": PYTHON, "args": [FAKE_SERVER]})
        assert server.status_code == 201

        test = client.post(f"/mcp-servers/{server.json()['id']}/test").json()
        assert test["ok"] is True and "echo" in [t["name"] for t in test["tools"]]
        [name] = vendor.boxes  # created on the first test, one per user
        assert name.startswith("agentspace-mcptest-") and vendor.labels[name]["agentspace.mcptest"]

        # A server that fails to start shows the end of its stderr log, read back from the sandbox.
        script = "import sys; sys.stderr.write('missing API_KEY\\n'); sys.exit(2)"
        broken = client.post("/mcp-servers", json={"name": "broken", "command": PYTHON, "args": ["-c", script]})
        failed = client.post(f"/mcp-servers/{broken.json()['id']}/test").json()
        assert (
            failed["ok"] is False and "exited with code 2" in failed["error"] and "missing API_KEY" in failed["error"]
        )
        assert list(vendor.boxes) == [name] and vendor.creates == 1  # the same test sandbox again
