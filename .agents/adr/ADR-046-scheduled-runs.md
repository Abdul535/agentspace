# ADR-046 — Scheduled runs: a `schedules` row is claimed once per due time and fires through the run queue

- **Status:** Accepted; §1 and §3 superseded in part by ADR-084 (a tick fires everything due, 4 at a time; each schedule starts at its own moment up to 5 minutes after its time, and is late a minute after that)
- **Date:** 2026-12-14
- **Deciders:** project owner (skipped the prediction step; the defaults below are recorded for review)

## Context
ADR-014 step 45: start a prompt on a session on a timer ("every morning, check
X"), with a list of schedules and their past runs.

Constraints we already have:

- Runs are queued as `runs` rows and taken by workers with `SKIP LOCKED`
  (ADR-037). There can be many API tasks and many worker tasks; none of them is
  special, and any can be killed at any time.
- A session has at most one active run; a user at most `max_runs_per_user`
  (ADR-026). Every run is paid with the user's own key (ADR-026).
- A tool call that needs approval waits `approval_timeout_seconds` (10 min) for
  the user, then is denied (ADR-039).

How the reference designs do it:

- **opencode** (`packages/core/src/automation.ts`, `schema/src/automation.ts`):
  triggers `at`, `every` (a duration) and `cron`, each with an IANA `tz`. One
  process per database is the scheduler, elected with a lease row in SQLite.
  `next_due_at` on the row; after a run it moves to the first slot strictly
  after now, so **downtime runs once, late**, and an interval keeps its phase.
  Cron uses Effect's `Cron.next`, stepping past a repeated wall-clock hour so a
  DST fall-back never runs a slot twice. A run whose earlier prompt is still
  pending is **skipped**. Failures retry after 5 minutes; code actions **pause
  after 3 failures** with the reason in `last_output`. Pause/resume; resume
  skips what fell due while paused.
- **CompanyOS** (`trigger-events/poll-store.ts`, `shared/job-queue.ts`): no
  leader. Every replica claims due rows with `FOR UPDATE SKIP LOCKED`, bumping a
  `claim` counter and setting `locked_until`; only the current claim may settle.
  At-least-once, so handlers must be idempotent.

## Decision
**In one line:** a schedule is a row with `next_fire_at`. Every worker's
scheduler loop claims due rows with `FOR UPDATE SKIP LOCKED`, moves
`next_fire_at` to the next slot and records a `schedule_fires` row in the same
transaction, then queues the prompt with the ordinary `RunManager.enqueue`.

### 1. Who fires: every worker, exactly once per due time
No leader and no timer per schedule. Each worker (the embedded one in the API
in dev, `agentspace-worker` in production) runs a `Scheduler` loop that ticks
every **15 s** (with jitter). A tick is:

1. One transaction: `SELECT … FROM schedules WHERE status = 'active' AND
   next_fire_at <= now() ORDER BY next_fire_at LIMIT 20 FOR UPDATE SKIP LOCKED`;
   for each row, set `next_fire_at` to the following slot and insert a
   `schedule_fires` row (`outcome = 'firing'`, `due_at` = the old
   `next_fire_at`); commit.
2. For each fire: check the session and key, then `RunManager.enqueue(session,
   store, "continue", prompt=…)` — the same path as `POST …/messages`, so the
   cap, the busy check, the queue, the doorbell and the worker are all
   unchanged. Then settle the fire: `queued` (with its `run_id`), `skipped` or
   `failed`, with a reason.

Two schedulers at once: `SKIP LOCKED` hands each due row to one of them; once
the first commits, the row's `next_fire_at` is in the future, so it is no
longer due. A unique constraint on `(schedule_id, due_at)` is the backstop:
the same due time can't be recorded twice. "Now" is the database's clock, so
servers whose clocks disagree still agree on what is due.

The claim is committed **before** the enqueue, and no lock is held across it
(holding the schedule's row lock while `enqueue` writes on another connection
can deadlock with a cascade delete of the session). So a fire is **at most
once**, like a run (ADR-037 §5): a worker killed between the claim and the
enqueue leaves a `firing` row, which any tick marks `failed` ("the server
stopped before the run could start") after 5 minutes. Re-firing it could run a
prompt twice.

### 2. Schedule format: an interval or a cron expression, in a time zone
`frequency` is a tagged union:

- `{"type": "interval", "minutes": N}` — every N minutes (5 to 44,640, a
  month), measured in real elapsed time, so a DST change doesn't move it. The
  first fire is N minutes after creation; later ones keep that phase.
- `{"type": "cron", "expression": "0 9 * * 1-5"}` — a standard 5-field cron
  expression, read in `timezone` (an IANA name such as `Europe/London`,
  defaulting to the browser's). It may not fire more often than every 5
  minutes (checked over its next 50 slots).

The web app offers "every N minutes/hours", "every day at", "weekdays at" and
"custom cron"; the first is an interval, the rest compile to cron.

Cron is computed by `cronsim` (a small, tested library: writing DST-correct
cron ourselves is real work). Its DST rules, pinned by tests:
- **Spring forward**: a time that doesn't exist that day (01:30 in London on
  the last Sunday of March) fires once, when the gap ends (02:00 BST).
- **Fall back**: a time that happens twice (01:30 on the last Sunday of
  October) fires once, the first time. An expression with a wildcard hour
  (`*/30 * * * *`) fires in both hours, since both are real elapsed time.

### 3. Missed fires: catch up once
After downtime, a row whose `next_fire_at` passed long ago is simply due: it
fires **once**, and the next slot is the first one after now (the rest are
skipped, opencode's rule). The fire records `due_at` and `fired_at`; the UI
marks one fired more than a minute late as "late".

### 4. The session is already running: skip
If the session has a queued or running run, `enqueue` raises
`SessionBusyError` and the fire is `skipped` ("the session was still busy").
The same for a user at their run cap. Queuing it behind the current run would
pile prompts up after a long run; a skip is visible in the list and the next
slot comes soon. A skip is not a failure.

### 5. Limits and pausing on repeated failures
- At most **20 schedules per user** (`AGENTSPACE_MAX_SCHEDULES_PER_USER`),
  counted under the user's row lock so two tabs can't both take the last one.
- Prompt at most 10,000 characters, name at most 100.
- Every scheduled run counts against the user's run cap and is paid with their
  key (ADR-026), like a run they started.
- A fire **fails** when the key is missing or unreadable, the session is
  archived, or anything unexpected happens; a fired run **fails** when it ends
  as `error`. After **3 failures in a row** (skips don't count) the schedule
  pauses itself with the reason, e.g. "Paused after 3 failed runs: Add your
  OpenRouter API key…". An archived session pauses it at once: it needs the
  user. Checked when a fire settles (fire failures) and before the next fire
  (run failures). Resume clears the count.
- Pause/resume is `PATCH status`. Resume skips what fell due while paused.

### 6. Approval in an unattended run
Nothing new. A scheduled run that hits a tool needing approval waits like any
run: the sidebar shows the session waiting (ADR-039), and if nobody answers in
`approval_timeout_seconds` the call is denied and the model is told. "Always
allow" on the session covers scheduled runs too, which is how a user makes a
schedule run unattended.

### 7. Past runs link back to the session
`schedule_fires` keeps `run_id`; the list joins `runs` for the run's status
(`queued`, `running`, `done`, `error`, …). The prompt is saved to the session's
transcript by `enqueue`, so the run's reply is in the session; the UI links
each fire to the session. A session deleted (cascade) deletes its schedules
and their fires. Each schedule keeps its latest **200** fires; older ones are
deleted at claim time.

### 8. API
`GET/POST /schedules`, `PATCH/DELETE /schedules/{id}`, `GET
/schedules/{id}/fires?before=` (newest first, 20 a page, cursor on `due_at`).
Every route is scoped to the caller (ADR-025): another user's schedule is a 404.

## Alternatives considered
- **A leader (opencode's lease).** One process does all firing; simple to
  reason about, but leadership hand-over is a second mechanism to get right,
  and the `SKIP LOCKED` claim already gives exactly once without it.
- **Hold the row lock until the run is queued.** Truly atomic, but `enqueue`
  uses its own connection, and a cascade delete of the session waiting on our
  lock while our insert waits on its lock is a deadlock Postgres can't see.
- **Re-fire a fire stuck in `firing`.** At least once would run the prompt
  twice if the enqueue had in fact committed. A visible failure is safer.
- **Catch up every missed slot.** A day of downtime on an every-30-minutes
  schedule would queue 48 runs, each billing the user.
- **Queue the prompt as a follow-up of the current run.** Prompts pile up
  behind long runs and the user loses track of which one answered.
- **Our own cron parser.** DST, day-of-month/day-of-week `OR` rules and ranges
  are where hand-written cron breaks; `cronsim` is small and well tested.
- **pg_cron / a cloud scheduler (EventBridge).** Another system to run, and
  neither knows our per-user limits.

## Consequences
- A schedule fires within about 15 s of its time (the tick), later after
  downtime.
- Each worker runs one indexed query every 15 s for the scheduler; cheap at
  any number of workers.
- A crash between claim and enqueue loses that one fire (shown as failed).
- New dependency: `cronsim`.
- `shortcut:` the scheduled prompt shows in the transcript as an ordinary user
  message, not marked "from a schedule"; mark it when messages get metadata.

## Build notes
Built on `feat/scheduled-runs`:

- **Where things are.** Timing rules (pure, no database) in `schedules/timing.py`; tables in
  `schedules/models.py` (migration `a3b05e908833_add_schedules`); the claim, fire and settle in
  `schedules/scheduler.py`; one user's reads and writes in `schedules/store.py`; routes in
  `api/schedules.py`. The worker starts the scheduler (`Worker(scheduler=…)`) and awaits it on
  close instead of cancelling it, so a tick that claimed a fire finishes queueing it.
- **The prompt goes through `enqueue` unchanged.** No edit to `runs.py`: the busy check, the cap,
  the transcript save, the Stream and the doorbell are the typed prompt's.
- **Settings.** `AGENTSPACE_MAX_SCHEDULES_PER_USER` (20), `AGENTSPACE_SCHEDULER_TICK_SECONDS` (15).
- **Proof** (`tests/test_schedule_timing.py`, `tests/test_schedules.py`), the two marked seen red
  with their line removed: two schedulers ticking at once fire once (red without `SKIP LOCKED`: the
  second blocks); runs ending in errors pause it before the next fire (red without the streak
  check). Also: DST spring-forward and fall-back, missed slots keep the interval's phase, catch-up
  once and marked late, busy skip, no-key failures pause after 3, a success resets the streak,
  archived session pauses, deleted session (before and between claim and fire) starts nothing, a
  fire stuck `firing` is failed, the unique constraint, limits, pause/resume, paging past runs,
  and the embedded worker firing a schedule end to end.
- **Checked in the app** (local mode): empty state with "New schedule" off and the reason shown;
  the form showing the API's "more often than every 5 minutes"; a daily schedule made due fired by
  the embedded worker within a tick, its run's error ("Error (late)") in the list and past runs,
  linked to the session; pause and resume.
