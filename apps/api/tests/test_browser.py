"""The `browser` tool (ADR-051): a scripted driver behind a fake sandbox, then the real driver with real Chromium.

The fake tests cross the tool's interface with a workspace whose `spawn` hands back a scripted driver, so the
protocol, the install on first use, and every sad path run offline. The real tests start `browser/driver.py`
through `SandboxWorkspace` over `HostBox` (this machine) when Chromium is installed, and in a real Daytona
sandbox when `DAYTONA_API_KEY` is set.
"""

import asyncio
import base64
import http.server
import io
import json
import os
import socket
import sys
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from host_box import HostBox
from PIL import Image

from agentspace.agent.tool import ToolContext, ToolError, ToolResult
from agentspace.ai.messages import IMAGE_NOT_SHOWN, ImageContent, TextContent, ToolResultMessage, strip_images
from agentspace.browser.session import DRIVER_SOURCE, GONE, Browsers, SessionBrowser
from agentspace.tools import TOOL_SETS, build_tools
from agentspace.tools.browser import NEEDS_SANDBOX, BrowserParams, BrowserTool
from agentspace.workspace.sandbox import Box, SandboxWorkspace

pytestmark = pytest.mark.anyio

# What a scripted driver does with one request: answer it (a dict without `id`), stay silent, or die.
type Script = Callable[[dict[str, Any]], dict[str, Any] | str]


def page(text: str = 'Page: Hi\nURL: https://example.com/\nbutton "Go" [ref=e1]') -> dict[str, Any]:
    """A successful answer with a snapshot."""
    return {"ok": True, "url": "https://example.com/", "title": "Hi", "text": text}


class FakeDriver:
    """A driver process that says hello, then answers each request with `script`."""

    def __init__(self, hello: dict[str, Any], script: Script) -> None:
        self.hello = hello
        self.script = script
        self.received: list[Any] = []
        self.out: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.killed = False
        self.got_source = False

    async def lines(self) -> AsyncIterator[bytes]:
        while (line := await self.out.get()) is not None:
            yield line

    def die(self) -> None:
        """stdout closes, as when the sandbox stops or the process crashes."""
        self.out.put_nowait(None)

    async def write(self, data: bytes) -> None:
        if self.killed:
            raise ConnectionError("gone")
        message = json.loads(data)
        if not self.got_source:
            # The first line is the driver's source, as one JSON string; the hello follows it.
            self.got_source = True
            assert message == DRIVER_SOURCE
            self.out.put_nowait(json.dumps({"hello": 1, **self.hello}).encode())
            if not self.hello.get("ready"):
                self.die()
            return
        self.received.append(message)
        answer = self.script(message)
        if answer == "die":
            self.die()
        elif answer != "silent":
            assert isinstance(answer, dict)
            self.out.put_nowait(json.dumps({"id": message["id"], **answer}).encode())

    async def wait(self) -> int | None:
        return None

    async def stderr_tail(self) -> str:
        return "Segmentation fault" if not self.killed else ""

    def keep_awake(self) -> Any:
        raise NotImplementedError

    async def kill(self) -> None:
        self.killed = True
        self.die()


class FakeSandbox:
    """A workspace that only spawns scripted drivers and runs the install command."""

    def __init__(self, script: Script = lambda _r: page(), *, missing: str | None = None) -> None:
        self.script = script
        self.missing = missing
        self.install_exit = 0
        self.drivers: list[FakeDriver] = []
        self.commands: list[str] = []

    async def spawn(self, command: str, args: Sequence[str], *, env: Mapping[str, str], name: str) -> FakeDriver:
        assert name == "browser"
        hello = {"ready": False, "missing": self.missing, "error": "No module named 'playwright'"}
        driver = FakeDriver(hello if self.missing else {"ready": True}, self.script)
        self.drivers.append(driver)
        return driver

    async def exec(self, command: str, *, timeout: float | None, output: Path) -> int:
        self.commands.append(command)
        output.write_text("Downloading chromium… 403 Forbidden\n" if self.install_exit else "done\n")
        if self.install_exit == 0:
            self.missing = None
        return self.install_exit


def tool(timeout: float = 5) -> BrowserTool:
    return BrowserTool(SessionBrowser(start_timeout=timeout, reply_timeout=timeout))


async def call(t: BrowserTool, sandbox: Any, updates: list[str] | None = None, **args: Any) -> ToolResult:
    """One call the way the loop makes it: prepared, validated, then executed."""

    async def on_update(partial: ToolResult) -> None:
        if updates is not None:
            updates.append(text(partial))

    params = BrowserParams.model_validate(t.prepare_arguments(dict(args)))
    return await t.execute(params, ToolContext(workspace=sandbox, on_update=on_update))


