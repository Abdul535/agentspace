# ADR-111 — Checks run side by side, and only where something changed

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** project owner

## Context
The pre-commit hook (ADR-010) ran every check one after another and took 7 min 2 s on the 20-core dev machine, 6 min 23 s
of it pytest running one test at a time. CI took 6 to 9 minutes, nearly all of it the same tests in the `api` job. Seven
PRs of 2026-12-25 (#120, #125 to #129, #131) each sped up a piece; they overlapped and conflicted, and none was merged.
This takes the best of them as one design.

## Decision
**Tests run on several workers** (pytest-xdist): `-n auto --maxprocesses 8 --dist worksteal` in `pnpm check:api`. Plain
`uv run pytest` stays one process, so running one file starts no workers. Each worker migrates its own template database;
every test already had its own database, Redis prefix and folders. A test that hangs for 120 s ends its worker
(`--timeout-method=thread`), which xdist replaces: pytest-timeout's default stopped the test but left its cleanup
hanging with no limit, and the whole run with it. The report names the test; run it alone for the stacks.

**The tests have their own Postgres** (`agentspace_test_db`, port 55432, started by `scripts/db.sh --server`): the dev
server's image, with its data in RAM and nothing flushed to disk. A new database per test, made and dropped, takes 25 ms.
It accepts 400 connections: three suites at once used 121, and the dev server, which every checkout's app shares, stops
at 100. Its write-ahead log is kept to 128 MB: at the usual 1 GB, three suites filled the 2 GB RAM disk and the server went
down under all of them; now they peak at 556 MB. In CI the Postgres service has its disk flushes turned off instead.

**CI splits the tests over four machines** (`api test (1/4)` to `(4/4)`, two workers each; `--shard i/n` in
`tests/conftest.py`), with lint and types in a job beside them. The required check `api (ruff, ty, pytest)` keeps its name
and is now a gate: green only when lint and all four shards passed, red when one failed or was cancelled, and skipped, as
before, for a PR that can't affect the API (ADR-089).

**`pnpm check` runs its four parts side by side** (`scripts/check.sh`): infra, api, web, landing. A failure doesn't stop
the others, so one run shows everything that is wrong.

**The hook leaves out a part whose files already passed.** Each part has a fingerprint, a hash of the names and contents
of every file it reads. The hook skips the part when that fingerprint passed before in this clone, in any worktree, or
equals the one of the `dev` commit the branch left from, which CI checked in full. Nothing is assumed about the last
commit: after a rebase, or a commit that never passed, the fingerprint is new and the part runs. A part whose files were
edited while it ran isn't remembered.

**One list says which part reads which files** (`scripts/check-parts.sh`), for the hook and for CI's `changes` job. A file
it doesn't know runs everything, and so now does the root `package.json`, which holds the check commands. Pushes to `dev`
still run everything.

**A test waits for what it needs, not for a time.** Full suites run three at once showed nine races that a quiet machine
hides. Two were bugs in the app: adding the to-do server twice at once could answer 409, and an MCP server whose command
doesn't exist could be reported as a stopped computer. Seven were in the tests. All are fixed at their cause.

| | Before | After |
|---|---|---|
| Hook, everything changed or `pnpm check` | 422 s | 69 s (76 s with the 90 tests of ADR-110) |
| pytest alone | 383 s | 63 s |
| Hook, web change only | 422 s | 15 s |
| Hook, notes only, or a tree that passed | 422 s | under 1 s |
| Three checkouts testing at once | not possible on the dev server | 155 s each |

## Alternatives considered
- **Emptying and reusing databases between tests** (#127) — as fast on the dev server, but 80 lines that must put a
  database back exactly, and a late write from one test could reach the next. With the data in RAM a fresh one costs the
  same.
- **More workers** — 12 on the dev machine saved 4 s of 63. Four per CI machine saved about 8 s in a local imitation, and
  failed a timing-sensitive test there and in #129.
- **Skipping by comparing with the last commit** (#128) — simpler, but trusts that the last commit passed, which a rebase
  or `--no-verify` breaks.
- **Skipping only a whole tree that passed** (#126) — safe, but one edited note runs everything again.
- **`pytest-split` or `pytest-shard`** for the CI split — a dependency for ten lines.

## Consequences
- The hook can't see a change outside git's files: an edited `.env`, or a `node_modules` that doesn't match the lockfile.
  `pnpm check` always runs everything, and so does CI on `dev`.
- A part that starts reading a file outside its folder needs a line in `scripts/check-parts.sh` and a case in
  `scripts/check.test.sh`.
- A full CI run is nine jobs instead of five, on machines that are free for a public repo; a burst of PRs can queue, as a
  free account runs 20 jobs at once.
- The tests' Postgres is one more container: about 400 MB of RAM in use, its data capped at 2 GB, empty after a restart.
- Tests share the machine with seven others, so one that leans on timing fails sooner. Fix the wait, not the worker count.
