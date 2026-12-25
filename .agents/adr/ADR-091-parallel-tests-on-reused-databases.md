# ADR-091 — Tests run in parallel, on databases emptied and reused between tests

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
`pnpm check` runs before every commit (ADR-010). Its pytest step went from about 30 s in mid-November to about
325 s by late December (1,346 tests), so each commit waited around five minutes. An audit of the coding agents'
tool calls found commits and `pnpm check` runs as the biggest wait in Bash.

Two causes, measured on the 14-core dev Mac:
- **One test at a time.** pytest used one core.
- **A new database per test** (ADR-027): `CREATE DATABASE … TEMPLATE` (~0.2 s) and `DROP DATABASE … WITH (FORCE)`
  (~0.5 s) after each test. A drop forces a Postgres checkpoint, so drops from parallel workers queue behind each
  other: with 14 workers each test paid 0.8–1.5 s for its database. Setup and teardown were 78% of the suite's time.

## Decision
- **Parallel workers with pytest-xdist.** `pnpm check:api` and CI run `pytest -n auto --maxprocesses 8`. Each worker is
  its own process, so it makes and migrates its own template (the run prefix holds its process id); nothing else
  changes in the fixtures. Plain `uv run pytest` stays serial, so running one test file doesn't start 8 workers.
  At most 8: the timing-sensitive tests (heartbeats, races) start missing their windows when every core is busy.
- **A used database is emptied and handed to the next test instead of dropped** (`pg.reset_database`): end the
  test's leftover connections, `TRUNCATE` every table, and put back the rows the migrations seed (the local user).
  About 60 ms, against 0.4–1.5 s for drop and copy.
- **Only when its schema is unchanged.** The template's schema fingerprint (columns, indexes, constraints, Alembic
  revision) is compared first. A test that downgraded, altered or dropped its database gets it dropped as before, so
  no test needs a marker.

Measured on the same machine with other work running: the suite went from 325 s (serial, a copy per test) to about
70 s; the database part alone from 0.8–1.5 s to about 0.1 s per test under parallel load.

## Alternatives considered
- **xdist alone** — 2.5× (325 s to 128 s): the drops' checkpoints become the bottleneck.
- **Dropping in a background thread** — the test doesn't wait, but the checkpoints still queue on the server.
- **Keep every copy and drop at the end** — no checkpoints during the run, but 1,346 copies of an 8.8 MB database.
- **A rolled-back transaction per test** — rejected by ADR-027 for the same reasons: the app opens its own
  connections and commits.
- **`-n auto` in `addopts`** — every one-file run would start a worker per core and migrate a template in each.

## Consequences
- A full `pnpm check` is a few times faster; CI's api job uses its runner's 4 cores.
- A test that leaves a thread or process writing after its fixtures end could leave rows for the next test on the
  same worker; with a drop those writes failed. Fixtures stop what they start before `database_url` tears down,
  which is torn down last.
- A table a migration seeds is restored from the template's rows; a seeded table that references another seeded one
  would need the inserts ordered.
- Timing-sensitive tests are more exposed to a loaded machine. `--maxprocesses 8` keeps headroom; a test that still
  flakes there should get a wider window or an event instead of a sleep.
