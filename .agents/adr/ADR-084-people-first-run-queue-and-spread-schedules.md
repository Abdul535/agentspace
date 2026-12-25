# ADR-084 — People's runs first: run priorities, background runs on a share of each worker, schedules spread out

- **Status:** Accepted; §3's one doorbell superseded by ADR-088 (a doorbell for each priority, and a worker whose
  background share is full hears only people's and wakes when one of its background runs ends)
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #10; the defaults are recorded here; supersedes in part ADR-037 §4 and
  §10 and ADR-046 §1 and §3)

## Context
A worker takes the oldest queued run, whatever it is (ADR-037 §4). Schedules bunch up at round times ("every day at
9:00", ADR-046), so at 9:00 hundreds of scheduled runs queue at once and fill every slot, and a prompt someone types
at 9:00:30 waits behind all of them. The scheduler was also slow to fire such a crowd: a tick claimed at most 20 due
schedules, fired them one after another and slept 15 s, so 500 schedules took 25 ticks, about six minutes, on one
worker.

Measured with a new load-test scenario, `schedule-burst` (500 schedules due at the same moment, each on its own
user's chat; one worker with production's 8 slots, its scheduler ticking every second; each scheduled reply streams
for 20 s; then 4 people send prompts for 60 s): the scheduler took 35.5 s to fire all 500, people sent 8 prompts and
none started within 30 s, and at the end 452 scheduled runs were still queued.

Runs come from a person's request (a prompt, continue, compact, undo, branch, a playbook: all through `queue_run`),
a schedule's fire (`Scheduler.start`) and a background task's result coming back (`TaskManager.deliver`, ADR-055).
Subagents are never queued: they run in their parent's worker slots, past its slot count if need be (ADR-052).

## Decision
**In one line:** a run is a person's or background; a worker takes a person's run ahead of any background run queued
less than 5 minutes before it, and lets background runs hold at most half its slots; each schedule starts at its own
fixed moment up to 5 minutes after its time; a scheduler tick fires everything due, 4 at a time.

### 1. Two priorities
`runs.priority` (`smallint`, `RunPriority`): **0, a person's**, someone is watching for it to start (everything
`queue_run` queues); **1, background**, nobody is (a schedule's prompt, a background task's result). A subagent's run
has its parent's priority. The column's server default is 0, so the code before this one, mid-deploy or after a
rollback, queues people's runs, which nearly all of its runs are; its workers take oldest first, as before.

### 2. Take: a background run counts as queued 5 minutes later
```sql
WITH person AS (SELECT id, queued_at, priority FROM runs WHERE status = 'queued' AND priority = 0
                ORDER BY queued_at, id LIMIT 1 FOR UPDATE SKIP LOCKED),
     background AS (... the same with priority = 1 ...)
UPDATE runs SET status = 'running', owner = :me, heartbeat_at = now(), started_at = now()
WHERE id = (SELECT id FROM (SELECT id, queued_at AS turn, priority FROM person
                            UNION ALL
                            SELECT id, queued_at + interval '5 minutes', priority FROM background) AS candidates
            ORDER BY turn, priority LIMIT 1)
  AND status = 'queued'
RETURNING id, session_id, user_id, kind, priority
```
Each head is one step down the index `runs_queued_by_priority (priority, queued_at, id) WHERE status = 'queued'`,
which replaces `runs_queued`, so a take costs two index probes at any queue length. A person's turn is when their run
was queued, a background run's 5 minutes after (`BACKGROUND_WAIT`); the earlier turn goes first, and a tie goes to the
person. A worker whose background share is full (§3) reads the person's head only. Both heads stay locked for the
take's few milliseconds, so another take at that moment passes over them: the order holds between takes, and only
roughly among takes at the same moment.

**Nothing waits for ever.** People: background runs hold at most their share of a worker's slots (§3), so the rest of
its slots only ever take people's runs. Background: a background run waits only for people's runs queued before its
turn, that is up to 5 minutes after it; everyone who types later queues behind it, and background runs go oldest
first among themselves. So it starts once the runs ahead of it have started and a slot of the background share is
free, however busy people keep the workers. 5 minutes is the spread of schedules set for the same time (§4), so
people typing during a 9:00 crowd go ahead of all of it.

### 3. Background runs hold at most a share of each worker's slots
`AGENTSPACE_WORKER_BACKGROUND_SHARE` (0.5): a worker drives at most `max(1, floor(slots × share))` background runs at
once, 4 of 8 (at least one, or a one-slot worker would never start one), their subagents counted. Once it holds that
many, a free slot takes only a person's run. A scheduled run's subagents may push background past its share, since
subagents never wait for a slot; what is past the share doesn't count against people's slots either: a worker takes a
person's run while its people's runs plus the background share are fewer than its slots. A share of 1 lets background
runs fill every slot.

There is one doorbell for both kinds. A worker with its share full that hears the ring of a background run takes
nothing; the run starts at another worker's next look, or at this one's once one of its background runs has ended,
within `AGENTSPACE_WORKER_POLL_SECONDS` (2 s). A person's ring is never wasted: a worker waiting on the doorbell has a
free slot, and a free slot can always take a person's run.

### 4. Each schedule starts at its own moment, up to 5 minutes after its time
`schedules.offset_seconds` (0 to 299; `SPREAD` is 5 minutes, `MIN_MINUTES`, the shortest gap a schedule may have):
the first 6 bytes of the SHA-256 of the schedule's id, modulo 300, set when it is made and never changed. A schedule
set for 9:00 always starts at, say, 9:03:12, and 500 set for 9:00 start spread over 9:00 to 9:05, about 100 a minute.
`next_fire_at` is the start (the time plus the offset), so the claim query and its index are unchanged. The migration
gives each existing schedule its offset, with the same sum in SQL, and moves its `next_fire_at` by it.

