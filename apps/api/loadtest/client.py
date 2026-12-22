"""A simulated user: the API calls the web app makes (`apps/web/src/lib/api`), each timed into a `Recorder`.

No call raises for an HTTP or network failure: it is recorded on its `Call` (`call.ok`, `call.error`), so a scenario
keeps going and the report counts it.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx

from loadtest.report import MILESTONES, Call, Recorder

# Route templates, so calls to different chats add up together in the report.
LIST_SESSIONS = "GET /sessions"
SESSION_STATUS = "GET /sessions/status"
CREATE_SESSION = "POST /sessions"
GET_SESSION = "GET /sessions/{id}"
FLOODED_SESSION = "GET /sessions/{id} (the flooder)"
GET_MESSAGES = "GET /sessions/{id}/messages"
LIST_SNAPSHOTS = "GET /sessions/{id}/snapshots"
LIST_TASKS = "GET /sessions/{id}/tasks"
SEND = "POST /sessions/{id}/messages"
WATCH = "GET /sessions/{id}/events"
ABORT = "POST /sessions/{id}/abort"
TERMINAL_TICKET = "POST /sessions/{id}/terminal"
DOWNLOAD = "GET /sessions/{id}/files/content (download)"

LIST_PAGE_SIZE = 50
"""Chats in a page of the sidebar's list: `CHAT_PAGE_SIZE` in `apps/web/src/lib/api/queries.ts`. Keep in step."""
MESSAGE_PAGE = 50
"""Messages in a page of a transcript: `TRANSCRIPT_PAGE_SIZE` in `apps/web/src/lib/api/transcript.ts`; keep in step."""
REQUEST_SECONDS = 60.0
"""The longest a plain request may take before it counts as a `timeout`."""
RUN_SECONDS = 300.0
"""The longest a prompt's stream may stay open waiting for its run's end before it counts as a `timeout`."""

# Told each stream event's type as it arrives, e.g. to press Stop once a run has started.
type OnEvent = Callable[[str], None]  # TS: type OnEvent = (kind: string) => void


