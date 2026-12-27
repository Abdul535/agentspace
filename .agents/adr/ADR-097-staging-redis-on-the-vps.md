# ADR-097 — Staging's Redis runs on the VPS, not on Upstash

- **Status:** Accepted
- **Date:** 2026-12-27
- **Deciders:** project owner

## Context
Staging (ADR-060) used a free Upstash database for Redis. The free plan allows 500K commands a month, and an idle
server sends about 1.3M (ADR-088's measurement, before its fix) or about 260K after it, per process; staging runs two
(the API and the worker), and every chat adds more. On 2026-12-27 the quota ran out: Upstash answered every command
with `max requests limit exceeded`, the new API couldn't start (`open_services` pings Redis) and the worker couldn't
read or write a stream, so staging was down until the next monthly reset or a paid plan.

The VPS has room for it: 2 GB of memory with about 1.1 GB available, and Redis needs a few MB for staging's data.

## Decision
- **A `redis` service in `infra/vps/docker-compose.yml`**, `redis:8.2-alpine` (the version `scripts/db.sh` runs
  locally), on Compose's private network with no published port. The firewall allows only 22, 80 and 443 anyway.
  No password: only the API and the worker can reach it.
- **The compose file sets `AGENTSPACE_REDIS_URL=redis://redis:6379/0`** for the API, the worker and the migration;
  `environment` wins over `app.env`, so a leftover Upstash URL there is ignored. `setup.sh` no longer asks for one.
- **Append-only file on a volume** (`redis_data`), so queued runs and streams survive a restart or a deploy.
- **`maxmemory 256mb`, `noeviction`**: a queue or stream key evicted under memory pressure loses a run without a
  trace, where a full Redis refuses writes and the error reaches the logs and Sentry. Upstash doesn't evict either.
- **The API and the worker wait for it** (`depends_on: service_healthy`, `redis-cli ping`).

Production keeps Upstash (ADR-030, ADR-040): it has several API tasks and workers, which need a Redis none of them
hosts.

## Alternatives considered
- **Upstash pay-as-you-go** — no change to the setup, and staging keeps the same Redis as production. But it costs
  per command for an environment one person checks, and a bug that loops on Redis turns into a bill.
- **A new free Upstash database** — free again for a month, then the same outage.
- **Valkey** — the open-source fork, a drop-in. Redis 8 is what local dev and tests already run, so staging matches
  them.

## Consequences
- Staging's Redis costs nothing per command; a chatty change can no longer take staging down by quota.
- Staging no longer exercises Upstash: TLS (`rediss://`), its latency, and `KEY_LOCKING` in the rate limiter's
  script (`rate_limits.gcra_script` adds it only for `*.upstash.io`). Those run only in production.
- Redis's data lives on the VPS: losing the box loses queued runs and rate-limit counters, which staging can afford.
  The Upstash database's contents were not moved; anything queued there when the quota ran out is gone.
- Redis takes some of the VPS's memory; `docker compose exec redis redis-cli info memory` shows how much.
