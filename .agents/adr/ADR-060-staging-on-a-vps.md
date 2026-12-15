# ADR-060 — Staging runs on one VPS with Docker Compose, not on ECS

- **Status:** Accepted
- **Date:** 2026-12-15
- **Deciders:** project owner

## Context
ADR-040 put staging on AWS beside production: its own load balancer, ECS API task, worker task, secrets and
Terraform state, about $55–65 a month at rest. None of it has been applied yet. The owner has a DigitalOcean VPS
(1 vCPU, 2 GB, Docker installed, `178.128.104.130`) and wants staging there.

What the backend needs from a host is small, because the heavy parts live elsewhere: Postgres is Supabase, Redis is
Upstash, sandboxes are Daytona and models are OpenRouter. The host only runs the API and the worker, which mostly
wait on those services. The AWS-only code is already off by default (`worker_metrics="off"`,
`worker_scale_in_protection=False`).

On AWS the two tasks get 0.5 vCPU / 1 GB each (`ecs.tf`, `workers.tf`), the VPS's whole size together, with the OS,
Docker and a proxy still to fit.

## Decision
**In one line:** staging is the same image as before, run by Docker Compose on the VPS as an API, one worker and
Caddy for HTTPS, deployed from the laptop by `infra/vps/deploy.sh`.

1. **Compose file** (`infra/vps/docker-compose.yml`, at `/opt/agentspace` on the server): `api` (embedded worker
   off, health-checked), `worker` (`agentspace-worker`, 8 slots), `caddy` (ports 80/443, certificate from Let's
   Encrypt), and `migrate` behind a profile so `up` never starts it. 120 s stop grace and 100 s run grace, as on
   ECS (ADR-030 §3). Logs are capped so they can't fill the disk.
2. **Secrets** live in `/opt/agentspace/app.env`, mode 600, written by `infra/vps/setup.sh` on the server with
   hidden input. `AGENTSPACE_SECRET_KEY` is generated there once and never replaced. Nothing secret is in git.
3. **No image registry.** `deploy.sh` builds on the laptop for the server's CPU (amd64 here, under emulation on
   Apple Silicon) and pipes it over SSH (`docker save | gzip | ssh docker load`). The image is tagged with the
   `apps/api` tree hash, as in ADR-040, so a web-only change rebuilds nothing.
4. **Deploy order:** check the commit is on `origin/dev` (or `STAGING_ANY_COMMIT=1`), send the image, copy the
   Compose files, `docker compose run --rm migrate` (a failure stops before anything restarts), then
   `docker compose up -d --wait`, then `/health` over HTTPS. The newest three images are kept for going back.
5. **2 GB of swap** (`setup.sh`), so the brief overlap during a restart can't run the box out of memory.
6. **DNS:** `api-staging.hackerlab.network` is an A record to the VPS, Cloudflare proxy off, so Caddy can get its
   certificate. Set by hand; Terraform no longer manages staging.

Production stays on ECS as ADR-040 describes. Staging's Terraform (`env/staging.tfvars`) is no longer applied.

## Alternatives considered
- **Keep staging on ECS (ADR-040).** Same platform as production, so staging tests the real deploy. But it costs
  ~$55–65 a month for an environment one person checks, and none of it exists yet.
- **GitHub Container Registry.** The usual way to ship an image, and it keeps history. But it needs a token on the
  laptop and another on the server; piping over SSH needs only the SSH key the owner already has.
- **Build on the server.** No laptop build. But `uv sync` and the build cache on a 2 GB box would compete with the
  running app for memory.
- **nginx + certbot** instead of Caddy. Well known, but two pieces and a renewal timer; Caddy does HTTPS by itself.
- **A bigger VPS (2 vCPU / 4 GB).** More headroom for deploys and testers; worth it once staging feels slow.

## Consequences
- Staging costs the VPS's price instead of ~$55–65 a month.
- **Staging no longer rehearses production's deploy.** It runs the same code, but production's ECS path (ARM64
  image in ECR, task definitions, `staged-<tree>` tag) is not exercised by staging. ADR-040 §7's "production only
  runs the image staging ran" can't hold until production moves too or staging pushes to ECR; a production deploy
  needs `staged-<tree>`, which `infra/vps/deploy.sh` doesn't add.
- One machine: if the VPS is down, staging is down. No autoscaling; one worker with 8 slots.
- A restart has a short gap: Compose stops the old API before starting the new one, and queued runs wait up to the
  old worker's 100 s drain. Fine for staging.
- The web app's staging environment on Vercel sets `API_URL=https://api-staging.hackerlab.network`.
- ADR-040 is partly superseded: its staging environment on AWS. Its production half stands.
