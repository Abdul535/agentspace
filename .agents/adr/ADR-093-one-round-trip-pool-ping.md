# ADR-093 — The pool pings a connection with one simple query, with a timeout

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner (staging latency; the defaults are recorded here)

## Context
Both engines in `session/db.py` (the app's pool and the heartbeat's, ADR-079) checked every pooled connection before
handing it out (`pool_pre_ping`), so a connection the server or a pooler dropped while it sat idle was replaced
instead of failing the request (ADR-027). SQLAlchemy's asyncpg dialect pings with three statements (`_async_ping`):
`BEGIN`, `fetchrow(";")`, `ROLLBACK`. It opens the transaction for PgBouncer's transaction mode (SQLAlchemy issue
#10226), because `fetchrow` uses the extended protocol: prepare, then run, two messages that a transaction pooler could
send to two different server connections. On the transaction pooler asyncpg caches no statement (ADR-081 §5), so the
`;` is prepared and run in two round trips: **four round trips on every checkout**. A heartbeat transaction's
statement log read `BEGIN; ROLLBACK; BEGIN; SET LOCAL statement_timeout…; SELECT…; COMMIT;`.

Staging's API runs in Singapore and its database in Mumbai, 127 ms apart, so the ping alone added about half a second
to every request. In one region it is still 3 needless round trips per request, and each one a Supavisor transaction.

The ping also had no timeout of its own: a connection that went silent (a pooler that stopped answering, a network
path that dropped) held its request, or the heartbeat, until TCP gave up, minutes later (ADR-079's `shortcut:`).

## Decision
**In one line:** `ping_before_use` (`session/db.py`) replaces `pool_pre_ping` on both engines: one simple query
(`SELECT 1`) on each checkout but the first, with a timeout, and a dead connection replaced by a new one before the
caller gets it.

1. **One simple query.** A pool `checkout` listener runs `execute("SELECT 1", timeout=…)` on the raw asyncpg
   connection. With no arguments asyncpg sends it as a simple query: one message, no prepare, which Postgres runs as a
   transaction of its own. A transaction pooler hands it to one server connection whole, so it needs no `BEGIN` around
   it, unlike the extended protocol of #10226. Nothing is left on the server connection.
2. **Not on a new connection.** A `connect` listener marks a new connection; its first checkout skips the ping, as
   `pool_pre_ping` did: it just answered its login.
3. **A timeout: the engine's connect timeout.** 10 s for the pool, 5 s for the heartbeat
   (`POOL_CONNECT_SECONDS`, `HEARTBEAT_CONNECT_SECONDS`): a connection that answers slower than a new one could be
   opened is treated as dead. On a timeout asyncpg also sends Postgres a cancel, on a short connection of its own.
4. **Only a dead connection is replaced.** A ping that times out, breaks the socket, or finds the connection closed
   by the server or a pooler (`DEAD_CONNECTION_ERRORS`, or the connection reports itself closed) terminates the
   connection at once and raises SQLAlchemy's `DisconnectionError`. The pool (`_ConnectionFairy._checkout`) then
   discards that one connection, opens a new one and hands it out unpinged; it tries twice before giving up with
   `This connection is closed`. Any other error fails the checkout once, as any database error fails a request,
   raised as SQLAlchemy's `OperationalError` (the asyncpg error in `.orig`), as `pool_pre_ping`'s errors were, so code
   that catches `SQLAlchemyError` still catches it. `pool_pre_ping` invalidated the whole pool when a ping found a dead connection; this replaces only
   the one that failed, and each other dead one fails its own ping.

## Alternatives considered
- **Keep `pool_pre_ping`.** Correct, and four round trips per request on the transaction pooler.
- **No ping; rely on SQLAlchemy noticing a disconnect when a statement fails.** No round trip, but the request that
  draws a dropped connection fails: Supavisor and Postgres drop idle connections (restarts, idle timeouts), and a
  route can't safely retry its own statements.
- **Override the dialect's `do_ping`** with the same one-query ping. No listener, and SQLAlchemy skips new connections
  itself; but it patches a method on the dialect object, and a ping that fails invalidates the whole pool.
- **Ping only connections idle longer than N seconds.** Fewer pings, but every request in a quiet period still pays
  one, and a connection dropped sooner than N fails its request.
- **Fold the ping into the transaction's first statement** (send `SET LOCAL` and the ping together). Fewer round
  trips still, but it reaches into how asyncpg starts a transaction, which ADR-081 already declined.

## Consequences
- **Measured** with `apps/api/loadtest`'s server and fake model, the pool on the transaction pooler's settings
  through a proxy that delays each direction by the given time; round trips are the median count of the proxy's
  client-to-server chunks per request at 1 ms (at 63 ms the same counts, plus other pool work that overlapped the slower requests). Every
  route is 3 round trips shorter (nine requests a route): at 63 ms each way (staging's 127 ms), 380–390 ms faster; at 1 ms, 7–9 ms.

  | Route | Round trips | 63 ms each way, median | 1 ms each way, median |
  |---|---|---|---|
  | `/sessions/status` | 10 → 7 | 1,159 → 771 ms | 28 → 21 ms |
  | `/sessions?limit=50` | 12 → 9 | 1,422 → 1,028 ms | 34 → 25 ms |
  | `/sessions/{id}` | 32 → 29 | 3,978 → 3,601 ms | 97 → 88 ms |
  | `/sessions/{id}/messages` | 14 → 11 | 1,668 → 1,285 ms | 40 → 32 ms |
  | `/provider-keys` | 12 → 9 | 1,415 → 1,026 ms | 34 → 25 ms |

- **A connection that went silent while idle** fails its ping within the timeout and is replaced, so the heartbeat
  waits at most 5 s for it (ADR-079 §2's worst case gains those 5 s: a check-in still lands within 25 s once a frozen
  database answers, well inside 90). One that goes silent mid-statement still holds its caller until TCP gives up:
  that `shortcut:` stays in `create_heartbeat_engine`.
- **A ping slower than its timeout drops a connection that was alive.** A database frozen for longer than 10 s
  (the pool) or 5 s (the heartbeat) has its pooled connections closed one by one as they're checked out, and new ones
  opened in their place, never more at once than the pool allows. Accepted: a connection that slow is as good as dead
  to its request, which would otherwise wait with no bound, and the new one waits on the same database.
- **Every checkout but a new connection's still costs one round trip.** A request that checks out twice (ADR-074's
  `release`) pays it twice.
- **The test watch** (`tests/connection_watch.py`, ADR-074) counts the pool's second try at the same checkout as the
  same connection.
- **Tests** (`tests/test_db.py`): a checkout sends exactly one simple-query message through a stand-in pooler, for
  both engines; a connection killed with `pg_terminate_backend` while idle is replaced and the request succeeds; one
  whose answers stop is replaced within the timeout; any other error fails the checkout once, without retrying.
- **Supersedes in part** ADR-081 §5 (the pool's ping runs outside a transaction, as one simple query, not inside
  one), ADR-079 (the heartbeat's ping has a timeout, so an idle connection that went silent no longer holds it until
  TCP gives up) and ADR-027 (`ping_before_use` replaces `pool_pre_ping`).
