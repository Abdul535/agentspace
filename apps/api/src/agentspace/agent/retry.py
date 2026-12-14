"""When to try a failed model call again, and how long to wait first (ADR-049).

The adapter says whether a failure is passing (`ErrorEvent.retryable`, `retry_after`); this policy decides
whether there is budget left: at most `max_attempts` tries per model call, exponential backoff with equal
jitter, each wait capped, `Retry-After` honoured as a minimum up to a limit, and all waits for one call capped
together so a retry fits inside a worker's drain. After pi's `retryDelayMs` and opencode's `model-retry.ts`.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agentspace.ai.overflow import is_context_overflow
from agentspace.ai.provider import ErrorEvent


# TS: frozen=True makes it read-only, like `Readonly<{...}>`; fields with defaults are optional constructor args.
@dataclass(frozen=True)
class RetryPolicy:
    """How many times, and how patiently, one model call is tried again after a passing failure."""

    max_attempts: int = 4
    """Tries per model call, the first one included."""
    base_delay: float = 2
    """Seconds before the second try; each later wait doubles it."""
    max_delay: float = 30
    """The longest backoff between two tries."""
    max_retry_after: float = 60
    """The longest `Retry-After` we wait for; a provider asking for more gets a final error instead."""
    max_total_wait: float = 90
    """All waits for one model call together: below a worker's 100 s drain, so a stopping worker still finishes."""
    jitter: Callable[[], float] = random.random
    """A number in [0, 1) picking where in the upper half of the backoff a wait lands; a test pins it."""
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    """How a wait is spent; cancelling the run cancels it at once. A test passes one that returns at once."""

    def delay(self, error: ErrorEvent, *, attempt: int, waited: float) -> float | None:
        """Seconds to wait before trying again after try `attempt` failed with `error`; None when it is final."""
        # Overflow is compaction's to fix (ADR-009), even when a proxy sends it as a 5xx.
        if not error.retryable or is_context_overflow(error.message) or attempt >= self.max_attempts:
            return None
        backoff = min(self.base_delay * 2 ** (attempt - 1), self.max_delay)
        # Equal jitter: between half and all of the backoff, so runs hit by one outage don't retry in step.
        wait = backoff / 2 + backoff / 2 * self.jitter()
        if error.retry_after is not None:
            if error.retry_after > self.max_retry_after:
                return None
            wait = max(wait, error.retry_after)
        if waited + wait > self.max_total_wait:
            return None
        return wait

    def final_note(self, error: ErrorEvent, *, attempt: int) -> str | None:
        """What to add to a final error so the user knows retrying happened, or why it didn't; None if nothing."""
        if attempt > 1:
            return f"gave up after {attempt} tries"
        if error.retryable and error.retry_after is not None and error.retry_after > self.max_retry_after:
            return f"the provider asked to wait {round(error.retry_after)} s; try again then"
        return None
