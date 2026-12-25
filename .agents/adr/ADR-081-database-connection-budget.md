# ADR-081 — A database connection budget, and the transaction pooler for requests and runs

- **Status:** Accepted; superseded in part by ADR-082 (an API task opens no heartbeat connection, so with the transaction pooler it needs none on the session pooler, whose share is divided over the worker tasks), by ADR-093 (§5: the pool's ping is one simple query outside a transaction), and by ADR-095 (§4: the timeout is sent in asyncpg's own `BEGIN`, the alternative rejected below)
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #13; the defaults are recorded here)

## Context
Every API and worker process opens up to 11 Postgres connections: a pool of `AGENTSPACE_DATABASE_POOL_SIZE` (5), as
many again in overflow when busy (ADR-027), and the heartbeat's own one (ADR-079). Nothing else in a process opens
its own; migrations are a separate one-off process. A busy process uses all 11: `burst-send` 50 and `steady` 20
users (`apps/api/loadtest`, one API and one worker, direct to Postgres) each took the API to 11, the worker to 4 to
8; with two APIs and two workers, `burst-send` 50 had 34 open at once (11, 11, 6, 6).

Production connects through Supabase's **session pooler** (ADR-030 §5), where each client connection is a Postgres
connection of its own, and Supavisor lets one database user have only the project's **Pool Size** of them at once
(15 by default up to the Medium compute size). A client past that waits for a slot, then is refused with
`max clients reached in session mode` (Supavisor's `EMAXCONNSESSION`). Production's Terraform runs 1 API task
(`deploy.sh`) and up to 4 workers (`workers_max`), and a rolling deploy runs the old tasks beside the new ones
(`deployment_maximum_percent = 200`): up to 10 processes, 110 connections, plus the migration task, against 15.
Staging's VPS (ADR-060) has 2 processes, 22, against 15.

Three more things turned up, each checked against a local Supavisor 2.10.6 (the version Supabase's CLI runs):

- **The statement timeouts never reached Postgres through Supavisor.** asyncpg sent them when connecting (a startup
  parameter); Supavisor passes on only the user, database, `application_name` and `search_path`. `SHOW
  statement_timeout` read `1234ms` direct and `0` through both of its ports, so production ran without the app's 25 s
  cap (ADR-027) and the heartbeat's 5 s one (ADR-079).
- **Uniquely named prepared statements pile up on a transaction pooler.** ADR-027 gave each statement a unique name on
  port 6543; nothing closes them, so they stay on the server connection: 200 transactions through Supavisor's
  transaction port left 155 on its 4 server connections.
- **asyncpg changes a session setting by itself.** To look up a type it has no codec for (the chat list's status poll
  reads a `varchar[]`), it turns JIT off for the session and back on (`set_config('jit', …, false)`). Supavisor 2.10
  can refuse that in transaction mode (`txn_mode_leak_action`): with it on, every status poll of a `steady` run through
  the transaction pooler failed (`ESESSIONLEAK`). What Supabase's hosted pooler is set to isn't published.

The **transaction pooler** (port 6543 on the same host, the same user) lends a client a Postgres connection for one
transaction only, so every client shares Pool Size connections; what a session keeps (a `SET`, a session advisory
lock, `LISTEN`, a named prepared statement, a temporary table) is lost or reaches another client. The app uses none
of them: no advisory locks; no `LISTEN`/`NOTIFY` (the run queue's doorbell is Redis, ADR-037 §6); no temporary tables
or `WITH HOLD` cursors; no `SET` but the one below. Its row locks (`FOR UPDATE`, and `SKIP LOCKED` when a worker takes
a run or the scheduler a schedule) last only their transaction, and its transactions are short (ADR-074).

## Decision
**In one line:** a written budget that Terraform checks before every apply and each process checks at startup;
requests and runs through the transaction pooler, the heartbeat and migrations on the session pooler; the statement
timeout set in every transaction; nothing left on a transaction pooler's connection for the next client.

1. **The budget.** Per process: pool + overflow + the heartbeat's 1 = `2 × db_pool_size + 1`
   (`Settings.database_connections` counts the part on `database_url`). At the most: `2 × (api_max + workers_max)`
   processes (a rolling deploy doubles them), and 2 connections kept free on the session pooler, for the migration task
   and a person with psql.

   | Pooler | Clients at the most | Limit | Production (`prod.tfvars`) |
   |---|---|---|---|
   | Session (`DATABASE_URL`, port 5432) | processes × (`2 × pool + 1`, or 1 through the transaction pooler) + 2 | Pool Size: `db_session_clients` (15) | 10 × 1 + 2 = **12** of 15 (session pooler only: 10 × 11 + 2 = 112) |
   | Transaction (port 6543) | processes × `2 × pool` | Max Client Connections: `db_transaction_clients` (200) | 10 × 10 = **100** of 200 |

   Postgres itself then sees at most Pool Size connections from each pooler mode (Supavisor keeps one pool per user,
   database and mode), so 2 × 15 = 30, plus Supabase's own services (Auth, Storage, PostgREST), under the compute
   size's 60 on Nano and Micro. Staging's VPS: 2 processes and no overlap, so 2 × 1 + 2 = 4 of 15 and 20 of 200.

   Supabase's published limits ([compute and disk](https://supabase.com/docs/guides/platform/compute-and-disk), read
   2026-12-22; max connections are recommended values, which can be changed):

   | Compute | Postgres max connections | Pooler max clients | Default pool size |
   |---|---|---|---|
   | Nano (Free), Micro | 60 | 200 | 15 |
   | Small | 90 | 400 | 15 |
   | Medium | 120 | 600 | 15 |
   | Large | 160 | 800 | 20 |
   | XL | 240 | 1,000 | 20 |
   | 2XL | 380 | 1,500 | 25 |
   | 4XL | 480 | 3,000 | 32 |

   Pool Size is per database user, and every Supavisor pool reads it
   ([connection management](https://supabase.com/docs/guides/database/connection-management),
   [pooling and limits](https://supabase.com/docs/guides/database/connecting-to-postgres/pooling-and-limits));
   Supabase suggests keeping it under 40% of max connections when PostgREST is busy, else under 80%. A session-mode
   client holds a Postgres connection until it leaves, up to Pool Size, and others wait
   ([Supavisor FAQ](https://supabase.com/docs/guides/troubleshooting/supavisor-faq-YyP5tI)). **Not verified:**
   production's compute size, Pool Size and Max Client Connections (the defaults above are assumed), the version of
   Supavisor Supabase hosts, and whether it opens a pool's connections at once or as clients come.
2. **Enforced where it's cheap.**
   - Terraform (`infra/terraform/database.tf`): `api_max`, `workers_max`, `db_pool_size`, `db_transaction_pooler`,
     `db_session_clients` and `db_transaction_clients` are variables, and a precondition fails `plan`, saying which
     to change, when either pooler's peak goes over its limit. Each task gets `AGENTSPACE_DATABASE_POOL_SIZE`,
     the pooler's port when it's on, and `AGENTSPACE_DATABASE_CONNECTION_BUDGET`: its share of the session pooler,
     `(db_session_clients − 2) ÷ processes`, rounded down (1 in production).
   - The app (`config.py`): a process whose `database_connections` is over `AGENTSPACE_DATABASE_CONNECTION_BUDGET`
     refuses to start, saying why, so a pool size changed by hand in a task definition can't go over it silently.
     Unset (locally), nothing is checked.
3. **Which pooler for what.** `AGENTSPACE_DATABASE_TRANSACTION_POOLER_PORT` sends the pool, so every request, run,
   schedule and sweep of an API or worker, to that port on `DATABASE_URL`'s host, with the same user and password: no
   new secret. Unset, everything uses `DATABASE_URL` as before; that's the default, and locally Postgres is direct.
   - **Workers too:** a run's transactions are as short as a request's (ADR-074), and their row locks need no session.
   - **The heartbeat stays on `DATABASE_URL`**, a Postgres connection of its own: through the transaction pooler it
     would wait behind every server's transactions for one of 15 shared connections, which ADR-079 exists to prevent.
   - **Migrations stay on `DATABASE_URL`:** `CREATE INDEX CONCURRENTLY` runs outside a transaction, where a statement's
     prepare and run could reach two different server connections, and a migration wants no statement timeout.
4. **The statement timeout is set in every transaction**, as `SET LOCAL statement_timeout` when it begins
   (`cap_statements`, a SQLAlchemy `begin` listener): 25 s for the pool, 5 s for the heartbeat. It ends with the
   transaction, so nothing stays on the connection for the next client, and no pooler can drop it. One statement more
   per transaction: one round trip on a direct or session connection, two (prepare, run) on the transaction pooler.
5. **Nothing for the session on a transaction pooler.** asyncpg's and SQLAlchemy's statement caches are off, and
   statements are unnamed: each replaces the last on its server connection, so none is left behind. Every statement
   runs inside a transaction (SQLAlchemy begins one first; the pool's ping does too), so a statement's prepare and run
   reach the same server connection. asyncpg is told the server has no JIT (`PoolerConnection`), so its type lookups
   set nothing; with JIT on they take about 4 ms, as before. A `DATABASE_URL` on port 6543 gets the same treatment.

## Owner steps
1. **Read the pooler settings** of each project (Supabase → Database → Settings → Connection pooling): Pool Size
   and Max Client Connections. If they aren't 15 and 200, set `db_session_clients` and `db_transaction_clients` in
   `infra/terraform/env/<env>.tfvars` to them (and, for staging, `AGENTSPACE_DATABASE_CONNECTION_BUDGET` in
   `infra/vps/docker-compose.yml`: `(Pool Size − 2) ÷ 2`, rounded down).
2. **Staging (VPS):** `infra/vps/deploy.sh`. Its compose file sends the pools through port 6543. Then use the app
   (open chats, send a prompt, wait for the reply) and check the logs show no `ESESSIONLEAK` or `EMAXCONN` errors.
3. **Production:** `ENV=prod infra/terraform/tf.sh plan`: the API and worker task definitions gain the three
   variables, and `terraform_data.database_budget` is created. `apply`, then `ENV=prod infra/scripts/deploy.sh`; the
   migration task still runs on `DATABASE_URL`. `DATABASE_URL` stays the session pooler's: no secret changes.
4. **Check** in Supabase's SQL editor that the connections stay inside the budget while the app is busy:
   `select usename, application_name, state, count(*) from pg_stat_activity group by 1, 2, 3 order by 4 desc;`.
5. **To go back**, set `db_transaction_pooler = false`: `plan` then says how far over the session pooler the sizes
   are, until `workers_max` or `db_pool_size` come down or Pool Size goes up.

No role setting is needed: the timeouts come from the app (§4). A role-level `statement_timeout` would also hold
migrations and the heartbeat to one value.

## Alternatives considered
- **Stay on the session pooler and raise Pool Size.** Production's peak is 112 connections; a Nano or Micro project
  allows 60 in all, and Supabase's own services need some of them.
- **Only the API on the transaction pooler.** Four workers still need 4 × 11 = 44 session connections at peak.
- **The heartbeat through the transaction pooler too.** One fewer session client per process, but its check-ins
  would queue behind every server's transactions again (ADR-079).
- **A separate URL for the pool** instead of a port: would allow a pooler on another host, but it's a new secret to
  set, and Supabase's transaction pooler is the same host and user on port 6543.
- **Supabase's dedicated pooler (PgBouncer)**: Pro plan and up, and IPv6 only without the IPv4 add-on, which Fargate's
  default networking can't reach (ADR-030 §5).
- **The timeout as a role setting** (`alter role … set statement_timeout`): no cost per transaction, but one value for
  every connection of the user, migrations and the heartbeat included, and a manual step outside the code.
- **The timeout appended to asyncpg's `BEGIN`** (a custom connection class): no extra statement, but it depends on how
  asyncpg starts a transaction inside, which can change without notice.
- **`text[]` instead of `varchar[]` in the status poll**, so asyncpg needs no type lookup: fixes that query, but the
  next array or enum a query reads would bring the session setting back. `PoolerConnection` leans on a private field
  of asyncpg instead; a test that watches what reaches the pooler fails if an upgrade changes that.
- **A Terraform `check` block** instead of a precondition: it only warns, so an apply could still start tasks that go
  over the budget, or refuse to start.

## Consequences
- **Measured** (`apps/api/loadtest`, two APIs and two workers, the most this machine runs side by side), through a
  local Supavisor 2.10.6 set like a small Supabase project (Pool Size 15, 200 clients, leak check on), each process
  given a budget of 3 (`(15 − 2) ÷ 4`):

  | Scenario | Session pooler only (production until now) | Transaction pooler (this change) |
  |---|---|---|
  | `burst-send` 50 | 21 of 50 answered: 13 `http 500`, 16 runs ended in `error`, `EMAXCONNSESSION` in all four processes; 44 connections to the pooler at once | 50 of 50; 28 connections to the poolers at once, 4 of them to the session pooler; Postgres saw at most 20 |
  | `steady` 20 users, 60 s | 85 replies; 169 requests failed, p95 up to 2.6 s | 107 replies, none failed; Postgres saw at most 15 |
  | Opening a chat, p50 | 25 ms | 39 ms |

  Before `PoolerConnection`, the same `steady` run lost all 259 status polls to `ESESSIONLEAK`. Direct to Postgres,
  before and after the change: `burst-send` 50 with one API and one worker still took the API to 11 connections (p50
  281 ms → 280 ms), `steady` to 11 (opening a chat 21 ms → 21 ms), so the per-transaction `SET LOCAL` costs nothing
  measurable there. The backend suite, run through the same Supavisor with each app's pool on its transaction port:
  1,212 passed and Supavisor logged no session leak. Of the 12 that failed, 10 passed when run again (Supavisor had
  timed out opening connections while 1,200 test databases came and went), one's instant check raced a commit that is
  slower through the pooler (the connection came back within 0.4 s), and the budget test read the pooler port from
  the environment (it now sets its own).
- **Each request takes longer through the transaction pooler:** each statement is prepared and run in two round trips,
  and the timeout is one statement more per transaction. Opening a chat went from 25 to 39 ms at p50 locally, where
  Docker's network on a Mac makes each round trip slow; worth measuring on staging.
- **The statement timeouts now apply in production:** a statement past 25 s (a heartbeat's past 5 s) is cancelled and
  its request or beat fails, as ADR-027 and ADR-079 meant.
- **At most Pool Size transactions run at once across every task** through the transaction pooler; the others wait in
  Supavisor's queue. A long transaction holds one of those 15 for everyone, so they stay short (ADR-074).
- **Raising `workers_max`, `api_max` or `db_pool_size` can now fail `plan`,** with the numbers and what to change.
- **A change that needs session state** (an advisory lock, `LISTEN`, a session `SET`) breaks on the transaction
  pooler; Supavisor drops the connection with `ESESSIONLEAK` when its leak check is on. Use the transaction-scoped
  form (`pg_advisory_xact_lock`, `SET LOCAL`), or Redis as the doorbell does.
- **Supersedes in part** ADR-027 (the statement timeout is set per transaction, not when connecting; on a transaction
  pooler statements are unnamed, not uniquely named) and ADR-030 §5 (the pool may go through the transaction pooler;
  `DATABASE_URL` stays the session pooler, for the heartbeat and migrations).
