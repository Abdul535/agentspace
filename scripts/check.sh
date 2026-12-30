#!/usr/bin/env bash
# Runs the checks CI runs (ADR-010), its four parts side by side: infra, api, web and landing (ADR-111).
# A part that passes is remembered by the exact content of the files it reads, for every worktree of this clone.
# Usage: scripts/check.sh          every part (`pnpm check`)
#        scripts/check.sh --hook   the pre-commit hook: leaves out a part whose files are exactly as they were when it
#                                  last passed here, or as they are on `dev`, where CI runs every part on every push
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
# shellcheck source=scripts/check-parts.sh
. scripts/check-parts.sh

# In the clone's shared git folder, so a part that passed in one worktree counts in the others.
passed_dir="$(git rev-parse --path-format=absolute --git-common-dir)/agentspace-checks-passed"
work="$(mktemp -d)"
pids=()

# Stops the parts still running (each is its own process group) when the run ends early, as on Ctrl-C.
# shellcheck disable=SC2329
clean_up() {
  # INT first, as Ctrl-C sends: pytest then removes the containers and databases its tests made. TERM ten seconds later
  # for what is left, since a run started in the background ignores INT.
  for pid in ${pids[@]+"${pids[@]}"}; do
    kill -INT -- "-$pid" 2>/dev/null || true
  done
  for pid in ${pids[@]+"${pids[@]}"}; do
    while kill -0 -- "-$pid" 2>/dev/null && [ "$SECONDS" -lt "$((${stopping:=$SECONDS} + 10))" ]; do sleep 0.1; done
    kill -TERM -- "-$pid" 2>/dev/null || true
  done
  rm -rf "$work"
}
trap clean_up EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# The working tree as one git tree: every tracked and untracked file, staged or not, without the ignored ones.
working_tree() {
  # A copy of the index, so the real one stays as it is and unchanged files aren't read again. With its time (-p): git
  # reads a file saved in the same second as the index again, and a newer copy would hide such an edit.
  # `&&`: inside `$(...)` bash forgets `set -e`, and a file git can't read must stop the run, not be passed over.
  cp -p "$(git rev-parse --git-path index)" "$work/index" &&
    GIT_INDEX_FILE="$work/index" git add -A &&
    GIT_INDEX_FILE="$work/index" git write-tree
}

# Writes `$2/<part>` for each part: a hash of the names and contents of every file it reads in the git tree `$1`.
fingerprint() {
  local meta path part
  mkdir -p "$2"
  git ls-tree -r "$1" >"$2/files"
  while IFS=$'\t' read -r meta path; do
    set_parts_of_file "$path"
    for part in $parts_of_file; do printf '%s %s\t%s\n' "$part" "$meta" "$path"; done
  done <"$2/files" >"$2/by-part"
  for part in "${PARTS[@]}"; do
    { grep "^$part " "$2/by-part" || true; } | git hash-object --stdin >"$2/$part"
  done
}

# Runs one part and says how it went; a failure prints everything the part said.
run_part() {
  local part="$1" start=$SECONDS
  if pnpm "check:$part" >"$work/$part.log" 2>&1 </dev/null; then
    echo "✓ $part ($((SECONDS - start)) s)"
  else
    # In one write, so two parts failing together don't mix their lines.
    printf '%s\n' "$(cat "$work/$part.log")" "✗ $part failed after $((SECONDS - start)) s (pnpm check:$part)" >&2
    return 1
  fi
}

tree="$(working_tree)"
fingerprint "$tree" "$work/now"

needed=("${PARTS[@]}")
if [ "${1:-}" = "--hook" ]; then
  # Where this branch left dev: CI checked every part of that commit.
  if base="$(git merge-base HEAD origin/dev 2>/dev/null)"; then fingerprint "$base" "$work/dev"; fi
  needed=()
  for part in "${PARTS[@]}"; do
    if [ -e "$passed_dir/$part-$(cat "$work/now/$part")" ]; then
      echo "– $part: already passed on exactly these files"
    elif cmp -s "$work/now/$part" "$work/dev/$part"; then
      echo "– $part: nothing it reads differs from dev"
    else
      needed+=("$part")
    fi
  done
  [ ${#needed[@]} -gt 0 ] || exit 0
fi

echo "Checking side by side: ${needed[*]}"
# Job control gives each part its own process group, so stopping it stops everything it started.
set -m
for part in "${needed[@]}"; do
  run_part "$part" &
  pids+=($!)
done
set +m

failed=()
for i in "${!needed[@]}"; do
  if wait "${pids[$i]}"; then touch "$work/${needed[$i]}.passed"; else failed+=("${needed[$i]}"); fi
done
pids=()

# Remember what passed, unless somebody edited its files while it ran: then nobody knows which version was checked.
tree="$(working_tree)"
fingerprint "$tree" "$work/after"
mkdir -p "$passed_dir"
for part in "${needed[@]}"; do
  if [ -e "$work/$part.passed" ] && cmp -s "$work/now/$part" "$work/after/$part"; then
    touch "$passed_dir/$part-$(cat "$work/now/$part")"
  fi
done
find "$passed_dir" -type f -mtime +30 -delete

if [ ${#failed[@]} -gt 0 ]; then
  echo "Failed: ${failed[*]}. Each one's output is above; rerun one alone with pnpm check:<name>." >&2
  exit 1
fi
