# agentspace

General-purpose AI agent, built from scratch. Subagents, skills, memory, MCP and app connections, sandboxes, a
terminal and live preview, on any model through OpenRouter.

A FastAPI backend runs the agent loop; a Next.js chat UI streams what the agent does as it happens. No agent
framework: the loop, tool calling, provider adapter, skills and sessions are all in this repo.

## What it can do

- **Subagents** — hand a sub-task to a child agent, or define your own agents with their own prompt, model and
  tools.
- **Skills, playbooks and slash commands** — reusable instructions the agent loads when a task fits.
- **Memory** — long-term notes the agent keeps across chats, plus context files per workspace.
- **MCP and app connections** — any MCP server, and apps (Gmail, GitHub, Slack, …) through Composio.
- **Sandboxes** — each chat gets its own workspace: a local folder, a Docker container, or a Daytona sandbox on your own account.
- **Terminal and live preview** — a shell into the workspace and a preview of the app the agent is running.
- **Any model through OpenRouter** — switch models per chat, with thinking levels, images and prompt caching.
- And: tools for files, `bash`, web search and fetch, todos and background tasks; tool approval; branching and undo;
  compaction; scheduled runs; usage and cost; Google sign-in with per-user data; evals graded on the state the
  agent leaves behind.

## Stack

| | |
|---|---|
| `apps/api/` | Python 3.13, FastAPI, SQLModel + Postgres (async, asyncpg), Alembic, uv |
| `apps/web/` | Next.js 16 (App Router), TypeScript, Tailwind CSS 4, shadcn/ui, TanStack Query, pnpm |
| Models | OpenRouter |

## Run it

