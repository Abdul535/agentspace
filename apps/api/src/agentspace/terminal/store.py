"""What every API server shares about terminals, in Redis (ADR-062, ADR-080).

A browser can't put an `Authorization` header on a WebSocket, so it trades its bearer token for a ticket over plain
HTTP first. A ticket lives `TICKET_TTL_SECONDS`, opens one socket (redeemed with `GETDEL`, so two servers can't
both take it) and names the user, the chat and the terminal it opens.

Each open terminal holds a slot in its user's sorted set, scored by when the slot expires. The server that runs
the terminal renews it while it lives; a crashed server's slots lapse on their own after `SLOT_TTL_SECONDS`.

Each terminal has four keys, so any server can serve a socket for it (ADR-080):
- its record (a hash): whose it is, the name its sandbox gives its shell, how far its output got, how it ended, and
  the fence: a number that grows each time another server takes the terminal over;
- its lease: held by the one server that runs its shell, renewed every few seconds, gone when that server stops;
- its log (a Stream): the shell's output, each entry's id the byte offset where its bytes end (`<end>-0`), trimmed
  to the newest `LOG_BYTES`, with the terminal's events between them (`<end>-<n>`: a socket took it, it moved, it
  ended);
- its queue (a Stream): what sockets on other servers send the running server: keys, sizes, close.

Every write of the running server goes through one script (`RUN`) that checks its fence first, so a server another
one has replaced can't write any more: it learns it was replaced from the answer.
"""

import re
import secrets
import time
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.typing import EncodableT

# A ticket opens a socket within this long of being handed out.
TICKET_TTL_SECONDS = 60
# A slot lapses this long after its last renewal; the hub renews every few seconds.
SLOT_TTL_SECONDS = 90
# What a ticket looks like (`secrets.token_urlsafe(32)`); anything else is refused before Redis is asked.
TICKET_SHAPE = re.compile(r"[A-Za-z0-9_-]{40,64}")

# Drop lapsed slots, then take one if the user is under the cap. Atomic, so two servers can't both take the last
# one. A terminal that already holds a slot keeps it (a retry after a lost reply).
# KEYS[1] = the user's set; ARGV = now, ttl, cap, terminal id. Returns 1 when the slot is held, 0 at the cap.
TAKE_SLOT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
local expires = tonumber(ARGV[1]) + tonumber(ARGV[2])
if redis.call('ZSCORE', KEYS[1], ARGV[4]) then
  redis.call('ZADD', KEYS[1], expires, ARGV[4])
  return 1
end
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then
  return 0
end
redis.call('ZADD', KEYS[1], expires, ARGV[4])
redis.call('EXPIRE', KEYS[1], math.ceil(tonumber(ARGV[2]) * 2))
return 1
"""


# The newest output a terminal's log keeps, for a socket that comes back; older entries are trimmed.
LOG_BYTES = 256 * 1024
# The most output one log entry carries.
LOG_ENTRY_BYTES = 64 * 1024
# What a terminal's queue keeps at most; its server reads entries as they come, so only a flood reaches this.
QUEUE_LENGTH = 100

# Create a terminal's record and lease, unless it exists. KEYS: record, lease. ARGV: user, session, workspace,
# shell name, server, lease ms, live ms. Returns 1, or 0 when the terminal exists already.
CREATE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('HSET', KEYS[1], 'user', ARGV[1], 'session', ARGV[2], 'workspace', ARGV[3], 'shell', ARGV[4],
  'fence', 1, 'end', 0, 'seq', 0)
redis.call('PEXPIRE', KEYS[1], ARGV[7])
redis.call('SET', KEYS[2], ARGV[5] .. ':1', 'PX', ARGV[6])
return 1
"""

