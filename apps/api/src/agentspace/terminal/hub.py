"""This server's live terminals (ADR-062): each shell, its recent output, who is watching it, and when it ends.

A terminal outlives the WebSocket that watches it. When the socket drops (a network blip, a reload), the shell
keeps running and its output keeps going into a ring buffer, for `reconnect_seconds`. A new socket that comes back
with the terminal's id and how many bytes it already has (its cursor) gets the rest replayed, then the live output.

A terminal ends when its shell exits, when nobody types for `idle_seconds`, when nobody reattaches within
`reconnect_seconds`, when the user closes it, or when this server shuts down. Ending kills the shell and gives the
user's slot back (`store.py`). An ended terminal stays listed for `reconnect_seconds`, so a socket that comes back
learns how it ended instead of finding nothing.

The hub knows nothing about WebSockets: `api/terminal.py` moves bytes between a socket and an `Attachment`.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Literal, Self

from agentspace.agent.tool import ToolError
from agentspace.terminal.computer import OpenShell
from agentspace.terminal.store import TerminalStore, Ticket
from agentspace.workspace.sandbox import Terminal, TerminalSize

log = logging.getLogger(__name__)

# Output kept per terminal for a reconnect to replay; older output is dropped first.
RING_BYTES = 512 * 1024
# The most one output frame carries.
FRAME_BYTES = 64 * 1024
# Typing pings a sandbox at most this often, so its auto-stop (which counts only API calls) sees it in use.
KEEPALIVE_SECONDS = 60
# The hub checks its timers and renews its slots this often (less when the timers themselves are shorter).
SWEEP_SECONDS = 5.0

# How a terminal ended:
# - "exited": its shell exited (`code` says how)
# - "idle": nobody typed for `idle_seconds`
# - "abandoned": no socket came back within `reconnect_seconds`
# - "closed": the user closed it
# - "lost": the connection to the sandbox dropped, as when it stops
# - "shutdown": this server is stopping (a deploy)
type EndReason = Literal["exited", "idle", "abandoned", "closed", "lost", "shutdown"]


def at_cap(limit: int) -> str:
    """Says the user has the most terminals open at once."""
    return f"You have {limit} terminal{'' if limit == 1 else 's'} open, the most at once."


class TerminalLimitError(Exception):
    """The user already has the most terminals open at once."""

    def __init__(self, limit: int) -> None:
        """`limit` is the cap, for the message."""
        super().__init__(f"{at_cap(limit)} Close one to open another.")
        self.limit = limit


@dataclass(frozen=True)
class Output:
    """Bytes the shell printed. `skipped` is True when older output was dropped before the watcher got it."""

    data: bytes
    skipped: bool


@dataclass(frozen=True)
class Ended:
    """The terminal is over, or this watcher was replaced by another (`superseded`)."""

    reason: EndReason | Literal["superseded"]
    code: int | None = None
    """The shell's exit code, for `exited`."""


class OutputRing:
    """A terminal's latest output, addressed by absolute byte offsets from its start."""

    def __init__(self, limit: int = RING_BYTES) -> None:
        """Keeps at most `limit` bytes."""
        self._limit = limit
        self._data = bytearray()
        self.start = 0
        """The offset of the oldest byte still kept."""

    @property
    def end(self) -> int:
        """The offset just past the newest byte: how many bytes the shell has printed in all."""
        return self.start + len(self._data)

    def append(self, data: bytes) -> None:
        """Add output, dropping the oldest beyond the limit."""
        self._data += data
        if (extra := len(self._data) - self._limit) > 0:  # TS: `:=` assigns and tests in one, like `(x = f()) > 0`
            del self._data[:extra]
            self.start += extra

    def since(self, cursor: int, most: int = FRAME_BYTES) -> tuple[bytes, int, bool]:
        """Up to `most` bytes from `cursor`: (bytes, the offset they start at, whether output before them was lost).

        A cursor past the end (a browser that counted wrong) is treated as the end.
        """
        skipped = cursor < self.start
        at = min(max(cursor, self.start), self.end)
        offset = at - self.start
        return bytes(self._data[offset : offset + most]), at, skipped


