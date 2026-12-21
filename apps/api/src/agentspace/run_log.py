"""Run events and control requests as Redis Streams, so any API server can serve any run (ADR-029).

Each session has one Stream for its run. Only the server driving the run writes to
it, and every SSE stream reads from it, so a client can watch from any server and
resume from the last entry id it saw. Each server also has a control Stream, where
other servers leave stop, steer and follow-up requests for the runs it drives. A
doorbell list wakes an idle worker when a run is queued (ADR-037). Streams are read
live through the process's one `StreamHub` read (ADR-075).
"""

import asyncio
import json
from collections.abc import AsyncGenerator, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import TypeAdapter
from redis.asyncio import Redis
from redis.typing import EncodableT, FieldT

from agentspace.agent.events import AgentEvent
from agentspace.stream_hub import ENTRY_ID, Feed, StreamHub

REPLAY_SIZE = 10_000
"""Entries a session's Stream keeps at least; a client that missed more gets a snapshot instead."""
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
        """Add one event (a checkpoint too when `saved` is given); returns its entry id, the event's SSE id."""
        fields: dict[FieldT, EncodableT] = {"run": run_id, "event": event.model_dump_json()}
        if saved is not None:
            fields |= {"saved": str(saved), "pending": json.dumps(list(pending))}  # TS: Object.assign(fields, {...})
        # `approximate` trims in whole blocks, which is much cheaper and keeps at least `REPLAY_SIZE`.
        entry_id = await self.redis.xadd(self.events_key(session_id), fields, maxlen=REPLAY_SIZE, approximate=True)
        return cast(str, entry_id)

    async def end(self, session_id: str, run_id: str, closing: AgentEvent | None = None) -> None:
        """Mark the run over, after a closing event if the loop never sent its own; the Stream then expires."""
        key = self.events_key(session_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            if closing is not None:
                closing_fields: dict[FieldT, EncodableT] = {"run": run_id, "event": closing.model_dump_json()}
                pipe.xadd(key, closing_fields, maxlen=REPLAY_SIZE, approximate=True)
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

    def doorbell_key(self) -> str:
        """The list a queued run rings, so an idle worker takes it now instead of at its next look (ADR-037 §6)."""
        return f"{self.prefix}runs:doorbell"

    async def ring(self) -> None:
        """Wake one idle worker; a ring nobody hears only costs latency, as idle workers look anyway."""
        key = self.doorbell_key()
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.lpush(key, "1")
            pipe.ltrim(key, 0, DOORBELL_SIZE - 1)
            pipe.expire(key, KEEP_SECONDS)
            await pipe.execute()

    async def wait_for_ring(self, timeout_seconds: float) -> bool:
        """Wait up to `timeout_seconds` for a ring, taking it; True if there was one."""
        # On the blocking client: the wait holds its connection. Returns the popped [key, value], or None on timeout.
        return await self.reader.blpop([self.doorbell_key()], timeout=timeout_seconds) is not None

    async def keep(self, owner: str) -> None:
        """Push back the expiry of `owner`'s control Stream; the server calls it while it is alive."""
        await self.redis.expire(self.control_key(owner), KEEP_SECONDS)
