# ADR-089 — CI skips the jobs a pull request can't affect

- **Status:** Proposed; where the file list lives, and what a `package.json` change runs, superseded by ADR-111
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
ADR-010 turned down path filters because "both jobs together take a few minutes". Since then the API tests grew to
about 7 minutes, and every pull request runs them, even one that only bumps a web dependency or edits the landing page.
In the 30 days to 2026-12-24 CI ran 182 times; 50 of those were Dependabot PRs, most of them for one app only.

GitHub's `paths:` filter on the workflow can't be used: a workflow that doesn't run leaves its required checks
("api (ruff, ty, pytest)", "web (eslint, tsc, build, API types)") waiting forever, and the PR can't merge. A *job* that
is skipped by its `if:` reports success instead. T3 Code (pingdotgg/t3code) does it this way: a `changes` job maps the
changed files to jobs, every job checks its output, and detection fails open.

## Decision
- A `changes` job checks out the PR's merge commit (depth 2) and runs `.github/scripts/ci-changes.sh`, which diffs it
  against its first parent (the base branch) and writes `api`, `web`, `landing`, `infra` as `true` or `false`:
  - `apps/api/**` → api and web (the web job exports the OpenAPI spec and checks the generated types);
  - `apps/web/**` → web; `apps/landing/**` → landing; `infra/**` → infra;
  - `package.json`, `pnpm-lock.yaml`, `pnpm-workspace.yaml` → web and landing;
  - `.agents/**`, `.claude/**`, `.vscode/**`, `*.md` → nothing;
  - anything else (the workflow, `scripts/`, `supabase/`, a new folder) → everything.
- Pushes to `dev` and manual runs check everything, so `dev` keeps a full result for every commit.
- Each job has `needs: changes` and `if: !cancelled() && needs.changes.outputs.<job> != 'false'`: if `changes` fails,
  its outputs are empty and every job runs.
- `.github/scripts/ci-changes.test.sh` tests the mapping on throwaway git repos; `pnpm check:infra` and the infra job
  run it.

## Alternatives considered
- **`dorny/paths-filter`** — the common action for this. A third-party action with the repo's token for a 40-line
  script; ours is tested and reads the same way as the rest of `.github/`.
- **Workflow `paths:` / `paths-ignore:`** — simplest, but required checks then never report and the PR can't merge.
- **Separate workflows per app** — the same problem with required checks, and they can't share a final gate.

## Consequences
- A PR that only changes the web app, the landing page or notes skips the 7-minute API tests.
- A file outside the known folders runs everything: a new top-level folder that only one app reads should get its own
  line in `ci-changes.sh` (and a case in its test).
- A dependency that crosses apps without showing in these paths (a web import from `apps/landing`, say) would be
  missed; none exists today, and the script is where to add one.
- `dev` still runs every job on every push, so anything a PR's skipped job would have caught shows on `dev` at once.
