#!/usr/bin/env bash
# Runs every check CI runs (ADR-010), the quick ones first, and remembers the working tree they passed on (ADR-089).
# `pnpm check` runs it; the pre-commit hook runs it with --hook, which skips a rerun on a tree that already passed.
# Usage: scripts/check.sh          run all checks
#        scripts/check.sh --hook   the same, unless they already passed on this exact working tree
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
# Per worktree: each has its own git dir under .git/worktrees/.
stamp="$(git rev-parse --git-path agentspace-check-passed)"

# The working tree as one git tree id (tracked and untracked files, not ignored ones): any changed byte changes it.
tree_id() {
  local index
  index="$(mktemp)"
  # A copy of the real index, so files whose size and mtime didn't change aren't read again; the real one is untouched.
  cp "$(git rev-parse --git-path index)" "$index"
  GIT_INDEX_FILE="$index" git add -A
  GIT_INDEX_FILE="$index" git write-tree
  rm -f "$index"
}

before="$(tree_id)"
if [ "${1:-}" = "--hook" ] && [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$before" ]; then
  echo "pnpm check already passed on this exact working tree; not running it again."
  exit 0
fi

pnpm check:infra
# Lint, format, types and the API-types diff take ~25 s together: a slip there fails before the minutes of tests.
pnpm check:fast
pnpm check:slow

# Only a tree nobody edited while the checks ran counts as passed. A stamp names one exact tree, so an older one
# stays true until a newer pass replaces it, even if a run in between failed or was stopped.
[ "$(tree_id)" = "$before" ] && echo "$before" >"$stamp"
exit 0