class Api:
    """One signed-in user of the API, calling it as the web app does."""

    def __init__(self, http: httpx.AsyncClient, recorder: Recorder, token: str | None) -> None:
        """`token` signs every call in; None for a no-login API, where every call is the one local user."""
        self.http = http
        self.recorder = recorder
        self.token = token
        self.headers = {"authorization": f"Bearer {token}"} if token else {}

    def on(self, http: httpx.AsyncClient) -> "Api":
        """The same user, calling the API server at `http`'s address."""
        return Api(http, self.recorder, self.token)

    async def create_chat(self, model: str) -> str | None:
        """A new chat on `model`, as the New chat button makes one; its id, or None when it failed."""
        body = await self._json(self.recorder.begin(CREATE_SESSION), "POST", "/sessions", {"model": model})
        return body.get("id") if isinstance(body, dict) else None  # TS: isinstance narrows like `instanceof`

    async def list_chats(self) -> list[dict[str, Any]] | None:
        """The first page of the sidebar's chat list (`useSessionList`), or None when it failed."""
        body = await self._json(self.recorder.begin(LIST_SESSIONS), "GET", f"/sessions?limit={LIST_PAGE_SIZE}")
        return body if isinstance(body, list) else None

    async def chat_status(self) -> dict[str, Any] | None:
        """Which chats run, and the list's version (`useSessionStatus`), or None when it failed."""
        body = await self._json(self.recorder.begin(SESSION_STATUS), "GET", "/sessions/status")
        return body if isinstance(body, dict) else None

    async def load_chat(self, session_id: str) -> int | None:
        """What the chat page fetches when it opens: the chat, its newest page of messages (ADR-077), undo points and
        tasks. The position of the newest message, which a stream then follows from; None for an empty chat."""
        path = f"/sessions/{session_id}"
        _, page, _, _ = await asyncio.gather(  # TS: Promise.all
            self._json(self.recorder.begin(GET_SESSION), "GET", path),
            self._json(self.recorder.begin(GET_MESSAGES), "GET", f"{path}/messages?limit={MESSAGE_PAGE}"),
            self._json(self.recorder.begin(LIST_SNAPSHOTS), "GET", f"{path}/snapshots"),
            self._json(self.recorder.begin(LIST_TASKS), "GET", f"{path}/tasks"),
        )
        # Newest first.
        return page[0]["seq"] if page else None

    async def send(
        self,
        session_id: str,
        text: str,
        *,
        stop_at: str = "agent_end",
        expect: str = "done",
        on_event: OnEvent | None = None,
        timeout: float = RUN_SECONDS,
    ) -> Call:
        """Send a prompt and read its run's stream until `stop_at` (`run_queued`, `agent_start` or `agent_end`).

        Leaving early only stops listening: the run goes on (ADR-007). A run that ends other than `expect`
        (`done`, or `aborted` for one we stop) fails the call as `run <reason>`; one still going after `timeout`
        seconds, as `timeout`.
        """
        call = self.recorder.begin(SEND)
        path = f"/sessions/{session_id}/messages"
        deadline = asyncio.get_running_loop().time() + timeout
        body = {"content": text}
        await self._stream(
            call, "POST", path, body, stop_at=stop_at, expect=expect, deadline=deadline, on_event=on_event
        )
        return call

    async def watch(self, session_id: str, *, until: float) -> Call:
        """Follow the chat's run as a reloaded tab does (`GET .../events`), holding the stream open until `until`.

        `until` is an event-loop time. The call works if the stream is still open then: a run that ends first fails
        it as `run <reason>` (`run idle` when nothing was running), a stream that closes first as `stream cut`.
        """
        call = self.recorder.begin(WATCH)
        path = f"/sessions/{session_id}/events"
        await self._stream(call, "GET", path, None, stop_at=None, deadline=until, hold=True)
        return call

    async def follow(self, session_id: str, *, after: int | None = None) -> Call:
        """Open the stream (`GET .../events`) of a chat with no run going, as the chat page attaches to a run, and read
        it to its end. `after`: the newest message the page has, so the snapshot carries only those after it.

        It works when the stream sends the idle snapshot and closes; a run going makes it a `timeout`.
        """
        call = self.recorder.begin(WATCH)
        deadline = asyncio.get_running_loop().time() + REQUEST_SECONDS
        path = f"/sessions/{session_id}/events" + (f"?after={after}" if after is not None else "")
        await self._stream(call, "GET", path, None, stop_at=None, expect="idle", deadline=deadline)
        return call

    async def get_chat(self, session_id: str, *, route: str = GET_SESSION, fine: set[int] | None = None) -> Call:
        """Ask for the chat itself (`useSession`), recorded under `route`; an error status in `fine` is no failure."""
        call = self.recorder.begin(route)
        await self._json(call, "GET", f"/sessions/{session_id}", fine=fine)
        return call

    async def terminal_ticket(self, session_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """The terminal panel's ticket request (ADR-062): a ticket, or why none (`status`); None when it failed."""
        call = self.recorder.begin(TERMINAL_TICKET)
        answer = await self._json(call, "POST", f"/sessions/{session_id}/terminal", body)
        return answer if isinstance(answer, dict) else None

    async def download(self, session_id: str, path: str) -> Call:
        """Download a workspace file as the files panel's Download button does, reading its body to the end.

        `call.size` is the bytes received; a body cut short fails the call as `stream cut`.
        """
        call = self.recorder.begin(DOWNLOAD)
        query = {"path": path, "download": "true"}
        try:
            async with asyncio.timeout(RUN_SECONDS):
                url = f"/sessions/{session_id}/files/content"
                async with self.http.stream("GET", url, params=query, headers=self.headers) as response:
                    call.mark("response")
                    call.status = response.status_code
                    if response.is_error:
                        call.fail(f"http {response.status_code}", (await response.aread()).decode(errors="replace"))
                        return call
                    call.size = 0
                    # Counted and dropped as they come, so the load tester never holds a whole file either.
                    async for chunk in response.aiter_raw():
                        call.size += len(chunk)
        except httpx.HTTPError as exc:
            cut = "response" in call.marks and not isinstance(exc, httpx.TimeoutException)
            call.fail("stream cut" if cut else type(exc).__name__, str(exc) or repr(exc))
        except TimeoutError:
            call.fail("timeout", f"not downloaded within {RUN_SECONDS:.0f} s")
        return call

    async def stop(self, session_id: str) -> Call:
        """Press Stop on the chat's run; a 409 (nothing running: it had ended) is no failure."""
        call = self.recorder.begin(ABORT)
        await self._json(call, "POST", f"/sessions/{session_id}/abort", fine={409})
        return call

    async def _json(
        self, call: Call, method: str, path: str, body: dict[str, Any] | None = None, *, fine: set[int] | None = None
    ) -> Any:
        """Make a plain request into `call`; its JSON answer, or None when it failed or had none.

        An error status in `fine` is an answer, not a failure.
        """
        try:
            # TS: `async with` is like `await using`: the timeout is cleared when the block ends.
            async with asyncio.timeout(REQUEST_SECONDS):
                response = await self.http.request(method, path, json=body, headers=self.headers)
        # TS: like `catch (e) { if (e instanceof httpx.HTTPError) ... }`; an error not named here propagates.
        except httpx.HTTPError as exc:
            call.fail(type(exc).__name__, str(exc) or repr(exc))
            return None
        except TimeoutError:
            call.fail("timeout", f"no answer within {REQUEST_SECONDS:.0f} s")
            return None
        call.mark("response")
        call.size = len(response.content)
        call.status = response.status_code
        if response.is_error and response.status_code not in (fine or set()):
            call.fail(f"http {response.status_code}", response.text)
            return None
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            call.fail("bad answer", response.text)
            return None

    async def _stream(
        self,
        call: Call,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        *,
        stop_at: str | None,
        deadline: float,
        expect: str = "done",
        hold: bool = False,
        on_event: OnEvent | None = None,
    ) -> None:
        """Read an SSE answer into `call` until `deadline` (an event-loop time): when each milestone came, how the run
        ended, and how it failed if it did. A `hold` stream works by still being open at the deadline."""
        headers = {**self.headers, "accept": "text/event-stream"}  # TS: { ...this.headers, accept: ... }
        ended: str | None = None
        try:
            async with asyncio.timeout_at(deadline):
                async with self.http.stream(method, path, json=body, headers=headers) as response:
                    call.mark("response")
                    call.status = response.status_code
                    if response.is_error:
                        call.fail(f"http {response.status_code}", (await response.aread()).decode(errors="replace"))
                        return
                    ended = await read_events(response, call, stop_at, on_event)
        except httpx.HTTPError as exc:
            # A connection lost after the status line is a stream the server dropped mid-way (an exception after its
            # first bytes ends it so); a timeout stays a timeout.
            cut = "response" in call.marks and not isinstance(exc, httpx.TimeoutException)
            call.fail("stream cut" if cut else type(exc).__name__, str(exc) or repr(exc))
            return
        except TimeoutError:
            if hold and "response" in call.marks:
                call.mark("held")
            else:
                call.fail("timeout", f"no {stop_at or 'answer'} before the deadline")
            return
        except ValueError as exc:
            call.fail("bad event", str(exc))
            return
        # The stream closed: a held one should still have been open; any other worked if its run ended as expected.
        if ended is not None and (hold or ended != expect):
            call.fail(f"run {ended}", f"the run ended with `{ended}`")
        elif hold or (stop_at is not None and stop_at not in call.marks):
            call.fail("stream cut", "the server closed the stream before the run ended")


async def read_events(
    response: httpx.Response, call: Call, stop_at: str | None, on_event: OnEvent | None
) -> str | None:
    """Mark `call`'s milestones as SSE events arrive, until `stop_at` or the stream's end; how the run ended.

    `call.size` counts the characters of the events' data, so a route's size is what its streams carried.

    A run ends with its `agent_end` reason, or `idle` for a snapshot that finds nothing running; None if it didn't.
    """
    ended: str | None = None
    data: list[str] = []
    call.size = 0
    async for line in response.aiter_lines():  # TS: for await (const line of response.aiterLines())
        if line.startswith("data:"):
            data.append(line.removeprefix("data:").removeprefix(" "))
            call.size += len(data[-1])
            continue
        # A blank line ends an event; `id:` lines and `: ping` keep-alives carry nothing we time.
        if line or not data:
            continue
        event = json.loads("\n".join(data))
        data = []
        kind = event.get("type", "")
        call.mark("first_event")
        if kind in MILESTONES:  # a stream event the report times: queued, taken by a worker, over
            call.mark(kind)
        if kind == "message_update":
            call.mark("first_text")
        if kind == "agent_end":
            ended = event.get("reason", "")
        if kind == "run_snapshot" and not event.get("running"):
            ended = "idle"
        if on_event is not None:
            on_event(kind)
        if kind == stop_at:
            break
    return ended
