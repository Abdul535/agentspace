#!/usr/bin/env bash
# Deploy the API, the worker and the to-do MCP server to the staging VPS, from your laptop: `infra/vps/deploy.sh` (ADR-060).
# Builds the image here (the server is too small to build), sends it over SSH (no image registry, no tokens), copies the
# Compose files, migrates, and restarts the three. Run `setup.sh` on the server once before the first one.
# VPS_HOST picks the server (default root@178.128.104.130). STAGING_ANY_COMMIT=1 deploys a commit not yet on `dev`.
set -euo pipefail

HOST="${VPS_HOST:-root@178.128.104.130}"
DOMAIN=api-staging.hackerlab.network
DIR=/opt/agentspace

# Step out with a message on stderr.
die() { echo "error: $*" >&2; exit 1; }
# A step header, so the output reads as a checklist.
step() { echo; echo "==> $*"; }

cd "$(git rev-parse --show-toplevel)"

# Every ssh and scp below shares one connection: the server's firewall (`ufw limit 22`) refuses an address that opens
# more than 6 in 30 s, and a deploy that reuses its image runs its eight steps faster than that.
# The socket goes in a fresh private folder (mktemp -d makes it 0700): a fixed name in /tmp could be taken first by
# another user on the laptop, who would then sit in the middle of the session.
MUX_DIR="$(mktemp -d /tmp/agentspace-deploy.XXXXXX)"
MUX=(-o ControlMaster=auto -o "ControlPath=$MUX_DIR/%C" -o ControlPersist=120)
ssh() { command ssh "${MUX[@]}" "$@"; }
scp() { command scp "${MUX[@]}" "$@"; }
trap 'command ssh "${MUX[@]}" -O exit "$HOST" 2>/dev/null || true; rm -rf "$MUX_DIR"' EXIT

step "1/6 Check the commit"
# An image must match a commit exactly, or no one can tell later what is running.
[[ -z "$(git status --porcelain)" ]] || die "uncommitted changes would be deployed untraceably; commit or remove them first"
git fetch --quiet origin dev
COMMIT="$(git rev-parse HEAD)"
SHORT="${COMMIT:0:7}"
# Staging runs what is merged into `dev` (ADR-040), unless asked on purpose to try a branch.
if ! git merge-base --is-ancestor HEAD origin/dev; then
  [[ "${STAGING_ANY_COMMIT:-}" == 1 ]] ||
    die "$SHORT isn't on origin/dev: staging runs what's merged into dev. Merge it first, or set STAGING_ANY_COMMIT=1 to try it on purpose"
  echo "warning: $SHORT isn't on origin/dev; deploying it anyway (STAGING_ANY_COMMIT=1)"
fi
# Named after the API's code (the `apps/api` folder's git tree), so a commit that changes only the web app reuses it.
TAG="$(git rev-parse HEAD:apps/api | cut -c1-12)"
echo "commit $SHORT, image agentspace-api:$TAG"

step "2/6 Check the server ($HOST)"
ssh -o ConnectTimeout=10 "$HOST" "test -f $DIR/app.env" ||
  die "can't reach $HOST, or it isn't set up. Run: scp infra/vps/setup.sh $HOST:/tmp/ && ssh -t $HOST bash /tmp/setup.sh"
ARCH="$(ssh "$HOST" uname -m)"
case "$ARCH" in
  x86_64) PLATFORM=linux/amd64 ;;
  aarch64 | arm64) PLATFORM=linux/arm64 ;;
  *) die "unknown server CPU '$ARCH'" ;;
esac
echo "server CPU: $ARCH ($PLATFORM)"

step "3/6 Build and send the image"
if ssh "$HOST" "docker image inspect agentspace-api:$TAG >/dev/null 2>&1"; then
  echo "already on the server: agentspace-api:$TAG (same API code as an earlier deploy)"
else
  # On an Apple Silicon Mac an amd64 build runs under emulation: slower (a few minutes), same result.
  docker build --platform "$PLATFORM" --label "org.opencontainers.image.revision=$COMMIT" \
    -t "agentspace-api:$TAG" apps/api
  echo "sending it over SSH..."
  docker save "agentspace-api:$TAG" | gzip | ssh "$HOST" "gunzip | docker load"
fi

step "4/6 Copy the Compose files"
scp -q infra/vps/docker-compose.yml infra/vps/Caddyfile "$HOST:$DIR/"
# Compose reads TAG from this file, so a plain `docker compose up -d` on the server later keeps this image.
ssh "$HOST" "printf 'TAG=%s\n' $TAG >$DIR/.env"

step "5/6 Migrate the staging database (alembic upgrade head)"
# A failed migration stops here, before anything runs the new code (ADR-030 §4).
ssh "$HOST" "cd $DIR && docker compose run --rm migrate" || die "migration failed; the running services were not changed"

step "6/6 Restart the worker, the API and the to-do server on $SHORT"
# The old worker gets SIGTERM and lets running replies finish for up to 100 s, so this can take two minutes.
# --wait returns once the API's health check passes, and fails if it never does.
ssh "$HOST" "cd $DIR && docker compose up -d --remove-orphans --wait --wait-timeout 300" ||
  die "the new containers didn't get healthy. Logs: ssh $HOST 'cd $DIR && docker compose logs --tail 100 api worker todo-mcp'"
# Compose doesn't restart Caddy when only its file changed. A reload checks the new file first and drops no connection.
ssh "$HOST" "cd $DIR && docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile" ||
  die "the new code runs, but Caddy kept its old settings. Logs: ssh $HOST 'cd $DIR && docker compose logs --tail 50 caddy'"
# Keep the newest three images, so going back one or two deploys needs no rebuild, without filling the disk.
ssh "$HOST" "docker images agentspace-api --format '{{.Repository}}:{{.Tag}}' | tail -n +4 | xargs -r docker rmi >/dev/null 2>&1 || true"

echo
curl -fsS "https://$DOMAIN/health" && echo && echo "Deployed $SHORT to staging at https://$DOMAIN" ||
  echo "Deployed $SHORT, but https://$DOMAIN/health didn't answer: check the DNS record (grey cloud) and ports 80/443, then: ssh $HOST 'cd $DIR && docker compose logs caddy'"