def text(result: ToolResult) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, TextContent))


async def test_without_a_sandbox_every_call_says_it_needs_one() -> None:
    with pytest.raises(ToolError) as caught:
        await call(BrowserTool(None), FakeSandbox(), action="open", url="https://example.com")
    assert str(caught.value) == NEEDS_SANDBOX


async def test_open_starts_the_browser_once_and_returns_the_snapshot() -> None:
    sandbox, t = FakeSandbox(), tool()
    first = await call(t, sandbox, action="open", url="example.com")
    await call(t, sandbox, action="click", ref="@e1")
    assert 'button "Go" [ref=e1]' in text(first)
    assert first.details == {"action": "open", "url": "https://example.com/", "title": "Hi"}
    assert len(sandbox.drivers) == 1
    assert [r["action"] for r in sandbox.drivers[0].received] == ["open", "click"]
    assert sandbox.drivers[0].received[0]["url"] == "https://example.com"  # a bare host got https://
    assert sandbox.drivers[0].received[1]["ref"] == "e1"  # `@e1` became the bare ref


async def test_a_sandbox_without_playwright_installs_it_once_then_starts() -> None:
    sandbox, t, updates = FakeSandbox(missing="playwright"), tool(), []
    result = await call(t, sandbox, updates, action="snapshot")
    await call(t, sandbox, action="snapshot")
    assert "[ref=e1]" in text(result)
    assert len(sandbox.commands) == 1 and "playwright install --only-shell chromium" in sandbox.commands[0]
    assert any("Installing the browser" in u for u in updates)


async def test_a_failed_install_says_why_with_the_end_of_its_output() -> None:
    sandbox = FakeSandbox(missing="browser")
    sandbox.install_exit = 1
    with pytest.raises(ToolError, match="403 Forbidden"):
        await call(tool(), sandbox, action="snapshot")


async def test_an_element_not_found_is_the_drivers_message_and_the_browser_stays() -> None:
    error = {"ok": False, "kind": "not_found", "error": "No element e9 on the page. Refs change…"}
    sandbox = FakeSandbox(lambda r: error if r["action"] == "click" else page())
    t = tool()
    with pytest.raises(ToolError, match="No element e9"):
        await call(t, sandbox, action="click", ref="e9")
    await call(t, sandbox, action="snapshot")
    assert len(sandbox.drivers) == 1


async def test_a_page_that_times_out_is_reported_and_the_browser_stays() -> None:
    timeout = {"ok": False, "kind": "timeout", "error": "Timeout 30000ms exceeded."}
    sandbox = FakeSandbox(lambda r: timeout if r["action"] == "open" else page())
    t = tool()
    with pytest.raises(ToolError, match="Timeout 30000ms"):
        await call(t, sandbox, action="open", url="https://slow.example")
    await call(t, sandbox, action="snapshot")
    assert len(sandbox.drivers) == 1


async def test_a_driver_that_stops_answering_is_killed_and_replaced_next_time() -> None:
    sandbox = FakeSandbox(lambda r: "silent" if r["action"] == "click" else page())
    t = tool(timeout=0.2)
    with pytest.raises(ToolError, match="didn't answer within"):
        await call(t, sandbox, action="click", ref="e1")
    assert sandbox.drivers[0].killed
    await call(t, sandbox, action="snapshot")
    assert len(sandbox.drivers) == 2


async def test_a_browser_that_crashes_mid_action_says_so_and_starts_fresh_next_time() -> None:
    sandbox = FakeSandbox(lambda r: "die" if r["action"] == "click" else page())
    t = tool()
    with pytest.raises(ToolError, match="stopped in the middle of the action") as caught:
        await call(t, sandbox, action="click", ref="e1")
    assert "Segmentation fault" in str(caught.value)
    await call(t, sandbox, action="snapshot")
    assert len(sandbox.drivers) == 2


async def test_after_the_sandbox_slept_the_next_action_gets_a_fresh_browser_and_is_told() -> None:
    sandbox, t = FakeSandbox(), tool()
    await call(t, sandbox, action="open", url="https://example.com")
    sandbox.drivers[0].die()  # the sandbox stopped between two actions
    await asyncio.sleep(0)
    result = await call(t, sandbox, action="snapshot")
    assert text(result).startswith(GONE)
    assert len(sandbox.drivers) == 2


def jpeg(width: int = 1280, height: int = 800) -> str:
    out = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(out, "JPEG")
    return base64.b64encode(out.getvalue()).decode()


