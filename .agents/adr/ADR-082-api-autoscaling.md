# ADR-082 — The API runs 2 to `api_max` tasks, scaled on CPU and open streams

- **Status:** Accepted; §7 superseded in part by ADR-087 (each API process also opens the rate limiter's own 4 Redis
  connections: 8 at most)
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #3; the targets and the measurements behind them are recorded here)

## Context
Production ran the API as one task: one uvicorn process on 0.5 vCPU and 1 GB (ADR-030 §1), with no autoscaling, and
every deploy set it back to one (`deploy.sh`, `--desired-count 1`). With one task, a crash or a stuck deploy stops the
API for everyone until ECS starts another (a minute or two), and the streams it held have nowhere to resume meanwhile.
A busy task gets no help.

ADR-030 §1 kept one task because a session's files were on the task's disk. Since then any server can drive, watch,
steer and stop any run (ADR-029, ADR-037, ADR-075), a terminal reattaches on any server (ADR-080), every task's
database connections are counted (ADR-081), and files live in a sandbox per session when sandboxes are on (ADR-035).
Without sandboxes, files were already split between the API and the worker tasks once runs moved to workers (ADR-037).

Two things still stood in the way:

- **The load balancer can't see streams.** A chat stream or a terminal is one request to the ALB however long it stays
  open, so its request count per target says nothing about a task holding hundreds of them.
- **The connection budget had room for 2 API tasks.** ADR-081 counted every task's heartbeat connection on the
  session pooler (Pool Size 15): beside 4 workers, `2 × (api_max + 4) + 2 ≤ 15` stops at `api_max = 2`.

Measured locally (`apps/api/loadtest`, fake model, M4 Pro, one API process and one worker, code 68a872e):

- `burst-send` 32 replies streaming at once: the API at ~8.5% of one core and 199 MB; the worker at ~15% of one core
  (90% for half a second as it took the 32 runs) and 177 → 197 MB.
- `open-streams` 1,000 streams at one event a second each: all 1,000 held; the API at 25% of one core on average and
  187 → 281 MB (~94 KB a stream); the worker at 461 MB with 1,000 slow runs.
- In both, the API spends ~250 µs of a local core on each event it delivers.

A local M4 Pro core runs this Python roughly 3 to 3.5 times as fast as one Graviton2 vCPU, and a task has half a
vCPU, so a share of one local core times ~7 estimates the share of one task. Staging's CloudWatch numbers should
replace this estimate.

## Decision
**In one line:** the API runs at least 2 tasks and up to `api_max`, adding one when its CPU passes 50% or its tasks
hold over 100 open streams each, which every API task now reports. API tasks open no heartbeat connection, so the
budget allows 6 of them in production, and a deploy keeps the count the scaling policies set.

### 1. Two target-tracking policies (`infra/terraform/ecs.tf`)
- `aws_appautoscaling_target.api`: from `api_min` (2) to `api_max` (6 in production, 4 by default; `plan` refuses an
  `api_max` under `api_min`). At least two, so a task that crashes or is stopped always leaves one serving, where its
  streams resume.
- **CPU at 50%** (`ECSServiceAverageCPUUtilization`). Fargate holds back a task that spends its 50 ms of a 100 ms slice
  early, so the slow tail grows well before the average is full. A new task takes 3 to 4 minutes (three one-minute
  data points over target, then a minute or so to start and pass `/health`), in which the load can double. Requests,
  history loads and busy streams show here: at ~250 µs of a local core per event, a task at target delivers about
  285 events a second, some 28 streams of a fast reply (at most 10 events a second each, ADR-078).
