"""HTTP routes for scheduled runs (ADR-046): create, list, pause or resume, delete, and page through past runs."""

from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator

from agentspace.api.deps import DBDep, SettingsDep, StoreDep, UserDep, refusal
from agentspace.schedules.models import FireOutcome, ScheduleRow, ScheduleStatus
from agentspace.schedules.scheduler import due_time, frequency_adapter
from agentspace.schedules.store import Fire, Listed, ScheduleStore, TooManySchedulesError
from agentspace.schedules.timing import Frequency, ScheduleError
from agentspace.session.models import RunStatus

router = APIRouter(prefix="/schedules", tags=["schedules"])

LATE_AFTER = timedelta(minutes=1)
"""A fire this long after its own moment (its time plus the schedule's offset) is shown as late: the servers were
down or busy."""
FIRES_PAGE = 20


def not_blank(value: str) -> str:
    """The text without surrounding whitespace; 422 if nothing is left."""
    if not value.strip():
        raise ValueError("can't be blank")
    return value.strip()


class ScheduleCreate(BaseModel):
    """A new schedule: what to send, to which session, and when."""

    session_id: str
    name: str = Field(min_length=1, max_length=100)
    prompt: str = Field(min_length=1, max_length=10_000)
    frequency: Frequency
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    """IANA name a cron expression is read in; the web app sends the browser's."""

    # TS: like zod's `.transform()` on these two fields: trims them and refuses all-whitespace.
    _trimmed = field_validator("name", "prompt")(not_blank)


class ScheduleUpdate(BaseModel):
    """Pause or resume a schedule."""

    status: ScheduleStatus


class FirePublic(BaseModel):
    """One time a schedule fired, and what came of it."""

    id: str
    due_at: datetime
    """The schedule's time it was for, as set (09:00)."""
    fired_at: datetime
    """When it started: its schedule's own moment, up to a few minutes after `due_at` (ADR-084), or later if late."""
    outcome: FireOutcome
    """`firing` (starting), `queued` (a run was started: see `run_status`), `skipped` or `failed` (see `detail`)."""
    detail: str | None
    run_id: str | None
    run_status: RunStatus | None
    """The run's status now; None if no run was started."""
    late: bool
    """Started over a minute after its schedule's own moment, e.g. after the servers were down."""


class SchedulePublic(BaseModel):
    """A schedule as the API returns it."""

    id: str
    session_id: str
    session_title: str | None
    name: str
    prompt: str
    frequency: Frequency
    timezone: str
    status: ScheduleStatus
    pause_reason: str | None
    """Why it paused itself; None when the user paused it."""
    next_due_at: datetime | None
    """The time its next run is for, as set (09:00); None while paused."""
    next_fire_at: datetime | None
    """When its next run starts: its own moment, up to a few minutes after `next_due_at` (ADR-084). None while
    paused."""
    created_at: datetime
    last_fire: FirePublic | None


class FirePage(BaseModel):
    """A page of a schedule's past runs, newest first."""

    fires: list[FirePublic]
    next_before: datetime | None
    """Pass as `before` for the next page; None on the last one."""


def fire_public(fire: Fire, schedule: ScheduleRow) -> FirePublic:
    """A fire of `schedule` as the API returns it."""
    row = fire.row
    return FirePublic(
        id=row.id,
        due_at=row.due_at,
        fired_at=row.fired_at,
        outcome=row.outcome,
        detail=row.detail,
        run_id=row.run_id,
        run_status=fire.run_status,
        late=row.fired_at - row.due_at > schedule.offset + LATE_AFTER,
    )


def public(listed: Listed) -> SchedulePublic:
    """A schedule as the API returns it."""
    row = listed.row
    active = row.status == "active"
    return SchedulePublic(
        id=row.id,
        session_id=row.session_id,
        session_title=listed.session_title,
        name=row.name,
        prompt=row.prompt,
        frequency=frequency_adapter.validate_python(row.frequency),
        timezone=row.timezone,
        status=row.status,
        pause_reason=row.pause_reason,
        next_due_at=due_time(row) if active else None,
        next_fire_at=row.next_fire_at if active else None,
        created_at=row.created_at,
        last_fire=fire_public(listed.last_fire, row) if listed.last_fire else None,
    )


def get_schedules(db: DBDep, user: UserDep) -> ScheduleStore:
    """The caller's schedule store: it only sees their schedules."""
    return ScheduleStore(db, user.id)


SchedulesDep = Annotated[ScheduleStore, Depends(get_schedules)]


async def get_schedule_row(schedule_id: str, schedules: SchedulesDep) -> ScheduleRow:
    """The caller's schedule named in the path, or a 404, also when it is someone else's."""
    row = await schedules.get(schedule_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Schedule {schedule_id} not found.")
    return row


ScheduleRowDep = Annotated[ScheduleRow, Depends(get_schedule_row)]


@router.get("")
async def list_schedules(schedules: SchedulesDep) -> list[SchedulePublic]:
    """The caller's schedules, oldest first, each with its next run and latest result."""
    return [public(listed) for listed in await schedules.list_all()]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_schedule(
    body: ScheduleCreate, schedules: SchedulesDep, store: StoreDep, settings: SettingsDep
) -> SchedulePublic:
    """Schedule a prompt on one of the caller's sessions. 404 for an unknown session, 422 for a bad time, 409 if
    the caller has as many as they may."""
    session = await store.get(body.session_id)
    if session is None or session.archived_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {body.session_id} not found.")
    if session.kind != "chat":
        # Its runs would all be refused (ADR-110 §8): say so now, not at every firing.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A group can't run on a schedule. Pick a chat.")
    try:
        row = await schedules.create(
            session,
            name=body.name,
            prompt=body.prompt,
            frequency=body.frequency,
            timezone=body.timezone,
            limit=settings.max_schedules_per_user,
        )
    except ScheduleError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except TooManySchedulesError as exc:
        detail = refusal(
            "too_many_schedules", f"You already have {exc.limit} schedules, the most you can keep. Delete one first."
        )
        raise HTTPException(status.HTTP_409_CONFLICT, detail) from exc
    return public(await schedules.listed(row))


@router.patch("/{schedule_id}")  # noqa: FAST003 (read by `ScheduleRowDep`)
async def update_schedule(body: ScheduleUpdate, row: ScheduleRowDep, schedules: SchedulesDep) -> SchedulePublic:
    """Pause or resume; resuming skips the times that passed while paused."""
    return public(await schedules.listed(await schedules.set_status(row, body.status)))


@router.delete("/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)  # noqa: FAST003 (read by `ScheduleRowDep`)
async def delete_schedule(row: ScheduleRowDep, schedules: SchedulesDep) -> None:
    """Delete the schedule and its history; a run it already started goes on."""
    await schedules.delete(row)


@router.get("/{schedule_id}/fires")  # noqa: FAST003 (read by `ScheduleRowDep`)
async def list_fires(
    row: ScheduleRowDep,
    schedules: SchedulesDep,
    before: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = FIRES_PAGE,
) -> FirePage:
    """The schedule's past runs, newest first; page with `before`."""
    # One extra row says whether another page follows.
    fires = await schedules.fires(row.id, before=before, limit=limit + 1)
    page = fires[:limit]
    more = len(fires) > limit
    return FirePage(fires=[fire_public(f, row) for f in page], next_before=page[-1].row.due_at if more else None)
