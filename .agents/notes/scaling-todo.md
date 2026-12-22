# Scaling to-do

From a scaling review on 2026-12-21. Each fix is its own commit on branch `t3/review-scaling-architecture`, and
ticks its box below.
Each item says what breaks, where it is, how it could be fixed (best option first) and how we'll know it's done.
Items marked **proven** were reproduced locally with the app's own code; the rest come from reading the code.

The core run engine (the Postgres run queue, workers, heartbeats, resumable streams) is sound. These are the
limits around it.

## Order

1. **First, a way to measure:** #0.
2. **Now: things that make everything fail at once:** #1, #2.
3. **Before real traffic:** #3 to #7. Going above one API task (#3) also needs #8 and #13.
4. **Later: slow problems:** #9 to #14.

Fix order on this branch: 0, 1, 2, 4, 5, 6, 7, 8, 13, 3, 9, 10, 11, 12, 14 (#8 and #13 go ahead of #3, which needs
them).

## Checklist

- [x] 0. A repeatable load test, so every fix below can be measured
- [x] 1. A request holds two database connections: 10 messages sent at once all fail (**proven**)
- [x] 2. About 100 open chat streams use up one server's Redis connections (**proven**)
- [x] 3. The API is one process on half a CPU, set back to one task by every deploy; runs top out at 32
- [x] 4. The sidebar downloads every chat, unpaged, every 2 seconds
- [x] 5. The whole chat history is reloaded and re-checked on every open, send and run
- [x] 6. One Redis write for every streamed piece of text
- [x] 7. A slow database can get healthy runs marked dead
- [x] 8. Terminals break once there is more than one API server
- [x] 9. One Daytona client per user key, kept forever
- [x] 10. Scheduled runs queue ahead of people typing
- [x] 11. No request rate limits
- [x] 12. Big files held in memory; output files stored in Postgres
- [x] 13. Database connections multiply with every server
- [ ] 14. The memory reflector scans every chat and falls behind with many users

---

## 0. A repeatable load test

**Why:** every "done when" below needs numbers, and nothing produces them today.

**Fix:** a script (Python asyncio + httpx, or k6) that signs in N test users, opens chats, sends prompts and keeps
streams open, against a local or staging API whose model is the fake provider
(`apps/api/src/agentspace/ai/providers/fake.py`), so a run costs nothing. It reports errors, p95 latency, database
pool waits and Redis connections. Run it before and after each fix.

**Baseline** on 5b7b337, default sizes (`apps/api/loadtest/README.md`): `burst-send` 10 → 0 of 10 answered, all
`http 500` after 10.05 s (the API logged 10 `QueuePool limit ... connection timed out`; 10 to 12 connections idle in a
transaction); `open-streams` 150 → 98 or 99 held, 51 or 52 cut once the API had 100 Redis connections
(`MaxConnectionsError`), and about 9 in 10 prompts sent meanwhile got `http 500`; `steady` 20 users for 60 s → no
errors, 174 replies, p95 20 to 31 ms on every route, first piece of a reply p95 106 ms, about 114 Redis commands per
run (51 of them `XADD`, for a 40-piece reply).

