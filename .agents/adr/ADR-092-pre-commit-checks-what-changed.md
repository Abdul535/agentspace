# ADR-092 — The pre-commit hook checks only what a commit's changes can break

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
ADR-010 put all of `pnpm check` in the pre-commit hook, and turned down path filters because "the whole check takes
about 10 s". By late December it took about five minutes, almost all of it pytest, and it ran for every commit,
including one that only fixed a typo in an ADR.

An audit of the coding agents' tool calls (2,026 sessions, 2026-11-15 to 2026-12-24) found 99 commits through the hook
taking 212 minutes, plus 64 hand-run `pnpm check`s taking 130 minutes; 35 of those ran right before a `git commit`
that ran the same checks again (70 minutes). Commits that changed only docs, ADRs or agent skills waited 150–200 s.

## Decision
`.husky/pre-commit` runs `scripts/check-changed.sh`, which runs only the `pnpm check:*` parts that the paths changed
since HEAD (staged, unstaged and untracked: the working tree, as before) can break:

| Changed | Parts run |
|---|---|
| `apps/api/**` | `api`, `web` (the web app's API types come from the API) |
| `apps/web/**` | `web` |
| `apps/landing/**` | `landing` |
| `infra/**` | `infra` |
| `.agents/**`, `.claude/**`, `.vscode/**`, `skills-lock.json`, a Markdown file at the root | none |
| anything else (root config, lockfiles, `scripts/`, `supabase/`, `.github/`) | all |

It says which parts it skipped and why. `CHECK_ALL=1 git commit` runs every part. CI keeps running every part on
every push and PR, so it stays the full check. `scripts/check-changed.test.sh` (in `check:infra` and CI's infra job)
pins the table.

The rule for agents: don't run `pnpm check` just before `git commit`, since the hook runs it.

## Alternatives considered
- **Checking only staged files** — rejected in ADR-010: stashing the rest would touch other work in the same tree.
- **Diff against the branch's base (`origin/dev`)** — would still catch a rebased branch, but once a branch has one
  API commit every later commit runs pytest, so most of the saving is lost. CI checks the rebased result.
- **Moving the checks to pre-push** — fewer runs, but a broken commit can sit locally until the push (ADR-010).
- **Keeping the full hook and only making it faster** — ADR-091 made pytest a few times faster; a docs-only commit
  still doesn't need it at all.

## Consequences
- A docs-only commit takes seconds instead of minutes; a web-only commit skips pytest.
- The hook trusts that HEAD passed. A commit made after a rebase onto `dev`, or after `--no-verify`, can skip a part
  that HEAD would now fail: CI catches it on the PR. Run `CHECK_ALL=1` after a rebase when in doubt.
- A new area (another app, a new top-level folder) runs every part until it gets a line in `parts_for`.