async def test_a_screenshot_is_image_content_with_a_caption_a_blind_model_still_reads() -> None:
    shot = {"ok": True, "url": "https://example.com/", "title": "Hi", "text": "", "screenshot": jpeg()}
    result = await call(tool(), FakeSandbox(lambda _r: shot), action="screenshot")
    assert isinstance(result.content[1], ImageContent) and result.content[1].mime_type == "image/jpeg"
    assert text(result) == "Screenshot of Hi (https://example.com/), 1280×800."
    message = ToolResultMessage(tool_call_id="c", tool_name="browser", content=result.content)
    [blind] = strip_images([message])
    assert [b.text for b in blind.content if isinstance(b, TextContent)] == [text(result), IMAGE_NOT_SHOWN]


async def test_a_huge_screenshot_is_shrunk_within_the_image_limits() -> None:
    shot = {"ok": True, "url": "u", "title": "t", "text": "", "screenshot": jpeg(4000, 3000)}
    result = await call(tool(), FakeSandbox(lambda _r: shot), action="screenshot")
    assert result.details is not None and result.details["image"] == {"width": 2000, "height": 1500}


@pytest.mark.parametrize(
    ("args", "missing"),
    [
        ({"action": "open"}, "url"),
        ({"action": "open", "url": "file:///etc/passwd"}, "url"),
        ({"action": "click"}, "ref"),
        ({"action": "type", "ref": "e1"}, "text"),
        ({"action": "press"}, "key"),
    ],
)
async def test_an_action_missing_what_it_needs_is_refused_before_the_browser_starts(
    args: dict[str, Any], missing: str
) -> None:
    sandbox = FakeSandbox()
    with pytest.raises(ToolError, match=f"`{missing}`"):
        await call(tool(), sandbox, **args)
    assert sandbox.drivers == []


async def test_close_before_any_action_starts_nothing() -> None:
    sandbox = FakeSandbox()
    result = await call(tool(), sandbox, action="close")
    assert text(result) == "The browser isn't open." and sandbox.drivers == []


async def test_the_browser_asks_first_and_runs_one_action_at_a_time_but_never_asks_without_a_sandbox() -> None:
    assert BrowserTool(SessionBrowser()).needs_approval and BrowserTool.execution_mode == "sequential"
    assert not BrowserTool(None).needs_approval


def test_the_browser_is_in_the_all_preset_only_and_built_only_when_given() -> None:
    assert "browser" in TOOL_SETS["all"]
    assert "browser" not in TOOL_SETS["coding"] and "browser" not in TOOL_SETS["read_only"]
    given = BrowserTool(None)
    assert [t.name for t in build_tools(["read", "browser"], bash=True)] == ["read"]
    assert build_tools(["read", "browser"], bash=True, browser=given)[1] is given


async def test_idle_browsers_are_closed_and_busy_ones_kept() -> None:
    browsers = Browsers(idle_seconds=0)
    idle, busy = browsers.for_session("a"), browsers.for_session("b")
    sandbox = FakeSandbox()
    await call(BrowserTool(idle), sandbox, action="snapshot")
    async with busy._lock:
        await browsers.reap_once()
    assert sandbox.drivers[0].killed
    assert browsers.for_session("a") is not idle and browsers.for_session("b") is busy


# ---- The real driver, with real Chromium ----


def _chromium_installed() -> bool:
    """Whether Playwright's headless Chromium is on this machine (`uv run playwright install --only-shell chromium`)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    with sync_playwright() as p:
        return Path(p.chromium.executable_path).exists() or _headless_shell_exists()


def _headless_shell_exists() -> bool:
    cache = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", Path.home() / "Library/Caches/ms-playwright"))
    linux = Path.home() / ".cache/ms-playwright"
    return any(any(c.glob("chromium_headless_shell-*")) for c in (cache, linux) if c.exists())


SITE = """<!doctype html><title>Form</title>
<h1>Sign up</h1><p>Fill in your name.</p>
<label>Name <input id="name"></label>
<button onclick="document.getElementById('out').textContent = 'Hello, ' + document.getElementById('name').value">
Send</button><p id="out"></p><a href="/two">Next page</a>
<a href="/two" target="_blank">Help</a>"""


@pytest.fixture(scope="module")
def site() -> Iterator[str]:
    """A tiny web server on this machine: `/` is a form, `/two` a second page; its address."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = (SITE if self.path == "/" else "<title>Two</title><h1>Second</h1>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.mark.skipif(not _chromium_installed(), reason="Playwright's Chromium is not installed here")
