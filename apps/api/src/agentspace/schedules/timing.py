"""When a schedule fires (ADR-046 §2, §3): an interval in real time, or a cron expression on a time zone's clock.

Pure functions of the schedule and "now", so every rule (missed slots, DST) is tested without a database.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cronsim import CronSim, CronSimError
from pydantic import BaseModel, Field

MIN_MINUTES = 5
"""The most often a schedule may fire: each fire is a paid model run."""
MAX_MINUTES = 60 * 24 * 31
"""The longest interval: a month."""
CHECKED_SLOTS = 50
"""How many upcoming cron slots are checked against `MIN_MINUTES`."""


class ScheduleError(ValueError):
    """The schedule can't be used as given; the message is safe to show the user."""


# TS: two zod objects joined by `z.discriminatedUnion("type", [...])`.
class Interval(BaseModel):
    """Every `minutes` of real elapsed time, whatever the wall clock does."""

    type: Literal["interval"] = "interval"
    minutes: int


class Cron(BaseModel):
    """A 5-field cron expression, read on the schedule's time zone's wall clock."""

    type: Literal["cron"] = "cron"
    expression: str = Field(max_length=200)


type Frequency = Annotated[Interval | Cron, Field(discriminator="type")]


def zone(name: str) -> ZoneInfo:
    """The IANA time zone, or a `ScheduleError` naming it."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ScheduleError(f"Unknown time zone: {name!r}.") from exc


def cron_after(expression: str, tz: str, after: datetime) -> datetime:
    """The cron's first slot strictly after `after`, in UTC; DST rules are cronsim's (see ADR-046 §2)."""
    try:
        slots = CronSim(expression, after.astimezone(zone(tz)))
        return next(slots).astimezone(UTC)
    except CronSimError as exc:
        raise ScheduleError(f"{expression!r} isn't a valid cron expression: {exc}.") from exc
    except StopIteration as exc:
        raise ScheduleError(f"{expression!r} never fires.") from exc


def first_fire(frequency: Interval | Cron, tz: str, now: datetime) -> datetime:
    """When a schedule made (or resumed) at `now` fires first."""
    # TS: `match` on classes is a switch over `instanceof` checks.
    match frequency:
        case Interval(minutes=minutes):
            return now + timedelta(minutes=minutes)
        case Cron(expression=expression):
            return cron_after(expression, tz, now)


def next_fire(frequency: Interval | Cron, tz: str, *, due: datetime, now: datetime) -> datetime:
    """The first slot strictly after `now`, for a schedule that was due at `due`: missed slots are skipped."""
    match frequency:
        case Interval(minutes=minutes):
            # Keep the phase: the slots are due + k·interval, so a late fire doesn't shift the ones after it.
            step = timedelta(minutes=minutes)
            missed = max(0, (now - due) // step)
            return due + (missed + 1) * step
        case Cron(expression=expression):
            return cron_after(expression, tz, max(due, now))


def check(frequency: Interval | Cron, tz: str, now: datetime) -> None:
    """Raise a `ScheduleError` if the schedule is malformed, never fires, or fires more often than allowed."""
    zone(tz)
    match frequency:
        case Interval(minutes=minutes):
            if minutes < MIN_MINUTES:
                raise ScheduleError(f"Run at least {MIN_MINUTES} minutes apart.")
            if minutes > MAX_MINUTES:
                raise ScheduleError(f"Run at most {MAX_MINUTES // (60 * 24)} days apart.")
        case Cron(expression=expression):
            if len(expression.split()) != 5:
                raise ScheduleError("A cron expression has five fields: minute hour day-of-month month day-of-week.")
            # Each slot after the last, so a burst (e.g. `0-4 9 * * *`) is caught as well as a steady pace.
            slot = cron_after(expression, tz, now)
            for _ in range(CHECKED_SLOTS):
                following = cron_after(expression, tz, slot)
                if following - slot < timedelta(minutes=MIN_MINUTES):
                    raise ScheduleError(f"This runs more often than every {MIN_MINUTES} minutes.")
                slot = following
