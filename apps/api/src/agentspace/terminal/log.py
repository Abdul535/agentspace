"""Copies one terminal's output and events into its log in Redis, in order, a round at a time (ADR-080).

The server running a terminal feeds every byte its shell prints into a `LogWriter`, beside its in-memory ring, so
sockets on other servers can follow the shell. Output that comes rarely (a keystroke's echo) goes out at once; output
that floods goes out at most every `ROUND_SECONDS`, and at most `LOG_BYTES_PER_SECOND`, so a busy shell costs at most
a few dozen writes a second.

A round that fails is sent again, the same pieces each time, after a growing pause: output written twice is skipped by
the store, so retrying is safe. What waits meanwhile is bounded: past `LOG_BYTES`, the oldest waiting output is
dropped, which leaves a gap in the log that a socket reading it reports as skipped output.
"""

import asyncio
import logging
import random
from collections import deque

from redis.exceptions import RedisError

from agentspace.terminal.store import (
    LOG_BYTES,
    LOG_ENTRY_BYTES,
    Event,
    Finish,
    HandOff,
    Lifetimes,
    Piece,
    TerminalStore,
    Write,
    Written,
)

log = logging.getLogger(__name__)

ROUND_SECONDS = 0.05
"""The least time between two rounds of writes while output keeps coming."""
LOG_BYTES_PER_SECOND = 256 * 1024
"""The most output one terminal writes to Redis a second: a flood (`cat` of a big file) costs no more, and what it
prints beyond that is dropped as it waits (`_bound`), so sockets reading the log show it as skipped."""
RETRY_SECONDS = (0.1, 5.0)
"""The pause after a failed round: the first one, and the most it doubles up to."""


class LogWriter:
    """Writes one terminal's output and events to its log for the server that runs it, until its last write."""

    def __init__(self, store: TerminalStore, terminal_id: str, fence: int, lifetimes: Lifetimes) -> None:
        """Writes as the holder of `fence`; nothing is sent until `run` runs."""
        self._store = store
        self._terminal_id = terminal_id
        self._fence = fence
        self._lifetimes = lifetimes
        # TS: a deque is an array built for queue use: `popleft()` is `shift()` without copying the rest.
        self._queued: deque[Write] = deque()
        """Writes waiting for the next round, in order."""
        self._output = bytearray()
        self._output_start = 0
        """Output after the last queued write, and its offset: grown in place, cut into log entries each round."""
        self._last: Write | None = None
        """The terminal's last write (its end or hand-off) once queued: nothing comes after it."""
        # TS: an Event is a flag a task can await: `set()` wakes the writer, `clear()` re-arms it.
        self._wake = asyncio.Event()

    def output(self, start: int, data: bytes) -> None:
        """The shell printed `data`, starting at byte offset `start`."""
        if self._last is not None or not data:
            return
        if not self._output:
            self._output_start = start
        self._output += data
        self._bound()
        self._wake.set()

    def event(self, *fields: tuple[str, str]) -> None:
        """Add an event to the log after the output so far, such as a socket taking the terminal."""
        self._queue(Event(fields))

    def finish(self, reason: str, code: int | None) -> None:
        """The terminal ended: its last write."""
        self._queue(Finish(reason, code))

    def hand_off(self) -> None:
        """This server stops running the terminal and leaves its shell for another: its last write."""
        self._queue(HandOff())

    async def run(self) -> Written:
        """Write rounds until the last write is in: `ok`; or what the store answered when this server may no longer
        write (`fenced`: another server runs the terminal or it is gone; `ended`: another server ended it)."""
        while True:
            await self._wake.wait()
            self._wake.clear()
            self._cut()
            batch = list(self._queued)
            self._queued.clear()
            if not batch:
                continue
            answers = await self._send(batch)
            for write, answer in zip(batch, answers, strict=True):
                # The end may come back `ended`: a round sent again after its answer was lost.
                if answer != "ok" and not (answer == "ended" and isinstance(write, Finish)):
                    return answer
            if batch[-1] is self._last:
                return "ok"
            # While output keeps coming, it waits for the next round and goes out with what comes meanwhile.
            sent = sum(len(write.data) for write in batch if isinstance(write, Piece))
            await asyncio.sleep(max(ROUND_SECONDS, sent / LOG_BYTES_PER_SECOND))

    def _queue(self, write: Write) -> None:
        """Queue `write` after the output so far; ignored after the last write."""
        if self._last is not None:
            return
        self._cut()
        self._queued.append(write)
        if isinstance(write, Finish | HandOff):
            self._last = write
        self._wake.set()

    def _cut(self) -> None:
        """Cut the output waiting into log entries, after the writes already queued."""
        for at in range(0, len(self._output), LOG_ENTRY_BYTES):
            piece = bytes(self._output[at : at + LOG_ENTRY_BYTES])
            self._queued.append(Piece(self._output_start + at, piece))
        self._output_start += len(self._output)
        self._output.clear()

    def _bound(self) -> None:
        """Keep at most `LOG_BYTES` of waiting output, the newest: the log would trim the rest anyway."""
        waiting = len(self._output) + sum(len(write.data) for write in self._queued if isinstance(write, Piece))
        extra = waiting - LOG_BYTES
        while extra > 0 and self._queued and isinstance(self._queued[0], Piece):
            dropped = self._queued.popleft()
            assert isinstance(dropped, Piece)
            extra -= len(dropped.data)
        if extra > 0:
            cut = min(extra, len(self._output))
            del self._output[:cut]
            self._output_start += cut

    async def _send(self, batch: list[Write]) -> list[Written]:
        """Send one round, again and again after a growing pause until Redis takes it; what each write found."""
        failures = 0
        while True:
            try:
                return await self._store.write(self._terminal_id, self._fence, batch, lifetimes=self._lifetimes)
            except RedisError as exc:
                failures += 1
                first, most = RETRY_SECONDS
                pause = min(first * 2 ** (failures - 1), most) * random.uniform(0.5, 1)
                log.warning(
                    "Writing terminal %s's output to Redis failed (%s); trying again in %.1fs",
                    self._terminal_id,
                    exc,
                    pause,
                )
                await asyncio.sleep(pause)
