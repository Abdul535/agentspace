#!/usr/bin/env bash
# Tests which `pnpm check:*` parts the pre-commit hook runs for a commit's paths (scripts/check-changed.sh, ADR-092).
# Run by `pnpm check:infra` and CI.
set -euo pipefail
cd "$(dirname "$0")"

failures=0
# Asserts the parts `scripts/check-changed.sh --list` prints for some paths, joined by spaces.
expect() {
  local want="$1"
  shift
  local got
  got="$(./check-changed.sh --list "$@" | tr '\n' ' ' | sed 's/ $//')"
  if [ "$got" != "$want" ]; then
    echo "FAIL: $* -> '$got', want '$want'" >&2
    failures=$((failures + 1))
  fi
}

expect "" AGENTS.md .agents/adr/ADR-001-x.md .claude/skills/pr skills-lock.json
expect "api web" apps/api/src/agentspace/main.py
expect "api web" apps/api/README.md
expect "web" apps/web/src/app/page.tsx
expect "landing" apps/landing/src/app/page.tsx
expect "infra" infra/scripts/deploy-count.sh
expect "infra api web landing" package.json
expect "infra api web landing" pnpm-lock.yaml
expect "infra api web landing" scripts/db.sh
expect "infra api web landing" .github/workflows/ci.yml
expect "infra api web landing" .gitignore
# A Markdown file inside an app is that app's: its tests may read it.
expect "web" apps/web/README.md
# Order is `pnpm check`'s whatever the paths' order, each part once.
expect "infra web landing" apps/landing/x.ts apps/web/y.ts infra/z.tf apps/web/w.ts
expect "api web landing" apps/landing/x.ts apps/api/y.py
expect ""

if [ "$failures" -gt 0 ]; then
  exit 1
fi
echo "check-changed: all cases pass"
