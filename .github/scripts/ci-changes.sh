#!/usr/bin/env bash
# Says which CI jobs a pull request can affect, as `api=true` lines and so on for $GITHUB_OUTPUT (ADR-089).
# Pushes and manual runs check everything; so does a pull request that touches a file this doesn't know, and any
# failure here: it fails open, since a skipped check that should have run is worse than a slow one.
# Usage: EVENT=pull_request bash .github/scripts/ci-changes.sh   (run in a checkout of the PR's merge commit)
set -euo pipefail

jobs=(api web landing infra)
out="${GITHUB_OUTPUT:-/dev/stdout}"

# Every job runs; the run stops here.
run_all() {
  for job in "${jobs[@]}"; do echo "$job=true"; done >>"$out"
  exit 0
}
trap run_all ERR

[ "${EVENT:-}" = pull_request ] || run_all

# A PR's checkout is its merge commit: the first parent is the base branch, so this is everything the PR changes.
files="$(git diff --name-only HEAD^1 HEAD)"
[ -n "$files" ] || run_all

api=false web=false landing=false infra=false
while IFS= read -r file; do
  case "$file" in
    # The web job exports the API's OpenAPI spec and checks the generated types against it.
    apps/api/*) api=true web=true ;;
    apps/web/*) web=true ;;
    apps/landing/*) landing=true ;;
    infra/*) infra=true ;;
    package.json | pnpm-lock.yaml | pnpm-workspace.yaml) web=true landing=true ;;
    # Notes for people and agents: no job reads them.
    .agents/* | .claude/* | .vscode/* | *.md) ;;
    # The workflow itself, scripts, Supabase config and anything new: check everything.
    *) run_all ;;
  esac
done <<<"$files"

{
  echo "api=$api"
  echo "web=$web"
  echo "landing=$landing"
  echo "infra=$infra"
} >>"$out"
