# ADR-095 — The statement timeout rides in the transaction's BEGIN

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner (the `shortcut:` in `session/db.py`, taken up once staging showed the cost)

## Context
ADR-081 §4 sets the statement timeout in every transaction, as `SET LOCAL statement_timeout = N` from a SQLAlchemy
`begin` listener (`cap_statements`): 25 s for the app's pool (`database_statement_timeout_ms`), 5 s for the heartbeat
(ADR-079). It ends with the transaction, so nothing stays on a server connection for the pooler's next client. It
was one statement more per transaction, and it rejected sending it with asyncpg's own `BEGIN` "because it depends on
how asyncpg starts a transaction inside, which can change without notice".

That statement costs more than it looked. On the transaction pooler asyncpg's statement cache is off, so each
statement is prepared, then run: 2 round trips. On a direct or session connection (the heartbeat's), the cached
statement is 1. Staging's database is 127 ms away, and every request and every step of a run pays it.

Measured before this change, the app's pool in pooler mode (statement cache off) through a proxy that counts
Postgres protocol messages (a round trip ends at each simple query, Sync or Flush):

| | Transactions | SQLAlchemy statements | Round trips |
|---|---|---|---|
| One run, 3 tool calls, 4 model turns (`tests/`, fake model) | 19 | 66 | 246 |
| Status poll, chat list, transcript, one chat (each) | 1 | 2, 3, 4, 13 | 12, 12, 14, 32 |

How asyncpg begins (0.32.0, `asyncpg/transaction.py`, `Transaction.start`): it builds `BEGIN`, then optionally
` ISOLATION LEVEL <level>`, ` READ ONLY`, ` DEFERRABLE`, then `;`, and sends it with `self._connection.execute(query)`
with no arguments: one simple-protocol message, nothing prepared. SQLAlchemy's asyncpg dialect starts every
transaction through `Transaction.start`, lazily, just before the transaction's first statement.

## Decision
1. **The timeout goes in the BEGIN's own message.** `CappedConnection` (`session/db.py`), the asyncpg connection
   class of every engine the app makes, overrides `execute`: asked to run, with no arguments, exactly one of the 20
   texts `Transaction.start` can build (`ASYNCPG_BEGINS`), it sends `BEGIN…; SET LOCAL statement_timeout = <ms>;` as
   one simple query. Postgres runs both in order, so the setting lands inside the transaction just begun and ends
   with it (still `SET LOCAL`, still ADR-081's reason). Any other statement, a hand-written `BEGIN` included, passes
   through untouched. `PoolerConnection` is now a `CappedConnection`.
2. **Each engine keeps its own value.** `connect_args(..., statement_timeout_ms=...)` makes a subclass carrying the
   value (`capped_connection`): `create_engine` passes `database_statement_timeout_ms`, `create_heartbeat_engine`
   passes `HEARTBEAT_STATEMENT_TIMEOUT_MS` (5 s, ADR-079). A value Postgres would refuse (outside 1 to 2³¹ − 1 ms)
   fails when the engine is made instead of failing every BEGIN. The `begin` listener (`cap_statements`) is gone.
3. **The heartbeat too.** Its connection caches statements, so its `SET LOCAL` was 1 round trip, not 2; folding
   still saves that one on each beat, and keeps one mechanism for both engines.
4. **Guarded by tests** (`tests/test_db.py`), which go red if asyncpg changes how it begins: every isolation, read-only
   and deferrable combination asyncpg can send is checked to be in `ASYNCPG_BEGINS` and to leave `SHOW
   statement_timeout` at the cap inside the transaction and at the server's default after it; a stand-in pooler sees
   a transaction open with one `Q` message holding both statements and no `Parse` naming the setting; after a commit
   or a rollback the same connection shows the server's default; and `pg_sleep` past the cap is still cancelled with
   Postgres's `QueryCanceledError`, direct and in pooler mode. Changing the BEGIN text in `ASYNCPG_BEGINS` (as an
   asyncpg upgrade could) turns 9 of them red.

## Alternatives considered
- **Keep the `begin` listener** — independent of asyncpg's internals, but 2 round trips per transaction on the
  transaction pooler: at staging's distance about 250 ms on every request (measured below).
- **The timeout as a role setting** — rejected in ADR-081 for the same reasons as then: one value for migrations,
  the heartbeat and the pool, and a manual step outside the code.
- **`server_settings` when connecting** — Supavisor drops startup parameters in transaction mode (ADR-081), and a
  session-wide setting would reach the next client anyway.
- **Override `Transaction.start` or SQLAlchemy's `_start_transaction`** — the same dependency on internals, on code
  with more of them (asyncpg's transaction state checks; a private SQLAlchemy method). `execute` is public, and the
  BEGIN text is easy to pin in a test.
- **Match any query starting with `BEGIN`** — would also rewrite a hand-written `BEGIN` or one a library sends
  without the trailing `;`, whose result or state nobody tested here. An exact match changes only asyncpg's own.

## Consequences
- **Measured after**, the same proxy and run:

  | | SQLAlchemy statements | Round trips |
  |---|---|---|
  | One run, 3 tool calls | 66 → 47 | 246 → 208 |
  | Each request above | one fewer | two fewer (12 → 10, 12 → 10, 14 → 12, 32 → 30) |

  Per transaction on the transaction pooler: 1 statement and 2 round trips fewer; on the heartbeat's cached
  connection, 1 round trip fewer.
- **Latency**, the load-test API (`loadtest.server`, one chat of 6 turns) with its pool through a local Supavisor
  2.10.6 in transaction mode (Pool Size 15) behind a proxy delaying each chunk, median of 15 calls, two rounds each:

  | Route | 63 ms each way, before → after | ~1 ms, before → after |
  |---|---|---|
  | Status poll | 1176–1181 → 912–919 ms | 31–35 → 26–27 ms |
  | Chat list | 1436–1438 → 1177 ms | 41–43 → 34 ms |
  | Transcript | 1698–1704 → 1435–1439 ms | 49–50 → 43–46 ms |
  | One chat | 4052–4075 → 3806 ms | 120–125 → 112–117 ms |

  Through Supavisor, 30 clients × 40 transactions each on 15 server connections: every transaction saw its own
  client's cap, and no `SHOW statement_timeout` outside one saw anything but the server's default; no
  `ESESSIONLEAK`.
- **An asyncpg upgrade can break it**, which ADR-081 feared; the tests in §4 make that a red build, not a silent loss
  of the cap. If asyncpg ever begins differently, add its text to `ASYNCPG_BEGINS` or go back to a listener.
- SQLAlchemy's `before_cursor_execute` no longer sees the timeout: a test counting statements counts one fewer per
  transaction (`tests/test_append.py`: a message's save is now its transaction's only statement).
- SQLAlchemy's own ping (`pool_pre_ping`, ADR-027) begins a transaction too, so it carries the setting: same message,
  no extra trip.
