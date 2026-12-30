# shellcheck shell=bash
# Which checks a file can break (ADR-111): the one list that both the pre-commit hook (scripts/check.sh) and CI's
# `changes` job (.github/scripts/ci-changes.sh) read. Sourced, not run.

# The four parts of `pnpm check`: each is a `check:<part>` script in package.json and a job in ci.yml.
PARTS=(infra api web landing)

# Sets `parts_of_file` to the parts that read `$1`, space-separated. A variable, not output: the hook asks this about
# every file in the repo, and a subshell each would take a second.
set_parts_of_file() {
  case "$1" in
    # The web app's API types are generated from the API, so an API change checks the web app too.
    apps/api/*) parts_of_file="api web" ;;
    apps/web/*) parts_of_file="web" ;;
    apps/landing/*) parts_of_file="landing" ;;
    infra/*) parts_of_file="infra" ;;
    pnpm-lock.yaml | pnpm-workspace.yaml) parts_of_file="web landing" ;;
    # Notes for people and agents: no check reads them.
    .agents/* | .claude/* | .vscode/* | *.md) parts_of_file="" ;;
    # The checks themselves (package.json, the workflow, scripts/), Supabase config and anything new: every part.
    *) parts_of_file="${PARTS[*]}" ;;
  esac
}
