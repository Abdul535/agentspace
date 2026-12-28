#!/usr/bin/env bash
# One-time setup of the staging VPS (ADR-060). Runs ON the server, as root, and is safe to run again:
#   scp infra/vps/setup.sh root@178.128.104.130:/tmp/ && ssh -t root@178.128.104.130 bash /tmp/setup.sh
# Adds swap, opens the firewall, checks Docker, and writes the settings and secrets (sandboxes and Langfuse optional) to
# /opt/agentspace/app.env (readable by root only), asking only for the ones still missing, with hidden input, so
# they never pass through a chat, the shell history or git.
set -euo pipefail

DIR=/opt/agentspace
ENV_FILE="$DIR/app.env"

# Step out with a message on stderr.
die() { echo "error: $*" >&2; exit 1; }
# A step header, so the output reads as a checklist.
step() { echo; echo "==> $*"; }

[[ "$(id -u)" == 0 ]] || die "run as root (ssh root@<server>)"

step "1/4 Check Docker"
docker compose version >/dev/null 2>&1 || die "Docker Compose is missing. Install Docker: https://docs.docker.com/engine/install/"
docker compose version

step "2/4 Swap (spare memory on disk, so a deploy's brief overlap can't run the server out of memory)"
if swapon --show | grep -q .; then
  echo "already on:"; swapon --show
else
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
  # Use swap only when memory is really short; it is much slower than RAM.
  sysctl -q vm.swappiness=10
  echo 'vm.swappiness=10' >/etc/sysctl.d/99-agentspace-swap.conf
  echo "added 2 GB of swap"
fi

step "Firewall (ufw): open 80 and 443"
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null && ufw allow 443/tcp >/dev/null && ufw allow 443/udp >/dev/null
  # Traffic to a container is forwarded, not delivered to the host, so ufw-docker also needs `route` rules.
  ufw route allow proto tcp from any to any port 80 >/dev/null
  ufw route allow proto tcp from any to any port 443 >/dev/null
  ufw route allow proto udp from any to any port 443 >/dev/null
  echo "opened 80 and 443 (host and containers)"
else
  echo "ufw is off; only the cloud firewall applies"
fi

step "3/4 Secrets ($ENV_FILE)"
mkdir -p "$DIR"
# umask so the file is never readable by others, not even for a moment.
(umask 077 && touch "$ENV_FILE")
chmod 600 "$ENV_FILE"

# Whether the file already sets $1.
has() { grep -q "^$1=" "$ENV_FILE"; }
# Append NAME=VALUE.
put() { printf '%s=%s\n' "$1" "$2" >>"$ENV_FILE"; }
# Ask for $1 without echoing it and check it starts with $2. $3=optional lets Enter skip it.
ask() {
  local name="$1" prefix="$2" optional="${3:-}" value
  if has "$name"; then echo "already set: $name"; return 0; fi
  local hint="starts with '$prefix'"
  [[ -n "$optional" ]] && hint="$hint; press Enter to skip"
  read -rsp "Paste staging's $name ($hint; input is hidden): " value
  echo
  if [[ -z "$value" && -n "$optional" ]]; then echo "skipped: $name"; return 1; fi
  [[ "$value" == "$prefix"* ]] || die "$name must start with '$prefix'"
  put "$name" "$value"
  echo "set: $name"
}

# The staging Supabase project → Connect → Session pooler, with `postgresql://` changed to `postgresql+asyncpg://`.
ask AGENTSPACE_DATABASE_URL "postgresql+asyncpg://"
# No Redis URL: Redis runs beside the app on this server, and docker-compose.yml points the app at it (ADR-102).
# Optional: a Daytona sandbox per session (ADR-035), on each user's own account with the key they save in the app
# (ADR-072), so there is no Daytona key here. Without it, files stay on this server and `bash` is off.
if has AGENTSPACE_WORKSPACE_BACKEND; then
  echo "already set: AGENTSPACE_WORKSPACE_BACKEND"
else
  read -rp "Run each chat in a sandbox on the user's own Daytona account? [y/N] " answer
  if [[ "$answer" == [yY]* ]]; then
    put AGENTSPACE_WORKSPACE_BACKEND daytona
    has AGENTSPACE_SANDBOX_PREFIX || put AGENTSPACE_SANDBOX_PREFIX agentspace-staging
    echo "set: AGENTSPACE_WORKSPACE_BACKEND"
  fi
fi

# Optional: Langfuse tracing (ADR-018), on only when both keys are set. Use a staging project of its own.
if ask LANGFUSE_PUBLIC_KEY "pk-lf-" optional; then
  ask LANGFUSE_SECRET_KEY "sk-lf-"
  # The EU cloud is the default; Enter keeps it.
  ask LANGFUSE_BASE_URL "https://" optional || true
fi

# Optional: Sentry error reporting (ADR-096), on only when the DSN is set. The agentspace-api project's DSN
# (Sentry → Project Settings → Client Keys); docker-compose.yml names the environment and the release.
ask SENTRY_DSN "https://" optional || true

# Generated here and set only once: a new one makes every saved key in the database unreadable (ADR-030 §7).
if has AGENTSPACE_SECRET_KEY; then
  echo "already set: AGENTSPACE_SECRET_KEY (never replace it)"
else
  put AGENTSPACE_SECRET_KEY "$(openssl rand -base64 32)"
  echo "generated: AGENTSPACE_SECRET_KEY"
  echo "  Back it up in your password manager now. Show it with: grep SECRET_KEY $ENV_FILE"
fi

step "4/4 Done"
echo "Secrets are in $ENV_FILE (root only). To change one, edit that file, then run deploy.sh again."
echo "Next, from your laptop: infra/vps/deploy.sh"
