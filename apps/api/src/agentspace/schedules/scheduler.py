"""The scheduler: every worker runs one; together they fire each due schedule exactly once (ADR-046 §1).

A tick claims due schedules with `FOR UPDATE SKIP LOCKED`, moves each one's `next_fire_at` on and records a
`firing` fire in the same transaction, then queues each prompt through `RunManager.enqueue`, the path a typed
prompt takes, and settles the fire as `queued`, `skipped` or `failed`.
"""

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import TypeAdapter
from sqlalchemy import delete, func, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.ai.messages import UserMessage
from agentspace.ai.providers import PROVIDER_LABELS, MissingApiKeyError, UnknownProviderError
from agentspace.encryption import SecretError
from agentspace.runs import RunManager, SessionBusyError, TooManyRunsError
from agentspace.schedules.models import FireOutcome, ScheduleFireRow, ScheduleRow
from agentspace.schedules.timing import Frequency, ScheduleError, next_fire
from agentspace.services import ProviderSource, Services
from agentspace.session.models import RunRow, utcnow
from agentspace.session.store import SessionStore

log = logging.getLogger(__name__)

# TS: like `z.discriminatedUnion(...).parse`: turns a stored `frequency` JSON back into `Interval | Cron`.
frequency_adapter: TypeAdapter[Frequency] = TypeAdapter(Frequency)

MAX_FAILURES = 3
"""Failures in a row (fires that failed or runs that ended in an error) before a schedule pauses itself."""
STUCK_AFTER = timedelta(minutes=5)
"""A fire still `firing` this long after its claim lost its scheduler (a crash) and is failed."""
KEPT_FIRES = 200
"""Each schedule's newest fires that are kept; older ones are deleted at claim time."""
BATCH = 20
"""Due schedules one tick claims; the rest wait for the next tick."""

STUCK = "The server stopped before this run could start."
UNEXPECTED = "Something went wrong starting this run; it will try again at the next time."
# Awaited inside a claim before it commits; tests use it to hold the claim open.
type ClaimHook = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class Claim:
    """A due time this scheduler claimed: the fire to settle and what to run."""

    fire_id: str
    schedule_id: str
    user_id: str
    session_id: str
    prompt: str


@dataclass(frozen=True)
class Result:
    """What came of a claim; `pause` pauses the schedule at once, since only the user can fix it."""

    outcome: FireOutcome
    detail: str | None = None
    run_id: str | None = None
    pause: bool = False


class Scheduler:
    """Claims due schedules and queues their prompts, on a timer; safe to run in every worker at once."""

    def __init__(
        self,
        db_factory: async_sessionmaker[AsyncSession],
        runs: RunManager,
        providers: ProviderSource,
        *,
        tick_seconds: float = 15.0,
    ) -> None:
        self.db_factory = db_factory
        self.runs = runs
        self.providers = providers
        self.tick_seconds = tick_seconds
        self.claimed: ClaimHook | None = None
        """Test hook: awaited inside the claim's transaction, with its rows locked, before it commits."""

    @classmethod
    def from_services(cls, services: Services) -> "Scheduler":
        """A scheduler on the process's services; it reads `services.providers` at each fire, so tests can swap it."""
        return cls(
            services.db_factory,
            services.runs,
            lambda db, user_id: services.providers(db, user_id),
            tick_seconds=services.settings.scheduler_tick_seconds,
        )

    async def serve(self, stopping: asyncio.Event) -> None:
        """Tick until `stopping` is set; a tick in progress finishes, so no claimed fire is left `firing`."""
        while not stopping.is_set():
            try:
                await self.tick()
            except Exception:
                # The database or Redis blinked: the next tick tries again; nothing claimed is lost by waiting.
                log.exception("A scheduler tick failed")
            # Jittered, so the workers' ticks spread out instead of all landing at once.
            delay = self.tick_seconds * random.uniform(0.8, 1.2)  # noqa: S311 (timing jitter, not security)
            # TS: `contextlib.suppress` swallows the timeout, like `.catch(() => {})` on a race with a timer.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), delay)

    async def tick(self) -> int:
        """Claim what is due and queue its runs; how many were fired (queued, skipped or failed)."""
        claims = await self.claim()
        for claim in claims:
            await self.fire(claim)
        return len(claims)

    async def claim(self) -> list[Claim]:
        """One transaction: fail stuck fires, lock due schedules other ticks haven't, move them on, record fires."""
        async with self.db_factory() as db:
            # The database's clock, so servers whose clocks disagree still agree on what is due.
            now: datetime = (await db.exec(select(func.now()))).one()
            await db.exec(
                update(ScheduleFireRow)
                .where(col(ScheduleFireRow.outcome) == "firing", col(ScheduleFireRow.fired_at) < now - STUCK_AFTER)
                .values(outcome="failed", detail=STUCK)
            )
            due = await db.exec(
                select(ScheduleRow)
                .where(col(ScheduleRow.status) == "active", col(ScheduleRow.next_fire_at) <= now)
                .order_by(col(ScheduleRow.next_fire_at))
                .limit(BATCH)
                # Another tick holding a row skips it rather than waiting, then finds it no longer due.
                .with_for_update(skip_locked=True)
            )
            rows = list(due.all())
            if self.claimed is not None:
                await self.claimed()
            claims = [claim for row in rows if (claim := await self.claim_one(db, row, now)) is not None]
            await db.commit()
        return claims

    async def claim_one(self, db: AsyncSession, row: ScheduleRow, now: datetime) -> Claim | None:
        """Move one locked, due schedule to its next slot and record the fire; None if it paused instead."""
        if reason := await failing(db, row):
            pause(db, row, reason)
            return None
        try:
            following = next_fire(
                frequency_adapter.validate_python(row.frequency), row.timezone, due=row.next_fire_at, now=now
            )
        except ScheduleError as exc:
            # Checked when it was made; only a time zone dropped from the system's database could get here.
            pause(db, row, f"Paused: {exc}")
            return None
        fire = ScheduleFireRow(schedule_id=row.id, user_id=row.user_id, due_at=row.next_fire_at, fired_at=now)
        row.next_fire_at = following
        db.add(row)
        db.add(fire)
        await prune(db, row.id)
        return Claim(fire.id, row.id, row.user_id, row.session_id, row.prompt)

    async def fire(self, claim: Claim) -> None:
        """Queue the claim's prompt on its session, then record what came of it on the fire."""
        try:
            result = await self.start(claim)
        except Exception:
            log.exception("Schedule %s couldn't queue its run (fire %s)", claim.schedule_id, claim.fire_id)
            result = Result("failed", UNEXPECTED)
        await self.settle(claim, result)

    async def start(self, claim: Claim) -> Result:
        """Check the session and the key, then queue the run the way a typed prompt is queued (ADR-037 §3)."""
        async with self.db_factory() as db:
            store = SessionStore(db, claim.user_id)
            session = await store.get(claim.session_id)
            # Deleted since the claim: the cascade took the schedule too, so there's nobody to tell.
            if session is None:
                return Result("failed", "The session no longer exists.")
            if session.archived_at is not None:
                return Result("failed", "Paused: the session was archived. Unarchive it, then resume.", pause=True)
            try:
                (await self.providers(db, claim.user_id))(session.provider)
            except (UnknownProviderError, MissingApiKeyError, SecretError) as exc:
                return Result("failed", key_problem(session.provider, exc))
            # On this same session, so a fire holds one connection, never two (ADR-074).
            try:
                queued = await self.runs.enqueue(session, store, "continue", prompt=UserMessage(content=claim.prompt))
            except SessionBusyError:
                return Result("skipped", "Skipped: the session was still running from before.")
            except TooManyRunsError as exc:
                return Result("skipped", f"Skipped: you already had {exc.limit} sessions running, the most at once.")
        return Result("queued", run_id=queued.run_id)

    async def settle(self, claim: Claim, result: Result) -> None:
        """Record the result on the fire; a failure may pause the schedule (ADR-046 §5)."""
        async with self.db_factory() as db:
            await db.exec(
                update(ScheduleFireRow)
                .where(col(ScheduleFireRow.id) == claim.fire_id)
                .values(outcome=result.outcome, detail=result.detail, run_id=result.run_id)
            )
            if result.outcome == "failed":
                # Locked, so a pause or resume from the user lands before or after this one, not inside it.
                row = (
                    await db.exec(select(ScheduleRow).where(col(ScheduleRow.id) == claim.schedule_id).with_for_update())
                ).first()
                if row is not None and row.status == "active":
                    reason = result.detail if result.pause else await failing(db, row)
                    if reason:
                        pause(db, row, reason)
            await db.commit()