async def test_the_real_driver_reads_types_clicks_follows_and_screenshots(site: str, tmp_path: Path) -> None:
    box = HostBox()

    async def open_box() -> Box:
        return box

    workspace = SandboxWorkspace(open_box, root=str(tmp_path), default_timeout=60)
    # This test's Python has Playwright, as a sandbox's has after the install.
    t = BrowserTool(SessionBrowser(python=sys.executable))
    try:
        opened = text(await call(t, workspace, action="open", url=site))
        assert 'heading "Sign up" [level 1]' in opened and 'text "Fill in your name."' in opened
        assert 'textbox "Name" [ref=e1] empty' in opened and 'button "Send" [ref=e2]' in opened
        assert "new tab" not in opened  # the browser's own first tab isn't news to the model
        typed = text(await call(t, workspace, action="type", ref="e1", text="Ada"))
        assert 'textbox "Name" [ref=e1] value="Ada"' in typed
        clicked = text(await call(t, workspace, action="click", ref="e2"))
        assert 'text "Hello, Ada"' in clicked
        with pytest.raises(ToolError, match="No element e99"):
            await call(t, workspace, action="click", ref="e99")
        followed = await call(t, workspace, action="click", ref="e3")
        assert followed.details is not None and followed.details["url"] == f"{site}/two"
        shot = await call(t, workspace, action="screenshot")
        assert isinstance(shot.content[1], ImageContent) and "Screenshot of Two" in text(shot)
        back = await call(t, workspace, action="back")
        assert back.details is not None and back.details["title"] == "Form"
        popped = await call(t, workspace, action="click", ref="e4")
        assert "A new tab opened" in text(popped) and popped.details is not None
        assert popped.details["url"] == f"{site}/two"
    finally:
        assert t.browser is not None
        await t.browser.close()


@pytest.mark.skipif(not _chromium_installed(), reason="Playwright's Chromium is not installed here")
async def test_the_real_driver_reports_a_page_it_cant_reach_and_keeps_going(tmp_path: Path) -> None:
    box = HostBox()
    with socket.socket() as probe:  # a free port nobody listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    async def open_box() -> Box:
        return box

    workspace = SandboxWorkspace(open_box, root=str(tmp_path), default_timeout=60)
    t = BrowserTool(SessionBrowser(python=sys.executable))
    try:
        with pytest.raises(ToolError) as failed:
            await call(t, workspace, action="open", url=f"http://127.0.0.1:{port}")
        # The raw Chromium code, plus what it means here: the sandbox's network may block the site.
        assert "ERR_CONNECTION_REFUSED" in str(failed.value) and "network may only allow" in str(failed.value)
        assert "Page:" in text(await call(t, workspace, action="snapshot"))  # the browser survived
    finally:
        assert t.browser is not None
        await t.browser.close()


DAYTONA_KEY = os.environ.get("DAYTONA_API_KEY")


@pytest.mark.skipif(DAYTONA_KEY is None, reason="DAYTONA_API_KEY is not set")
async def test_a_real_daytona_sandbox_installs_the_browser_and_reads_a_local_page() -> None:
    """The whole path for real: install on first use (timed), then a page served inside the sandbox."""
    import time

    from daytona import AsyncDaytona, CreateSandboxFromSnapshotParams, DaytonaConfig

    from agentspace.workspace.daytona import DaytonaBox

    async with AsyncDaytona(DaytonaConfig(api_key=DAYTONA_KEY)) as client:
        name = f"agentspace-test-browser-{uuid.uuid4().hex[:8]}"
        sandbox = await client.create(
            CreateSandboxFromSnapshotParams(name=name, labels={"agentspace-test": "1"}, auto_stop_interval=15)
        )
        try:
            box = DaytonaBox(sandbox)
            # As `sandboxes.ensure` does: a terminal can't start in a missing folder (Daytona blames the shell).
            await box.run("mkdir -p /home/daytona/workspace", cwd="/", on_stdout=print, on_stderr=print)

            async def open_box() -> Box:
                return box

            workspace = SandboxWorkspace(open_box, root="/home/daytona/workspace", default_timeout=600)
            serve = "mkdir -p site && echo '<title>Inside</title><h1>Hi</h1>' > site/index.html"
            await workspace.exec(serve, timeout=30, output=Path(f"/tmp/{name}-serve.log"))
            await workspace.spawn("python3", ["-m", "http.server", "8765", "-d", "site"], env={}, name="site")
            t = tool(timeout=120)
            started = time.monotonic()
            updates: list[str] = []
            opened = text(await call(t, workspace, updates, action="open", url="http://localhost:8765"))
            print(f"first browser action, install included: {time.monotonic() - started:.0f} s; cues: {updates}")
            assert 'heading "Hi" [level 1]' in opened
        finally:
            await client.delete(sandbox)
