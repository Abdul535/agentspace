"""The terminals this server runs, and the sockets it serves for any terminal (ADR-062, ADR-080).

One server runs each terminal: it holds the shell's connection, its timers and its lease in Redis (`store.py`). It
keeps the shell's recent output in a ring in memory for the sockets it serves itself (`DirectAttachment`), and copies
it to the terminal's log in Redis (`log.py`) for sockets on other servers (`relay.py`), whose keys come back through
the terminal's queue. So a socket may land on any server.

A terminal outlives the WebSocket that watches it. When the socket drops (a network blip, a reload), the shell keeps
running and its output keeps going into the ring and the log, for `reconnect_seconds`. A new socket that comes back
with the terminal's id and how many bytes it already has (its cursor) gets the rest replayed, then the live output.

A terminal ends when its shell exits, when nobody types for `idle_seconds`, when nobody reattaches within
`reconnect_seconds`, when the user closes it, or when its server stops and its shell ran on that server's own machine.
Ending kills the shell and gives the user's slot back. An ended terminal stays known for `reconnect_seconds`, so a
socket that comes back learns how it ended instead of finding nothing.

A sandbox's shell outlives its server: a server that stops leaves it running (it hands it off), and one that crashes
lets its lease lapse. The next server that needs the terminal takes it over (`take_over`): it reconnects to the shell
by name and runs the terminal from there.

The hub knows nothing about WebSockets: `api/terminal.py` moves bytes between a socket and an `Attachment`.
"""

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Callable, Coroutine
from typing import Any, Self

from redis.exceptions import RedisError

from agentspace.agent.tool import ToolError
from agentspace.stream_hub import FeedCut, StreamHub
from agentspace.terminal.attachment import Attachment, Ended, Output, Ready, ending, new_screen
from agentspace.terminal.computer import Computer, ComputerError, FindComputer, NoComputer
from agentspace.terminal.log import LogWriter
from agentspace.terminal.relay import RelayedAttachment
from agentspace.terminal.store import LOG_BYTES, Lifetimes, Record, TerminalStore, Ticket
from agentspace.workspace.sandbox import Terminal, TerminalSize

log = logging.getLogger(__name__)

# Output kept in memory per terminal, for the sockets this server serves itself: as much as its log keeps.
RING_BYTES = LOG_BYTES
# The most one output frame carries.
FRAME_BYTES = 64 * 1024
# Typing pings a sandbox at most this often, so its auto-stop (which counts only API calls) sees it in use.
KEEPALIVE_SECONDS = 60
# The hub checks its timers and renews its leases and slots this often (less when the timers themselves are shorter).
SWEEP_SECONDS = 5.0
# A lease lasts this many sweeps, so one slow renewal doesn't hand a terminal to another server.
LEASE_SWEEPS = 3
# How long a stopping server waits for its terminals' last writes (ends, hand-offs) to reach Redis.
FLUSH_SECONDS = 5.0
# Printed into a shell this server took over: the shell's output while no server was connected to it is gone.
TAKEN_OVER = (
    b"\r\n\x1b[2m[Reconnected to this shell after the server running it stopped. "
    b"Anything it printed in between is missing.]\x1b[0m\r\n"
)


def at_cap(limit: int) -> str:
    """Says the user has the most terminals open at once."""
    return f"You have {limit} terminal{'' if limit == 1 else 's'} open, the most at once."


class TerminalLimitError(Exception):
    """The user already has the most terminals open at once."""

    def __init__(self, limit: int) -> None:
        """`limit` is the cap, for the message."""
        super().__init__(f"{at_cap(limit)} Close one to open another.")
        self.limit = limit


