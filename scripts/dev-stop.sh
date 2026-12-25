#!/usr/bin/env bash
# Stops dev servers (`pnpm dev:api`, `dev:web`, `dev:worker`, `dev:landing`) so they don't hold RAM and take runs.
# Usage: scripts/dev-stop.sh            this checkout's servers (before removing a worktree, or to restart cleanly)
#        scripts/dev-stop.sh --orphans  servers of worktrees that no longer exist (removed but left running)
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
here="$(pwd)"
worktrees="$(git worktree list --porcelain | sed -n 's/^worktree //p')"
# Linked worktrees sit side by side in one folder (T3's ~/.t3/worktrees/agentspace): orphans are looked for only there,
# so another project's servers are never touched. The first entry is the main checkout.
second="$(sed -n 2p <<<"$worktrees")"
home="${second:+$(dirname "$second")}"

# Every process's working directory, one `pid<TAB>dir` per line, from one lsof call.
cwds() {
  lsof -nP -d cwd -Fpn 2>/dev/null | awk '/^p/ { pid = substr($0, 2) } /^n/ { print pid "\t" substr($0, 2) }'
}

# The checkout a dev server runs in: its directory up to `/apps/<app>`, or nothing for any other process.
checkout_of() {
  case "$1" in
    */apps/api | */apps/api/* | */apps/web | */apps/web/* | */apps/landing | */apps/landing/*) echo "${1%%/apps/*}" ;;
  esac
}

pids=()
while IFS=$'\t' read -r pid dir; do
  root="$(checkout_of "$dir")"
  [ -n "$root" ] || continue
  if [ "${1:-}" = "--orphans" ]; then
    [ -n "$home" ] && [ "${root%/*}" = "$home" ] || continue
    grep -qxF "$root" <<<"$worktrees" && continue
  else
    [ "$root" = "$here" ] || continue
  fi
  # Only the servers: not an editor, a shell or a test run that happens to sit in the same folder.
  command="$(ps -o command= -p "$pid" 2>/dev/null || true)"
  case "$command" in
    *"fastapi dev"* | *uvicorn* | *agentspace-worker* | *"next dev"* | *next-server* | *next/dist/server*)
      echo "Stopping $pid: ${command:0:100}"
      pids+=("$pid")
      ;;
  esac
done < <(cwds)

if [ ${#pids[@]} -eq 0 ]; then
  echo "No dev servers to stop."
  exit 0
fi
kill "${pids[@]}" 2>/dev/null || true
# A server finishing its runs gets a few seconds (the API drains on SIGTERM); then it is killed.
for _ in $(seq 1 10); do
  alive=()
  for pid in "${pids[@]}"; do kill -0 "$pid" 2>/dev/null && alive+=("$pid"); done
  [ ${#alive[@]} -eq 0 ] && echo "Stopped ${#pids[@]} process(es)." && exit 0
  sleep 1
done
kill -9 "${alive[@]}" 2>/dev/null || true
echo "Stopped ${#pids[@]} process(es); ${#alive[@]} needed a kill -9."