# The writes of the server running a terminal, in order, each only while its fence is still the terminal's and the
# terminal hasn't ended: renew its lease (and its slot), append output, add an event, end it, or hand it off. One call
# per round of writes, so a busy shell costs one command a round. KEYS: record, lease, log, queue, and for `renew` the
# user's slots. ARGV: the fence, lease ms, live ms, ended ms, the bytes the log keeps; then each operation's name and
# its arguments. Returns one answer per operation: `ok`, `fenced` (another server runs it, or it is gone) or `ended`.
RUN = """
local record, lease, log, queue, slots = KEYS[1], KEYS[2], KEYS[3], KEYS[4], KEYS[5]
local fence, lease_ms, live_ms, ended_ms, kept = ARGV[1], ARGV[2], ARGV[3], ARGV[4], tonumber(ARGV[5])
local sizes = {renew = 3, write = 2, note = -1, ['end'] = 2, hand_off = 0}
local answers = {}
local i = 6
while i <= #ARGV do
  local op = ARGV[i]
  local size = sizes[op]
  if size == nil then return redis.error_reply('unknown terminal operation ' .. op) end
  -- `note` says how many fields and values follow.
  if size < 0 then size = 1 + tonumber(ARGV[i + 1]) end
  local answer = 'ok'
  if redis.call('HGET', record, 'fence') ~= fence then
    answer = 'fenced'
  elseif redis.call('HEXISTS', record, 'ended') == 1 then
    answer = 'ended'
  elseif op == 'renew' then
    -- ARGV: the server, when the user's slot expires, the terminal's id
    redis.call('SET', lease, ARGV[i + 1] .. ':' .. fence, 'PX', lease_ms)
    redis.call('ZADD', slots, 'XX', ARGV[i + 2], ARGV[i + 3])
    redis.call('PEXPIRE', record, live_ms)
    redis.call('PEXPIRE', log, live_ms)
    redis.call('PEXPIRE', queue, live_ms)
  elseif op == 'write' then
    -- ARGV: the offset the bytes end at, the bytes. Written already (sent again after a lost answer): nothing to do.
    -- The bytes start after the previous entry's, or later when the writer dropped some (a gap).
    local stop = tonumber(ARGV[i + 1])
    if stop > tonumber(redis.call('HGET', record, 'end')) then
      redis.call('XADD', log, ARGV[i + 1] .. '-0', 'd', ARGV[i + 2])
      redis.call('HSET', record, 'end', ARGV[i + 1])
      if stop > kept then redis.call('XTRIM', log, 'MINID', (stop - kept) .. '-0') end
      redis.call('PEXPIRE', log, live_ms)
    end
  else
    -- An event, after the output so far.
    local id = redis.call('HGET', record, 'end') .. '-' .. redis.call('HINCRBY', record, 'seq', 1)
    if op == 'note' then
      -- ARGV: how many fields and values, then them
      redis.call('XADD', log, id, unpack(ARGV, i + 2, i + size))
      redis.call('PEXPIRE', log, live_ms)
    elseif op == 'end' then
      -- ARGV: the reason, the exit code ('' for none)
      redis.call('XADD', log, id, 'k', 'end', 'r', ARGV[i + 1], 'c', ARGV[i + 2])
      redis.call('HSET', record, 'ended', ARGV[i + 1], 'code', ARGV[i + 2])
      redis.call('DEL', lease, queue)
      redis.call('PEXPIRE', record, ended_ms)
      redis.call('PEXPIRE', log, ended_ms)
    else
      -- hand_off: the shell keeps running; the next server that needs it takes it over.
      redis.call('XADD', log, id, 'k', 'moved')
      redis.call('DEL', lease)
      redis.call('PEXPIRE', record, live_ms)
      redis.call('PEXPIRE', log, live_ms)
      redis.call('PEXPIRE', queue, live_ms)
    end
  end
  answers[#answers + 1] = answer
  i = i + 1 + size
end
return answers
"""

