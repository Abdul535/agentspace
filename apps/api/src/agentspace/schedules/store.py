"""One user's schedules and their past fires (ADR-046); scoped to that user like `SessionStore` (ADR-025)."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import distinct_on
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.schedules.models import ScheduleFireRow, ScheduleRow, ScheduleStatus
from agentspace.schedules.scheduler import due_time, frequency_adapter
from agentspace.schedules.timing import Cron, Interval, check, first_fire, next_fire, offset_seconds
from agentspace.session.models import RunRow, RunStatus, SessionRow, UserRow, utcnow


def run_status(value: str | None) -> RunStatus | None:
    """A `runs.status` read from the database; only the statuses `RunStatus` names are ever written."""
    return cast(RunStatus | None, value)


class TooManySchedulesError(Exception):
    """The user already has as many schedules as they may."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.limit = limit


@dataclass(frozen=True)
class Fire:
    """A fire with the status of the run it queued, if any."""

    row: ScheduleFireRow
    run_status: RunStatus | None


@dataclass(frozen=True)
class Listed:
    """A schedule as the list shows it: with its session's title and its latest fire."""

    row: ScheduleRow
    session_title: str | None
    last_fire: Fire | None


class ScheduleStore:
    """Creates, lists, pauses, resumes and deletes one user's schedules. Every write commits."""

    def __init__(self, db: AsyncSession, user_id: str) -> None:
        self.db = db
        self.user_id = user_id

    async def now(self) -> datetime:
        """The database's clock, which the scheduler fires by."""
        return (await self.db.exec(select(func.now()))).one()

    async def create(
        self, session: SessionRow, *, name: str, prompt: str, frequency: Interval | Cron, timezone: str, limit: int
    ) -> ScheduleRow:
        """Save a schedule on the user's session. Raises `ScheduleError` (bad timing) or `TooManySchedulesError`."""
        now = await self.now()
        check(frequency, timezone, now)
        # Lines up this user's creates, so two tabs can't both take the last free place.
        await self.db.exec(select(UserRow).where(col(UserRow.id) == self.user_id).with_for_update())
        count = (
            await self.db.exec(
                select(func.count()).select_from(ScheduleRow).where(col(ScheduleRow.user_id) == self.user_id)
            )
        ).one()
        if count >= limit:
            await self.db.rollback()
            raise TooManySchedulesError(limit)
        # Its own moment after each of its times, fixed by its id for good (ADR-084).
        schedule_id = uuid.uuid4().hex
        offset = offset_seconds(schedule_id)
        row = ScheduleRow(
            id=schedule_id,
            user_id=self.user_id,
            session_id=session.id,
            name=name,
            prompt=prompt,
            frequency=frequency.model_dump(),
            timezone=timezone,
            next_fire_at=first_fire(frequency, timezone, now) + timedelta(seconds=offset),
            offset_seconds=offset,
            counting_from=now,
        )
        self.db.add(row)
        await self.db.commit()
        return row

    async def get(self, schedule_id: str) -> ScheduleRow | None:
        """The user's schedule with this id, or None, whether it doesn't exist or is someone else's."""
        result = await self.db.exec(
            select(ScheduleRow).where(col(ScheduleRow.id) == schedule_id, col(ScheduleRow.user_id) == self.user_id)
        )
        return result.first()

    async def list_all(self) -> list[Listed]:
        """The user's schedules, oldest first, each with its session's title and latest fire; three queries."""
        rows = await self.db.exec(
            select(ScheduleRow, SessionRow.title)
            .join(SessionRow, col(SessionRow.id) == col(ScheduleRow.session_id))
            .where(col(ScheduleRow.user_id) == self.user_id)
            .order_by(col(ScheduleRow.created_at), col(ScheduleRow.id))
        )
        schedules = list(rows.all())
        # The newest fire of each schedule: `DISTINCT ON` keeps the first row per schedule in this order.
        latest = await self.db.exec(
            select(ScheduleFireRow, RunRow.status)
            .join(RunRow, col(RunRow.id) == col(ScheduleFireRow.run_id), isouter=True)
            .where(col(ScheduleFireRow.user_id) == self.user_id)
            .order_by(col(ScheduleFireRow.schedule_id), col(ScheduleFireRow.due_at).desc())
            .ext(distinct_on(col(ScheduleFireRow.schedule_id)))
        )
        # TS: Object.fromEntries(latest.map(([fire, status]) => [fire.schedule_id, { fire, status }]))
        last = {fire.schedule_id: Fire(fire, run_status(status)) for fire, status in latest.all()}
        return [Listed(row, title, last.get(row.id)) for row, title in schedules]

    async def listed(self, row: ScheduleRow) -> Listed:
        """One schedule as the list shows it."""
        return next(item for item in await self.list_all() if item.row.id == row.id)

    async def set_status(self, row: ScheduleRow, status: ScheduleStatus) -> ScheduleRow:
        """Pause or resume. Resuming skips what fell due meanwhile and starts the failure count again."""
        # Locked, so a scheduler settling a fire on it waits rather than undoing this.
        locked = (await self.db.exec(select(ScheduleRow).where(col(ScheduleRow.id) == row.id).with_for_update())).one()
        if locked.status == status:
            await self.db.commit()
            return locked
        now = await self.now()
        if status == "active":
            frequency = frequency_adapter.validate_python(locked.frequency)
            # Its next time after now, at the same moment after it as before (ADR-084).
            following = next_fire(frequency, locked.timezone, due=due_time(locked), now=now)
            locked.next_fire_at = following + locked.offset
            locked.counting_from = now
        locked.status = status
        locked.pause_reason = None
        locked.updated_at = utcnow()
        self.db.add(locked)
        await self.db.commit()
        return locked

    async def delete(self, row: ScheduleRow) -> None:
        """Delete the schedule and its fires; runs it already queued go on."""
        await self.db.delete(row)
        await self.db.commit()

    async def fires(self, schedule_id: str, *, before: datetime | None, limit: int) -> list[Fire]:
        """The schedule's fires due before `before` (all if None), newest first, at most `limit`."""
        query = (
            select(ScheduleFireRow, RunRow.status)
            .join(RunRow, col(RunRow.id) == col(ScheduleFireRow.run_id), isouter=True)
            .where(col(ScheduleFireRow.schedule_id) == schedule_id, col(ScheduleFireRow.user_id) == self.user_id)
            .order_by(col(ScheduleFireRow.due_at).desc())
            .limit(limit)
        )
        if before is not None:
            query = query.where(col(ScheduleFireRow.due_at) < before)
        return [Fire(fire, run_status(status)) for fire, status in (await self.db.exec(query)).all()]