class LiveTerminal:
    """One shell this server runs, and its state."""

    def __init__(self, ticket: Ticket, now: float) -> None:
        """A terminal not yet started; `open` gives it its shell."""
        self.id = ticket.terminal_id
        self.user_id = ticket.user_id
        self.session_id = ticket.session_id
        self.shell: Terminal | None = None
        self.ring = OutputRing()
        self.changed = asyncio.Event()
        """Set on new output, an end or a new watcher; each watcher clears it before it looks."""
        self.watcher: Attachment | None = None
        self.last_input = now
        self.last_keepalive = now
        self.detached_at: float | None = now
        self.ended: Ended | None = None
        self.ended_at: float | None = None
        self.tasks: set[asyncio.Task[None]] = set()
        """Its shell watcher and keepalive pings: owned here, cancelled when it is dropped."""

    def feed(self, data: bytes) -> None:
        """The shell printed `data`."""
        self.ring.append(data)
        self.changed.set()


class Attachment:
    """One socket's view of a terminal: its output from a cursor on, and a way to type, resize and close."""

    def __init__(self, hub: "TerminalHub", live: LiveTerminal, cursor: int) -> None:
        """Starts reading at `cursor`."""
        self._hub = hub
        self._live = live
        self.cursor = cursor

    @property
    def terminal_id(self) -> str:
        """The terminal's id, which a reconnect names."""
        return self._live.id

    async def next(self) -> Output | Ended:
        """The next output after the cursor, waiting for it; or how the terminal ended once everything was read."""
        live = self._live
        while True:
            if live.watcher is not self:
                return Ended("superseded")
            # Cleared before looking, so output that lands between the look and the wait still wakes us.
            live.changed.clear()
            data, at, skipped = live.ring.since(self.cursor)
            if data:
                self.cursor = at + len(data)
                return Output(data, skipped)
            if live.ended is not None:
                return live.ended
            await live.changed.wait()

    async def send(self, data: bytes) -> None:
        """Type `data` into the shell; it counts as activity. Dropped once the terminal has ended."""
        live = self._live
        if live.ended is not None or live.shell is None:
            return
        now = self._hub.clock()
        live.last_input = now
        if now - live.last_keepalive >= KEEPALIVE_SECONDS:
            live.last_keepalive = now
            self._hub.spawn(live, self._keep_awake(live.shell))
        try:
            await live.shell.send(data)
        except ConnectionError:
            # The shell is gone; its watcher reports how it ended.
            log.info("Input to terminal %s after it closed", live.id)

    async def resize(self, size: TerminalSize) -> None:
        """Change the terminal's size; a vendor failure is logged, since the shell still works at its old size."""
        live = self._live
        if live.ended is not None or live.shell is None:
            return
        try:
            await live.shell.resize(size)
        except ToolError as exc:
            log.warning("Resizing terminal %s failed: %s", live.id, exc)

    async def close(self) -> None:
        """The user closed the terminal: end it now."""
        await self._hub.end(self._live, Ended("closed"))

    def detach(self) -> None:
        """The socket is gone: the shell keeps running for `reconnect_seconds` in case it comes back."""
        if self._live.watcher is self:
            self._live.watcher = None
            self._live.detached_at = self._hub.clock()

    @staticmethod
    async def _keep_awake(shell: Terminal) -> None:
        """One ping; a failure only means the sandbox may stop sooner."""
        try:
            await shell.keep_awake()
        except ToolError as exc:
            log.warning("Keeping a terminal's sandbox awake failed: %s", exc)


