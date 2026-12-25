# ADR-037 — Worker service: runs queued in the `runs` table, taken with `SKIP LOCKED`, woken by a Redis doorbell

- **Status:** Accepted (change 1 built; change 2, the AWS worker service, built with scale-in protection: ADR-038); superseded in part by ADR-079 (a `running` row is stale after 90 s, not 30, and swept only once Redis no longer hears from its owner either); §4 and §10 superseded in part by ADR-084 (a person's run is taken before background runs queued less than 5 minutes before it; `OldestQueuedSeconds` counts people's runs only); §6 superseded in part by ADR-088 (an idle worker looks every 30 s, not 2 s, and people's and background runs ring separate doorbells)
- **Date:** 2026-12-04
- **Deciders:** project owner (asked for sensible defaults without questions; the defaults are recorded here)

## Context
ADR-022 step 61, the only step of Milestone D. Today the process that answers a
`POST …/messages` also drives the run it starts (`RunManager.start`, ADR-007,
ADR-029). An agent run can take minutes and holds model streams, tool calls,
MCP servers and sandboxes; an HTTP request takes milliseconds. One process doing
both means they can only scale together, and a deploy of the API is also a
deploy of every run.

ADR-029 already made a run's state shared: a `runs` row in Postgres says who
drives a run and when it last checked in, its events go to a Redis Stream per
session that every server can read, and stop/steer/follow-up requests reach the
driving server through its control Stream. ADR-029 ends with: *"a worker is a
task that owns runs and never serves HTTP … step 61 only adds the queue that
hands a run to a worker."* This ADR is that queue.

Requirements (from ADR-022 and the step's brief):

- A run survives a worker crashing mid-run as far as the user can tell: it is
  never left "running" forever, and it **never runs twice** (an agent run is not
  idempotent: it bills the model and its tools change files).
- Stop, steer and follow-up keep working, also while a run waits in the queue.
- Workers drain on `SIGTERM` like the API does today (ADR-030 §3).
- Events still reach the browser over SSE, with `Last-Event-ID` resume (ADR-028).
- A queue-depth metric, so workers can scale on it.
- One command still runs everything in dev.
- Our own small queue: no Celery, RQ, arq or other library that hides the loop.

How the reference designs do it:

- **CompanyOS** has a Postgres job queue (`apps/api/src/shared/job-queue.ts`,
  table `kortix.job_queue`): workers claim due rows with `FOR UPDATE SKIP LOCKED`
  and hold them for a visibility timeout (`locked_until`); a crashed worker's job
  becomes claimable again when it passes. Delivery is **at least once**, so
  "handlers must be idempotent". Every replica runs the worker loop
  (`replica/job-queue.ts`), which polls on an idle timer and is woken early when
  a slot frees. Its trigger polls use the same `SKIP LOCKED` claim fenced by a
  claim counter (`trigger-events/poll-store.ts`).
- **opencode** is one process. A session's turn is serialized by a run
  coordinator (`packages/core/src/session/run-coordinator.ts`): one fiber per
  session drains its inbox, and `wake()` is a doorbell that makes it drain again.
  The "turn in flight" claim is stored in SQLite so a crash is noticed on restart.
- **pi** is local-only; its `durable` package commits work before showing it and
  resumes cut-off work (our step 54).

## Decision
**In one line:** the `runs` row *is* the job. The API inserts it as `queued`;
a worker takes it with one `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED)`
that turns it `running` under its own name; a Redis list rings a doorbell so a
worker wakes at once. From there everything is ADR-029: heartbeat, sweep,
event Stream, control Stream.

### 1. Postgres, not Redis, holds the queue
The decision a queue must make atomically is "may this session start a run, and
who drives it". Postgres already makes it: the partial unique index (one active
run per session), the user row lock (the per-user cap, ADR-026), and the
heartbeat sweep. A Redis queue (a list or a Stream consumer group) would be a
second source of truth beside the `runs` row, written in a second step: a crash
between the two writes leaves a row with no job or a job with no row. With the
row as the job, enqueueing is one insert in the transaction that already claims
the slot.

`SKIP LOCKED` lets many workers take from one table without waiting on each
other: each sees only rows no one else has locked, so two workers never get the
same row. Supabase's session pooler (ADR-030 §5) supports it.

### 2. The row's life
`runs` gets three column changes (migration `add_run_queue`):

| column | change | meaning |
|---|---|---|
| `kind` | new, `text not null default 'continue'` | `continue` or `compact`: what the worker runs |
| `queued_at` | new, `timestamptz not null default now()` | queue order and the queue-age metric |
| `owner` | now nullable | null while queued |
| `started_at` | now nullable | set when a worker takes it |

Statuses: `queued → running → done | aborted | error | interrupted`, or
`queued → aborted` when stopped before a worker took it. "Active" now means
`queued` or `running`: the unique index `runs_one_active` and the cap index
`runs_active_by_user` cover both, so a queued run holds its session's slot and
counts against the user's cap. A new partial index `runs_queued (queued_at, id)
WHERE status = 'queued'` keeps the take query an index scan.

**There is no `prompt` kind.** The API saves the user's prompt to the transcript
when it enqueues, and the worker runs a `continue` on it. So the message is in
Postgres before anyone can take the run, the browser sees it at once (its
`message_end` is written to the Stream right away), and a reload while queued
still shows it. A run stopped while queued leaves the prompt saved, like a stop
before the reply today; the web app already offers Continue for that.

### 3. Enqueue (API)
`RunManager.enqueue(session, store, kind, prompt=…, refuse=…)`, one transaction:

1. Sweep stale runs of the session and the user (unchanged from ADR-029).
2. Lock the user row, check busy and the cap (`SessionBusyError` 409,
   `TooManyRunsError` 429, unchanged).
3. Insert the row as `queued`. It is not committed yet, so no worker sees it,
   but its unique-index entry already blocks any other claim on the session.
4. Load the transcript and run the route's check (`refuse`: "nothing to
   continue" / "nothing to compact", 422). It cannot change under us: no other
   run can start on the session now.
5. Save the prompt, if any.
6. Clear the session's Stream and write the run's opening entries: the first
   checkpoint, the prompt's `message_start`/`message_end` (a checkpoint), and a
   new `run_queued` event.
7. Commit, then ring the doorbell.

The Stream is written before the commit on purpose: after the commit a worker
may already be appending, and step 6 clears the Stream. If the commit fails, the
Stream holds a run no row knows; a watcher finds no active row and gets the
saved transcript, and the next run clears it.

Moving the 422 checks into this transaction also removes ADR-029's "claim, then
give the slot back" (`release`/`forget`): a refused run is rolled back, never
committed.

### 4. Take (worker)
```sql
UPDATE runs SET status = 'running', owner = :me, heartbeat_at = now(), started_at = now()
WHERE id = (SELECT id FROM runs WHERE status = 'queued'
            ORDER BY queued_at, id LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING id, session_id, user_id, kind
```
Oldest first. The worker then loads the transcript, builds the run's loop
(`worker.recipe_builder`: the session row, the user's provider key, their MCP
servers, the catalog and the sandbox vendor) and drives it exactly as the API
did before (`RunManager.start`). If building fails (the session was deleted, the
key was removed since the API checked it), the run ends as `error` with an
assistant error message saying why, so the user isn't left with a silent stop.

### 5. Delivery: at most once, failed clearly
CompanyOS's queue is at least once with idempotent handlers. An agent run is not
idempotent, so ours is **at most once once taken**:

- A `queued` row is taken by exactly one worker (`SKIP LOCKED` plus the
  conditional `UPDATE`). Until then it waits, however long; nothing is lost if
  every worker is down.
- A `running` row is leased by its owner's heartbeat (every 5 s, stale after
  30 s, ADR-029). A worker that crashes stops beating; any process's sweep ends
  the run as `interrupted`, appends the closing `agent_end` and the end marker,
  and the web app says "press Continue". It is **not** re-queued: re-running it
  would repeat tool calls and model spend. Resuming mid-run is step 54.
- A worker that was only paused (GC, network) and finds its row swept stops
  driving it at its next beat (ADR-029's fencing, unchanged), so a run never has
  two drivers.

### 6. The doorbell: a Redis list
`<prefix>runs:doorbell`. Enqueue does `LPUSH` (then `LTRIM` to 100 and
`EXPIRE`, so it can't grow); a worker with a free slot waits on `BLPOP` with a
timeout. Each ring wakes at most one worker, which takes a run and then tries
again before it waits, so a backlog drains back to back. A lost ring (Redis
failover, a worker that died holding it) only costs latency: the `BLPOP`
timeout, **2 s** (`AGENTSPACE_WORKER_POLL_SECONDS`), makes every idle worker
look at the table anyway. That is one indexed query per idle worker every 2 s.

Postgres `LISTEN/NOTIFY` would avoid Redis here, but each listener holds a
dedicated connection the Supabase pooler doesn't support (ADR-029), and Redis is
already required.

### 7. Stop, steer and follow-up on a queued run
- **Stop:** `UPDATE … SET status = 'aborted' WHERE id = :id AND status = 'queued'`.
  If a worker took it at that instant, the update waits for the row lock, then
  matches nothing, and the request goes to the new owner's control Stream as
  ADR-029 does for any running run. Either way the user gets 204 and an
  `agent_end` (`aborted`).
- **Steer / follow-up:** the message is saved to the transcript, under a
  `SELECT … FOR UPDATE` on the queued row (a worker's `SKIP LOCKED` passes over
  it meanwhile, and takes it on its next try), and its `message_end` goes to the
  Stream. The run hasn't had a turn yet, so both kinds mean the same thing: the
  model reads it in its first turn. The web app already removes a queued message
  from its list when its user `message_end` arrives. If the row is no longer
  queued, the request takes the running path.

### 8. Events over SSE: unchanged
The worker writes the session's Stream exactly as the API did; every API server
streams it (ADR-029). New: a `run_queued` event, and `queued` on `run_snapshot`,
so the browser can say what it is waiting for. The worker's first event is
`agent_start`, which ends the waiting. A stream of a queued run stays open:
"alive" now means the row is `queued` or `running`.

### 9. Workers and their drain
`agentspace.worker` is the worker: a loop that takes runs while it has a free
slot (**8** at once by default, `AGENTSPACE_WORKER_CONCURRENCY`; a run mostly
waits on the model, so one task holds several), plus the heartbeat, sweep and
control reader every `RunManager` runs.

- **Separate process:** `agentspace-worker` (a `[project.scripts]` entry), the
  same image as the API with another command (ADR-022: "a second Dockerfile
  entrypoint, same code"). Locally: `pnpm dev:worker`.
- **In the API process:** `AGENTSPACE_EMBEDDED_WORKER` (default **true**) runs
  the same worker inside the API. Dev stays one command (`pnpm dev:api`), the
  tests drive the real path, and production keeps working unchanged until
  change 2 sets it to false on the API service.
- **`SIGTERM`:** the worker first stops taking runs (queued ones stay for other
  workers), then lets its own runs finish for `AGENTSPACE_SHUTDOWN_GRACE_SECONDS`,
  then interrupts the rest: the same drain as ADR-030 §3. `Worker.close` stops
  the taking; leaving `services.open_services` runs `RunManager.shutdown`.

### 10. Queue depth for scaling
With `AGENTSPACE_WORKER_METRICS=cloudwatch` (off by default, so a dev terminal
stays quiet; on in `ecs.tf`), every worker logs, every **60 s**, one CloudWatch
Embedded Metric Format line
(a JSON log line with an `_aws` key; CloudWatch Logs turns it into metrics, no
SDK and no extra permission):

- `QueuedRuns`: rows `queued` now (the backlog).
- `OldestQueuedSeconds`: how long the oldest has waited. Alarm on it: it is what
  users feel, and it catches "no worker is running" that `QueuedRuns` alone
  wouldn't page on.
- `RunsInFlight` and `WorkerSlots`: this worker's load.

The scaling rule (change 2): target tracking on `QueuedRuns + RunsInFlight`
per worker slot, i.e. "backlog per worker". The API scales on requests (ALB
`RequestCountPerTarget`).

### 11. Two changes
1. **Code (this PR):** queue, worker, embedded mode, entrypoint, metrics,
   `run_queued` in the web app. Production behavior is unchanged: one API task
   with the embedded worker.
2. **AWS (next):** a `agentspace-worker` ECS service from the same image with
   `command = ["agentspace-worker"]`, `AGENTSPACE_EMBEDDED_WORKER=false` on the
   API service, the scaling policy and the alarm, and `deploy.sh` rolling both
   services. Separate because it can't be tested here and changes what the
   deploy does.

## Alternatives considered
- **A Redis Stream with a consumer group** (`XREADGROUP`, `XAUTOCLAIM` for a
  dead consumer's entries). Built-in pending lists, but it is at least once (a
  dead consumer's entry is re-delivered and would run twice), and it is a second
  record beside the `runs` row that must agree with it.
- **A Redis list (`BRPOPLPUSH` / `BLMOVE` into a processing list).** Same two
  problems, and its crash recovery is ours to write anyway.
- **A separate `jobs` table** (CompanyOS's shape). General, but a run already
  has a row with an owner and a heartbeat; a second table duplicates both.
- **Visibility timeout instead of a heartbeat** (CompanyOS's `locked_until`).
  Simpler, but a run longer than the timeout gets taken twice; ours renews.
- **Re-queue a crashed worker's run.** Replays tool calls and model spend. Step
  54 (durable runs) is the right way to continue.
- **Steer/follow-up on a queued run as a 409.** Simple, but under load a run
  can wait in the queue and the user would be told "no run" for one they can
  see waiting.
- **Celery / RQ / arq.** Ruled out by the brief, and each brings its own broker
  semantics we'd have to reconcile with the `runs` row.
- **A queue timeout** that fails runs waiting too long. With no worker, any
  timeout fails everyone's runs at once; the `OldestQueuedSeconds` alarm and
  Stop are the better answer for now.

## Consequences
- **Supersedes in part ADR-029:** the run is claimed by the API but driven by a
  worker; "claim, then release" becomes one enqueue transaction; "active" is
  `queued` or `running`. The heartbeat, sweep, event Stream and control Stream
  stand. ADR-007's "the server owns the run" now means "a worker owns the run".
- A run's start costs one doorbell ring and one indexed query; in the embedded
  mode that's well under a millisecond.
- The browser sees the prompt sooner (saved at enqueue), and a "waiting for a
  worker" line if a run waits more than a second.
- An MCP server's connections live in the worker that ran the session. An edit
  on the API (`PATCH /mcp-servers/{id}`) stops the API process's own
  connections only; a worker's close on their idle timeout (already true with
  several API tasks, ADR-029).
- Production needs change 2 before workers scale apart from the API.
- `shortcut:` none; the queue timeout above is a deliberate omission, revisit
  if the alarm fires in practice.

## Build notes
Change 1, built on `feat/worker-service`:

- **Where things are.** The queue is in `runs.py` (`enqueue`, `take`,
  `add_to_queued`, `abort_queued`, `queue_stats`); the doorbell in `run_log.py`
  (`ring`, `wait_for_ring`); the worker, its recipe builder, the metric record
  and the `agentspace-worker` command in `worker.py`. `services.py` opens what
  both the API and the worker need (database, Redis, runs, MCP, catalog,
  sandboxes, provider source) and runs the drain on exit; `main.py` only adds the
  routes and the embedded worker. Migration `b511bc1c7699_add_run_queue`.
- **4xx answers come from dependencies.** A route that streams SSE has sent its
  headers before its body runs, so the enqueue (busy 409, cap 429, nothing to do
  422) runs in `queue_prompt` / `queue_continue` / `queue_compact` in
  `api/sessions.py`. A first version raised them in the body and the client got a
  broken 200 stream.
- **The recipe's kinds are the row's kinds.** `PromptRun`, `ContinueRun` and
  `CompactRun` are gone: `run_recipe` takes `"continue" | "compact"`, the same
  `RunKind` the `runs` row stores. The trace's root input is the transcript's
  last user message, since the prompt is saved before the run starts.
- **Rollout safety.** `queued_at` and `kind` have server defaults, so the old
  API task, still running during a deploy, can keep inserting rows; the unique
  index covers `queued`, so its claims see queued runs as busy.
- **Test seam.** Tests swap fakes into the app's `Services` with
  `tests/fakes.py:use_fakes` (provider source, catalog, sandboxes), which the
  routes and the in-process worker both read; FastAPI `dependency_overrides`
  can't reach the worker.
- **Proof** (`tests/test_worker.py`), each seen red with its line broken: a take
  skips a row another worker has locked (`SKIP LOCKED` removed: it blocks); runs
  go oldest first; a queued stream stays open (alive = `queued` or `running`);
  stop and steer on a queued run; a full worker leaves the next run queued and a
  closing one drains; a missing key ends the run with a message. Also: a worker
  that dies mid-run leaves it `interrupted`, run once; two workers taking at
  once never overlap; the real `agentspace-worker` process takes a run and exits
  0 on `SIGTERM`.
- **Checked in the app** with the API's worker off: the prompt shows at once,
  then "Waiting for a free worker…" with Stop; `pnpm dev:worker` took the run and
  the reply streamed in. With the default embedded worker the line never shows.

Change 2, built on `feat/worker-service-aws`: the `agentspace-worker` ECS service, its scaling policy and alarm
(`infra/terraform/workers.tf`), the API's embedded worker off, and `deploy.sh` rolling the workers before the API.
It adds one decision this ADR didn't have, scale-in protection for busy workers, recorded in ADR-038.
