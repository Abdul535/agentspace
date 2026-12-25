# ADR-090 — The hook and CI check the apps a change touches

- **Status:** Proposed
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
ADR-010 runs every check before every commit and on every pull request, and turned down path filters because "the
whole check takes about 10 s" and "both jobs together take a few minutes". Now pytest alone takes 5–20 minutes
locally (1,300 tests) and the api job 7–8 minutes in CI. An audit of the agent session history found commits that
touched only docs paying the whole suite: a notes file (3.6 min), five `AGENTS.md`-only commits (1.8–3.0 min each,
three within 7 minutes), a skills-only commit (3.2 min). Web-only changes wait on pytest, API-only changes on two
`next build`s. ADR-089 removed the repeat run after `pnpm check`, but not this.

## Decision
- **The hook** (`scripts/check.sh --hook`) reads the uncommitted changes (`git diff --name-only --no-renames HEAD`
  plus untracked files) and runs only those apps' checks, the quick ones first:
  - `apps/api/**` → ruff, format, `ty`, the API-types diff (the web app's generated types follow the API), pytest;
  - `apps/web/**` → eslint, `tsc`, the API-types diff, `next build`;
  - `apps/landing/**` → its eslint, `tsc`, `next build`;
  - `infra/**` → the deploy script's tests;
  - `.agents/**`, `.claude/**`, `.vscode/**` and Markdown outside the apps → nothing;
  - anything else (root config, lockfiles, `scripts/`, `.github/`, `supabase/`) → every check, as before.
  A file moved between apps counts for both. ADR-089's skip still comes first.
- **CI** gets a `changes` job (`dorny/paths-filter`, pinned) with the same split. Each job runs only when its app
  changed; a skipped job satisfies a required check, so auto-merge works. Pushes to `dev` and manual runs check
  everything.
- `pnpm check` still runs everything, for anyone who wants the whole picture.

## Alternatives considered
- **Keep ADR-010 as is** — simplest, and a mistake outside the expected folders is always caught locally; but a docs
  commit costs minutes and CI minutes grow with the suite.
- **A pre-push hook instead** (opencode) — fewer runs, but failures surface later, and pushes are where agents
  already wait on CI.
- **Checking only staged files** — exact, but ADR-010's reason still holds: stashing touches other work in the tree.
- **Path filters at the workflow level (`paths-ignore`)** — a skipped workflow leaves required checks pending forever,
  which blocks auto-merge; job-level `if` reports them as skipped instead.

## Consequences
- A docs-only commit takes about a second; a web-only one skips pytest; an API-only one skips both builds.
- A change can break an app the split didn't check (an app reading a file outside its folder). Locally it slips past
  the hook; CI catches it on the push to `dev`, which runs everything. Today no app reads outside its folder.
- `dorny/paths-filter` is one more third-party action, pinned to a SHA like the rest; Dependabot updates it.
- The split lives in two places (`scripts/check.sh`, `ci.yml`); a new app or shared folder goes into both.