class TerminalHub:
    """The terminals this server runs, by id. One per API process; `async with hub:` runs its timers."""

    def __init__(
        self,
        store: TerminalStore,
        *,
        idle_seconds: float,
        reconnect_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`store` holds the user slots; the timers are in seconds; `clock` is swapped in tests."""
        self.store = store
        self.idle_seconds = idle_seconds
        self.reconnect_seconds = reconnect_seconds
        self.clock = clock
        self._live: dict[str, LiveTerminal] = {}
        self._sweeper: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        """Start the timer loop."""
        self._sweeper = asyncio.create_task(self._sweep_forever())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Stop the timers and end every terminal: a stopping server can't keep its shells."""
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
        await asyncio.gather(*(self.end(live, Ended("shutdown")) for live in list(self._live.values())))
        for live in list(self._live.values()):
            self._drop(live)

    async def open(self, ticket: Ticket, open_shell: OpenShell) -> Attachment:
        """Start a new shell for `ticket` and attach to it.

        Raises `TerminalLimitError` at the user's cap, `ValueError` for an id already in use, and whatever
        `open_shell` raises (`ToolError` from a sandbox), with the slot given back.
        """
        if ticket.terminal_id in self._live:
            raise ValueError(f"Terminal {ticket.terminal_id} is already open.")
        if not await self.store.take_slot(ticket.user_id, ticket.terminal_id):
            raise TerminalLimitError(self.store.max_per_user)
        live = LiveTerminal(ticket, self.clock())
        self._live[live.id] = live
        try:
            live.shell = await open_shell(TerminalSize(cols=ticket.cols, rows=ticket.rows), live.feed)
        except BaseException:
            self._drop(live)
            await self._release(live)
            raise
        self.spawn(live, self._watch(live, live.shell))
        return self._attach(live, 0)

    def attach(self, ticket: Ticket) -> Attachment | None:
        """Reattach to the ticket's terminal from its cursor; None when this server has no such terminal of theirs.

        A watcher already attached is replaced: its `next()` says `superseded`.
        """
        live = self._live.get(ticket.terminal_id)
        if live is None or live.user_id != ticket.user_id or live.session_id != ticket.session_id:
            return None
        return self._attach(live, ticket.cursor)

    def _attach(self, live: LiveTerminal, cursor: int) -> Attachment:
        """Make a new watcher the terminal's only one."""
        attachment = Attachment(self, live, cursor)
        live.watcher = attachment
        live.detached_at = None
        live.changed.set()  # wakes the watcher it replaces, which then sees it was superseded
        return attachment

    def count(self) -> int:
        """How many terminals this server has, ended ones included."""
        return len(self._live)

    async def end(self, live: LiveTerminal, ended: Ended) -> None:
        """End the terminal once: record how, kill its shell, give back the slot. A second call does nothing."""
        if live.ended is not None:
            return
        live.ended = ended
        live.ended_at = self.clock()
        # The slot first, so a browser told of the end can open a new shell at once; the kill may take a second.
        await self._release(live)
        live.changed.set()
        if live.shell is not None and ended.reason != "exited":
            await live.shell.kill()

    def spawn(self, live: LiveTerminal, work: Coroutine[Any, Any, None]) -> None:
        """Run `work` as a task the terminal owns, cancelled if it is dropped first."""
        task = asyncio.create_task(work)
        live.tasks.add(task)
        task.add_done_callback(live.tasks.discard)

    async def _watch(self, live: LiveTerminal, shell: Terminal) -> None:
        """Wait for the shell to end on its own, then record how."""
        code = await shell.wait()
        await self.end(live, Ended("exited", code) if code is not None else Ended("lost"))

    async def _release(self, live: LiveTerminal) -> None:
        """Give the terminal's slot back; if Redis fails, the slot lapses by itself (`SLOT_TTL_SECONDS`)."""
        try:
            await self.store.release(live.user_id, live.id)
        except Exception as exc:  # noqa: BLE001 — any Redis failure; the slot expires on its own
            log.warning("Releasing terminal %s's slot failed: %s", live.id, exc)

    def _drop(self, live: LiveTerminal) -> None:
        """Forget the terminal and cancel the tasks it owns."""
        self._live.pop(live.id, None)
        for task in list(live.tasks):
            task.cancel()

    async def sweep(self) -> None:
        """One pass of the timers: end idle and abandoned terminals, forget long-ended ones, renew the rest's slots."""
        now = self.clock()
        for live in list(self._live.values()):
            if live.ended is None:
                if now - live.last_input >= self.idle_seconds:
                    await self.end(live, Ended("idle"))
                elif live.detached_at is not None and now - live.detached_at >= self.reconnect_seconds:
                    await self.end(live, Ended("abandoned"))
            elif live.ended_at is not None and now - live.ended_at >= self.reconnect_seconds:
                self._drop(live)
        alive = [(live.user_id, live.id) for live in self._live.values() if live.ended is None]
        try:
            await self.store.renew(alive)
        except Exception as exc:  # noqa: BLE001 — any Redis failure; the next pass tries again
            log.warning("Renewing %d terminal slots failed: %s", len(alive), exc)

    async def _sweep_forever(self) -> None:
        """Run `sweep` on a timer; short timers (tests) get a faster one."""
        every = min(SWEEP_SECONDS, self.idle_seconds / 3, self.reconnect_seconds / 3)
        while True:
            await asyncio.sleep(every)
            try:
                await self.sweep()
            except Exception:
                log.exception("Terminal sweep failed")
