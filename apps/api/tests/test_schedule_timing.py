"""When a schedule fires next (ADR-046 §2, §3): intervals keep their phase, cron follows the wall clock through DST;
each schedule starts at its own fixed moment after its time (ADR-084)."""

from datetime import UTC, datetime, timedelta

import pytest

from agentspace.schedules.timing import (
    MIN_MINUTES,
    SPREAD,
    Cron,
    Interval,
    ScheduleError,
    check,
    first_fire,
    next_fire,
    offset_seconds,
)


def utc(*args: int) -> datetime:
    """A UTC instant."""
    return datetime(*args, tzinfo=UTC)


def test_an_interval_first_fires_one_interval_after_it_is_made() -> None:
    assert first_fire(Interval(minutes=60), "UTC", utc(2026, 1, 1, 10, 7)) == utc(2026, 1, 1, 11, 7)


def test_a_missed_interval_fires_once_then_keeps_its_phase() -> None:
    # Due at 10:00 every 30 min; the server was down until 12:10: the next slot is 12:30, not 10:30.
    assert next_fire(Interval(minutes=30), "UTC", due=utc(2026, 1, 1, 10), now=utc(2026, 1, 1, 12, 10)) == utc(
        2026, 1, 1, 12, 30
    )


def test_an_interval_on_time_moves_by_one_interval() -> None:
    assert next_fire(Interval(minutes=30), "UTC", due=utc(2026, 1, 1, 10), now=utc(2026, 1, 1, 10)) == utc(
        2026, 1, 1, 10, 30
    )


def test_an_interval_counts_real_time_across_a_dst_change() -> None:
    # London springs forward at 01:00 UTC on 2026-03-29; an hourly interval still fires every 60 real minutes.
    due = utc(2026, 3, 29, 0, 30)
    assert next_fire(Interval(minutes=60), "Europe/London", due=due, now=due) == utc(2026, 3, 29, 1, 30)


def test_daily_cron_stays_at_nine_local_across_spring_forward() -> None:
    spec = Cron(expression="0 9 * * *")
    # 09:00 GMT is 09:00 UTC before the change, 09:00 BST is 08:00 UTC after it.
    before = next_fire(spec, "Europe/London", due=utc(2026, 3, 28, 9), now=utc(2026, 3, 28, 9))
    assert before == utc(2026, 3, 29, 8)


def test_a_cron_time_skipped_by_spring_forward_fires_once_when_the_gap_ends() -> None:
    spec = Cron(expression="30 1 * * *")
    # 01:30 doesn't exist in London on 2026-03-29: it fires at 02:00 BST (01:00 UTC), once.
    first = next_fire(spec, "Europe/London", due=utc(2026, 3, 28, 1, 30), now=utc(2026, 3, 28, 1, 30))
    assert first == utc(2026, 3, 29, 1)
    second = next_fire(spec, "Europe/London", due=first, now=first)
    assert second == utc(2026, 3, 30, 0, 30)


def test_a_cron_time_repeated_by_fall_back_fires_once() -> None:
    spec = Cron(expression="30 1 * * *")
    # 01:30 happens twice in London on 2026-10-25 (BST, then GMT): it fires the first time only.
    first = next_fire(spec, "Europe/London", due=utc(2026, 10, 24, 0, 30), now=utc(2026, 10, 24, 0, 30))
    assert first == utc(2026, 10, 25, 0, 30)
    assert next_fire(spec, "Europe/London", due=first, now=first) == utc(2026, 10, 26, 1, 30)


def test_a_missed_cron_fires_once_then_waits_for_its_next_slot() -> None:
    spec = Cron(expression="0 9 * * *")
    # Due on the 1st at 09:00; back up on the 4th at 10:00: the next slot is the 5th, not the 2nd.
    assert next_fire(spec, "UTC", due=utc(2026, 1, 1, 9), now=utc(2026, 1, 4, 10)) == utc(2026, 1, 5, 9)


def test_cron_reads_the_wall_clock_of_its_time_zone() -> None:
    assert first_fire(Cron(expression="0 9 * * *"), "America/New_York", utc(2026, 1, 1, 0)) == utc(2026, 1, 1, 14)


def test_the_next_fire_is_always_strictly_after_now() -> None:
    now = utc(2026, 1, 1, 9)
    assert first_fire(Cron(expression="0 9 * * *"), "UTC", now) == now + timedelta(days=1)


# TS: like `test.each([...])`: one test per pair.
@pytest.mark.parametrize(
    ("spec", "zone", "message"),
    [
        (Interval(minutes=4), "UTC", "at least 5 minutes"),
        (Interval(minutes=60 * 24 * 32), "UTC", "at most"),
        (Cron(expression="* * * * *"), "UTC", "more often than every 5 minutes"),
        (Cron(expression="0 9 * *"), "UTC", "five fields"),
        (Cron(expression="0 25 * * *"), "UTC", "isn't a valid cron"),
        (Cron(expression="0 0 31 2 *"), "UTC", "isn't a valid cron"),
        (Cron(expression="0 9 * * *"), "Mars/Olympus", "time zone"),
        (Cron(expression="0 9 * * * 2026"), "UTC", "five fields"),
    ],
)
def test_a_schedule_that_would_misfire_is_refused(spec: Interval | Cron, zone: str, message: str) -> None:
    with pytest.raises(ScheduleError, match=message):
        check(spec, zone, utc(2026, 1, 1))


def test_a_valid_schedule_passes_the_check() -> None:
    check(Cron(expression="*/5 * * * *"), "Asia/Karachi", utc(2026, 1, 1))
    check(Interval(minutes=5), "UTC", utc(2026, 1, 1))


def test_a_schedules_offset_comes_from_its_id_and_stays_inside_the_spread() -> None:
    offsets = [offset_seconds(f"schedule-{n}") for n in range(1000)]
    assert offsets == [offset_seconds(f"schedule-{n}") for n in range(1000)]
    assert all(0 <= offset < SPREAD.total_seconds() for offset in offsets)
    # Spread evenly: each of the five minutes gets about a fifth of them, so a 09:00 crowd starts a fifth at a time.
    per_minute = [sum(1 for offset in offsets if offset // 60 == minute) for minute in range(5)]
    assert all(150 < count < 250 for count in per_minute), per_minute


def test_the_spread_is_never_longer_than_the_shortest_gap_between_two_runs() -> None:
    # Longer, and a run could start after the time of the one that follows it.
    assert timedelta(minutes=MIN_MINUTES) >= SPREAD
