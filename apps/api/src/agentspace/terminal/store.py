"""What every API server shares about terminals, in Redis (ADR-062): one-use tickets and each user's open terminals.

A browser can't put an `Authorization` header on a WebSocket, so it trades its bearer token for a ticket over plain
HTTP first. A ticket lives `TICKET_TTL_SECONDS`, opens one socket (redeemed with `GETDEL`, so two servers can't
both take it) and names the user, the chat and the terminal it opens.

Each open terminal holds a slot in its user's sorted set, scored by when the slot expires. The server that runs
the terminal renews it while it lives; a crashed server's slots lapse on their own after `SLOT_TTL_SECONDS`.
"""

import re
import secrets
import time
from typing import Literal

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis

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

    def _ticket_key(self, token: str) -> str:
        """Where one ticket lives."""
        return f"{self._prefix}terminal:ticket:{token}"

    def _slots_key(self, user_id: str) -> str:
        """The user's open terminals."""
        return f"{self._prefix}terminal:slots:{user_id}"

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

    async def renew(self, slots: list[tuple[str, str]]) -> None:
        """Push back the expiry of these (user id, terminal id) slots, in one round trip."""
        if not slots:
            return
        expires = time.time() + SLOT_TTL_SECONDS
        # TS: `async with` is `await using`: the pipeline sends its commands when the block ends.
        async with self._redis.pipeline(transaction=False) as pipe:
            for user_id, terminal_id in slots:
                # XX: only renew a slot that is still there, so a released one isn't brought back.
                pipe.zadd(self._slots_key(user_id), {terminal_id: expires}, xx=True)
            await pipe.execute()

    async def release(self, user_id: str, terminal_id: str) -> None:
        """Give the terminal's slot back."""
        await self._redis.zrem(self._slots_key(user_id), terminal_id)