**Fixed:** `uv run python -m loadtest <burst-send|open-streams|steady>` from `apps/api` starts its own API and run worker on a throwaway database, answers with a paced fake model (`loadtest/fake`) and signs a real token per simulated user, then reports errors by kind, p50/p95/p99 per route, stream milestones, Postgres, Redis and process peaks, and the exceptions the servers logged. Left out: staging runs (it refuses servers not on this machine) and a direct per-request pool-wait timer (pool timeouts from the log and the API's open connections stand in for it).

## 1. A request holds two database connections (proven)

**What breaks:** each API server has 10 database connections (`pool_size` 5 + 5 overflow). Most routes keep their
connection from their first query (who is the user?) until the response ends. Sending a message then opens a
*second* one inside `RunManager.enqueue`. If 10 messages arrive together, each holds one and waits for another that
never frees up, and all 10 fail after 10 s. Routes that hold their connection while waiting on something slow make it
happen sooner:

- stop (`runs.abort`) opens a second connection, then waits up to 10 s for the run to end;
- steer, follow-up and approval answers (`runs.send`, `runs.answer`) also open a second connection;
- the files routes call Daytona (up to 30 s per call, 300 s to wake a sandbox) without giving their connection back.

**Proof:** with the app's own pool settings, 9 sends at once all worked in 0.3 s; 10 at once all failed with
`TimeoutError` after 10 s (script below).

**Where:** `apps/api/src/agentspace/api/deps.py:37` (`get_db`), `apps/api/src/agentspace/runs.py:435` (`enqueue`
opens its own session), `apps/api/src/agentspace/api/files.py:99`, pool settings in
`apps/api/src/agentspace/session/db.py:43`.

**Fix options:**

- **Best: one connection per request, never two.** Run `enqueue` on the request's own DB session: insert the run
  row, read what it needs and save the prompt in that one transaction, then commit once. `SessionStore.append` needs
  a way to save without committing (flush only). This also makes `enqueue` really one transaction, as its docstring
  says; today the prompt commits on one connection before the run row commits on the other. Do the same for
  `abort`, `send` and `answer`, or `release()` the request's connection before calling them.
- **Give the connection back before anything slow:** call `release(db)` once the route has checked the user and the
  session, before Daytona calls, waits and streams.
- **Make it impossible to bring back:** a test fixture that listens to SQLAlchemy's pool `checkout`/`checkin` events
  and fails any test where one task holds two connections at once.
- Not a fix: a bigger pool only moves the cliff, and costs Supabase connections (#13).

**Done when:** 50 sends at once to one API server (pool size 5) all succeed, and the fixture runs in CI.

<details><summary>Reproduce (read-only: <code>SELECT 1</code> on the local dev database; run from <code>apps/api</code> with <code>uv run python</code>)</summary>

```python
import asyncio
from sqlalchemy import text
from agentspace.session.db import create_engine, session_factory

async def send(factory):
    async with factory() as request_db:          # the request's connection (get_db)
        await request_db.exec(text("SELECT 1"))  # get_user: now held until the request ends
        await asyncio.sleep(0.2)                 # the other dependencies
        async with factory() as db:              # RunManager.enqueue's own connection
            await db.exec(text("SELECT 1"))

async def main(n):
    engine = create_engine("postgresql+asyncpg://postgres:postgres@127.0.0.1:55322/postgres", pool_size=5)
    factory = session_factory(engine)
    results = await asyncio.gather(*(send(factory) for _ in range(n)), return_exceptions=True)
    print(n, "at once:", sum(isinstance(r, Exception) for r in results), "failed")
    await engine.dispose()

asyncio.run(main(9))   # 0 failed
asyncio.run(main(10))  # 10 failed (TimeoutError after 10 s)
```

</details>

**Fixed:** `enqueue`, `send` and `answer` run on the request's own DB session (the prompt and its run in one transaction), routes that wait (Stop, sandbox files/previews/terminal/mentions, tasks, MCP, Composio, key checks, export) give their connection back first, and an autouse pytest fixture fails any test in which one task holds two connections (ADR-074); `burst-send` 50 at once on one API server with the default pool: 50 of 50 answered, p95 335 ms (before: 0 of 50, all `http 500` after 10.1 s). Left out: the fixture can't see one connection held across a wait, so only the files, mentions and Stop routes have tests for that.

## 2. Open chat streams use up Redis (proven)

**What breaks:** every open chat stream waits for new events with its own blocking Redis read (`XREAD BLOCK`, up to
5 s), which holds one Redis connection the whole time. redis-py allows 100 connections per client by default and
fails straight away above that ("Too many connections"). The app has one client for everything, so past about 100
open streams on one API server, starting runs, stop/steer and terminals on that server fail too.

**Proof:** with a client built exactly like `services.py` builds it, 100 waiting reads worked; 101 gave 1 failure;
150 gave 50 failures (`MaxConnectionsError`).

**Where:** `apps/api/src/agentspace/services.py:137` (the one client), `apps/api/src/agentspace/run_log.py:172` (the
read each stream does), `apps/api/src/agentspace/main.py:67` (terminals share it).

**Fix options:**

- **Best: one reader per server, many listeners.** A small hub that does one `XREAD BLOCK` over every session being
  watched (`XREAD` takes many keys) and hands each new entry to the streams that want it through in-memory queues.
  Redis connections per server stay at one or two however many chats are open, and Redis commands drop too. A new
  watcher has to wake the blocking read (a short block time, or a private "wake" key the hub also reads). The "is the
  run still alive?" check becomes one query for all watched runs instead of one per stream.
- **Quick guard:** two clients, one for blocking reads and one for everything else, so streams can never starve run
  start/stop. Use a `BlockingConnectionPool` so an extra stream waits instead of failing, and cap streams per server
  (503 with `Retry-After`, and the browser reconnects).
- Alternative: Redis pub/sub for live events, with the Stream kept only for resuming after a drop. One connection per
  server, but more edge cases between the snapshot and the subscription.

**Done when:** 1,000 open streams on one API server use fewer than 5 Redis connections, and runs still start and
stop meanwhile.

<details><summary>Reproduce (read-only: reads a key nothing writes; run from <code>apps/api</code> with <code>uv run python</code>)</summary>

```python
import asyncio
from redis.asyncio import Redis
from agentspace.run_log import SOCKET_TIMEOUT_SECONDS

async def main(n):
    redis = Redis.from_url("redis://127.0.0.1:55379/0", decode_responses=True, socket_timeout=SOCKET_TIMEOUT_SECONDS)

    async def watch():  # what each open chat stream does (RunLog.follow)
        await redis.xread({"scratch:nothing-writes-here": "$"}, block=2000)

    results = await asyncio.gather(*(watch() for _ in range(n)), return_exceptions=True)
    print(n, "streams:", sum(isinstance(r, Exception) for r in results), "failed")
    await redis.aclose()

asyncio.run(main(100))  # 0 failed
asyncio.run(main(101))  # 1 failed: MaxConnectionsError "Too many connections"
```

</details>

**Fixed:** each process reads every Stream it follows (chat streams, its control Stream, the test page's) with one shared `XREAD BLOCK` in a stream hub that hands entries to listeners in memory: exact catch-up then join, a private wake Stream, slow listeners cut and resumed by `Last-Event-ID`, retries and restarts, and one Postgres query per heartbeat for lost end markers; commands get their own waiting pool of 3 connections (ADR-075). `open-streams` 1,000 on one API server: 1,000 of 1,000 held, 34 of 34 prompts ran and were stopped meanwhile, 4 Redis connections (before, at 150: 99 held, 4 of 66 prompts ran, 100 connections). Left out: a cap on streams per server (503 with `Retry-After`), since the web client doesn't retry a 503 yet.

## 3. The API can't grow, and runs top out at 32

**What breaks:** production runs the API as one process (`uvicorn`, no `--workers`) on half a CPU and 1 GB. Nothing
autoscales it, and every deploy sets it back to exactly one task (`--desired-count 1`). With one task, a crash, a
deploy hiccup or one CPU-heavy request hits every user at once. Workers do autoscale, but to at most 4 × 8 = 32 runs
at once for the whole app; the 33rd waits in the queue.

**Where:** `infra/scripts/deploy.sh:167`, `infra/terraform/ecs.tf:120` (no scaling target for the API),
`apps/api/Dockerfile:27`, `infra/terraform/env/prod.tfvars:5`, `worker_concurrency` in
`apps/api/src/agentspace/config.py`.

**Fix options:**

- **API autoscaling with at least 2 tasks:** an `aws_appautoscaling_target` and a target-tracking policy for the API
  service, and `deploy.sh` stops forcing the count to 1 (it keeps the current count, as it does for workers). Scale
  on CPU and on open streams per task (a metric the API reports, like the workers' queue metric), since a long SSE
  stream counts as a single request to the load balancer.
- **Raise run capacity on purpose:** measure memory and CPU per run (#5 shrinks them), then set
  `worker_concurrency` and `workers_max` from that and the budget. Check that database connections (#13) and vendor
  rate limits still fit.
- Needs #8 (terminals) and #13 (connection budget) before going above one API task.

**Done when:** a load test at 3× expected peak keeps p95 latency steady while API tasks scale up and back down by
themselves.

**Fixed:** the API runs 2 to `api_max` tasks (6 in production), added by target tracking on CPU (50%) or on the open streams each API task now reports (`OpenStreams`, 100 a task); API tasks no longer open a heartbeat connection, which lifts the budget's room from 2 API tasks to 6, and `deploy.sh` keeps the scaled count, lifting it only under the minimum (tested offline in `pnpm check`), ADR-082. `steady` 40 users on 7 local API processes and 1 worker: 219 replies, no errors, sends at p95 24 ms, every API reporting its streams; a stream cut by an API's `SIGTERM` resumed on the other API with the reply intact. Left out: the 3× staging check (owner steps in ADR-082), and more run capacity (4 workers × 8 slots stays, since the fake model can't show what real runs cost).

## 4. The sidebar downloads every chat every 2 seconds

**What breaks:** while any chat is running, the sidebar calls `GET /sessions` every 2 s (every 10 s otherwise) in
each open tab that's in view. The answer is every chat the user has, unpaged, each with its full system prompt and
tool lists. Each call also checks the sign-in token and runs three queries. The cost grows with users × tabs × chats.

**Where:** `apps/web/src/lib/api/queries.ts:58`, `apps/api/src/agentspace/api/sessions.py:234`,
`apps/api/src/agentspace/session/store.py:65`.

**Fix options:**

- **Page it and slim it:** a list item with only what the sidebar shows (id, title, updated time, running, waiting
  for approval, agent name), paged by cursor over `(updated_at, id)` with a matching index. The coding standards ask
  for this.
- **Push instead of poll:** one stream per user that says "chat X started / finished / needs approval", and the
  sidebar refreshes on those. Keep a slow poll (30–60 s) as a fallback. Or, smaller: a tiny `GET /sessions/running`
  polled only while something runs.
- **Meanwhile:** an `ETag`, so an unchanged list answers `304` with no body.

**Done when:** the sidebar's response size stays the same as a user's chats grow, and a running chat costs at most
one tiny request every few seconds.

**Fixed:** `GET /sessions` answers a page of slim items (50 by default, at most 100) after an opaque `(updated_at, id)` cursor over a partial index, and searches titles itself; the sidebar and the schedule form's new chat picker load more as they scroll, and the sidebar polls a tiny `GET /sessions/status` (running and waiting chats, and a list version) every 3 s while a chat runs and every 30 s otherwise, fetching the list's first page again only when the version moves (ADR-076). `steady` with 100 chats per user: 11.1 KB per list request (before: 66.2 KB, the whole list), about 4.6 MB of lists a minute (before: 38.7 MB); the first page is 11.5 KB at 500 chats (before: 331 KB); in the app a running chat cost one status request of 105 to 139 B every 3 s, and one first page when it ended. Left out: `ETag`/`304`, since the version already answers "nothing changed" in under 100 B, and a `pg_trgm` index for search.

## 5. The whole chat history is reloaded again and again

**What breaks:** `SessionStore.messages()` reads every message of a chat and re-checks each one with Pydantic. It
runs when a chat opens (`GET /sessions/{id}`), when its live stream starts (the snapshot), on every send (inside the
queueing transaction, while holding the user's lock and two connections), and when a worker starts the run. Pasted
images and screenshots are stored inside messages as base64, so a long chat can be many MB. The cost of each action
grows with chat length, and parsing a big chat on the API's single CPU pauses every other stream on that server.

**Where:** `apps/api/src/agentspace/session/store.py:164`, `apps/api/src/agentspace/api/sessions.py:245` and `:537`,
`apps/api/src/agentspace/runs.py:460` (send) and `:529` (worker start).

**Fix options:**

- **Page the history for the UI:** `GET /sessions/{id}/messages?before=<seq>&limit=50`; the chat shows the newest
  page and loads older ones on scroll. The stream's snapshot sends only messages after the last one the browser
  already has.
- **Read only what's needed:** sending only needs to know whether there's something to run, which the last few
  messages answer. The worker only needs messages since the last compaction summary (ADR-009).
- **Move image bytes out of messages:** store them in object storage (or their own table) and keep a reference in
  the message; turn them into base64 only when building the model request.
- **Pass stored JSON straight through** on read-only responses: it was checked when it was saved, so re-checking and
  re-serializing it on every read is wasted CPU.

**Done when:** opening a 5,000-message chat sends one page, and API CPU per open doesn't grow with chat length.

**Fixed:** `GET /sessions/{id}/messages?before=<seq>` pages the transcript newest first, straight from the stored JSON; the chat opens on the newest 50 and loads older pages as the reader scrolls up without moving what they read, the stream's snapshot sends only what the browser lacks (`?after=`), sends and runs read only the last rows and the model's context since the latest summary, and pasted or tool images go to their own table behind `session/images.py`, served to their owner by `GET /images/{id}` (ADR-077). `long-chat` at 5,000 messages with 20 pictures: opening sends 937 B of chat and a 393 KB first page (before: 12.4 MB, twice), and costs the API 11 ms of CPU at 500 and at 5,000 messages (before: 27 and 220 ms). Left out: older messages keep their pictures inline (read as they are, not migrated), and a reader who scrolls through every page loads it all, since the list isn't virtualized.

## 6. One Redis write for every streamed piece of text

**What breaks:** each text or thinking piece the model streams becomes its own Redis write (`XADD`), and every
watching stream's read wakes up for it. Commands grow with tokens × watchers. Redis memory grows too: each running
chat's Stream keeps up to 10,000 entries.

**Where:** `apps/api/src/agentspace/run_log.py:132`, `apps/api/src/agentspace/agent/loop.py:329`.

**Fix options:**

- **Best: batch the pieces.** In the worker, collect text and thinking pieces per run and write them every 50–100 ms
  (or every 1–2 KB) as one entry, always flushing before any other event so the order holds. The web app already
  appends pieces, so a bigger piece looks the same. Expect 5–20× fewer writes and reads.
- Send several writes in one pipeline when flushing.
- #2's hub already cuts the reads to one per server.

**Done when:** Redis commands per streamed reply drop at least 5× in a measured run, and streaming still looks
smooth.

**Fixed:** each run writes through one `RunWriter` that sends a reply's first text or thinking piece at once, then joins the next pieces of one kind into one entry every 100 ms or 2 KB, written in one pipeline ahead of any other event and of the run's end (Stop, crash and shutdown too), so order, ids and resume are unchanged (ADR-078); the load test's fake model now streams like a real one, 4 characters every 15 ms. `steady` at that pace: 454 → 115 Redis commands per run, `XADD` 411 → 75 (64 piece entries per reply instead of 400), so a streamed reply's own commands, beyond the 31 a one-piece run costs, went from 423 to 84 (5.0×); in the app the reply grows in steps about 100 ms apart, each word faded in. Left out: the total per run drops 3.9×, as its fixed commands stay, the hub's `XREAD`s among them (about 27 a run here, capped at 50 a second per server); a model at 30 ms a piece gains only about 3×.

## 7. A slow database can get healthy runs marked dead

**What breaks:** not reproduced; this comes from reading the code. Each server proves its runs are alive by updating
them every 5 s (`beat()`). After 30 s without an update, another server marks those runs "interrupted", and the
owner then stops them itself. The heartbeat uses the same small pool (waits up to 10 s for a connection) and the
same database (statements up to 25 s) as everything else. So a database slowdown can turn into "every run in flight
dies", even though the workers were fine.

**Where:** `apps/api/src/agentspace/runs.py:853`, `run_heartbeat_seconds` and `run_stale_seconds` in
`apps/api/src/agentspace/config.py`, `apps/api/src/agentspace/session/db.py:45`.

**Fix options:**

- **A connection of its own for heartbeats** (a tiny separate engine, pool size 1) with a short statement timeout,
  so user traffic can't starve it.
- **A wider stale window:** well above pool wait + statement timeout + heartbeat interval (say 90 s). Noticing a dead
  worker a bit later only delays recovery; a false "dead" destroys real work.
- **A second witness before sweeping:** also check the owner's control Stream in Redis (renewed while the server
  lives) before marking its runs dead.
- **A metric and an alarm** for "runs swept as interrupted", so a spike gets noticed.

**Done when:** a test that freezes database answers for 40 s doesn't interrupt live runs.

**Fixed:** check-ins and the sweeps in them run on a connection of their own (one per process, 5 s timeouts) and renew only the runs and tasks the server drives; a row goes stale after 90 s instead of 30, and a sweep ends it only once Redis has stopped hearing from its server too (a key each busy server renews), logging each with its server and silence and counting them in a `RunsSwept` metric with an alarm (ADR-079). `tests/test_heartbeats.py` at production timings, every connection of the server driving a run held for 40 s, its heartbeat's too: the run ended `done` (before: swept as `interrupted` 30.2 s into the freeze). Left out: the extra connection per process is for #13's budget to count, swept tasks are logged but not counted, and a connection that hangs with no answer at all still has no client-side timeout (the Redis key covers it); the load test has no freeze scenario, since only code inside a server can starve its pool.

## 8. Terminals break once there's more than one API server

**What breaks:** a terminal's shell and its recent output live in one API server's memory. The load balancer doesn't
pin a browser to a server, so a reconnect (a blip, a reload) can land on another server, which doesn't know the
terminal, and the shell is lost. ADR-062 already says "fix when scaling out". Harmless with one API task; it breaks
as soon as #3 adds a second.

**Where:** `apps/api/src/agentspace/terminal/hub.py`, `apps/api/src/agentspace/api/terminal.py`,
`infra/terraform/alb.tf:71`.

**Fix options:**

- **Keep the shell in the sandbox,** if Daytona can reattach to a running PTY session by id (or by running the shell
  inside `tmux` in the sandbox): any API server can then reattach, and the scrollback comes from there. Check
  Daytona's API first.
- **Route by terminal id:** Redis already tracks each user's terminals; also record which server runs each one, and
  have the wrong server forward the socket to the right one (or tell the browser where to connect).
- **Sticky routing just for terminal sockets:** a listener rule for the terminal path, to a target group with
  stickiness. Simplest, but load-balancer cookies on a WebSocket opened from another site have their own catches.

**Done when:** with 2+ API tasks, reloading the page gets back the same shell 20 times out of 20.

**Fixed:** any API server now serves any terminal (ADR-080, superseding ADR-062): the server that opened a shell runs it and copies its output into a per-terminal Redis Stream that sockets on other servers follow (their keys come back through a second one), and a server that stops hands its sandbox shells to the next, which reconnects to the Daytona PTY by name; `uv run python -m loadtest terminal-reload` (20 reloads alternating between 2 API servers) went from 10 to 20 of 20 reloads getting the same shell back (`ready` p95 46 ms), also checked through a hand-off with a real Daytona sandbox. Left out: a local-backend shell still ends with its server (now said as `shutdown` or `orphaned`), output printed between a crash and the takeover is lost, and a crashed server's PTY that nobody comes back to runs until the sandbox's auto-stop.

## 9. One Daytona client per user key, kept forever

**What breaks:** each server keeps an `AsyncDaytona` client (with its own HTTP connections) for every user key it
has seen, and closes them only at shutdown. A changed key leaves the old client behind. Memory and open sockets grow
with the number of users until the process restarts.

**Where:** `apps/api/src/agentspace/workspace/daytona.py:436`.

**Fix options:**

- **A bounded cache:** keep the few hundred most recently used, drop idle ones, and close a dropped client once
  nothing is using it (count its users, since a run may still hold it).
- Key the cache by a hash of the key rather than the key itself.

**Done when:** a soak test with 5,000 different keys keeps memory and open sockets flat.

**Fixed:** `DaytonaAccounts` keeps one client per SHA-256 of a key and counts its live leases (the `DaytonaSandboxes` that `for_key` returns, which every box and terminal made through it holds), closes one only when nothing uses it and more than 100 are unused or it has been unused for 10 minutes, runs a garbage collection after every 50 closes (a closed client leaves 1.4 MB in the SDK's reference cycles), and still closes them all at shutdown (ADR-083). A soak with real SDK clients and 5,000 keys held malloc'd memory at 166 MB, TCP sockets at 100 and live clients at 100 (before: 1.42 MB more per key, 2.9 GB and up to 1,517 sockets at 2,000 keys). Left out: the load test never reaches Daytona, so the soak ran as a scratch script against a local stand-in for its API, and the committed test pushes 5,000 keys through fake clients; a new client still costs about 17 ms of CPU.

## 10. Scheduled runs queue ahead of people typing

**What breaks:** workers take the oldest queued run first, whatever it is. Schedules bunch up at round times ("every
day at 9:00"), so a burst of scheduled runs can fill all 32 slots while people who just typed wait behind them. The
scheduler also fires at most 20 per worker every 15 s, one at a time.

**Where:** `apps/api/src/agentspace/runs.py:529` (`take`, oldest first),
`apps/api/src/agentspace/schedules/scheduler.py:44`.

**Fix options:**

- **Priority:** a `priority` on runs (people first, scheduled and background runs after); `take()` orders by it, and
  scheduled runs may use only part of each worker's slots, so they can't fill them all.
- **Spread fire times:** a small fixed offset per schedule (from its id), so "9:00" schedules start between 9:00 and
  9:05; the UI says "around 9:00".
- **Fairness between users:** take the next run from the user served least recently, so one busy account can't hold
  up the queue.

**Done when:** with 500 schedules due at 9:00, a typed prompt still starts within a few seconds.

**Fixed:** runs carry a priority (a person's, or background: schedules' prompts and background tasks' results, with subagents taking their parent's), `take()` takes a person's run ahead of any background run queued less than 5 minutes before it, so neither side waits for ever, background runs hold at most half of each worker's slots (`AGENTSPACE_WORKER_BACKGROUND_SHARE`), each schedule starts at its own fixed moment 0 to 5 minutes after its time (an offset from its id; the app says "around 09:00"), and a scheduler tick fires everything due, 4 at a time (ADR-084). `schedule-burst` (500 schedules due at once, one worker of 8 slots, 4 people typing for 60 s): all 500 fired in 3.4 s and 24 of 24 prompts started, each within 92 ms (before: 35.5 s to fire, 0 of 8 prompts started within 30 s). Left out: fairness between users, since `max_runs_per_user` already holds one account to 3 places in the queue and a least-recently-served order would slow every take.

## 11. No request rate limits

**What breaks:** there are caps on how many runs, terminals, tasks and schedules a user has at once, but nothing
limits how many requests a user (or a script, or a buggy loop in the web app) sends. Some routes call Daytona or
create sandboxes, so each request costs real time and money.

**Where:** no limiter anywhere in `apps/api`.

**Fix options:**

- **A Redis rate limiter as a FastAPI dependency:** a sliding window per user (per IP before sign-in), with
  different budgets for cheap reads, routes that touch sandboxes, and run starts. It answers `429` with
  `Retry-After`, and the web app says when to try again. Requests arrive through Vercel's proxy, so limit by user id
  after sign-in, not by IP.
- **A coarse backstop at the edge:** a rate-based rule per IP on the load balancer (AWS WAF).

**Done when:** a test proves the 429 path, and the web app shows a clear "try again in N s".

**Fixed:** every signed-in request spends a token from one of its user's three budgets (`cheap` 600 a minute in bursts of 300, `sandbox` 300/150, `runs` 60/30, a route marked by `@spends`), a GCRA token bucket in Redis counted by one script call per request or stream, past which the API answers `429` with `Retry-After`; Redis trouble lets requests through after 0.2 s, and the web app counts down "Too many requests: try again in N s" (a notice, or in the chat for a refused run) while retries and polls wait it out (ADR-085). `flood` (10 people while one more user's script asks 500 times a second): the people's median went from 191-244 ms to 5-18 ms and the API's average CPU from 67% to 23%, 599 of the script's 13,309 requests answered; `steady` met no 429 and 1-2 ms more at the median. Left out: a limit by address before sign-in (no address can be trusted behind Vercel, and those routes are bounded otherwise), a WAF rule (ADR-085 proposes one keyed on a secret header from Vercel), and the JWKS refetch an unknown signing key causes in `auth.py`, which comes before any budget.

**Follow-up:** a flood could switch the limits off: the limiter's 0.2 s also timed its wait for one of the 3 shared command connections, and any timeout let every request through uncounted for 5 s. Now the limiter has 4 connections of its own, and only Redis failing stops it asking. At most 64 of one user's requests wait for Redis on a server, and each server counts every budget in memory first, so a Redis that can't answer leaves the limits looser, never off (ADR-087). In `flood` with Redis 7 ms away, the flooder got 599 answers instead of 4,279.

## 12. Big files held in memory; output files stored in Postgres

**What breaks:** file downloads read the whole file (up to 25 MB) into memory before sending it, and exports are
built in memory (up to 50 MB), on 1 GB servers: a few dozen big downloads at once can run a server out of memory and
drop every stream on it. Files the model shows the user are stored as bytes in Postgres (up to 200 MB per chat),
which grows the database, its backups and its traffic; the code already marks that one as a `shortcut:`.

**Where:** `apps/api/src/agentspace/api/files.py:24` and `:183`, `apps/api/src/agentspace/session/export.py:50`,
`apps/api/src/agentspace/outputs/models.py:31`.

**Fix options:**

- **Stream instead of buffering:** send files in chunks as they're read.
- **Object storage for outputs and exports** (Supabase Storage or S3): keep only the metadata in Postgres and give
  the browser a short-lived signed link, so the bytes never pass through the API. Build exports in the background
  and link them when ready.
- **Meanwhile:** limit how many big transfers one server runs at once.

**Done when:** 100 downloads of 25 MB at once leave API memory under its limit.

**Fixed:** workspace downloads, shown files and exports are sent a piece at a time as they are read (256 KiB pieces, exports 100 messages a batch), at most 16 at once per server (past that a request waits up to 5 s, then gets a `503 busy` with `Retry-After` that the web app counts down and retries), and with `AGENTSPACE_STORAGE_BUCKET` set, shown files and pasted pictures go to an S3 bucket (Terraform: private, encrypted, reached through the task roles, an alarm on failed calls) with only their key in Postgres, streamed to their owner through the API rather than by signed links; rows saved before, or while the bucket failed, keep their bytes and are read as they are (ADR-086). `big-downloads` (100 downloads of 25 MB at once): the API's memory peaked at 215 MB (before: 2,005 MB), and 100 of 100 got the whole file (before: 99). Left out: signed links and background exports (one owner-checked path, with headers S3 can't send), moving existing rows into the bucket, and a sweep for objects orphaned by a crash between upload and commit.

## 13. Database connections multiply with every server

**What breaks:** through Supabase's session pooler, each app connection is one real Postgres connection. Every API
task and every worker opens up to 10, so the total is (API tasks + workers) × 10. Supabase caps connections by plan
size, so adding servers (#3) can hit that cap, and then new connections fail everywhere.

**Where:** `apps/api/src/agentspace/session/db.py:37`, `database_pool_size` in `apps/api/src/agentspace/config.py`,
ADR-030 §5.

**Fix options:**

- **Write down the budget:** (most API tasks + most workers) × 2 × pool size must stay below the plan's limit, minus
  room for migrations and Studio. Set the Terraform maximums and the pool size from it.
- **The transaction pooler (port 6543) for the API:** many app connections share a few real ones, and `db.py`
  already turns off prepared statements on that port. Check that `statement_timeout` still applies there (it's sent
  when connecting, and the pooler may not pass it on); setting it on the database role is safer.
- **Fewer connections needed** once #1 is fixed: no request holds two, and none is held during slow waits.

**Done when:** there's a written budget, and a load test at the most tasks stays inside it.

**Fixed:** ADR-081 writes the budget down (11 connections per process, twice the tasks during a deploy), Terraform's
plan and each process's startup refuse sizes over it, and each task's pool now goes through Supabase's transaction
pooler (heartbeat and migrations stay on the session pooler), with the statement timeout set per transaction, since
Supavisor had dropped it, and nothing left on a pooled connection. Through a local Supavisor (Pool Size 15) with 2
APIs and 2 workers, `burst-send` 50 went from 21 of 50 answered (`EMAXCONNSESSION`) to 50 of 50 with Postgres at 20
connections, and `steady` from 169 failed requests to none; left out: production's real pooler settings (owner steps
in ADR-081) and the ~14 ms a request gains through the pooler locally.

## 14. The memory reflector scans every chat and falls behind

**What breaks:** every 5 minutes, each worker's reflector runs a query that groups by user all top-level chats quiet
for 10+ minutes. The time filter is open-ended, so it reads almost every chat ever made, and it grows with them. It
then curates at most 5 users per tick, one after another. With many active users, memories fall further behind each
day. This is a delay, not an outage.

**Where:** `apps/api/src/agentspace/memory/reflector.py:46` (`BATCH`) and `:308` (`due()`).

**Fix options:**

- **A "needs reflection" list instead of a scan:** mark the user when one of their chats gets a message (one upsert
  into `memory_reflections`), and have the reflector read due users from that small, indexed table.
- **Run a few passes at the same time** per worker; the lease still keeps each user to one pass.

**Done when:** the reflector's query reads only users with new activity, and its backlog stays flat in a load test.

## Open questions to check

- **Vercel in front of the API:** API calls and chat streams go through the web app's `/api/*` rewrite. Check
  Vercel's limits for long streams on external rewrites before traffic grows.
- **Upstash plan limits:** the Fixed plan's maximum connections and commands per second, against #2 and #6.
- **Supabase plan limits:** the pooler's client and pool sizes for the current compute size, against #13. The
  published ones are in ADR-081, which assumes 15 and 200; production's own are an owner step there.
