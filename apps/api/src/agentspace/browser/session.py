"""One browser per session, running in its sandbox and driven over JSON lines (ADR-051).

`SessionBrowser.act` is the whole interface: it starts the driver (`browser/driver.py`) through the run's
workspace on first use, installs Playwright and Chromium in the sandbox when they are missing, sends one
action, and waits for its answer within a time limit. A driver that stopped (the sandbox went to sleep, the
browser died) is started again on the next action, which is told the earlier pages are gone. `Browsers`
keeps one per session in this process and closes those left idle.
"""

import asyncio
import base64
import contextlib
import json
import logging
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentspace.agent.tool import ToolError
from agentspace.workspace import Process, Workspace

log = logging.getLogger(__name__)

DRIVER_SOURCE = (Path(__file__).parent / "driver.py").read_text()
# Typed into the sandbox's terminal: reads the driver's source (one JSON string) from stdin and runs it.
BOOTSTRAP = (
    "import json,sys;"
    "exec(compile(json.loads(sys.stdin.readline()),'agentspace-browser','exec'),{'__name__':'__main__'})"
)
# The Playwright the sandbox gets; the same pin as the dev dependency the local smoke test runs on.
PLAYWRIGHT_VERSION = "1.66.0"
# Installs Playwright for the sandbox user, then the headless Chromium and the system libraries it needs.
# pip refuses a "system" Python on newer Debian (PEP 668), hence the second try; install-deps needs root.
INSTALL_SCRIPT = f"""set -e
if ! "$PY" -c 'import playwright' 2>/dev/null; then
  "$PY" -m pip install --user --quiet --disable-pip-version-check 'playwright=={PLAYWRIGHT_VERSION}' \\
  || "$PY" -m pip install --user --quiet --disable-pip-version-check --break-system-packages \\
       'playwright=={PLAYWRIGHT_VERSION}'
fi
"$PY" -m playwright install --only-shell chromium
"$PY" -m playwright install-deps chromium 2>/dev/null || sudo -n "$PY" -m playwright install-deps chromium || true
"""

# How long the driver may take to say hello: Python starting, plus Chromium launching in a cold sandbox.
START_TIMEOUT_S = 60
# How long one action may take before the driver counts as stuck. Above the driver's own 30 s page limit, so a
# slow page comes back as the driver's "timeout" answer, and only a driver that stopped answering is killed.
REPLY_TIMEOUT_S = 90
# Installing Playwright and Chromium (about 150 MB) the first time a sandbox uses the browser.
INSTALL_TIMEOUT_S = 600
# A browser unused this long is closed; the next action starts a fresh one.
IDLE_SECONDS = 600
# The end of a failed install's output shown to the model.
INSTALL_LOG_TAIL = 1500

# Progress for the tool card while the browser starts or installs ("Installing the browser…").
type OnProgress = Callable[[str], Awaitable[None]]

GONE = (
    "The browser stopped since the last action (the sandbox went to sleep, or the browser was closed), "
    "so this is a fresh browser: earlier pages and sign-ins are gone."
)


@dataclass(frozen=True)
class Reply:
    """What one action gave back: text for the model, where the page is now, and a screenshot if asked for."""

    text: str
    url: str
    title: str
    screenshot: bytes | None = None


class Driver:
    """A started driver process and its stdout, read in the background into a queue of parsed lines."""

    def __init__(self, process: Process) -> None:
        self.process = process
        self.messages: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()  # None: stdout ended
        self.ended = False
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        """Every JSON line onto the queue; anything else is a stray print and is logged."""
        try:
            async for line in self.process.lines():
                try:
                    message = json.loads(line)
                except ValueError:
                    log.info("Browser driver printed: %s", line[:200])
                    continue
                if isinstance(message, dict):
                    self.messages.put_nowait(message)
        finally:
            self.ended = True
            self.messages.put_nowait(None)

    async def next(self, timeout: float) -> dict[str, Any] | None:
        """The next message, None if the driver stopped, or `TimeoutError`."""
        async with asyncio.timeout(timeout):
            return await self.messages.get()

    async def kill(self) -> None:
        """Stop the driver and its Chromium; never raises."""
        await self.process.kill()
        self.reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.reader