def pause(db: AsyncSession, row: ScheduleRow, reason: str) -> None:
    """Pause the schedule itself, saying why; the caller commits."""
    log.info("Schedule %s paused: %s", row.id, reason)
    row.status = "paused"
    row.pause_reason = reason
    row.updated_at = utcnow()
    db.add(row)


async def failing(db: AsyncSession, row: ScheduleRow) -> str | None:
    """Why the schedule should pause, if its last `MAX_FAILURES` results since `counting_from` all failed."""
    # Skips are neither: a busy session says nothing about whether the schedule works.
    result = await db.exec(
        select(ScheduleFireRow.outcome, ScheduleFireRow.detail, RunRow.status)
        .join(RunRow, col(RunRow.id) == col(ScheduleFireRow.run_id), isouter=True)
        .where(
            col(ScheduleFireRow.schedule_id) == row.id,
            col(ScheduleFireRow.outcome).in_(("queued", "failed")),
            col(ScheduleFireRow.fired_at) >= row.counting_from,
        )
        .order_by(col(ScheduleFireRow.due_at).desc())
        .limit(MAX_FAILURES)
    )
    latest = result.all()
    if len(latest) < MAX_FAILURES:
        return None
    if not all(outcome == "failed" or status == "error" for outcome, _, status in latest):
        return None
    outcome, detail, _ = latest[0]
    why = detail if outcome == "failed" and detail else "the run ended with an error; open the session to see it."
    return f"Paused after {MAX_FAILURES} failed runs in a row. Latest: {why}"


async def prune(db: AsyncSession, schedule_id: str) -> None:
    """Delete the schedule's fires older than its newest `KEPT_FIRES`, so the history can't grow forever."""
    oldest_kept = (
        select(ScheduleFireRow.due_at)
        .where(col(ScheduleFireRow.schedule_id) == schedule_id)
        .order_by(col(ScheduleFireRow.due_at).desc())
        .offset(KEPT_FIRES - 1)
        .limit(1)
        .scalar_subquery()
    )
    await db.exec(
        delete(ScheduleFireRow).where(
            col(ScheduleFireRow.schedule_id) == schedule_id, col(ScheduleFireRow.due_at) < oldest_kept
        )
    )


def key_problem(provider: str, exc: Exception) -> str:
    """What to tell the user when a scheduled run can't get its provider."""
    label = PROVIDER_LABELS.get(provider, provider)
    match exc:
        case MissingApiKeyError():
            return f"Add your {label} API key in Settings → API keys."
        case SecretError():
            return f"Your saved {label} key can't be read any more. Add it again in Settings → API keys."
        case _:
            return str(exc)
