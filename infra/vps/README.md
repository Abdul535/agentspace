# Staging on a VPS: setup and deploy runbook

Staging runs on one DigitalOcean VPS (`178.128.104.130`) with Docker Compose (ADR-060). Production stays on AWS
(`infra/README.md`).

```
browser → Vercel (web, staging) → /api/* → api-staging.hackerlab.network (grey cloud) → VPS
            VPS: Caddy :443 → api :8000 ─┐
                                 worker ─┼→ redis (on the VPS, ADR-102)
                                         ├→ todo-mcp :8000 (on the VPS, ADR-107) → Supabase
                                         └→ Supabase (staging) + Daytona (each user's key)
a user's coding agent → https://api-staging.hackerlab.network/mcp → Caddy → todo-mcp :8000 (ADR-108)
```

| File | Job | When |
|---|---|---|
| `setup.sh` | Runs on the server: swap, Docker check, secrets into `/opt/agentspace/app.env`. | Once, and to add a missing secret |
| `deploy.sh` | Runs on your laptop: build → send over SSH → migrate → restart → check `/health`. | Every release |
| `docker-compose.yml` | What runs: `api`, `worker`, `todo-mcp`, `redis`, `caddy`, and the one-off `migrate`. | Copied by `deploy.sh` |
| `Caddyfile` | HTTPS for `api-staging.hackerlab.network`; `/mcp` goes to `todo-mcp`, the rest to `api`. | Copied and reloaded by `deploy.sh` |

## First time

1. **DNS.** In Cloudflare, under `hackerlab.network`, add an `A` record `api-staging` → `178.128.104.130` with
   **DNS only** (grey cloud).
2. **Firewall.** In DigitalOcean → Networking → Firewalls, allow inbound `22` (SSH), `80` and `443` only, and apply
   it to the droplet.
3. **SSH.** Check `ssh root@178.128.104.130` logs in with your key, without a password.
4. **Setup.** Have the staging values ready: the Supabase session pooler URL, and optionally a staging Langfuse project's keys and the Sentry `agentspace-api` DSN (ADR-096). (Users bring their
   own Daytona keys, ADR-072.) Then:
   ```sh
   scp infra/vps/setup.sh root@178.128.104.130:/tmp/ && ssh -t root@178.128.104.130 bash /tmp/setup.sh
   ```
   Back up the generated `AGENTSPACE_SECRET_KEY` in your password manager: losing it makes saved keys unreadable.
5. **Deploy.** From an up-to-date `dev` checkout: `infra/vps/deploy.sh`.
6. **Check.** `curl https://api-staging.hackerlab.network/health`. `curl https://api-staging.hackerlab.network/mcp`
   must say the key is missing (401).
7. **Web.** In Vercel's staging (Preview) environment set `API_URL=https://api-staging.hackerlab.network` and the
   staging Supabase `NEXT_PUBLIC_SUPABASE_URL` and `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`. In the staging Supabase
   project → Auth → URL Configuration, add the staging web URL.

## Every release

```sh
git switch dev && git pull && infra/vps/deploy.sh
```

To try a branch before it's merged: `STAGING_ANY_COMMIT=1 infra/vps/deploy.sh`.

## Day to day (on the server, in `/opt/agentspace`)

| Want to | Run |
|---|---|
| See what's running | `docker compose ps` |
| Read logs | `docker compose logs -f --tail 100 api worker todo-mcp` |
| Look inside Redis | `docker compose exec redis redis-cli` (e.g. `info memory`, `dbsize`) |
| Change a secret | edit `app.env`, then `docker compose up -d --force-recreate api worker todo-mcp` |
| Restart everything | `docker compose restart` |
| Go back one deploy | `docker images agentspace-api`, set `TAG=` in `.env` to the older tag, then `docker compose up -d` (only if no migration was added since) |
