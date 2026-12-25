# ADR-088 — Tests on their own Postgres, in RAM, with no disk flushes

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
ADR-027 gives every test a fresh copy of a migrated template database on the local Supabase Postgres, which every
checkout also uses for dev. It put a copy at about 22 ms. With 1,300 tests the suite now takes 4–9 minutes, but uses
less than half of one core: it mostly waits. Postgres's own counters show why. Every `DROP DATABASE` forces a
checkpoint, which flushes all pending writes to disk across the whole server (123,961 forced checkpoints since
2026-12-15). Measured on the dev server: create 64 ms, **drop 497 ms** (max 920 ms) per test. Several worktrees running
tests at once queue behind each other's checkpoints and slow the dev database for everyone. The pre-commit hook runs
the whole suite, so every commit pays this.

## Decision
- `scripts/db.sh --server` (which `pnpm check:api` already runs) also starts `agentspace_test_db`: the dev server's
  image, on `127.0.0.1:55432`, data on a tmpfs (RAM, 2 GB cap), started with `fsync=off`, `synchronous_commit=off`,
  `full_page_writes=off` and `max_connections=300` (room for parallel test workers). The same container serves every
  checkout, like Redis.
- `tests/pg.py` makes test databases there by default; `AGENTSPACE_TEST_DATABASE_URL` still overrides it.
- CI's Postgres service gets the same three settings through `ALTER SYSTEM` before the tests run.
- Each test still gets a fresh copy of the template (ADR-027 is unchanged there). Measured: create 12 ms, drop 3 ms.
  `test_users.py` + `test_web_tools.py` (72 tests): 44.8 s → 12.1 s.

## Alternatives considered
- **`fsync=off` on the dev server** — no new container, but a crash of the Docker VM could corrupt the dev data every
  checkout shares. Test data is throwaway; dev data isn't.
- **Reuse and empty databases instead of dropping them** — avoids the drop entirely; being built separately with
  pytest-xdist (`perf/parallel-pytest`). The two add up: emptying is cheaper too without flushes, and parallel workers
  stop slowing the dev database.
- **Drop in a background thread** — hides the wait inside one run, but the checkpoints still hit the shared server.

## Consequences
- One more container, about 100 MB plus the databases in use (each test's copy is dropped when it ends).
- Restarting Docker or the container empties it; the next run migrates its template again, as every run already does.
- Tests no longer touch the dev server, so a long test run doesn't slow `pnpm dev:api` in any checkout.
