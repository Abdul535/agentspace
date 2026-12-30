#!/usr/bin/env bash
# Tests which parts `check.sh` runs and remembers, on throwaway git repos with a stand-in `pnpm` that only notes what it
# was asked to run. Run by `pnpm check:infra` and CI.
set -euo pipefail
# Run from the pre-commit hook, git points GIT_DIR, GIT_INDEX_FILE and friends at this checkout: the throwaway repos'
# commits must not reach it.
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

scripts="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
failures=0

# The stand-in: notes each part it runs, fails those named in $FAIL, and edits $EDIT while a part runs.
mkdir "$work/bin"
cat >"$work/bin/pnpm" <<'PNPM'
#!/usr/bin/env bash
part="${1#check:}"
echo "$part" >>"$RAN"
[ -z "${EDIT:-}" ] || echo edited >>"$EDIT"
case " ${FAIL:-} " in *" $part "*) echo "what $part said"; exit 1 ;; esac
PNPM
chmod +x "$work/bin/pnpm"
export PATH="$work/bin:$PATH" RAN="$work/ran"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t

# Makes a repo at `$1` with a file in every part, our scripts, and the hook, and goes there.
new_repo() {
  git init -q -b dev "$1"
  cd "$1"
  mkdir -p apps/api apps/web apps/landing infra .agents scripts
  for file in apps/api/a.py apps/web/w.ts apps/landing/l.ts infra/i.tf .agents/n.md; do echo 1 >"$file"; done
  cp "$scripts/check.sh" "$scripts/check-parts.sh" scripts/
  git add -A
  git commit -q -m base
  printf '#!/bin/sh\nexec bash scripts/check.sh --hook\n' >.git/hooks/pre-commit
  chmod +x .git/hooks/pre-commit
}

# Runs `check.sh` with the given arguments; prints the parts it ran, sorted, and its exit code when it failed.
ran() {
  : >"$RAN"
  local code=0
  bash scripts/check.sh "$@" >"$work/out" 2>&1 || code=$?
  sort "$RAN" | tr '\n' ' ' | sed 's/ $//'
  [ "$code" -eq 0 ] || echo " exit $code"
}

# Notes a failure unless `got` is `want`.
expect() {
  local name="$1" want="$2" got="$3"
  if [ "$got" = "$want" ]; then
    echo "ok: $name"
  else
    echo "FAIL: $name: want '$want', got '$got'" >&2
    failures=$((failures + 1))
  fi
}

ALL="api infra landing web"

new_repo "$work/one"
expect "with nothing known to have passed, the hook runs everything" "$ALL" "$(ran --hook)"
expect "a tree that passed isn't checked again" "" "$(ran --hook)"
expect "without --hook everything runs, passed or not" "$ALL" "$(ran)"
echo 2 >apps/api/a.py
expect "an API change checks the API and the web app's types" "api web" "$(ran --hook)"
echo 1 >apps/api/a.py
expect "a change undone is a tree that passed" "" "$(ran --hook)"
echo new >apps/web/new.ts
expect "a new file git doesn't know yet counts" "web" "$(ran --hook)"
git rm -q apps/landing/l.ts
expect "a deleted file counts" "landing" "$(ran --hook)"
echo 2 >.agents/n.md
echo 2 >NOTES.md
expect "notes need no check" "" "$(ran --hook)"
echo 2 >new-file-at-the-root
expect "a file no part claims runs everything" "$ALL" "$(ran --hook)"

# Git tells a changed file by its size and the second it was saved, and looks closer only when that is the index's too.
git config core.trustctime false
for saved in 1 9; do
  echo "$saved" >apps/api/a.py
  touch -t 202601010000 apps/api/a.py
  if [ "$saved" = 1 ]; then git add apps/api/a.py; fi
  touch -t 202601010000 .git/index
  got="$(ran --hook)"
done
expect "an edit of the same length in the same second counts" "api web" "$got"

chmod 000 apps/web/w.ts
expect "a file git can't read stops the run instead of being passed over" " exit 128" "$(ran --hook)"
chmod 644 apps/web/w.ts

echo 3 >apps/api/a.py
expect "a failure fails the run, and the other parts still finish" "api web exit 1" "$(FAIL=api ran --hook)"
expect "its output is shown" "1" "$(grep -c "what api said" "$work/out")"
expect "only what failed runs again" "api" "$(ran --hook)"

echo 4 >apps/web/w.ts
expect "(a part whose files change while it runs)" "web" "$(EDIT=apps/web/w.ts ran --hook)"
expect "isn't remembered as passed" "web" "$(ran --hook)"

echo 5 >apps/web/w.ts
echo staged >staged.md
git add staged.md
before="$(git status --porcelain)"
ran --hook >/dev/null
expect "the real index stays as it was" "$before" "$(git status --porcelain)"

# The hook itself, as git runs it: `commit -a` and `commit <path>` give it an index of their own.
echo 6 >apps/web/w.ts
: >"$RAN"
git commit -q -a -m "web" >/dev/null 2>&1
expect "git commit -a runs what changed" "web" "$(cat "$RAN")"
echo 7 >apps/web/w.ts
if FAIL=web git commit -q -m "web" apps/web/w.ts >/dev/null 2>&1; then got=committed; else got=stopped; fi
expect "a failure stops the commit" "stopped" "$got"

git add -A
git commit -q -m "everything" >/dev/null 2>&1
git worktree add -q "$work/one-more" HEAD
cd "$work/one-more"
expect "what passed in one worktree counts in the others" "" "$(ran --hook)"

# A branch from `dev` in a new clone, where nothing is remembered: CI checked the commit it left from.
new_repo "$work/two"
git update-ref refs/remotes/origin/dev HEAD
echo 2 >.agents/n.md
expect "files as they are on dev need no check" "" "$(ran --hook)"
echo 2 >apps/api/a.py
expect "a part that differs from dev is checked" "api web" "$(ran --hook)"
echo 3 >apps/api/a.py
FAIL=api git commit -q --no-verify -a -m "never checked"
echo 3 >.agents/n.md
expect "a commit that never passed is caught by the next, whatever that changes" "api web" "$(ran --hook)"

# Ctrl-C: the parts must stop too, not run on without anyone waiting for them.
cat >"$work/bin/pnpm" <<'PNPM'
#!/usr/bin/env bash
echo "$$" >>"$RAN"
exec sleep 60
PNPM
: >"$RAN"
echo 8 >apps/api/a.py
# Job control, as in a terminal: without it the parts ignore INT, and stop only at the TERM ten seconds later.
set -m
bash scripts/check.sh --hook >/dev/null 2>&1 &
check=$!
set +m
for _ in $(seq 100); do [ "$(wc -l <"$RAN")" -ge 2 ] && break; sleep 0.1; done
kill -TERM "$check"
wait "$check" 2>/dev/null || true
got=stopped
while read -r pid; do if kill -0 "$pid" 2>/dev/null; then got="$pid still runs"; fi; done <"$RAN"
expect "stopping the run stops its parts" "stopped" "$got"

[ "$failures" -eq 0 ] || exit 1
