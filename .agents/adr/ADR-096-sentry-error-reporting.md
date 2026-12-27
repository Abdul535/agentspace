# ADR-096 — Sentry error reporting, with chats and keys kept out

- **Status:** Accepted
- **Date:** 2026-12-27
- **Deciders:** project owner

## Context
When something breaks for a user today, the only record is a log line on one server (the API, a worker, or
the Next server on Vercel) or a console error in their browser, which nobody sees. The owner asked to integrate
Sentry. Langfuse (ADR-018) already traces each run's model and tool calls; it answers "how did the agent do",
not "what crashed, for how many people, since which deploy".

Sentry's SDKs (Python `sentry-sdk` 3.1, `@sentry/nextjs` 11.27) collect a lot by default: request bodies, query
strings, cookies, IP addresses, local variables in stack frames, SQL parameters, AI prompts and replies. In
agentspace those carry users' chats, their saved provider keys (in variables while a call is made), MCP sign-in
codes (`?code=`) and terminal tickets (`?ticket=`). Sentry is an observability client, not an agent framework,
so the no-framework rule allows it.

## Decision
- **Off unless a DSN is set**, as Langfuse is. `SENTRY_DSN` for the API and worker (`agentspace/sentry.py`,
  `start_sentry`), `NEXT_PUBLIC_SENTRY_DSN` for the web app at build time (`src/lib/sentry.ts`). Two Sentry
  projects, `agentspace-api` and `agentspace-web`, so backend and browser issues stay apart; the API and the worker
  share one and are told apart by a `service` tag.
- **What is sent:** unhandled errors (FastAPI requests, the Next server's `onRequestError`, the browser, and
  `app/global-error.tsx`); every `log.error`/`log.exception` as an issue, because a crashed run is handled and
  logged, never raised; warnings and errors as Sentry logs; the signed-in user's id, and nothing else about them,
  so an issue shows how many people it hit.
- **What is never sent**, set explicitly in each SDK's `data_collection`/`dataCollection` and covered by
  `tests/test_sentry.py` (each setting removed turns it red): request bodies, query strings, cookies, IP
  addresses, stack frame variables, SQL parameters, AI and MCP inputs and outputs. The web app uses the SDK's
  `ExhaustiveDataCollection` type, so an SDK update that adds a category fails the build until it is decided.
- **What the data settings don't cover, closed by hand** (found in a security review of this change):
  - SQLAlchemy writes a failed statement's values into the error's text: both engines set `hide_parameters=True`,
    which keeps them out of the logs too.
  - Postgres quotes the row's values on a constraint error (`Key (body)=(…) already exists.`, `Failing row
    contains (…)`): `scrub` in `before_send` and `before_send_log` replaces them, keeping the column names.
  - A preview's host carries its signed link (ADR-061): `scrub` replaces any label matching `preview.links.LABEL`,
    and the sampler never traces a request to a preview.
  - The Stdlib integration records every subprocess's full command line (the agent's `bash` commands with the
    local backend), and the HTTP client integrations record outgoing URLs, whose paths can hold a key (an MCP
    server's URL). `Stdlib`, `Httpx`, `Httpx2` and `AioHttp` are disabled: no breadcrumbs or spans for outgoing
    calls.
- **Traces only for requests.** Sentry 3 makes every database query outside a request its own trace; the worker's
  heartbeats and sweeps would send one every few seconds. `request_sampler` keeps a trace only when it starts at an
  HTTP request or a WebSocket, never for `/health`, and follows the browser's choice when the web app's trace
  reaches the API, so one trace runs from a click through the API. Every trace in `development`, 10% elsewhere.
- **Environment and release:** `SENTRY_ENVIRONMENT` (`development` by default; `staging` on the VPS and staging
  ECS, `production` on prod ECS) and `SENTRY_RELEASE` (the image tag on the VPS). On Vercel, `withSentryConfig`
  reads the commit itself.
- **A last-resort error page.** The web app had no error boundary, so a render error showed Next's blank default.
  `app/global-error.tsx` reports it and offers Try again and Reload, in the design system's style.

## Alternatives considered
- **Sentry's defaults** — less config, but sends chats, keys and sign-in codes to a third party. Rejected.
- **No tracing, errors only** — cheaper, but loses the request around an error, which Sentry's own setup guide
  recommends keeping. The sampler bounds the cost instead.
- **A tunnel route for the browser** (`tunnel: true`), so ad blockers don't drop browser errors — more server
  load and a route the sign-in proxy must let through. Left for later; many developers run ad blockers, so browser
  issue counts are a floor.
- **Session Replay** — records the screen, which is the user's chats and files. Not turned on.

## Consequences
- A new category of data the SDKs start collecting needs a decision here first (the web build enforces it; the
  Python SDK has no such type, so `data_collection` is reviewed on each `sentry-sdk` upgrade).
- Postgres also quotes a value in some messages the scrub doesn't know, such as a failed cast (`invalid input
  syntax for type integer: "…"`). Typed parameters make those rare; a new pattern goes in `POSTGRES_VALUES`.
- Without `SENTRY_AUTH_TOKEN` the web build warns that it uploads no source maps; browser stack traces are then
  minified.
- Sentry's servers still derive a rough location (city) from the sender's IP even though the IP isn't stored;
  turning on "Prevent Storing of IP Addresses" in each Sentry project stops that.

## Owner steps
- API and worker: set `SENTRY_DSN` to the `agentspace-api` DSN (VPS: `infra/vps/setup.sh` asks for it; ECS:
  `sentry_dsn` in `env/<env>.tfvars`).
- Web on Vercel: `NEXT_PUBLIC_SENTRY_DSN` (the `agentspace-web` DSN) and `NEXT_PUBLIC_SENTRY_ENVIRONMENT`
  (`production`, or `staging` for the staging deployment); for readable stack traces also `SENTRY_AUTH_TOKEN`
  (an organization token with source map upload), `SENTRY_ORG` and `SENTRY_PROJECT=agentspace-web`.
