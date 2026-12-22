# Load test

A repeatable load test for the API (scaling item #0 in `.agents/notes/scaling-todo.md`). Run a scenario before and
after a scaling fix and compare the two reports. It never calls a real model, so a run costs nothing.

## Run it

From `apps/api`, with the local Postgres and Redis up (`bash ../../scripts/db.sh --server`):

```sh
uv run python -m loadtest burst-send     # 10 prompts at the same moment (item #1)
uv run python -m loadtest open-streams   # 150 chat streams held open while runs start and stop (item #2)
uv run python -m loadtest steady         # 20 people using the app for 60 s
uv run python -m loadtest terminal-reload  # a terminal's page reloaded 20 times across 2 API servers (item #8)
uv run python -m loadtest schedule-burst   # 500 schedules due at once while 4 people type (item #10)
uv run python -m loadtest flood          # one script asks for a chat 500 times a second while 10 people type (item #11)
uv run python -m loadtest big-downloads  # 100 downloads at once of a 25 MB workspace file (item #12)
uv run python -m loadtest steady --help  # every scenario's sizes, such as --users 50 --duration 120
```

Each takes under a minute and a half at its default sizes. The report is printed and saved with the servers' logs in
`loadtest/.runs/<run>/` (`report.txt`, `report.json` with every sample, `api.log`, `worker.log`). The command exits 0
when nothing failed, 1 when the load hit errors, and 2 when the scenario couldn't run.

For each run the tool starts, and afterwards stops and deletes:

- one API process, as the production image runs it: uvicorn, no reload, no embedded worker. `--apis 2` starts two
  on the same database and Redis, like API tasks behind the load balancer, each simulated user calling one of them in
  turn (`terminal-reload` starts 2 by default);
- one run worker process (ADR-037), as production runs it beside the API; `--workers 2` starts two;
- a fresh database `agentspace_loadtest_<run>` on the local Postgres and the Redis key prefix
  `agentspace-loadtest:<run>:`, so the dev database and other checkouts are untouched (`--keep` keeps the database
  and the chats' data folder).

Ctrl-C and `kill` clean up too; only `kill -9` leaves the servers and the database behind. It refuses to run when the
API, `AGENTSPACE_DATABASE_URL` or `AGENTSPACE_REDIS_URL` points anywhere but this machine.

## The fake model

Load-test chats use the model id `loadtest/fake`. The stock app has no setting or model id for the fake provider
(`agentspace/ai/providers/fake.py`; only the tests and the evals' `eval/oracle` use it), so the load-test servers
(`server.py` for the API, `worker.py` for the worker) start the real app and swap its provider source and model catalog
for `fake_model.py`: `FakeProvider` replies paced like a streaming model. A prompt's directive sets a reply's shape,
such as `[loadtest pieces=40 piece_ms=50 piece_chars=20]` (40 pieces of 20 characters, one every 50 ms); the scenarios
set it with `--pieces`, `--piece-ms` and `--piece-chars`. Without a directive, a reply streams like a real model's: 400
pieces of 4 characters, one every 15 ms. Bigger, slower pieces would hide what each piece costs, such as the Redis
writes of scaling item #6 (ADR-078). Any other model id gets an error reply, and the servers ignore the OpenRouter,
Daytona, Composio and Langfuse keys and the hosted Supabase URL in `.env`.

## Users and settings

Each simulated user is a real user with its own id and token. The tool makes a key pair per run, the API checks tokens
with the production verifier against that public key (the eval API's mechanism, ADR-066 §2), and the user is created
on its first request as in production. There is no auth backdoor, and per-user limits apply per simulated user as they
do per person, so they stay at their defaults (`AGENTSPACE_MAX_RUNS_PER_USER` is 3; no scenario gives a user more than
one run at a time; the request budgets of ADR-085 are far above what one simulated user sends, except `flood`'s
flooder, whose refusals it counts).

Settings that differ from a plain `pnpm dev:api`, and why:

- `AGENTSPACE_WORKER_CONCURRENCY`: one slot per simulated user who can have a run going (production: 8 per worker
  task), so runs never wait for a free slot and the API is what gets measured; `schedule-burst` keeps production's 8,
  since waiting for a slot is what it measures. Change it with `--worker-slots`.
- `AGENTSPACE_EMBEDDED_WORKER=false`, as in production; the memory reflector, web tools, MCP and bash are off, so a
  run measures only the scenario's load whatever your `.env` turns on. `terminal-reload` turns bash on, since its
  terminals are shells on this machine (the local workspace backend).

Any other setting can be changed for one run with `--env`, for example `--env AGENTSPACE_DATABASE_POOL_SIZE=10` to see
whether a bigger pool moves a cliff. The report's first lines list the code version and the settings that ran.

### Through a pooler

To measure the connection budget (ADR-081), point `AGENTSPACE_DATABASE_URL` at a local Supavisor's session port and
add `--env AGENTSPACE_DATABASE_TRANSACTION_POOLER_PORT=<its transaction port>`. The run's database line then counts
the Postgres connections the pooler opened, and each process line the connections the process opened to either port.

### Against servers you started yourself

`--api-url` skips starting servers, for example to run the API under a profiler. Start the load-test API and worker on
a throwaway database (never the shared `postgres` one: the load fills it with chats) and a Redis prefix of their own
(with the default one, another checkout's dev worker would take their runs):

```sh
docker exec supabase_db_agentspace psql -U postgres -c 'create database agentspace_loadtest_manual'
export AGENTSPACE_DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:55322/agentspace_loadtest_manual
export AGENTSPACE_REDIS_PREFIX=agentspace-loadtest:manual: AGENTSPACE_DATA_DIR=loadtest/.runs/manual-data
export AGENTSPACE_EMBEDDED_WORKER=false AGENTSPACE_MEMORY_REFLECTOR_ENABLED=false
export AGENTSPACE_MAX_RUNS_PER_USER=1000 AGENTSPACE_WORKER_CONCURRENCY=50 AGENTSPACE_ENABLE_RATE_LIMITS=false
uv run uvicorn --factory loadtest.server:create_app --port 8160 &
until curl -sf localhost:8160/health >/dev/null; do sleep 0.5; done  # the API has migrated the database
AGENTSPACE_AUTO_MIGRATE=false uv run python -m loadtest.worker &
uv run python -m loadtest burst-send --api-url http://127.0.0.1:8160 --api-pid "$(lsof -iTCP:8160 -sTCP:LISTEN -t)"
```

That API has no login, so every simulated user is the one local user, each with a chat of their own; hence the raised
`AGENTSPACE_MAX_RUNS_PER_USER`, which would otherwise refuse that user's fourth run at once, and the rate limits turned
off, which would otherwise count every simulated user's requests as one person's. The tool samples the
database named by the same `AGENTSPACE_DATABASE_URL`; `--api-pid` adds the API process's own numbers. Stop both
servers and drop the database when done.

## The scenarios

- `burst-send`: `--sends` users, each with a chat, send a prompt at the same moment and read the reply to the end.
  Measures what item #1 is about: a prompt's request holding database connections while it queues its run.
- `open-streams`: `--chats` running chats (default one per stream) followed by `--streams` open chat streams
  (`GET /sessions/{id}/events`, a reloaded tab), opened over `--ramp` seconds and held for `--hold`, while `--churn`
  other users keep starting a run and pressing Stop. Measures item #2: one Redis connection per open stream.
- `steady`: `--users` people for `--duration` seconds. Each one's sidebar works as the web app's does (ADR-076): it
  loads the chat list's first page, then polls the chats' status every 30 s (every 3 s while a chat runs, and at once
  on each run's start and end), loading the first page again whenever the status says the list changed. They open a
  chat (a new one a fifth of the time), send a prompt, read the reply, reload the chat and wait `--think` seconds.
  `--existing-chats` gives each person that many chats before the load, so their list is as long as a regular's;
  `--seed` repeats the choices.
- `long-chat`: one chat of `--messages` messages (5,000), written straight into the database as exchanges of a
  prompt, a tool call, its result and an answer, with `--images` of the prompts (20) carrying a 250 KB picture inline,
  as chats saved them before images had a table of their own. It is then opened `--opens` times (20) one after another
  as the chat page opens it: the chat, its newest page of messages, undo points and tasks, then the chat's stream from
  the newest message. Measures item #5: what opening a long chat costs, in time, bytes and API CPU per open. With
  `--api-url`, the chat is written into the database `AGENTSPACE_DATABASE_URL` names, which must be that API's.
- `terminal-reload`: one user opens a terminal on the first API server and notes its shell's process id, then reloads
  the page `--reloads` times (20), each time on the next of the `--apis` servers (2) in turn, as a load balancer that
  doesn't pin a browser would send it. Each reload asks that server for a ticket to resume the terminal, opens its
  socket, waits for `ready` and types `echo $$`. Measures item #8: how many reloads got the same shell back (the
  milestones: `terminal attached (ready)` and `the shell answered`). It can't run with `--api-url`.
- `schedule-burst`: `--schedules` chats (500), each its own user's, get a daily schedule set for the current minute
  and written straight into the database (the API allows 20 a person and makes each due at its next time), with no
  offset, so all are due at the same moment: the worst case, as schedules the API makes start spread over the 5
  minutes after their time (ADR-084). The worker's scheduler, ticking every second here, fires them all; each scheduled
  run's reply streams for `--scheduled-seconds` (20). Then `--users` people (4) send prompts on chats of their own for
  `--duration` seconds, `--think` seconds apart, each stopped if its reply hasn't ended within 30 s. The worker has
  production's 8 slots, far fewer than the burst. Measures item #10: whether a person's run starts while hundreds of
  scheduled ones wait (the route's `run started` line), and how long the scheduler took to fire them all.
- `flood`: `--users` people (10) use the app as in `steady` for `--duration` seconds (30) while one more user's script
  asks for its chat (`GET /sessions/{id}`) `--rate` times a second (500, more than one API server answers on a laptop),
  at most 64 at once, never waiting out a refusal's `Retry-After`. Measures item #11: what one runaway client costs
  everyone else. The people's routes are their own lines in the report; the flooder's is `GET /sessions/{id} (the
  flooder)`, where a 429 counts as an answer, and the notes give its answers by status.
- `big-downloads`: one user's chat gets a `--size-mb` file (25, the download cap) of random bytes written straight into
  its workspace folder, then `--downloads` downloads of it (100) start at the same moment, as the files panel's Download
  button asks for it, each read to its end and dropped as it comes. Measures item #12: the API's memory while it sends
  big files (the notes give its peak and how many downloads got the whole file). Past the per-server transfer limit
  (ADR-086) a download waits; one that waits too long is a 503, counted by status in the notes. It can't run with
  `--api-url`, since it writes into the data folder of the API it starts.

## Reading the report

- Notes: the scenario's own result in a sentence, such as how many streams stayed open to the end.
- Per route: calls, how many worked, latency, the time to the answer's status line (a stream's opening), as
  p50/p95/p99/max, and the mean size of an answer's body (a stream's: the data its events carried). Under a
  streaming route come its milestones, each timed from the request: `first event` (time to the first stream event),
  `run queued`, `run started` (a worker took it), `first piece of the reply` and `run ended`.
- Errors by kind, with what the first one said: `http 500`, `stream cut` (the server ended a stream early), `timeout`,
  `run <reason>` (a run that ended other than expected, such as `run error`), or a network error's name, such as
  `ConnectError`.
- Server numbers, sampled every `--sample-ms` (250) during the load, at their peak with the value before the load in
  parentheses: the run database's Postgres connections (in use, idle in a transaction, waiting on a lock) and the whole
  Postgres server's; each server process's open Postgres and Redis connections, CPU (100% is one core) and memory;
  Redis's connected and blocked clients, connections refused, commands run (in all, the fastest second, per run) and the
  most-run commands. With the default settings, a worker at 11 Postgres connections has its whole pool open (5 + 5
  overflow) and the heartbeat's one (ADR-079), and an API server at 10, as it opens no heartbeat connection (ADR-082):
  another request waits up to 10 s for one, then fails. With more than one process, `all N processes` is the most they
  held at one moment, which the connection budget counts. Its Redis connections are one for the stream hub's read of
  every Stream it follows (two in a worker, with the doorbell's) and at most `AGENTSPACE_REDIS_MAX_CONNECTIONS` (3) for
  commands; a command that finds those busy waits up to 5 s for one, then fails with `No connection available`
  (ADR-075). Redis's own numbers cover the whole Redis server, which every checkout's dev servers share, so keep other
  servers quiet while measuring; the process lines count only the run's own servers.
- Exceptions the servers it started logged during the load, by kind: the causes behind the client's errors.
- The load tester's own CPU: near 100% means the tool, not the API, was the bottleneck; use smaller sizes.

## Its tests

`uv run pytest loadtest` runs the tests of the report maths and the fake model. CI's pytest collects only `tests/`,
so it never runs the load test itself.