- **Open streams at 100 a task** (`OpenStreams`, the average over the API's tasks; §2). A quiet stream costs little
  CPU, so CPU alone would pack hundreds onto one task, and all of them are cut when that task stops. At 100, a
  scale-in or a crash sends about a hundred browsers to resume on the others at once, and 100 streams at one event a
  second cost an estimated 17% of a task, well under the CPU target. Memory is not the limit: ~10 MB for 100 streams.
- **Cooldowns:** another task may follow a minute after one is added, as a new one serves within a minute; a removal
  waits 5 minutes after the last one, since each cuts streams and a task is minutes away again. Application Auto
  Scaling adds tasks when either policy is over target, removes one only when both are well under (about 10% below,
  for 15 minutes), and removes none while a deploy rolls.
- The ALB keeps routing round robin. New streams spread evenly, so a new task takes its share as streams turn over: a
  chat stream lasts as long as its run.

### 2. Each API server counts its open streams (`agentspace/open_streams.py`)
`CountOpenStreams`, the outermost of the app's middleware, counts a request from its SSE response's start, or its
WebSocket's accept, until the app is done with it: finished, failed, the client gone, or cancelled at shutdown. Chat
streams, terminals and preview sockets count; plain responses and refused sockets don't. With
`AGENTSPACE_WORKER_METRICS=cloudwatch` (set for the API since ADR-079), the server logs its count every
`worker_metrics_seconds` (60) as an Embedded Metric Format record: `OpenStreams`, with the dimension `Service=api`.
It reports 0 too, since a metric with missing data points stops target tracking.

### 3. An API server opens no heartbeat connection (`services.py`, `database.tf`)
An API task (`AGENTSPACE_EMBEDDED_WORKER=false`) drives no runs and no tasks, so nothing of its own can be marked dead:
its beats only sweep other servers' silent work, which can wait for the pool. `open_services(drives_runs=False)` opens
no heartbeat engine, and its beats use the pool. With the transaction pooler, an API task then needs nothing on the
session pooler:

- Session pooler at a deploy's peak: `2 × workers_max × 1 + 2` = 10 of 15 in production, whatever `api_max` is.
- Transaction pooler at a deploy's peak: `2 × (api_max + workers_max) × 2 × db_pool_size` = `2 × (6 + 4) × 10` = 200
  of 200, so 6 is the most API tasks beside 4 workers. More workers need fewer API tasks or a larger compute size,
  and `plan` says so with the numbers.
- Each task's budget (`AGENTSPACE_DATABASE_CONNECTION_BUDGET`) is the session pooler shared by the tasks that use it,
  the workers: `floor(13 / 8) = 1`. `Settings.database_connections` still counts a heartbeat for an API task, so its
  own check errs on the safe side.

Without the transaction pooler, the budget is ADR-081's: an API task is counted at 11, as before.

### 4. A deploy keeps the count (`infra/scripts/deploy.sh`, `deploy-count.sh`)
`deploy_count` reads a service's task count and its scaling minimum, and a deploy passes `--desired-count` only to
lift a count under the minimum: the first deploy (0 → `api_min`), or the first after applying this ADR (1 → 2), since
Application Auto Scaling lifts a count under its minimum only on a scale-out alarm. A service with no scaling target
gets at least 1, as before. A failed read stops the deploy, so a broken login can never set a busy service to its
minimum. The workers use the same function. `deploy-count.test.sh` runs it against a stand-in `aws` in `pnpm check`
(`check:infra`) and in CI.

### 5. A scale-in ends streams as a deploy does (ADR-030 §3)
ECS deregisters the task: the ALB sends it nothing new and keeps its open streams for up to 120 s
(`deregistration_delay`). Then `SIGTERM`: uvicorn closes WebSockets at once (1012: terminals reconnect elsewhere, their
sandbox shells handed off, ADR-080 §5) and cuts the SSE streams still open after 5 s. The browser shows
"reconnecting" and resumes 500 ms later with `Last-Event-ID` on another task (`use-agent-run.ts`). Measured locally
with two API processes: a reply's stream was cut 5.1 s after `SIGTERM`, resumed on the other one with the rest of the
reply, its pieces joined to exactly the saved reply (2,400 of 2,400 characters), and the stopped API exited 5.2 s
after `SIGTERM`. No scale-in protection: unlike a worker's run (ADR-038), a stream resumes elsewhere.

### 6. One uvicorn process per task, 0.5 vCPU and 1 GB
- **One process.** asyncio uses one core at most and a task has half of one, so a second process would only split it,
  while opening its own database pool, Redis connections, stream hub and terminal hub. ECS and the ALB already spread
  the load over tasks.
- **0.5 vCPU / 1 GB stays.** An API holds ~190 MB at rest and ~94 KB a stream, so memory is not the limit; CPU is, and
  the policies add tasks for it. Two 0.5 vCPU tasks cost what one 1 vCPU task does, and survive a crash. 1 GB is
  Fargate's smallest size for 0.5 vCPU.

### 7. Run capacity stays at 4 workers × 8 slots; how to set it
The fake model suggests a worker could take more runs: each streaming run costs ~0.5% of a local core (~3% of a task
by the estimate, so 8 runs ~26% and 16 ~52%) and 0.3 to 0.6 MB. But a real run also parses the provider's stream,
calls tools and builds context, which the fake model doesn't, so the numbers don't clearly support a change. Set them
from staging's:

1. **Slots** (`worker_slots`): load one worker with real-model runs; slots = 60% of a task's CPU ÷ one run's share,
   rounded down, while memory at that many runs stays under ~700 MB.
2. **Workers** (`workers_max`): the queue's peak ÷ slots, within the database budget (`database.tf`: 4 today, beside
   `api_max = 6`; fewer API tasks or a larger compute size make room).