# Take over a terminal no server runs any more. KEYS: record, lease, log, queue, the user's slots. ARGV: server,
# lease ms, live ms, ended ms, terminal id. Returns the new fence; or `gone`, `ended`, `running` (a server holds
# its lease). A shell on its server's own machine (no shell name) died with that server: it is ended `orphaned`.
CLAIM = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 'gone' end
if redis.call('HEXISTS', KEYS[1], 'ended') == 1 then return 'ended' end
if redis.call('EXISTS', KEYS[2]) == 1 then return 'running' end
if redis.call('HGET', KEYS[1], 'shell') == '' then
  local id = redis.call('HGET', KEYS[1], 'end') .. '-' .. redis.call('HINCRBY', KEYS[1], 'seq', 1)
  redis.call('XADD', KEYS[3], id, 'k', 'end', 'r', 'orphaned', 'c', '')
  redis.call('HSET', KEYS[1], 'ended', 'orphaned', 'code', '')
  redis.call('DEL', KEYS[4])
  redis.call('ZREM', KEYS[5], ARGV[5])
  redis.call('PEXPIRE', KEYS[1], ARGV[4])
  redis.call('PEXPIRE', KEYS[3], ARGV[4])
  return 'ended'
end
local fence = redis.call('HINCRBY', KEYS[1], 'fence', 1)
redis.call('SET', KEYS[2], ARGV[1] .. ':' .. fence, 'PX', ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
redis.call('PEXPIRE', KEYS[3], ARGV[3])
redis.call('PEXPIRE', KEYS[4], ARGV[3])
return fence
"""

# Queue an entry for the server running a terminal, unless the terminal ended or is gone. KEYS: record, queue.
# ARGV: the queue's length, then the entry's fields and values. Returns 1 when queued. The queue lives as long as
# the record, so a socket typing into a terminal whose server died can't keep it alive.
SEND = """
if redis.call('HEXISTS', KEYS[1], 'ended') == 1 then return 0 end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then return 0 end
redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[1], '*', unpack(ARGV, 2))
redis.call('PEXPIRE', KEYS[2], ttl)
return 1
"""

# What a write of the running server found: done, another server runs the terminal (or it's gone), or it ended.
type Written = Literal["ok", "fenced", "ended"]
# What taking over a terminal found: the new fence, or why not.
type Claimed = int | Literal["gone", "ended", "running"]


# TS: @dataclass(frozen=True) writes the constructor from the fields; frozen is like Readonly<T>.
@dataclass(frozen=True)
class Lifetimes:
    """How long a terminal's keys live in Redis, in milliseconds."""

    lease_ms: int
    """The running server's lease: renewed every sweep, so it lapses this long after its server stopped."""
    live_ms: int
    """A live terminal's record, log and queue: past the lease by the reconnect window, so a browser that comes back
    after its server stopped still finds the terminal to take over."""
    ended_ms: int
    """An ended terminal's record and log: the reconnect window, so a socket that comes back learns how it ended."""


@dataclass(frozen=True)
class Record:
    """What every server knows about one terminal."""

    user_id: str
    session_id: str
    workspace_id: str
    shell: str
    """The sandbox's name for its shell, which any server can connect to again; empty for a shell on its server's own
    machine, which dies with that server."""
    end: int
    """The byte offset just past its newest logged output."""
    reason: str | None
    """How it ended; None while it lives."""
    code: int | None
    """The shell's exit code, when it exited."""
    running: bool
    """A server holds its lease: it runs the shell now."""


# TS: a Pydantic model is a zod schema and its type in one; `model_validate_json` is `schema.parse(JSON.parse(s))`.
class Ticket(BaseModel):
    """What one ticket lets its holder do: open a new terminal, or reattach to one, in one chat's workspace."""

    user_id: str
    session_id: str
    """The chat whose panel opened it."""
    workspace_id: str
    """The session whose workspace the shell runs in: the chat's own, or its parent's for a subagent (ADR-052)."""
    terminal_id: str
    mode: Literal["new", "resume"]
    cursor: int = 0
    """With `resume`, how many output bytes the browser already has; the rest is replayed."""
    cols: int
    rows: int