A fire still records `due_at`, now the time it was for (9:00), and `fired_at`, when it started. The time is worked
back from the start (`timing.due_of`): for an interval, the start minus the offset; for a cron expression, its first
slot after the start minus 5 minutes. Slots are at least 5 minutes apart, so a `next_fire_at` that the code before
this one set without the offset (mid-deploy, or after a rollback) reads as its own slot too, never an earlier one
that would run again. The claim moves a schedule to its next time whose start hasn't come yet. A fire is `late` when
it started more than a minute after its schedule's own moment (`due_at` + offset + 1 min).

The API adds `next_due_at` (the time of the next run; `null` while paused) beside `next_fire_at` (its start). The web
app says "around 9:00" for a schedule's next run, its last result and each past run, with the start on hover and
focus ("Starts at 09:03. Each schedule starts at its own moment, up to 5 minutes after its time, so schedules set for
the same time don't all start at once."); the form says so under the time.

### 5. A tick fires everything due, 4 at a time
A tick claims up to 20 due schedules in one transaction as before (`FOR UPDATE SKIP LOCKED`, committed before any
fire), fires them with at most 4 (`FIRE_AT_ONCE`) going at once, each on its own task and database connection
(ADR-074), and claims again while the batch came back full. A stopping worker fires what it claimed and leaves the
rest due. Several workers draining at once still fire each due time once: the claim's lock and the move of
`next_fire_at` are unchanged. The fire's insert gains `ON CONFLICT (schedule_id, due_at) DO NOTHING`: a due time
already recorded moves the schedule on without a second run, instead of failing every claim of the batch. A fire whose
outcome can't be recorded (the database blinked) no longer stops the rest of its batch; it stays `firing` and is
failed as stuck after 5 minutes.

### 6. Metrics and alarms
`OldestQueuedSeconds` now counts people's runs only, so its alarm (`runs-waiting`, over 60 s) still means "people
wait". A new `OldestBackgroundSeconds` covers background runs, with an alarm at 30 minutes (`background-runs-waiting`;
missing data isn't breaching, since `runs-waiting` already pages when no worker reports). `QueuedRuns` still counts
both, so the worker autoscaling (ADR-037 §10) adds workers for a background backlog too.

### 7. Fairness between users: not added
One account already holds at most 3 places in the queue: `max_runs_per_user` counts its queued and running runs,
refuses a prompt past it and skips a schedule's fire past it. Taking from the user served least recently would need a
per-user lookup in every take, or a table of users' turns, where a take is now two index probes. Revisit if one
account's 3 runs at a time ever hold others up.

## Alternatives considered
- **Strict priority, people always first** — simplest, but a steady flow of prompts would hold background runs back
  for ever.
- **A priority that grows with age** (`priority - age / k`) — the same idea, but the order is an expression no index
  serves, so every take would sort the whole queue. A fixed 5 minutes keeps the order a column the index holds.
- **Slots reserved for background runs**, which people can't use — background progress even while people fill the
  worker, but slots stay idle while people wait. The 5 minutes gives that progress without idle slots.
- **A queue table per kind** — two queues to keep, sweep and measure, for what one column and one index do.
- **A random offset, or one recomputed from the id each time** — random needs storing just the same; recomputing
  would move every schedule if the sum ever changed. Stored, from a hash of the id: spread evenly, and fixed.
- **Spreading inside the scheduler** (firing a crowd over the next minutes) — the app couldn't say when a schedule
  starts, and a worker restart would lose the plan.
- **A bigger batch per tick, or a shorter tick** — fires a crowd sooner, but it still queues ahead of people.

## Consequences
- `schedule-burst` again, same sizes: the scheduler fired all 500 in 3.4 s; people sent 24 prompts and all 24
  started, a worker taking each within 92 ms of the request (p50 75 ms); at the end 484 scheduled runs were queued,
  4 running and 12 done. Before: 35.5 s to fire; 0 of 8 prompts started within 30 s; 452 queued, 8 running, 40 done.
- Background runs use half of each worker's slots even when nobody types, so a backlog of them clears at half the
  rate per worker; it counts in the autoscaling metric, so workers are added for it.
  `AGENTSPACE_WORKER_BACKGROUND_SHARE=1` gives them every slot.
- A background run whose ring reached a worker with its share full may start up to 2 s later.
- A schedule starts up to 5 minutes after its time, always at the same moment; the app says "around".
- Tests: a person's run goes ahead of background runs until those have waited 5 minutes longer, and a people-only take
  leaves them queued (`test_worker.py`); with 500 schedules fired at once on a 4-slot worker, a typed prompt is
  running within 3 s while scheduled runs hold only 2 slots (`test_schedules.py`, seen red before); a tick fires
  everything due, 4 at a time, two schedulers draining together fire each once, a stopping one leaves the rest due, a
  due time already recorded moves on without a run, and a fire that can't be recorded leaves the rest of its batch
  going (all but the stopping one seen red: on the old scheduler, or with the new catch removed); offsets come from
  the id, stay inside 5 minutes and survive pause and resume; a cron start set without the offset fires once under its
  own time; schedules set for the same time start one by one; a scheduled run's subagent is background work and, past
  the share, leaves people their slots (`test_subagents.py`, seen red with the plain slot count). The migration ran
  up, down and up again on a database with a schedule set for 09:00, giving it the offset `offset_seconds` gives in
  Python.