3. **Vendor limits.** Models, sandboxes and web search run on each user's own key (ADR-026, ADR-072), so their rate
   limits are per user, and `max_runs_per_user` caps one user's runs. App-wide, the limits are Supabase's connections
   (the budget) and Upstash's: each API process opens 1 Redis connection plus up to 3 for commands, each worker 2 plus
   3, and `steady` used ~150 commands a run. Check the plan's connections against `api_max + workers_max` processes,
   and its commands a second against the runs a second at peak.

### Owner steps
1. `ENV=prod infra/terraform/tf.sh plan`: 3 to add (`aws_appautoscaling_target.api`,
   `aws_appautoscaling_policy.api_cpu`, `aws_appautoscaling_policy.api_streams`), nothing to change or destroy.
   Apply.
2. Deploy as usual (`ENV=prod infra/scripts/deploy.sh`): it lifts the API to 2 tasks. Until then the API stays at 1,
   unless load scales it out.
3. An hour later: CloudWatch → Metrics → `agentspace-prod` → `Service` → `OpenStreams` has a line, and
   `aws application-autoscaling describe-scaling-activities --service-namespace ecs --resource-id service/agentspace-prod/agentspace-prod-api`
   lists what scaled.
4. **The 3× check** (scaling to-do #3's "done when"). It needs an ECS environment and a load generator other than
   `apps/api/loadtest`, which refuses servers that aren't on this machine on purpose.
   1. Pick P, the most people you expect using the app at once. The check runs 3 × P.
   2. Stand up staging on ECS (it normally runs on the VPS, ADR-060): give `env/staging.tfvars` production's sizes
      (`workers_max = 4`, `api_max = 6`), then follow `infra/README.md`'s first-time setup with `ENV=staging`.
   3. From a machine in `ap-southeast-1`, run 3 × P simulated users with k6 or Locust, each doing what `steady` does:
      sign in as a test user (with a saved OpenRouter key on a cheap, fast model), list chats, poll
      `/sessions/status`, open a chat, send a prompt and read its stream to the end, then wait 2 to 6 s. Ramp up over
      10 minutes, hold for 20, stop.
   4. Watch in CloudWatch: the ECS service `agentspace-staging-api`'s running tasks and CPU, `OpenStreams`, and the
      ALB's `TargetResponseTime` p95 and 5xx count.
   5. It passes when the tasks rise from 2 during the ramp and are back to 2 within about 30 minutes of the stop, the
      p95 of plain requests stays within twice its value at P throughout, there are no 5xx, and every reply arrives
      whole (a stream a scale-in cut resumes with `Last-Event-ID`).
   6. Put `env/staging.tfvars` back and destroy the ECS staging (`infra/first-deploy.md`, "Tear it all down", A).

## Alternatives considered
- **The ALB's request count per target** — the simplest metric, but a stream is one request however long it lasts.
- **Least outstanding requests routing** — sends new streams to a new task at once, but also piles requests onto a
  task that fails them fast. Round robin evens out as streams end.
- **The stream hub's listener count** (ADR-075) — already there, but it misses terminal and preview sockets, and it
  counts the server's own control Stream.
- **Keep the API's heartbeat and raise the Pool Size** — the Pool Size comes with the compute size. Not opening a
  connection nothing needed was free.
- **More uvicorn processes per task, or bigger tasks** — see §6.
- **End streams cleanly on `SIGTERM`**, with a hook that sends each a last event before uvicorn cuts it — the browser
  treats a cut and an end alike; the cut only costs a log line per stream on the stopping task.
- **Scale-in protection for API tasks holding streams** — streams resume elsewhere, and long-lived terminals would block
  every scale-in.

## Consequences
- The API survives a crashed task and grows with load: 2 tasks at rest (about $16 a month more: a task and its public
  IP), up to 6 in production.
- `api_max = 6` fills the transaction pooler at a deploy's peak: more workers need fewer API tasks or a larger compute
  size, and `plan` stops until then.
- The targets come from a laptop and a 7× estimate. Replace them with staging's numbers (`CPUUtilization` against
  `OpenStreams` in CloudWatch).
- A scale-in, like a deploy, logs one `Exception in ASGI application` per stream it cuts.
- Without sandboxes (`sandboxes_enabled = false`), a session's files are on whichever task's disk served the call, and
  more API tasks spread uploads and listings over more disks. Turn sandboxes on (ADR-035) before relying on files.
- Load test, 7 API processes and 1 worker, `steady` with 40 users for 60 s: 219 replies, no errors on any route, sends
  at p95 24 ms, a reply's first piece at p95 81 ms, 41 Postgres connections at the peak. Every API reported
  `OpenStreams` every 5 s, 5 or 6 at most each, and 0 after the load.
- Supersedes ADR-030 §1, and in part ADR-031 (one task; `deploy.sh` setting the API's count), ADR-029 (one API task
  until Milestone C), ADR-038 §3 (an API that reports no metrics), ADR-079 §1 (a heartbeat connection in every
  process) and ADR-081 (the budget's count per task).
