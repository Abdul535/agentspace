#!/usr/bin/env bash
# Says which CI jobs a pull request can affect, as `api=true` lines and so on for $GITHUB_OUTPUT (ADR-089).
# Pushes and manual runs check everything; so does a pull request that touches a file this doesn't know, and any
# failure here: it fails open, since a skipped check that should have run is worse than a slow one.
# Usage: EVENT=pull_request bash .github/scripts/ci-changes.sh   (run in a checkout of the PR's merge commit)
set -euo pipefail

out="${GITHUB_OUTPUT:-/dev/stdout}"

# Every job runs; the run stops here.
run_all() {
  for job in api web landing infra; do echo "$job=true"; done >>"$out"
  exit 0
}
trap run_all ERR

# Which parts read which files: the same list as the pre-commit hook's (ADR-111).
# shellcheck source=scripts/check-parts.sh
. "$(dirname "$0")/../../scripts/check-parts.sh"

[ "${EVENT:-}" = pull_request ] || run_all

# A PR's checkout is its merge commit: the first parent is the base branch, so this is everything the PR changes.
files="$(git diff --name-only HEAD^1 HEAD)"
[ -n "$files" ] || run_all

needed=" "
while IFS= read -r file; do
  set_parts_of_file "$file"
  needed+="$parts_of_file "
done <<<"$files"

for job in api web landing infra; do
  case "$needed" in
    *" $job "*) echo "$job=true" ;;
    *) echo "$job=false" ;;
  esac
done >>"$out"