class OutputRing:
    """A terminal's latest output, addressed by absolute byte offsets from its start."""

    def __init__(self, limit: int = RING_BYTES, start: int = 0) -> None:
        """Keeps at most `limit` bytes; the first byte it gets is at offset `start`."""
        self._limit = limit
        self._data = bytearray()
        self.start = start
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
    """One terminal this server runs, and its state."""

    def __init__(self, terminal_id: str, record: Record, fence: int, writer: LogWriter, now: float) -> None:
        """A terminal whose shell isn't connected yet; its output starts at the record's end."""
        self.id = terminal_id
        self.user_id = record.user_id
        self.session_id = record.session_id
        self.shell_name = record.shell
        """The sandbox's name for its shell; empty when it runs on this server's own machine."""
        self.fence = fence
        self.writer = writer
        self.shell: Terminal | None = None
        self.ring = OutputRing(start=record.end)
        self.first = record.end
        """The offset of the first byte this server got: output before it (from the server that ran the terminal
        before) is only in the log."""
        self.changed = asyncio.Event()
        """Set on new output, an end or a new watcher; each direct socket clears it before it looks."""
        self.watcher: str | None = None
        """The socket that took the terminal last, on any server; None while nobody is attached."""
        self.last_input = now
        self.last_keepalive = now
        self.detached_at: float | None = now
        self.ended: Ended | None = None
        self.ended_at: float | None = None
        self.taking_input: asyncio.Task[None] | None = None
        self.writing: asyncio.Task[None] | None = None
        self.tasks: set[asyncio.Task[None]] = set()
        """Its shell watcher, log writer, queue reader and keepalive pings: owned here, cancelled when it is dropped."""

    def feed(self, data: bytes) -> None:
        """The shell printed `data`."""
        start = self.ring.end
        self.ring.append(data)
        self.writer.output(start, data)
        self.changed.set()


class DirectAttachment:
    """A socket's view of a terminal this server runs: output from the ring in memory, keys straight to the shell."""

    def __init__(self, hub: "TerminalHub", live: LiveTerminal, cursor: int, *, resumed: bool) -> None:
        """Starts reading at `cursor`."""
        self._hub = hub
        self._live = live
        self.cursor = cursor
        self.screen = new_screen()
        self._ready: Ready | None = Ready(resumed)

    @property
    def terminal_id(self) -> str:
        """The terminal's id, which a reconnect names."""
        return self._live.id

    async def next(self) -> Ready | Output | Ended:
        """`Ready` first; then the next output after the cursor, waiting for it; or how the terminal ended once
        everything was read."""
        if self._ready is not None:
            ready, self._ready = self._ready, None
            return ready
        live = self._live
        while True:
            if live.watcher != self.screen:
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
        """Type `data` into the shell."""
        await self._hub.type_into(self._live, data)

    async def resize(self, size: TerminalSize) -> None:
        """Change the terminal's size."""
        await self._hub.resize(self._live, size)

    async def close(self) -> None:
        """The user closed the terminal: end it now."""
        await self._hub.end(self._live, Ended("closed"))

    async def detach(self) -> None:
        """The socket is gone: the shell keeps running for `reconnect_seconds` in case it comes back."""
        self._hub.left(self._live, self.screen)


