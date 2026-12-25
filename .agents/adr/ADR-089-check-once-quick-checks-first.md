# ADR-089 — `pnpm check` runs the quick checks first, and the hook skips a tree that already passed

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
ADR-010 runs the whole `pnpm check` in the pre-commit hook, and put it at about 10 s. It now takes 2–10 minutes,
almost all of it pytest (1,300 tests). An audit of the agent session history found two avoidable costs:
- **The same check twice.** Agents run `pnpm check`, see it pass, then `git commit`, and the hook runs it all again on
  the same files (15 times in one half of the history, about 23 minutes).
- **Quick failures found late.** `check:api` (with pytest) ran before `check:web` (with the API-types diff). A stale
  `schema.d.ts` or an unformatted file, each found in seconds, failed only after minutes of tests (17 stale-types
  failures, about 30 minutes).

## Decision
- `pnpm check` runs `scripts/check.sh`: `check:infra`, then `check:fast` (ruff, format, `ty`, eslint, `tsc`, the
  API-types diff, the landing page's lint and `tsc`, ~25 s), then `check:slow` (pytest, both `next build`s). The
  same steps as before; only the order changed. `check:api`, `check:web` and `check:landing` stay for one app.
- After a pass, it saves the working tree's git tree id (tracked and untracked files, not ignored ones, hashed through a
  copy of the index) in the worktree's git dir. It is saved only if the tree didn't change while the checks ran.
- The hook runs `scripts/check.sh --hook`, which exits at once when the current tree id matches the saved one. Any
  changed byte changes the id, so the hook never skips files that haven't passed.
- CI is unchanged.

## Alternatives considered
- **An AGENTS.md rule: "don't run `pnpm check` before committing"** — agents still need to see failures before the
  commit, and nothing enforces the rule.
- **Checking only the apps that changed** — a bigger win, but against ADR-010's "same checks as CI"; proposed
  separately (ADR-090).
- **Running the stages in parallel** — saves ~25 s of builds next to pytest, but interleaves the logs of a failure.

## Consequences
- A commit right after a green `pnpm check` takes about a second.
- Things outside the tree (a different `node_modules` or `.venv` without a lockfile change) don't reset the skip; CI
  still catches them.
- A slip in lint, format, types or the API types fails in about 25 s instead of after the tests.