class SessionBrowser:
    """One session's browser in its sandbox; actions run one at a time."""

    def __init__(
        self,
        *,
        python: str = "python3",
        start_timeout: float = START_TIMEOUT_S,
        reply_timeout: float = REPLY_TIMEOUT_S,
        install_timeout: float = INSTALL_TIMEOUT_S,
    ) -> None:
        """`python` is the sandbox's interpreter (tests point it at one with Playwright)."""
        self.python = python
        self.start_timeout = start_timeout
        self.reply_timeout = reply_timeout
        self.install_timeout = install_timeout
        self._driver: Driver | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        self.last_used = time.monotonic()

    @property
    def busy(self) -> bool:
        """Whether an action is running now (an idle reaper leaves it alone)."""
        return self._lock.locked()

    async def act(
        self, workspace: Workspace, request: Mapping[str, Any], *, on_progress: OnProgress | None = None
    ) -> Reply:
        """Run one action (`{"action": ..., ...}`) in the browser, starting it first if needed.

        Raises `ToolError` with a message for the model: the action failed (element not found, page timed out),
        the browser couldn't be installed or started, or it stopped answering (then it is killed).
        """
        async with self._lock:
            self.last_used = time.monotonic()
            try:
                return await self._act(workspace, request, on_progress)
            finally:
                self.last_used = time.monotonic()

    async def _act(self, workspace: Workspace, request: Mapping[str, Any], on_progress: OnProgress | None) -> Reply:
        """The body of `act`, under the lock."""
        notes: list[str] = []
        if self._driver is not None and self._driver.ended:
            await self._forget()
            notes.append(GONE)
        if self._driver is None:
            if request.get("action") == "close":
                return Reply(text="The browser isn't open.", url="", title="")
            self._driver = await self._start(workspace, on_progress)
        driver = self._driver
        self._next_id += 1
        request_id = self._next_id
        try:
            await driver.process.write((json.dumps({**request, "id": request_id}) + "\n").encode())
        except ConnectionError as exc:
            await self._forget()
            raise ToolError(f"The browser stopped before the action reached it ({exc}). Try again.") from exc
        message = await self._answer(driver, request_id)
        if request.get("action") == "close":
            await self._forget()
        if not message.get("ok"):
            raise ToolError("\n".join([*notes, str(message.get("error") or "The browser action failed.")]))
        text = "\n".join([*notes, str(message.get("text") or "")]).strip()
        shot = message.get("screenshot")
        screenshot = base64.b64decode(shot) if isinstance(shot, str) else None
        return Reply(
            text=text, url=str(message.get("url") or ""), title=str(message.get("title") or ""), screenshot=screenshot
        )

    async def _answer(self, driver: Driver, request_id: int) -> dict[str, Any]:
        """The driver's answer to `request_id`; a driver that stops or goes silent is dropped with a `ToolError`."""
        deadline = time.monotonic() + self.reply_timeout
        while True:
            try:
                message = await driver.next(max(0.0, deadline - time.monotonic()))
            except TimeoutError as exc:
                await self._forget()
                raise ToolError(
                    f"The browser didn't answer within {round(self.reply_timeout)} s, so it was stopped. "
                    "The next action starts a fresh one."
                ) from exc
            if message is None:
                tail = (await driver.process.stderr_tail()).strip()[-500:]
                await self._forget()
                reason = f" Its last words:\n{tail}" if tail else ""
                raise ToolError(
                    "The browser stopped in the middle of the action (it crashed, or the sandbox went to sleep). "
                    f"The next action starts a fresh one, on a blank page.{reason}"
                )
            if message.get("id") == request_id:
                return message

    async def _start(self, workspace: Workspace, on_progress: OnProgress | None) -> Driver:
        """Start the driver; install Playwright and Chromium once if the sandbox lacks them."""
        if on_progress:
            await on_progress("Starting the browser in this session's sandbox…")
        driver, hello = await self._spawn(workspace)
        if hello.get("ready"):
            return driver
        await driver.kill()
        log.info("Browser missing %s in the sandbox; installing: %s", hello.get("missing"), hello.get("error"))
        if on_progress:
            await on_progress("Installing the browser in this session's sandbox (first use only, about a minute)…")
        await self._install(workspace)
        driver, hello = await self._spawn(workspace)
        if hello.get("ready"):
            return driver
        await driver.kill()
        detail = str(hello.get("error") or "").strip()[-INSTALL_LOG_TAIL:]
        raise ToolError(f"The browser was installed but still can't start in the sandbox:\n{detail}")

    async def _spawn(self, workspace: Workspace) -> tuple[Driver, dict[str, Any]]:
        """Start the driver process, hand it its source, and wait for its hello."""
        process = await workspace.spawn(self.python, ["-u", "-c", BOOTSTRAP], env={}, name="browser")
        driver = Driver(process)
        try:
            await process.write((json.dumps(DRIVER_SOURCE) + "\n").encode())
            hello = await driver.next(self.start_timeout)
        except TimeoutError as exc:
            await driver.kill()
            raise ToolError(f"The browser didn't start within {round(self.start_timeout)} s. Try again.") from exc
        except ConnectionError as exc:
            await driver.kill()
            raise ToolError(f"The browser couldn't be started in the sandbox: {exc}") from exc
        except BaseException:
            await driver.kill()
            raise
        if hello is None:
            tail = (await process.stderr_tail()).strip()[-INSTALL_LOG_TAIL:]
            await driver.kill()
            raise ToolError(f"The browser couldn't be started in the sandbox (is Python 3 installed?):\n{tail}")
        return driver, hello

    async def _install(self, workspace: Workspace) -> None:
        """Run the install script in the sandbox; its output's end explains a failure."""
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "install.log"
            command = f"PY={self.python}\n{INSTALL_SCRIPT}"
            try:
                code = await workspace.exec(command, timeout=self.install_timeout, output=output)
            except TimeoutError as exc:
                raise ToolError(
                    f"Installing the browser in the sandbox took over {round(self.install_timeout / 60)} minutes "
                    "and was stopped. Try again later."
                ) from exc
            if code != 0:
                tail = output.read_text(errors="replace").strip()[-INSTALL_LOG_TAIL:]
                raise ToolError(
                    "Installing the browser in the sandbox failed (the sandbox's network may block the "
                    f"download):\n{tail}"
                )

    async def _forget(self) -> None:
        """Kill the driver, if any, and start afresh next time."""
        driver, self._driver = self._driver, None
        if driver is not None:
            await driver.kill()

    async def close(self) -> None:
        """Close the browser now (idle, or the server shutting down)."""
        async with self._lock:
            await self._forget()


