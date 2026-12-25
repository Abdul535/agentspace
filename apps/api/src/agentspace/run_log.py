"""Run events and control requests as Redis Streams, so any API server can serve any run (ADR-029).

Each session has one Stream for its run. Only the server driving the run writes to
it, through the run's `RunWriter`, and every SSE stream reads from it, so a client
can watch from any server and resume from the last entry id it saw. The writer joins
text and thinking pieces that come close together into one entry (ADR-078). Each
server also has a control Stream, where other servers leave stop, steer and
follow-up requests for the runs it drives. Two doorbell lists, one for people's runs
and one for background ones, wake an idle worker that can take the run just queued
(ADR-037, ADR-088). Streams are read live through the process's one `StreamHub` read
(ADR-075).
"""

import asyncio
import json
from collections.abc import AsyncGenerator, Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import TypeAdapter
from redis.asyncio import Redis
from redis.typing import EncodableT, FieldT

from agentspace.agent.events import AgentEvent, MessageUpdateEvent
from agentspace.ai.provider import TextDeltaEvent, ThinkingDeltaEvent
from agentspace.session.models import RunPriority
from agentspace.stream_hub import ENTRY_ID, Feed, StreamHub

REPLAY_SIZE = 10_000
"""Entries a session's Stream keeps at least; a client that missed more gets a snapshot instead."""
PIECE_SECONDS = 0.1
"""The most often a run writes its text and thinking pieces. A model sends a few characters every 10 to 30 ms, and an
entry for each made Redis commands grow with every token and every server watching (scaling to-do #6). 100 ms is about
where a wait starts to show (opencode batches its deltas at 100 ms too), and the web app fades each new word in one
after another, so a reply still streams smoothly. A piece after a quiet spell goes out at once: replies start as soon
as before."""
PIECE_BYTES = 2048
"""The most piece text (UTF-8) a run holds back before writing it, even within `PIECE_SECONDS`: a fast model or a
burst still streams in steps of 2 KB, and no entry grows big however fast the text comes."""
KEEP_SECONDS = 3600
"""How long a Stream outlives the run that wrote it, or the server that read it."""
KEEP_EVERY_SECONDS = 30.0
"""How often a quiet server pushes back its control Stream's expiry: once per 30 s, not per heartbeat, so an idle
server sends a few commands a minute (ADR-030 §6). A request renews it too."""
DOORBELL_SIZE = 100
"""Rings kept at most; more would wake no more workers than there are, so the rest are dropped."""
PAGE = 200
"""Entries read per round when looking back for a checkpoint."""

# TS: a TypeAdapter validates a type that isn't a model class, like `AgentEvent.parse(...)` on a zod union.
event_adapter: TypeAdapter[AgentEvent] = TypeAdapter(AgentEvent)

# "approve" carries an `Answer` as JSON, with the tool call it answers (ADR-039).
# `stop_task` names a background task (ADR-055) where the others name a run.
type ControlKind = Literal["abort", "steer", "follow_up", "approve", "stop_task"]


@dataclass(frozen=True)
class Entry:
    """One entry of a session's Stream: an event, a checkpoint, the end marker, or an event that is a checkpoint."""

    id: str
    run: str
    event: AgentEvent | None = None
    saved: int | None = None
    """Set on checkpoints: how many transcript messages were in Postgres once this entry was written."""
    pending: tuple[str, ...] = ()
    """On checkpoints: the tool calls still running."""
    end: bool = False
    """The run is over: nothing more comes for it."""

    @classmethod
    def parse(cls, entry_id: str, fields: dict[str, str]) -> "Entry":
        """An entry as Redis returns it (all strings) back into its parts."""
        # TS: `"x" in d` is `"x" in obj` / `d.has("x")`.
        return cls(
            id=entry_id,
            run=fields.get("run", ""),
            event=event_adapter.validate_json(fields["event"]) if "event" in fields else None,
            saved=int(fields["saved"]) if "saved" in fields else None,
            pending=tuple(json.loads(fields.get("pending", "[]"))),
            end="end" in fields,
        )


@dataclass(frozen=True)
class Control:
    """A request for a run, left in its server's control Stream by whichever server got it."""

    id: str
    run: str
    kind: ControlKind
    content: str


# Stream entries as the client returns them: `decode_responses=True` makes every value a `str`.
type StreamEntries = list[tuple[str, dict[str, str]]]

