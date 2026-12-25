# ADR-088 — CI runs the API tests in four shards, beside a separate lint job

- **Status:** Proposed
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
CI (ADR-010) took about 8 minutes a run, and 7 of them were one step: `pytest` in the `api` job, 1,346 tests one at a
time. Every other job (web, landing, infra) finishes in under 1.5 minutes, so the API tests alone set how long a
pull request waits. Each test already gets its own copy of a migrated template database and its own Redis key prefix
(`tests/conftest.py`), so tests don't share state and any subset of them can run anywhere.

T3 Code (pingdotgg/t3code) splits its web tests over a `matrix: shard: [1, 2]` and uses one final job as the check
branch protection requires. OpenMausBot shards its tests too (ADR-010).

## Decision
- `tests/conftest.py` takes `--shard i/n`: it keeps every n-th collected test starting at the i-th (round-robin) and
  reports the rest as deselected. Round-robin rather than by file, so a file full of slow tests spreads over every
  shard.
- `ci.yml` splits the old `api` job into:
  - `api-lint`: `uv sync --locked`, ruff check, ruff format, ty. No Postgres or Redis, so it starts at once.
  - `api-test`: a `matrix` of four shards, each with its own Postgres and Redis service containers, running
    `pytest --shard N/4`. `fail-fast: false`, so one failing shard still lets the others report their failures.
  - `api`: named `api (ruff, ty, pytest)` like the old job, so the branch protection rule stays as it is. It passes
    only when `api-lint` and every shard passed.
- Locally, `pnpm check` still runs every test in one process.

## Alternatives considered
- **pytest-xdist in the one job** — workers on one runner share its 4 CPUs with Postgres, Redis and moto; some tests
  that wait on timers then fail. Left for its own change; sharding keeps each test's conditions as they were.
- **pytest-split or pytest-shard plugins** — pytest-split balances by recorded durations, but needs a durations file
  kept up to date in the repo; a dozen lines in conftest does the round-robin.
- **More shards** — each shard pays about 50 s of fixed setup (service containers, uv, ripgrep) and holds a job slot;
  the free plan runs 20 jobs at once and Dependabot opens several PRs together. Four keeps a run at 9 jobs.
- **Faster runners (Blacksmith, Depot)** — paid per minute beyond a free tier, and they need an app installed on the
  account; standard GitHub runners are free on a public repo. Worth measuring after this.

## Consequences
- A run's API tests take about a quarter of the time; the wall clock is roughly setup plus a quarter of the suite.
- A run uses more runner minutes (setup four times over): free on this public repo, but it would cost on a private one.
- A new check for the API goes into `api-lint` or every shard, and the gate job's `needs` lists any new API job.
- When the suite grows, add shards to the matrix: the job names and `--shard` read its size.
