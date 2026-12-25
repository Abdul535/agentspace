#!/usr/bin/env bash
# Runs every check CI runs (ADR-010), the quick ones first, and remembers the working tree they passed on (ADR-089).
# `pnpm check` runs it; the pre-commit hook runs it with --hook, which skips a rerun on a tree that already passed and
# otherwise checks only the apps the uncommitted changes touch (ADR-090).
# Usage: scripts/check.sh          run all checks
#        scripts/check.sh --hook   nothing if this exact tree passed, else the checks of the apps that changed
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

# The apps the uncommitted changes touch: `all`, or some of `infra api web landing`, or nothing when only docs changed.
changed_apps() {
  local api="" web="" landing="" infra="" path
  while IFS= read -r path; do
    case "$path" in
      apps/api/*) api=1 ;;
      apps/web/*) web=1 ;;
      apps/landing/*) landing=1 ;;
      infra/*) infra=1 ;;
      # Notes, ADRs, skills for coding agents and editor settings: no app or check reads them.
      .agents/* | .claude/* | .vscode/* | *.md) ;;
      # Root config, lockfiles, scripts, CI, Supabase: any app may depend on them.
      *)
        echo all
        return
        ;;
    esac
  # --no-renames: a file moved between apps counts for both.
  done < <({ git diff --name-only --no-renames HEAD; git ls-files --others --exclude-standard; } | sort -u)
  echo ${infra:+infra} ${api:+api} ${web:+web} ${landing:+landing}
}

# Each app's checks, quick ones first; an API change also checks the web app's generated API types.
check_apps() {
  local fast=() slow=() app step
  for app in "$@"; do
    case "$app" in
      infra) fast+=(check:infra) ;;
      api) fast+=(check:api:static check:api-types) slow+=(check:api:test) ;;
      web) fast+=(check:web:static check:api-types) slow+=(build:web) ;;
      landing) fast+=(check:landing:static) slow+=(check:landing:build) ;;
    esac
  done
  # Each step once, in order (check:api-types is in both api and web).
  # `${a[@]+"${a[@]}"}`: an empty array, which macOS's bash 3.2 calls unbound under `set -u`.
  for step in $(printf '%s\n' ${fast[@]+"${fast[@]}"} ${slow[@]+"${slow[@]}"} | awk 'NF && !seen[$0]++'); do
    pnpm "$step"
  done
}

before="$(tree_id)"
if [ "${1:-}" = "--hook" ] && [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$before" ]; then
  echo "pnpm check already passed on this exact working tree; not running it again."
  exit 0
fi

if [ "${1:-}" = "--hook" ]; then
  apps="$(changed_apps)"
  if [ "$apps" != all ]; then
    # Committed work already passed its own hook, and CI checks every app on every PR.
    echo "Checking only what changed since the last commit: ${apps:-nothing but docs}. CI checks everything (ADR-090)."
    # shellcheck disable=SC2086 # one word per app
    [ -z "$apps" ] || check_apps $apps
    exit 0
  fi
fi

pnpm check:infra
# Lint, format, types and the API-types diff take ~25 s together: a slip there fails before the minutes of tests.
pnpm check:fast
pnpm check:slow

# Only a tree nobody edited while the checks ran counts as passed. A stamp names one exact tree, so an older one
# stays true until a newer pass replaces it, even if a run in between failed or was stopped.
[ "$(tree_id)" = "$before" ] && echo "$before" >"$stamp"
exit 0