class TerminalStore:
    """Tickets and per-user terminal slots in Redis, under `prefix`."""

    def __init__(self, redis: Redis, prefix: str, *, max_per_user: int) -> None:
        """`redis` decodes responses to `str`; `max_per_user` is how many terminals a user may have open at once."""
        self._redis = redis
        self._prefix = prefix
        self.max_per_user = max_per_user
        self._take_slot = redis.register_script(TAKE_SLOT)
        self._create = redis.register_script(CREATE)
        self._run = redis.register_script(RUN)
        self._claim = redis.register_script(CLAIM)
        self._send = redis.register_script(SEND)

    def _ticket_key(self, token: str) -> str:
        """Where one ticket lives."""
        return f"{self._prefix}terminal:ticket:{token}"

    def _slots_key(self, user_id: str) -> str:
        """The user's open terminals."""
        return f"{self._prefix}terminal:slots:{user_id}"

    def _keys(self, terminal_id: str) -> list[str]:
        """A terminal's record, lease, log and queue."""
        base = f"{self._prefix}terminal:{terminal_id}"
        return [base, f"{base}:lease", self.log_key(terminal_id), self.queue_key(terminal_id)]

    def log_key(self, terminal_id: str) -> str:
        """The Stream of a terminal's output and events, which sockets follow."""
        return f"{self._prefix}terminal:{terminal_id}:log"

    def queue_key(self, terminal_id: str) -> str:
        """The Stream of what sockets on other servers send the server that runs a terminal."""
        return f"{self._prefix}terminal:{terminal_id}:queue"

    async def mint(self, ticket: Ticket) -> str:
        """A new random ticket for `ticket`, valid for `TICKET_TTL_SECONDS`."""
        token = secrets.token_urlsafe(32)
        await self._redis.set(self._ticket_key(token), ticket.model_dump_json(), ex=TICKET_TTL_SECONDS)
        return token

    async def redeem(self, token: str) -> Ticket | None:
        """The ticket's grant, once: None when it is malformed, expired, unknown or already used."""
        if not TICKET_SHAPE.fullmatch(token):
            return None
        raw = await self._redis.getdel(self._ticket_key(token))
        if raw is None:
            return None
        try:
            return Ticket.model_validate_json(raw)
        except ValidationError:
            # Written by an older or newer server with another shape: refuse rather than guess.
            return None

    async def count(self, user_id: str) -> int:
        """How many terminals the user has open now, on every server."""
        return await self._redis.zcount(self._slots_key(user_id), time.time(), "+inf")

    async def take_slot(self, user_id: str, terminal_id: str) -> bool:
        """Hold a slot for the terminal; False when the user is at the cap."""
        held = await self._take_slot(
            keys=[self._slots_key(user_id)],
            args=[time.time(), SLOT_TTL_SECONDS, self.max_per_user, terminal_id],
        )
        return held == 1

    async def release(self, user_id: str, terminal_id: str) -> None:
        """Give the terminal's slot back."""
        await self._redis.zrem(self._slots_key(user_id), terminal_id)

    async def create(self, ticket: Ticket, *, shell: str, server: str, lifetimes: Lifetimes) -> bool:
        """Record a new terminal, run by `server` (fence 1); False when its id is taken already."""
        created = await self._create(
            keys=self._keys(ticket.terminal_id)[:2],
            args=[
                ticket.user_id,
                ticket.session_id,
                ticket.workspace_id,
                shell,
                server,
                lifetimes.lease_ms,
                lifetimes.live_ms,
            ],
        )
        return created == 1

    async def discard(self, terminal_id: str) -> None:
        """Forget a terminal whose shell never started."""
        await self._redis.delete(*self._keys(terminal_id))

    async def load(self, terminal_id: str) -> Record | None:
        """What is known of the terminal; None when there is no such terminal (any more)."""
        record_key, lease_key = self._keys(terminal_id)[:2]
        # TS: `async with` is `await using`: the pipeline sends its commands in one round trip when the block ends.
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hgetall(record_key)
            pipe.exists(lease_key)
            fields, leased = await pipe.execute()
        if not fields:
            return None
        code = fields.get("code")
        return Record(
            user_id=fields["user"],
            session_id=fields["session"],
            workspace_id=fields["workspace"],
            shell=fields["shell"],
            end=int(fields["end"]),
            reason=fields.get("ended"),
            code=int(code) if code else None,
            running=leased == 1,
        )

    async def claim(self, terminal_id: str, user_id: str, *, server: str, lifetimes: Lifetimes) -> Claimed:
        """Take over a terminal whose server stopped (atomic: of two servers trying, one wins), or end it as
        `orphaned` when its shell died with that server; the new fence, or why not."""
        claimed = await self._claim(
            keys=[*self._keys(terminal_id), self._slots_key(user_id)],
            args=[server, lifetimes.lease_ms, lifetimes.live_ms, lifetimes.ended_ms, terminal_id],
        )
        # TS: cast is `claimed as Claimed`: the script returns one of these, which the type checker can't see.
        return cast(Claimed, claimed)

    async def renew(self, terminals: list[tuple[str, str, int]], *, server: str, lifetimes: Lifetimes) -> list[Written]:
        """Renew these (user id, terminal id, fence) terminals' leases and slots in one round trip; what each found."""
        if not terminals:
            return []
        expires = time.time() + SLOT_TTL_SECONDS
        async with self._redis.pipeline(transaction=False) as pipe:
            for user_id, terminal_id, fence in terminals:
                keys = [*self._keys(terminal_id), self._slots_key(user_id)]
                args = [*_header(fence, lifetimes), "renew", server, expires, terminal_id]
                await self._run(keys=keys, args=args, client=pipe)
            answers = await pipe.execute()
        return [cast(Written, answer[0]) for answer in answers]

    async def write(
        self, terminal_id: str, fence: int, writes: list["Write"], *, lifetimes: Lifetimes
    ) -> list[Written]:
        """Apply the running server's writes in order, in one call; what each found.

        Safe to repeat after a lost answer: output already written is skipped, events may be added twice.
        """
        args = [*_header(fence, lifetimes), *(part for each in writes for part in each.args())]
        return cast(list[Written], await self._run(keys=self._keys(terminal_id), args=args))

    async def send(self, terminal_id: str, fields: dict[str, str]) -> bool:
        """Queue `fields` for the server running the terminal; False when it ended or is gone."""
        record_key, _, _, queue_key = self._keys(terminal_id)
        flat = [part for pair in fields.items() for part in pair]
        return await self._send(keys=[record_key, queue_key], args=[QUEUE_LENGTH, *flat]) == 1

    async def queue_end(self, terminal_id: str) -> str:
        """The id of the newest entry in the terminal's queue, or `0-0`: a server taking it over reads after it, so
        keys typed for its old server are never typed again."""
        newest = cast(
            list[tuple[str, dict[str, str]]], await self._redis.xrevrange(self.queue_key(terminal_id), count=1)
        )
        return newest[0][0] if newest else "0-0"