class TerminalHub:
    """The terminals this server runs, by id, and the sockets it serves. One per API process; `async with hub:` runs
    its timers."""

    def __init__(
        self,
        store: TerminalStore,
        streams: StreamHub,
        *,
        find: FindComputer,
        idle_seconds: float,
        reconnect_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`store` holds what every server shares; `streams` follows its Streams; `find` finds a user's computer to
        open or reconnect to a shell on; the timers are in seconds; `clock` is swapped in tests."""
        self.store = store
        self.streams = streams
        self.find = find
        self.idle_seconds = idle_seconds
        self.reconnect_seconds = reconnect_seconds
        self.clock = clock
        self.server = secrets.token_hex(6)
        """This server, in the leases it holds (for whoever reads Redis)."""
        self.sweep_seconds = min(SWEEP_SECONDS, idle_seconds / 3, reconnect_seconds / 3)
        self.lease_seconds = LEASE_SWEEPS * self.sweep_seconds
        # shortcut: a sandbox shell whose server crashed, and that nobody comes back to before its record expires,
        # runs on until the sandbox's auto-stop; sweep a sandbox's PTY sessions if sandboxes ever stop auto-stopping.
        self.lifetimes = Lifetimes(
            lease_ms=_ms(self.lease_seconds),
            live_ms=_ms(self.lease_seconds + reconnect_seconds),
            ended_ms=_ms(reconnect_seconds),
        )
        self._live: dict[str, LiveTerminal] = {}
        self._taking_over: dict[str, asyncio.Task[None]] = {}
        self._sweeper: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        """Start the timer loop."""
        self._sweeper = asyncio.create_task(self._sweep_forever())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Stop the timers; leave sandbox shells running for another server, and end the ones on this machine."""
        tasks = [task for task in (self._sweeper, *self._taking_over.values()) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        running = [live for live in self._live.values() if live.ended is None]
        await asyncio.gather(
            *(self._hand_off(live) if live.shell_name else self.end(live, Ended("shutdown")) for live in running)
        )
        # Their last writes reach Redis before it closes, if it answers in time.
        writing = [live.writing for live in self._live.values() if live.writing is not None]
        if writing:
            await asyncio.wait(writing, timeout=FLUSH_SECONDS)
        for live in list(self._live.values()):
            self._drop(live)

    async def open(self, ticket: Ticket) -> Attachment | NoComputer:
        """Start a new shell for `ticket` and attach to it; `NoComputer` when there is nowhere to start one now.

        Raises `TerminalLimitError` at the user's cap, `ComputerError` when the sandbox vendor fails, `ValueError` for
        an id already in use, and whatever opening the shell raises (`ToolError` from a sandbox), with the slot given
        back.
        """
        found = await self.find(ticket.user_id, ticket.workspace_id)
        if not isinstance(found, Computer):
            return found
        if ticket.terminal_id in self._live:
            raise ValueError(f"Terminal {ticket.terminal_id} is already open.")
        if not await self.store.take_slot(ticket.user_id, ticket.terminal_id):
            raise TerminalLimitError(self.store.max_per_user)
        # A sandbox keeps the shell under this name, so another server can connect to it again (ADR-080).
        shell_name = f"agentspace-{ticket.terminal_id}" if found.attach_shell is not None else ""
        try:
            created = await self.store.create(ticket, shell=shell_name, server=self.server, lifetimes=self.lifetimes)
        except RedisError:
            # Best effort: if Redis is down for this too, the slot lapses on its own.
            with contextlib.suppress(RedisError):
                await self.store.release(ticket.user_id, ticket.terminal_id)
            raise
        if not created:
            raise ValueError(f"Terminal {ticket.terminal_id} exists already.")
        record = Record(
            user_id=ticket.user_id,
            session_id=ticket.session_id,
            workspace_id=ticket.workspace_id,
            shell=shell_name,
            end=0,
            reason=None,
            code=None,
            running=True,
        )
        live = self._run(ticket.terminal_id, record, fence=1)
        try:
            size = TerminalSize(cols=ticket.cols, rows=ticket.rows)
            live.shell = await found.open_shell(shell_name or ticket.terminal_id, size, live.feed)
        except BaseException:
            self._drop(live)
            await self._release(live)
            with contextlib.suppress(RedisError):
                await self.store.discard(live.id)
            raise
        self._start(live, queue_after="0-0")
        return self._attach(live, 0, resumed=False)

    async def attach(self, ticket: Ticket) -> Attachment | None:
        """Reattach to the ticket's terminal from its cursor, on whichever server runs it; None when there is no such
        terminal of theirs (any more).

        A socket already attached is replaced: its `next()` says `superseded`. A terminal whose server stopped is taken
        over here first (or ended, when its shell died with that server).
        """
        live = self._live.get(ticket.terminal_id)
        if live is not None and live.first <= ticket.cursor:
            if live.user_id != ticket.user_id or live.session_id != ticket.session_id:
                return None
            return self._attach(live, ticket.cursor, resumed=True)
        record = await self.store.load(ticket.terminal_id)
        if record is None or record.user_id != ticket.user_id or record.session_id != ticket.session_id:
            return None
        if record.reason is None and not record.running:
            await self.take_over(ticket.terminal_id, record.user_id)
            live = self._live.get(ticket.terminal_id)
            if live is not None and live.first <= ticket.cursor:
                return self._attach(live, ticket.cursor, resumed=True)
        # Run elsewhere, ended, or taken over here after output this socket still needs: the log has that output.
        return RelayedAttachment(self, record, ticket)

    def count(self) -> int:
        """How many terminals this server has, ended ones included."""
        return len(self._live)

    async def take_over(self, terminal_id: str, user_id: str) -> None:
        """Take over a terminal no server runs any more, or end it when its shell died with its server.

        One try at a time on this server, and of several servers trying, one wins (`store.claim`).
        """
        task = self._taking_over.get(terminal_id)
        if task is None:
            task = asyncio.create_task(self._claim(terminal_id, user_id), name=f"terminal-take-over:{terminal_id}")
            self._taking_over[terminal_id] = task
            task.add_done_callback(lambda done: self._forget_take_over(terminal_id, done))
        # Shielded: a socket that leaves meanwhile doesn't stop the takeover halfway.
        await asyncio.shield(task)

    async def end(self, live: LiveTerminal, ended: Ended) -> None:
        """End the terminal once: record how, kill its shell, give back the slot. A second call does nothing."""
        if live.ended is not None:
            return
        live.ended = ended
        live.ended_at = self.clock()
        # The slot first, so a browser told of the end can open a new shell at once; the kill may take a second.
        await self._release(live)
        live.changed.set()
        live.writer.finish(ended.reason, ended.code)
        self._stop_taking_input(live)
        if live.shell is not None and ended.reason != "exited":
            await live.shell.kill()

    async def type_into(self, live: LiveTerminal, data: bytes) -> None:
        """Type into the shell; it counts as activity. Dropped once the terminal has ended."""
        if live.ended is not None or live.shell is None:
            return
        now = self.clock()
        live.last_input = now
        if now - live.last_keepalive >= KEEPALIVE_SECONDS:
            live.last_keepalive = now
            self.spawn(live, _keep_awake(live.shell))
        try:
            await live.shell.send(data)
        except ConnectionError:
            # The shell is gone; its watcher reports how it ended.
            log.info("Input to terminal %s after it closed", live.id)

    async def resize(self, live: LiveTerminal, size: TerminalSize) -> None:
        """Change the terminal's size; a vendor failure is logged, since the shell still works at its old size."""
        if live.ended is not None or live.shell is None:
            return
        try:
            await live.shell.resize(size)
        except ToolError as exc:
            log.warning("Resizing terminal %s failed: %s", live.id, exc)

    def left(self, live: LiveTerminal, screen: str) -> None:
        """Socket `screen` is gone: if it had the terminal, the reconnect timer starts."""
        if live.watcher == screen:
            live.watcher = None
            live.detached_at = self.clock()

    def spawn(self, live: LiveTerminal, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run `work` as a task the terminal owns, cancelled if it is dropped first."""
        task = asyncio.create_task(work)
        live.tasks.add(task)
        task.add_done_callback(live.tasks.discard)
        return task

    async def sweep(self) -> None:
        """One pass of the timers: end idle and abandoned terminals, forget long-ended ones, renew the rest's leases
        and slots, and stop running any terminal another server took over."""
        now = self.clock()
        for live in list(self._live.values()):
            if live.ended is None:
                if now - live.last_input >= self.idle_seconds:
                    await self.end(live, Ended("idle"))
                elif live.detached_at is not None and now - live.detached_at >= self.reconnect_seconds:
                    await self.end(live, Ended("abandoned"))
            elif live.ended_at is not None and now - live.ended_at >= self.reconnect_seconds:
                self._drop(live)
        running = [live for live in self._live.values() if live.ended is None]
        try:
            renewed = await self.store.renew(
                [(live.user_id, live.id, live.fence) for live in running], server=self.server, lifetimes=self.lifetimes
            )
        except RedisError as exc:
            # The leases last a few sweeps: the next pass tries again in time.
            log.warning("Renewing %d terminal leases failed: %s", len(running), exc)
            return
        for live, answer in zip(running, renewed, strict=True):
            if answer != "ok":
                await self._replaced(live)

    def _run(self, terminal_id: str, record: Record, *, fence: int) -> LiveTerminal:
        """Start running a terminal here, holding `fence`: its log writer first, before any output comes."""
        writer = LogWriter(self.store, terminal_id, fence, self.lifetimes)
        live = LiveTerminal(terminal_id, record, fence, writer, self.clock())
        self._live[terminal_id] = live
        live.writing = self.spawn(live, self._write_log(live))
        return live

    def _start(self, live: LiveTerminal, *, queue_after: str) -> None:
        """The shell is connected: watch for its end, and take what sockets on other servers send after
        `queue_after`."""
        assert live.shell is not None
        self.spawn(live, self._watch(live, live.shell))
        live.taking_input = self.spawn(live, self._take_input(live, queue_after))

    def _attach(self, live: LiveTerminal, cursor: int, *, resumed: bool) -> DirectAttachment:
        """A new socket on this server takes the terminal."""
        # A cursor past the output (bytes its old server showed but never logged before it died) counts from the end.
        attachment = DirectAttachment(self, live, min(cursor, live.ring.end), resumed=resumed)
        self._watched_by(live, attachment.screen)
        return attachment

    def _watched_by(self, live: LiveTerminal, screen: str) -> None:
        """Socket `screen`, on any server, takes the terminal: the one before it learns it was superseded, from the
        ring's wake-up here or from the log elsewhere."""
        live.watcher = screen
        live.detached_at = None
        live.changed.set()
        live.writer.event(("k", "watch"), ("s", screen))

    async def _watch(self, live: LiveTerminal, shell: Terminal) -> None:
        """Wait for the shell to end on its own, then record how."""
        code = await shell.wait()
        await self.end(live, Ended("exited", code) if code is not None else Ended("lost"))

    async def _write_log(self, live: LiveTerminal) -> None:
        """Copy the terminal's output and events to its log until its last write; if this server may no longer write,
        another server runs the terminal (or ended it): stop running it here."""
        if await live.writer.run() != "ok":
            await self._replaced(live)

    async def _take_input(self, live: LiveTerminal, after: str) -> None:
        """Apply what sockets on other servers queue for the terminal, in order, while it runs here."""
        key = self.store.queue_key(live.id)
        while live.ended is None:
            try:
                with self.streams.follow(key, after) as feed:
                    async for entry_id, fields in feed:
                        after = entry_id
                        await self._apply(live, fields)
                        if live.ended is not None:
                            return
            except FeedCut:
                if self.streams.closed:
                    return
                # Fell behind (a flood of keys): follow again from the last entry taken.

    async def _apply(self, live: LiveTerminal, fields: dict[str, str]) -> None:
        """One entry of the terminal's queue, from a socket on another server."""
        match fields.get("k"):  # TS: like a switch on the entry's kind
            case "keys":
                # Latin-1 back to the bytes the socket sent (`relay.py`).
                await self.type_into(live, fields.get("d", "").encode("latin-1"))
            case "size":
                try:
                    size = TerminalSize(cols=int(fields["c"]), rows=int(fields["r"]))
                except (KeyError, ValueError):
                    log.info("Ignoring a malformed resize of terminal %s", live.id)
                    return
                await self.resize(live, size)
            case "watch":
                self._watched_by(live, fields.get("s", ""))
            case "leave":
                self.left(live, fields.get("s", ""))
            case "close":
                await self.end(live, Ended("closed"))
            case kind:
                log.info("Ignoring a terminal queue entry of kind %r", kind)

    async def _claim(self, terminal_id: str, user_id: str) -> None:
        """Claim a terminal no server runs (`store.claim`), and on winning, connect to its shell and run it here."""
        try:
            claimed = await self.store.claim(terminal_id, user_id, server=self.server, lifetimes=self.lifetimes)
            # gone, ended (just now, when its shell died with its server), or another server runs it
            if not isinstance(claimed, int):
                return
            record = await self.store.load(terminal_id)
            if record is None:
                return
            queue_after = await self.store.queue_end(terminal_id)
        except RedisError as exc:
            # A socket waiting on it checks again soon.
            log.warning("Taking over terminal %s failed: %s", terminal_id, exc)
            return
        live = self._run(terminal_id, record, fence=claimed)
        try:
            found = await self.find(record.user_id, record.workspace_id)
            if not isinstance(found, Computer) or found.attach_shell is None:
                raise ComputerError(found.message if isinstance(found, NoComputer) else "No sandbox to reconnect to.")
            live.shell = await found.attach_shell(record.shell, live.feed)
        except (ComputerError, ToolError) as exc:
            log.info("Terminal %s's shell couldn't be reached to take it over: %s", terminal_id, exc)
            await self.end(live, Ended("lost"))
            return
        except Exception:
            log.exception("Taking over terminal %s failed", terminal_id)
            await self.end(live, Ended("lost"))
            return
        log.info("Took over terminal %s (fence %d)", terminal_id, claimed)
        self._start(live, queue_after=queue_after)
        live.feed(TAKEN_OVER)
        # Sockets on any server queue their `watch` again on seeing this, for this server.
        live.writer.event(("k", "adopted"))

    def _forget_take_over(self, terminal_id: str, task: asyncio.Task[None]) -> None:
        """A takeover finished: the next one starts afresh."""
        if self._taking_over.get(terminal_id) is task:
            del self._taking_over[terminal_id]

    async def _hand_off(self, live: LiveTerminal) -> None:
        """This server is stopping: leave the terminal's sandbox shell running for the next server that needs it."""
        live.ended = Ended("moved")
        live.ended_at = self.clock()
        live.changed.set()
        self._stop_taking_input(live)
        if live.shell is not None:
            await live.shell.detach()
        live.writer.hand_off()

    async def _replaced(self, live: LiveTerminal) -> None:
        """This server may no longer write for the terminal: another server took it over, or ended it. Stop running it
        here, leaving a shell another server took over running."""
        if live.ended is not None:
            return
        try:
            record = await self.store.load(live.id)
        except RedisError:
            record = None
        if record is not None and record.reason is None and record.shell:
            # Taken over elsewhere: this server's sockets reconnect, and find where it runs now.
            log.info("Terminal %s is run by another server now", live.id)
            live.ended = Ended("moved")
            live.ended_at = self.clock()
            live.changed.set()
            self._drop(live)
            if live.shell is not None:
                await live.shell.detach()
            return
        ended = ending(record.reason, record.code) if record is not None and record.reason else Ended("lost")
        log.info("Terminal %s ended elsewhere (%s)", live.id, ended.reason)
        live.ended = ended
        live.ended_at = self.clock()
        live.changed.set()
        self._drop(live)
        await self._release(live)
        if live.shell is not None and ended.reason != "exited":
            await live.shell.kill()

    def _stop_taking_input(self, live: LiveTerminal) -> None:
        """Stop reading the terminal's queue: nothing in it can reach the shell any more."""
        task = live.taking_input
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _release(self, live: LiveTerminal) -> None:
        """Give the terminal's slot back; if Redis fails, the slot lapses by itself (`SLOT_TTL_SECONDS`)."""
        try:
            await self.store.release(live.user_id, live.id)
        except Exception as exc:  # noqa: BLE001 — any Redis failure; the slot expires on its own
            log.warning("Releasing terminal %s's slot failed: %s", live.id, exc)

    def _drop(self, live: LiveTerminal) -> None:
        """Forget the terminal and cancel the tasks it owns (but not the one calling)."""
        if self._live.get(live.id) is live:
            del self._live[live.id]
        for task in list(live.tasks):
            if task is not asyncio.current_task():
                task.cancel()

    async def _sweep_forever(self) -> None:
        """Run `sweep` on a timer; short timers (tests) get a faster one."""
        while True:
            await asyncio.sleep(self.sweep_seconds)
            try:
                await self.sweep()
            except Exception:
                log.exception("Terminal sweep failed")


async def _keep_awake(shell: Terminal) -> None:
    """One ping; a failure only means the sandbox may stop sooner."""
    try:
        await shell.keep_awake()
    except ToolError as exc:
        log.warning("Keeping a terminal's sandbox awake failed: %s", exc)


def _ms(seconds: float) -> int:
    """Seconds as whole milliseconds, for Redis expiries."""
    return max(1, round(seconds * 1000))