class Browsers:
    """Every session's browser in this process, by session id, with the idle ones closed."""

    def __init__(self, *, idle_seconds: float = IDLE_SECONDS, make: Callable[[], SessionBrowser] = SessionBrowser):
        self.idle_seconds = idle_seconds
        self._make = make
        self._sessions: dict[str, SessionBrowser] = {}
        self._reaper: asyncio.Task[None] | None = None

    def for_session(self, session_id: str) -> SessionBrowser:
        """The session's browser handle; nothing starts until its first action."""
        if session_id not in self._sessions:
            self._sessions[session_id] = self._make()
        return self._sessions[session_id]

    def start(self) -> None:
        """Start closing idle browsers in the background."""
        self._reaper = asyncio.create_task(self._reap())

    async def reap_once(self) -> None:
        """Close and forget every browser unused for `idle_seconds` and not busy."""
        now = time.monotonic()
        for session_id, browser in list(self._sessions.items()):
            if not browser.busy and now - browser.last_used > self.idle_seconds:
                del self._sessions[session_id]
                await browser.close()

    async def _reap(self) -> None:
        """`reap_once` every minute (or sooner with a short idle time), forever; a failure is logged."""
        while True:
            await asyncio.sleep(min(60.0, self.idle_seconds))
            try:
                await self.reap_once()
            except Exception:
                log.exception("Closing idle browsers failed")

    async def shutdown(self) -> None:
        """Stop the reaper and close every browser."""
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper
        sessions, self._sessions = list(self._sessions.values()), {}
        for browser in sessions:
            await browser.close()
