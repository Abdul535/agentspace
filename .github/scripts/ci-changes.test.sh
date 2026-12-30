#!/usr/bin/env bash
# Tests `ci-changes.sh` on throwaway git repos: a pull request's merge commit touching some files, and the jobs it
# should run. Run by `pnpm check:infra` and CI.
set -euo pipefail
# Run from the pre-commit hook, git points GIT_DIR, GIT_INDEX_FILE and friends at this checkout: without this, the
# throwaway repos' init, commits and merges went to the real repository (they moved `dev` and set core.bare).
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

script="$(cd "$(dirname "$0")" && pwd)/ci-changes.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
failures=0

# The jobs `ci-changes.sh` turns on when `event` is a merge commit changing `files`, as `api=… web=… …`.
detect() {
  local event="$1"
  shift
  local repo="$work/repo-$RANDOM"
  git init -q -b dev "$repo"
  (
    cd "$repo"
    git -c user.name=t -c user.email=t@t commit -q --allow-empty -m base
    git switch -q -c feature
    for file in "$@"; do
      mkdir -p "$(dirname "$file")"
      echo changed >"$file"
    done
    git add -A
    git -c user.name=t -c user.email=t@t commit -q --allow-empty -m change
    git switch -q dev
    # As GitHub checks a PR out: a merge commit whose first parent is the base branch.
    git -c user.name=t -c user.email=t@t merge -q --no-ff -m merge feature
    : >"$work/out"
    EVENT="$event" GITHUB_OUTPUT="$work/out" bash "$script"
  )
  tr '\n' ' ' <"$work/out" | sed 's/ $//'
}

# Fails the run (at the end) unless `detect` gave `want`.
expect() {
  local want="$1" name="$2"
  shift 2
  local got
  got="$(detect "$@")"
  if [ "$got" = "$want" ]; then
    echo "ok: $name"
  else
    echo "FAIL: $name: want '$want', got '$got'" >&2
    failures=$((failures + 1))
  fi
}

ALL="api=true web=true landing=true infra=true"

expect "api=true web=true landing=false infra=false" "an API change runs the API and the web app's type check" \
  pull_request apps/api/src/agentspace/main.py
expect "api=false web=true landing=false infra=false" "a web change runs only the web job" \
  pull_request apps/web/src/app/page.tsx
expect "api=false web=false landing=true infra=false" "a landing change runs only the landing job" \
  pull_request apps/landing/src/app/page.tsx
expect "api=false web=true landing=true infra=false" "a lockfile change runs both Node apps" \
  pull_request pnpm-lock.yaml apps/web/package.json
expect "api=false web=false landing=false infra=true" "an infra change runs only the deploy script's tests" \
  pull_request infra/scripts/deploy-count.sh
expect "api=false web=false landing=false infra=false" "notes alone run nothing" \
  pull_request README.md .agents/adr/ADR-001-x.md
expect "$ALL" "the workflow itself runs everything" pull_request .github/workflows/ci.yml apps/web/x.ts
expect "$ALL" "a file it doesn't know runs everything" pull_request scripts/db.sh
expect "$ALL" "the check commands run everything" pull_request package.json
expect "$ALL" "a push runs everything" push apps/web/src/app/page.tsx
expect "$ALL" "a manual run runs everything" workflow_dispatch README.md
expect "$ALL" "a PR that changes nothing runs everything" pull_request

# Not a merge commit, as a misconfigured checkout would give: HEAD^1 is missing, so it fails open.
repo="$work/single"
git init -q -b dev "$repo"
git -C "$repo" -c user.name=t -c user.email=t@t commit -q --allow-empty -m only
: >"$work/out"
(cd "$repo" && EVENT=pull_request GITHUB_OUTPUT="$work/out" bash "$script" 2>/dev/null)
got="$(tr '\n' ' ' <"$work/out" | sed 's/ $//')"
if [ "$got" = "$ALL" ]; then echo "ok: a checkout without the base commit runs everything"; else
  echo "FAIL: a checkout without the base commit: got '$got'" >&2
  failures=$((failures + 1))
fi

[ "$failures" -eq 0 ] || exit 1
