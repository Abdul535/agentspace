# ADR-101 — Evals run on a database next to the checkout's own

- **Status:** Accepted (built 2026-12-28)
- **Date:** 2026-12-28
- **Deciders:** project owner

## Context
ADR-066 §2 runs the eval API on `agentspace_evals`, one database for every checkout. The eval API migrates it on start.
A branch that adds a migration therefore moves it to a revision no other checkout knows, and from then on their evals
stop at startup ("Can't locate revision"). Seen 2026-12-28 while building ADR-099/100: evals on `dev` failed until
the shared database was downgraded by hand. `pnpm db:own` (`scripts/db.sh`) already gives such a branch its own dev
database, but `uv run agentspace-evals` neither used it nor loaded `.worktree.env`, where that database is written.

## Decision
1. The eval API's database follows the checkout's: `agentspace_evals` when the checkout uses the shared `postgres`
   database, `<its own database>_evals` when it has its own (`eval_database` in `evals/runner.py`).
2. The checkout's database is `AGENTSPACE_DATABASE_URL` when set, else the line `pnpm db:own` wrote to the repo
   root's `.worktree.env` (`checkout_database_url`), so a bare `uv run agentspace-evals run` finds it.

## Alternatives considered
- **A new eval database per run** — always clean, but each run pays for every migration and leaves the results'
  rows nowhere to read after the run (ADR-066 §3 keeps them).
- **Run the evals through a `pnpm` script that loads `.worktree.env`** — the docs and agents run `uv run
  agentspace-evals`; a second way to start them would be forgotten.

## Consequences
- A migration branch's evals no longer touch the shared eval database; after `pnpm db:own`, it gets its own.
- A branch that adds a migration without `pnpm db:own` still migrates the shared one, as its dev API already would.
- Supersedes in part ADR-066 §2 (the eval database's name).
