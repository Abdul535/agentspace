#!/usr/bin/env bash
# With AGENTSPACE_WORKSPACE_BACKEND=docker, downloads the image chats' sandboxes are made from, once (ADR-106).
# `pnpm dev:api` and `pnpm dev:worker` run it, so a chat's first command never waits on 7.7 GB. Safe to run by hand.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

# As the API reads it: the environment first, then apps/api/.env (its last line wins; quotes and spaces dropped).
backend="${AGENTSPACE_WORKSPACE_BACKEND:-$(sed -n 's/^AGENTSPACE_WORKSPACE_BACKEND=//p' apps/api/.env 2>/dev/null | tail -1 | tr -d "\"' \r")}"
[ "$backend" = "docker" ] || exit 0

# The one place the image is named.
image="$(sed -n 's/^SANDBOX_IMAGE = "\(.*\)"$/\1/p' apps/api/src/agentspace/workspace/sandboxes.py)"
[ -n "$image" ] || { echo "No SANDBOX_IMAGE in apps/api/src/agentspace/workspace/sandboxes.py" >&2; exit 1; }
docker image inspect "$image" >/dev/null 2>&1 && exit 0

echo "Downloading the sandbox image $image, once (7.7 GB on Intel/AMD, 3.4 GB on ARM; 24 GB on disk)..."
docker pull "$image"