# One entry's fields as written: the run, then its event, a checkpoint's fields, or the end marker.
type Fields = dict[FieldT, EncodableT]

# The pieces a run holds back and joins: reply text and reasoning. Every other event is written as it comes.
type PieceKind = Literal["text_delta", "thinking_delta"]


def event_fields(run_id: str, event: AgentEvent, *, saved: int | None = None, pending: Sequence[str] = ()) -> Fields:
    """The fields of the entry for one of the run's events, a checkpoint too when `saved` is given."""
    fields: Fields = {"run": run_id, "event": event.model_dump_json()}
    if saved is not None:
        fields |= {"saved": str(saved), "pending": json.dumps(list(pending))}  # TS: Object.assign(fields, {...})
    return fields


def _read_failure(write: asyncio.Task[None]) -> None:
    """Read a finished write's error, if any, so asyncio doesn't warn it went unread: the run's next write raises it."""
    if not write.cancelled():
        write.exception()


class RunLog:
    """Reads and writes the run Streams of one app, under its key prefix."""

    def __init__(self, redis: Redis, prefix: str, *, hub: StreamHub, reader: Redis) -> None:
        """`redis` runs commands; `hub` follows Streams live; `reader` waits for the doorbell (it blocks, so it
        never shares a connection with a command)."""
        self.redis = redis
        self.prefix = prefix
        self.hub = hub
        self.reader = reader
        self.following: dict[str, set[Feed]] = {}
        """The feeds of this server's open streams, by run id, so `stop_following` can end those of a run."""

    def events_key(self, session_id: str) -> str:
        """The session's event Stream."""
        return f"{self.prefix}session:{session_id}:events"

    def control_key(self, owner: str) -> str:
        """The control Stream of the server `owner`."""
        return f"{self.prefix}server:{owner}:control"

    async def begin(self, session_id: str, run_id: str, saved: int) -> str:
        """Clear the session's Stream for a new run and write the run's first checkpoint; returns its entry id."""
        key = self.events_key(session_id)
        # TS: `async with` here is like `await using`: the pipeline is reset when the block ends.
        async with self.redis.pipeline(transaction=True) as pipe:
            # The earlier run is over (the `runs` row says so), so only this one's entries are kept from here.
            pipe.xtrim(key, maxlen=0, approximate=False)
            pipe.persist(key)
            pipe.xadd(key, {"run": run_id, "saved": str(saved), "pending": "[]"})
            *_, entry_id = await pipe.execute()
        return cast(str, entry_id)

    async def append(
        self, session_id: str, run_id: str, event: AgentEvent, *, saved: int | None = None, pending: Sequence[str] = ()
    ) -> str:
        """Add one event (a checkpoint too when `saved` is given); returns its entry id, the event's SSE id.

        For writes outside a run's own loop (queueing a prompt, say); the run's loop writes through its `writer`.
        """
        fields = event_fields(run_id, event, saved=saved, pending=pending)
        # `approximate` trims in whole blocks, which is much cheaper and keeps at least `REPLAY_SIZE`.
        entry_id = await self.redis.xadd(self.events_key(session_id), fields, maxlen=REPLAY_SIZE, approximate=True)
        return cast(str, entry_id)

    def writer(self, session_id: str, run_id: str) -> "RunWriter":
        """The writer of the run's events on the server driving it, which joins pieces that come close (ADR-078)."""
        return RunWriter(self, session_id, run_id)

    # TS: `*closing` gathers the arguments after `run_id` into a tuple, like a `...closing` rest parameter.
    async def end(self, session_id: str, run_id: str, *closing: AgentEvent | None) -> None:
        """Mark the run over after its last events, if any (None ones are skipped); the Stream then expires.

        The run's last pieces and a closing event the loop never sent itself, say: one transaction with the marker.
        """
        key = self.events_key(session_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            for event in closing:
                if event is not None:
                    pipe.xadd(key, event_fields(run_id, event), maxlen=REPLAY_SIZE, approximate=True)
            pipe.xadd(key, {"run": run_id, "end": "1"})
            pipe.expire(key, KEEP_SECONDS)
            await pipe.execute()

    async def run_of(self, session_id: str, entry_id: str) -> str | None:
        """The run whose entry `entry_id` is, while the session's Stream still holds it; None otherwise.

        Trimming only drops the oldest entries, so while it is there, every entry after it is too.
        """
        if not ENTRY_ID.fullmatch(entry_id):
            return None
        found = cast(StreamEntries, await self.redis.xrange(self.events_key(session_id), entry_id, entry_id))
        return found[0][1].get("run") if found else None

    async def last_id(self, session_id: str) -> str:
        """The id of the session's newest entry; `0-0` if the Stream is empty."""
        newest = cast(StreamEntries, await self.redis.xrevrange(self.events_key(session_id), count=1))
        return newest[0][0] if newest else "0-0"

    async def follow(self, session_id: str, run_id: str, after: str) -> AsyncGenerator[Entry]:
        """The run's events after entry `after`, as they are written, until its end marker.

        Read through the hub, so any number of streams share one Redis connection (ADR-075). Ends early once
        `stop_following` names the run (its end marker never made it to Redis: lost in a failover, say). Raises
        `FeedCut` if the reader fell too far behind or the server is shutting down: follow again from the last id.
        """
        with self.hub.follow(self.events_key(session_id), after) as feed:
            feeds = self.following.setdefault(run_id, set())
            feeds.add(feed)
            try:
                async for entry_id, fields in feed:
                    entry = Entry.parse(entry_id, fields)
                    # Another run's entry means a newer run cleared the Stream: ours is over too.
                    if entry.run != run_id or entry.end:
                        return
                    if entry.event is not None:
                        yield entry
            finally:
                feeds.discard(feed)
                if not feeds and self.following.get(run_id) is feeds:
                    del self.following[run_id]

    def followed(self) -> list[str]:
        """The runs this server's open streams follow."""
        return list(self.following)

    def stop_following(self, run_ids: Iterable[str]) -> None:
        """End the open streams of these runs, after the events they already have."""
        for run_id in run_ids:
            for feed in list(self.following.get(run_id, ())):
                feed.close()

    async def since_checkpoint(self, session_id: str, run_id: str) -> list[Entry]:
        """The run's newest checkpoint and every entry after it, oldest first.

        Starts with a non-checkpoint only if trimming dropped them all; empty if the Stream has nothing of the run.
        """
        key = self.events_key(session_id)
        newer: list[Entry] = []
        top = "+"
        while page := cast(StreamEntries, await self.redis.xrevrange(key, top, "-", count=PAGE)):
            for entry_id, fields in page:
                entry = Entry.parse(entry_id, fields)
                if entry.run != run_id:
                    return newer[::-1]  # TS: [...newer].reverse()
                newer.append(entry)
                if entry.saved is not None:
                    return newer[::-1]
            top = f"({page[-1][0]}"  # `(` makes the bound exclusive, so the next page starts below this one
        return newer[::-1]

    async def send(self, owner: str, run_id: str, kind: ControlKind, content: str = "") -> None:
        """Leave a request for the run in its server's control Stream."""
        key = self.control_key(owner)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.xadd(key, {"run": run_id, "kind": kind, "content": content})
            # If the server is gone, nobody reads it: it disappears with the server's last renewal.
            pipe.expire(key, KEEP_SECONDS)
            await pipe.execute()

    async def requests(self, owner: str, after: str) -> AsyncGenerator[Control]:
        """Requests for `owner`'s runs after entry `after`, as they are written, through the hub.

        Pushes back the Stream's expiry whenever it has been quiet for `KEEP_EVERY_SECONDS`. Raises `FeedCut` once
        the hub closes.
        """
        with self.hub.follow(self.control_key(owner), after) as feed:
            while True:
                try:
                    # A wait cut short by the timeout loses nothing: the feed hands the entry out next time.
                    async with asyncio.timeout(KEEP_EVERY_SECONDS):
                        entry_id, fields = await anext(feed)  # TS: `(await feed.next()).value`
                except TimeoutError:
                    await self.keep(owner)
                    continue
                except StopAsyncIteration:
                    return
                kind = cast(ControlKind, fields["kind"])
                yield Control(id=entry_id, run=fields["run"], kind=kind, content=fields["content"])

    def doorbell_key(self, priority: RunPriority) -> str:
        """The list a queued run of `priority` rings, so an idle worker takes it now, not at its next look (ADR-088)."""
        # People's runs keep the one key there was before (ADR-037 §6): an API and a worker from either side of a
        # deploy still hear each other's people at once.
        if priority == RunPriority.PERSON:
            return f"{self.prefix}runs:doorbell"
        return f"{self.prefix}runs:doorbell:background"

    async def ring(self, priority: RunPriority) -> None:
        """Wake one idle worker that can take a run of `priority`; a ring nobody hears only costs latency."""
        key = self.doorbell_key(priority)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.lpush(key, "1")
            pipe.ltrim(key, 0, DOORBELL_SIZE - 1)
            pipe.expire(key, KEEP_SECONDS)
            await pipe.execute()

    async def wait_for_ring(self, timeout_seconds: float, *, people_only: bool = False) -> bool:
        """Wait up to `timeout_seconds` for the ring of a run the worker can take, taking it; True if there was one.

        `people_only` (a worker whose background share is full, ADR-084) hears only people's rings, so it never takes
        a background run's ring away from a worker that could take that run.
        """
        keys = [self.doorbell_key(RunPriority.PERSON)]
        if not people_only:
            keys.append(self.doorbell_key(RunPriority.BACKGROUND))
        # One command however many keys: Redis pops the first key with a ring, people's first. On the blocking client,
        # as the wait holds its connection. Returns the popped [key, value], or None on timeout.
        return await self.reader.blpop(keys, timeout=timeout_seconds) is not None

    async def keep(self, owner: str) -> None:
        """Push back the expiry of `owner`'s control Stream; the server calls it while it is alive."""
        await self.redis.expire(self.control_key(owner), KEEP_SECONDS)

    def alive_key(self, owner: str) -> str:
        """Where the server `owner` says that it lives, until its word expires (ADR-079)."""
        return f"{self.prefix}server:{owner}:alive"

    async def mark_alive(self, owner: str, seconds: float) -> None:
        """Say that the server `owner` lives, for the next `seconds`; only that server says it."""
        # Its own key, not the control Stream's expiry: a stop sent to a dead server renews that one.
        await self.redis.set(self.alive_key(owner), "1", px=max(1, round(seconds * 1000)))

    async def still_alive(self, owners: Collection[str]) -> set[str]:
        """The servers among `owners` whose word that they live hasn't expired: one round trip for them all."""
        if not owners:
            return set()
        ordered = list(owners)
        words = await self.redis.mget([self.alive_key(owner) for owner in ordered])
        # TS: zip pairs the two lists by position (`strict`: same length or it raises); `{...}` builds a Set.
        return {owner for owner, word in zip(ordered, words, strict=True) if word is not None}

    async def mark_gone(self, owner: str) -> None:
        """Take back the server `owner`'s word that it lives: it has stopped, so its runs needn't wait for it."""
        await self.redis.delete(self.alive_key(owner))


class RunWriter:
    """Writes one run's events to its session's Stream, joining the text and thinking pieces that come close together.

    A piece goes out at once when no piece went out in the last `PIECE_SECONDS`. The ones after it are held back and
    joined, until `PIECE_SECONDS` after that write or `PIECE_BYTES` of them, whichever comes first. A piece of the
    other kind, any other event and the run's end write the held pieces first, in the same round trip. Only pieces of
    one kind with nothing between them are joined and nothing changes place, so a reader that appends pieces (the web
    app, a snapshot) sees the same reply in far fewer entries (ADR-078).

    Writes land in the order they were made: each waits for the one before it. A write goes on even if the run is
    cancelled meanwhile (Stop), so none is cut in half or overtaken by the run's end.
    """

    def __init__(self, log: RunLog, session_id: str, run_id: str) -> None:
        """A writer of the run `run_id`'s events to the Stream of session `session_id`."""
        self.log = log
        self.session_id = session_id
        self.run_id = run_id
        self._kind: PieceKind = "text_delta"
        self._held: list[str] = []
        """The pieces held back, oldest first, all of `_kind`."""
        self._held_bytes = 0
        self._last_out = float("-inf")
        """When pieces last went out, on the event loop's clock."""
        self._timer: asyncio.TimerHandle | None = None
        self._tail: asyncio.Task[None] | None = None
        """The newest write: the next one waits for it."""
        self._failed: Exception | None = None
        self._closed = False

    async def write(self, event: AgentEvent, *, saved: int | None = None, pending: Sequence[str] = ()) -> None:
        """Write the event (a checkpoint too when `saved` is given), after the pieces held back; a piece may be held.

        Raises the error of a write that failed, this one or an earlier one nobody waited for: the run then fails, as
        it would on any Redis error. Raises `RuntimeError` once the run has ended here.
        """
        if self._closed:
            raise RuntimeError(f"Run {self.run_id} has ended here: nothing more goes to its Stream.")
        if self._failed is not None:
            raise self._failed
        # TS: `match` on classes is a switch over `instanceof` checks; `as piece` names the matched part.
        match event:
            case MessageUpdateEvent(event=TextDeltaEvent() | ThinkingDeltaEvent() as piece) if saved is None:
                await self._hold(piece.type, piece.delta)
            case _:
                await self._wait(self._queue(event_fields(self.run_id, event, saved=saved, pending=pending)))

    async def end(self, closing: AgentEvent | None = None) -> None:
        """The run is over here: write the pieces held back, `closing` if given, and the end marker, in one
        transaction, after every write before them. Nothing is written after."""
        self._closed = True
        held = self._take()
        if self._tail is not None:
            await asyncio.wait([self._tail])  # TS: like `await Promise.allSettled([tail])`: done, whatever the outcome
        await self.log.end(self.session_id, self.run_id, held, closing)

    async def abandon(self) -> None:
        """The run was ended elsewhere (a sweep wrote its end marker): drop the pieces held back, write nothing more.

        Waits for the writes already on their way, so none is still going once the run is let go.
        """
        self._closed = True
        self._take()
        if self._tail is not None:
            await asyncio.wait([self._tail])

    async def _hold(self, kind: PieceKind, delta: str) -> None:
        """Hold the piece back with the ones before it, or write them all now when it is time."""
        queued: asyncio.Task[None] | None = None
        if self._held and kind != self._kind:
            # Another kind of piece starts another block: the held ones go first, never joined with it.
            queued = self._queue()
        self._kind = kind
        self._held.append(delta)
        self._held_bytes += len(delta.encode())
        loop = asyncio.get_running_loop()
        if self._held_bytes >= PIECE_BYTES or loop.time() - self._last_out >= PIECE_SECONDS:
            queued = self._queue()
        elif self._timer is None:
            # TS: like setTimeout, but at a time on the loop's clock: `PIECE_SECONDS` after pieces last went out.
            self._timer = loop.call_at(self._last_out + PIECE_SECONDS, self._on_timer)
        # Only a piece that queued a write waits, for that write (it lands after any before it): a slow Redis then slows
        # the model's stream down instead of piling writes up, as one write per piece did.
        if queued is not None:
            await self._wait(queued)

    def _on_timer(self) -> None:
        """`PIECE_SECONDS` since pieces last went out: write the ones held back since."""
        self._timer = None
        if self._held and not self._closed:
            self._queue()

    def _take(self) -> MessageUpdateEvent | None:
        """The pieces held back as one piece (None if there are none); the next ones are held afresh."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self._held:
            return None
        delta = "".join(self._held)
        self._held, self._held_bytes = [], 0
        self._last_out = asyncio.get_running_loop().time()
        piece = TextDeltaEvent(delta=delta) if self._kind == "text_delta" else ThinkingDeltaEvent(delta=delta)
        return MessageUpdateEvent(event=piece)

    def _queue(self, *events: Fields) -> asyncio.Task[None]:
        """Start one round trip: the pieces held back, taken now (later ones wait for the next), then `events`."""
        held = self._take()
        entries = [*([event_fields(self.run_id, held)] if held else []), *events]  # TS: `[...a, ...b]`
        task = asyncio.create_task(self._send(self._tail, entries), name=f"run-log:{self.run_id}")
        task.add_done_callback(_read_failure)  # TS: like `.finally(...)`, handed the finished task
        self._tail = task
        return task

    async def _send(self, previous: asyncio.Task[None] | None, entries: list[Fields]) -> None:
        """Write `entries` in one round trip once the write before has landed; fail if it, or one before, failed."""
        if previous is not None:
            await asyncio.wait([previous])
        if self._failed is not None:
            raise self._failed
        key = self.log.events_key(self.session_id)
        try:
            async with self.log.redis.pipeline(transaction=False) as pipe:
                for fields in entries:
                    # `approximate` trims in whole blocks, which is much cheaper and keeps at least `REPLAY_SIZE`.
                    pipe.xadd(key, fields, maxlen=REPLAY_SIZE, approximate=True)
                await pipe.execute()
        except Exception as exc:
            self._failed = exc
            raise

    async def _wait(self, write: asyncio.Task[None]) -> None:
        """Wait for a write to land; shielded, so cancelling the run (Stop) never cuts it in half."""
        await asyncio.shield(write)