def _header(fence: int, lifetimes: Lifetimes) -> list[EncodableT]:
    """The arguments every `RUN` call starts with."""
    return [fence, lifetimes.lease_ms, lifetimes.live_ms, lifetimes.ended_ms, LOG_BYTES]


@dataclass(frozen=True)
class Piece:
    """Output for the log: `data`, from byte offset `start` on."""

    start: int
    data: bytes

    def args(self) -> list[EncodableT]:
        """The `write` operation. Bytes go as Latin-1 text: one character per byte, any byte value, so they survive a
        client that decodes answers to text."""
        return ["write", self.start + len(self.data), self.data.decode("latin-1")]


@dataclass(frozen=True)
class Event:
    """An event for the log: a socket took the terminal (`watch`), it was taken over (`adopted`)."""

    fields: tuple[tuple[str, str], ...]

    def args(self) -> list[EncodableT]:
        """The `note` operation."""
        flat = [part for pair in self.fields for part in pair]
        return ["note", len(flat), *flat]


@dataclass(frozen=True)
class Finish:
    """The terminal ended: `reason`, and the shell's exit code if it exited."""

    reason: str
    code: int | None

    def args(self) -> list[EncodableT]:
        """The `end` operation."""
        return ["end", self.reason, "" if self.code is None else self.code]


@dataclass(frozen=True)
class HandOff:
    """This server is stopping and leaves the terminal's shell running, for another server to take over."""

    def args(self) -> list[EncodableT]:
        """The `hand_off` operation."""
        return ["hand_off"]


# One write of the server running a terminal.
type Write = Piece | Event | Finish | HandOff
