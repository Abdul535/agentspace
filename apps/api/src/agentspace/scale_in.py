"""Scale-in protection: a worker tells ECS "don't remove me" while it drives runs, and lifts it when idle (ADR-038).

When the worker service scales in, ECS stops tasks that aren't protected and leaves protected ones alone. So a
busy worker is never picked, and its runs aren't cut off after `stopTimeout` (120 s on Fargate). The flag expires
on its own (`PROTECTION_MINUTES`), so a stuck worker can't block scale-in or a deploy forever; a busy worker renews
it. Crashes and `SIGTERM` from anything else (a deploy, a manual stop) still go through the drain (ADR-030 §3).
"""

import asyncio
import logging
import os
import time
from collections.abc import Callable
from typing import Protocol

import httpx

log = logging.getLogger(__name__)

# How long one "protect me" lasts; a worker still busy renews it well before then.
PROTECTION_MINUTES = 60
RENEW_SECONDS = 15 * 60


class ProtectionError(Exception):
    """ECS's agent refused or failed to change this task's protection."""


# TS: like an interface — any class with these methods fits, no "implements" needed.
class ProtectionPort(Protocol):
    """Sets this task's scale-in protection; raises `ProtectionError` or `httpx.HTTPError` when it can't."""

    async def set_protection(self, enabled: bool, minutes: int) -> None: ...

    async def aclose(self) -> None: ...


class EcsAgent:
    """The ECS agent's task-protection endpoint, which ECS gives every task at `$ECS_AGENT_URI`."""

    def __init__(self, agent_uri: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.client = httpx.AsyncClient(base_url=agent_uri, timeout=5, transport=transport)

    async def set_protection(self, enabled: bool, minutes: int) -> None:
        """`PUT /task-protection/v1/state`; the agent answers 200 with `failure` or `error` when it didn't apply."""
        body: dict[str, object] = {"ProtectionEnabled": enabled}
        if enabled:
            body["ExpiresInMinutes"] = minutes
        response = await self.client.put("/task-protection/v1/state", json=body)
        try:
            answer = response.json()
        except ValueError as exc:
            raise ProtectionError(f"ECS agent answered {response.status_code} with no JSON") from exc
        # TS: `a or b` is like `a || b`: the first truthy one.
        problem = answer.get("failure") or answer.get("error")
        if response.is_error or problem or "protection" not in answer:
            raise ProtectionError(f"ECS agent answered {response.status_code}: {problem or answer}")

    async def aclose(self) -> None:
        """Close the HTTP connection pool."""
        await self.client.aclose()


class ScaleInGuard:
    """Keeps the task's protection matching "is this worker busy?", sending only changes and renewals."""

    def __init__(
        self,
        port: ProtectionPort,
        busy: Callable[[], bool],
        *,
        minutes: int = PROTECTION_MINUTES,
        renew_seconds: float = RENEW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.port = port
        self.busy = busy
        self.minutes = minutes
        self.renew_seconds = renew_seconds
        self.clock = clock
        # What ECS last accepted; None until the first call, and after a failure, so the next sync sends again.
        self.protected: bool | None = None
        self.sent_at = 0.0
        # One change at a time, so a "lift" racing a "protect" can't land last when the worker just got busy.
        self.lock = asyncio.Lock()

    async def sync(self) -> None:
        """Send busy → protected, idle → unprotected, if that changed or the protection is due for renewal.

        Never raises: a failed call is logged and retried on the next sync; meanwhile the drain still applies.
        """
        async with self.lock:
            # Read inside the lock: a sync waiting here sees what the one before it couldn't.
            want = self.busy()
            renew = want and self.clock() - self.sent_at >= self.renew_seconds
            if want == self.protected and not renew:
                return
            try:
                await self.port.set_protection(want, self.minutes)
            except (ProtectionError, httpx.HTTPError) as exc:
                self.protected = None
                log.warning("Setting scale-in protection to %s failed: %s", want, exc)
                return
            self.protected = want
            self.sent_at = self.clock()
            log.info("Scale-in protection %s", "on" if want else "off")

    async def aclose(self) -> None:
        """Close the port. Protection is left as it is: a stopping task is past caring, and it expires anyway."""
        await self.port.aclose()


def from_environment(enabled: bool, busy: Callable[[], bool]) -> ScaleInGuard | None:
    """The production guard when protection is on; it needs `ECS_AGENT_URI`, which only ECS sets."""
    if not enabled:
        return None
    agent_uri = os.environ.get("ECS_AGENT_URI")
    if not agent_uri:
        raise RuntimeError(
            "AGENTSPACE_WORKER_SCALE_IN_PROTECTION is on but ECS_AGENT_URI is not set: it only works in an ECS task"
        )
    return ScaleInGuard(EcsAgent(agent_uri), busy)