Needs [ripgrep](https://github.com/BurntSushi/ripgrep) on `PATH` for the `grep` and `find` tools
(`brew install ripgrep`). Two processes. The backend first:

```bash
cd apps/api
echo 'OPENROUTER_API_KEY=sk-or-...' > .env
uv run fastapi dev          # http://127.0.0.1:8000, docs at /docs
```

Or `pnpm dev:api` from the repo root, once `.env` exists. Then the web app, from the repo root:

```bash
pnpm install
pnpm dev:web                # http://localhost:3000
```

The browser only ever talks to the Next.js origin: `/api/*` is rewritten to the API in
`next.config.ts` (set `API_URL` if the backend isn't on `127.0.0.1:8000`), so there is no CORS
to configure. Migrations run when the API starts. The database is Postgres: `pnpm dev:api` starts
local Supabase in Docker (so Docker must be running; install the CLI with `brew install supabase/tap/supabase`)
and checks the shared dev database (a branch that adds a migration runs `pnpm db:own` first). It also starts a
Redis container (`agentspace_redis` on port 55379), which carries run events and stop/steer requests between API servers. The per-session workspaces live in `data/` (gitignored).

Agent runs are queued by the API and driven by a worker. In dev the worker runs inside the API, so
`pnpm dev:api` is still the one command. To try a separate worker, start the API with
`AGENTSPACE_EMBEDDED_WORKER=false pnpm dev:api` and run `pnpm dev:worker` next to it.

To give agents the user's to-do list, run `pnpm dev:todo-mcp` next to the API (one port up, `8001`) and click
**Add to-do list** on the MCP page (ADR-107). The same page makes a key and the setup command for your own coding agent,
such as Claude Code (ADR-108). In Claude Code, type `/todos` for its ready-made prompts and `@todos` to attach your open
or finished to-dos to a message (ADR-109).

## How it works

```
prompt ──> agent loop ──> provider (OpenRouter) ──> model
              │  ▲                                    │
              │  └──────── tool results ──────────────┘
              └──> tools in the session's workspace (local folder or sandbox)
```

- **`ai/`** — provider-neutral message types and a `Provider` protocol whose one method streams
  a reply. Providers are registered by name; each session stores its provider and model.
- **`agent/`** — the loop: stream a reply, run its tool calls (in parallel by default), feed the results
  back, repeat until a reply has no tool calls or `max_turns` is hit. It emits events
  (`turn_start`, `message_delta`, `tool_start`, `message_end`, …) and owns no storage.
- **`tools/`** — `read`, `write`, `edit`, `grep`, `find`, `ls`, `bash`, `web_fetch`, `web_search`, `todo`,
  `task`, `subagent` and more; file tools are refused for any path outside the session's workspace.
- **`workspace/`** — where a session's files live: a local folder, a Docker container or a Daytona sandbox, behind one protocol.
- **`session/`** — sessions and an append-only message transcript in Postgres.
- **`api/`** — `POST /sessions`, `GET /sessions`, `GET /sessions/{id}`, and
  `POST /sessions/{id}/messages`, which streams the run's events as SSE. One run per session
  at a time.
- **`runs.py`, `run_log.py`** — background runs that any API server can watch, steer or stop: a `runs`
  row in Postgres names the server driving each run, and the events go through a Redis Stream per
  session.

The web app reads that SSE stream over `fetch` (`EventSource` can't POST) and renders the
streaming text and tool calls live; closing the tab only stops listening, and the run goes on.
Everything already finished is saved.

## Configuration

Set in the environment or `apps/api/.env`: `OPENROUTER_API_KEY`, `AGENTSPACE_DEFAULT_MODEL`
(default `anthropic/claude-sonnet-5.5`), `AGENTSPACE_DEFAULT_PROVIDER`, `AGENTSPACE_DATA_DIR`,
`AGENTSPACE_DATABASE_URL`, `AGENTSPACE_REDIS_URL` (default the local one on port 55379), `AGENTSPACE_MAX_TURNS`, `AGENTSPACE_MAX_OUTPUT_TOKENS`, `AGENTSPACE_ENABLE_BASH`
(default `false`: the `bash` tool runs commands unsandboxed as your user), `AGENTSPACE_ENABLE_WEB_TOOLS` (default `false`: gives `all`-preset sessions `web_fetch` and `web_search`; search needs a Tavily key on the API keys page), `AGENTSPACE_WORKSPACE_BACKEND` (default `local`; `daytona` runs each chat in a sandbox on the user's own Daytona account, with the key they save on the API keys page; `DAYTONA_API_KEY` fills it once for the local user; `docker` runs each chat in a local container made like a Daytona sandbox, see below), `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` (both set turns on a Langfuse trace per run;
`LANGFUSE_BASE_URL` defaults to the EU cloud, `https://us.cloud.langfuse.com` for the US one). See
[`config.py`](apps/api/src/agentspace/config.py).

### Local Docker sandboxes

`AGENTSPACE_WORKSPACE_BACKEND=docker` in `apps/api/.env` gives each chat a container with a Daytona sandbox's image,
user, memory and CPU, and no key ([ADR-106](.agents/adr/ADR-106-docker-sandboxes-for-development.md)). The next
`pnpm dev:api` downloads the image once (7.7 GB, 24 GB on disk). Its disk size and network are not limited as Daytona's are.

Checkouts share one run queue, so set it in every checkout you run, or run `pnpm db:own` in the worktree: otherwise a
server on `local` may take the chat and run its commands on your machine.

```bash
docker ps -a --filter label=agentspace.session                               # each chat's container
docker exec -it agentspace-<chat id> zsh                                     # look inside one
docker rm -f $(docker ps -aq --filter label=agentspace.session)              # delete them all, with their files
```

Sign-in (Google through Supabase) is on when `AGENTSPACE_SUPABASE_URL` is set in `apps/api/.env` and
`NEXT_PUBLIC_SUPABASE_URL` plus `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` in `apps/web/.env.local`. Without them the
app runs in local mode: no login, anyone who reaches the API can use it.

Each signed-in user sees only their own sessions and MCP servers. Local mode, and everything saved before
users existed, belongs to one built-in `local` user. MCP env values are encrypted with `AGENTSPACE_SECRET_KEY`; without
it the API generates `apps/api/data/secret.key`. Back that key up: without it, saved MCP env values can't be read.

## Development

```bash
pnpm check                      # from the root: everything CI runs (lint, format, types, tests, build)
uv run pytest                   # from apps/api
uv run ruff check . && uv run ruff format .
uv run ty check                 # Python type check
pnpm lint:web                   # from the root
pnpm gen:api                    # regenerate the web app's API types after an API change
```

`pnpm install` sets up a git pre-commit hook (husky) that runs these checks before every commit,
except for the apps whose files already passed as they are
([ADR-111](.agents/adr/ADR-111-faster-checks.md)); CI
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the same checks on every push to `dev`
and every pull request.

`pnpm gen:api` exports the OpenAPI spec without starting the server and runs
`openapi-typescript` into `apps/web/src/lib/api/schema.d.ts`; both generated files are
committed, so run it and commit the result whenever a route or model changes.

Models go through OpenRouter, behind the `Provider` protocol
([`ai/provider.py`](apps/api/src/agentspace/ai/provider.py)); the adapter is
[`ai/providers/openai_compat.py`](apps/api/src/agentspace/ai/providers/openai_compat.py).

Contributor and agent conventions are in [`AGENTS.md`](AGENTS.md).
