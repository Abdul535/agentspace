#!/usr/bin/env bash
# The pre-commit hook's checks (ADR-010, ADR-092): only the `pnpm check:*` parts that this commit's changes can break.
# A change is the working tree against HEAD (staged, unstaged and untracked), which passed the hook when it was made.
# A path outside the known areas runs every part; CHECK_ALL=1 runs every part; CI always runs every part.
# Usage: scripts/check-changed.sh               run the parts for what changed since HEAD
#        scripts/check-changed.sh --list PATH…  print the parts those paths need, one per line (for the tests)
set -euo pipefail

# The order `pnpm check` runs them in.
PARTS=(infra api web landing)

# The parts one changed path can break, space-separated; none for docs and the coding agents' own files.
parts_for() {
  case "$1" in
    # The web app's API types are generated from the API, so an API change checks the web app too.
    apps/api/*) echo "api web" ;;
    apps/web/*) echo "web" ;;
    apps/landing/*) echo "landing" ;;
    infra/*) echo "infra" ;;
    # Read by people and coding agents only: no check, test or build reads them.
    .agents/* | .claude/* | .vscode/* | skills-lock.json) echo "" ;;
    */*) echo "${PARTS[*]}" ;;
    *.md) echo "" ;;
    # Root config (package.json, the lockfile, .gitignore…), scripts/, supabase/, .github/: anything can break.
    *) echo "${PARTS[*]}" ;;
  esac
}

# The parts the given paths need, in `PARTS` order, one per line.
parts_needed() {
  local path part needed=" "
  for path in "$@"; do
    for part in $(parts_for "$path"); do
      needed+="$part "
    done
  done
  for part in "${PARTS[@]}"; do
    if [[ "$needed" == *" $part "* ]]; then
      echo "$part"
    fi
  done
}

# Every path that differs from HEAD, a rename as both its names, plus untracked files.
changed_paths() {
  git diff --name-only --no-renames HEAD --
  git ls-files --others --exclude-standard
}

if [ "${1:-}" = "--list" ]; then
  shift
  parts_needed "$@"
  exit 0
fi

cd "$(git rev-parse --show-toplevel)"
if [ "${CHECK_ALL:-}" = "1" ] || ! git rev-parse -q --verify HEAD >/dev/null; then
  needed=("${PARTS[@]}")
  echo "pre-commit: running every check."
else
  paths=()
  while IFS= read -r path; do paths+=("$path"); done < <(changed_paths)
  needed=()
  while IFS= read -r part; do needed+=("$part"); done < <(parts_needed ${paths[@]+"${paths[@]}"})
  skipped=()
  for part in "${PARTS[@]}"; do
    [[ " ${needed[*]-} " == *" $part "* ]] || skipped+=("check:$part")
  done
  if [ ${#needed[@]} -eq 0 ]; then
    echo "pre-commit: only docs or agent files changed, so no check runs (CHECK_ALL=1 git commit runs them all)."
    exit 0
  fi
  if [ ${#skipped[@]} -gt 0 ]; then
    echo "pre-commit: skipping ${skipped[*]}: nothing they check changed (CHECK_ALL=1 git commit runs them all)."
  fi
fi
for part in "${needed[@]}"; do
  echo "pre-commit: pnpm check:$part"
  pnpm "check:$part"
done
