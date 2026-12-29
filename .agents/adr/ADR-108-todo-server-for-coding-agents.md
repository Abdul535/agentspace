# ADR-108 — The to-do server is open to users' own coding agents

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** project owner

## Context
The to-do MCP server (ADR-107) was reachable only by our API and worker. The owner wants their coding agent (Claude
Code, Cursor) on the same list. That puts a server that reads and changes users' data on the internet, and needs a key
the user can hold.

## Decision
- **One path is public.** Caddy sends `/mcp` on the API's domain to the to-do server, and nothing else of it. Not on the
  web app's domain, where `/mcp` is a page. `AGENTSPACE_TODO_MCP_PUBLIC_URL` turns it on; it must be `https`, or this
  machine. Unset, the server refuses the public name and the page shows nothing.
- **A named key per program** (`todo_keys`), up to 20 a user. The key is shown once and saved only as a SHA-256 hash.
  Deleting one ends it from the next request and leaves the others. The page shows when each was last used, to the
  minute, so an unknown or idle key stands out.
- **Our own agents' key stays where it is** (ADR-107), on the `mcp_servers` row, because we must send it and so must be
  able to read it. The user never sees it, and deleting a program's key can't break their chats.
- **Two budgets for requests from outside**, on the limiter of ADR-085: 300 a minute for an internet address, counted
  before the key is looked up, so guessing costs us no query past it; and 120 a minute for a user, all their keys
  together. An IPv6 /64 counts as one address, and addresses are hashed before they reach Redis or a log. Requests
  under the private name aren't counted: they come from one address for everyone, and runs have limits of their own.
- **At most 2,000 to-dos a user**, so a looping agent can't fill the table.
- **The page gives the whole setup to paste**, for Claude Code, Cursor or any client, and says when it has connected.

## Alternatives considered
- **Show the key our own agents use.** No new table, but one leak would mean replacing the key of every program and
  chat at once.
- **OAuth**, as MCP's own authorization describes. The right choice for clients that only have a "Sign in" button, such as
  claude.ai. It needs an authorization server with client registration; every coding agent we want takes a header.
- **A host name of its own** (`mcp.…`). Cleaner to move later, but another DNS record and certificate for one path.
- **Read-only keys.** Not asked for; a column on `todo_keys` can add them.
- **Keys that expire.** They would break a coding agent on a day nobody expects. Last use and Delete cover it for now.

## Consequences
- The server now needs Redis for its limits; without it, each copy goes on its own count (ADR-087).
- uvicorn there believes any `X-Forwarded-For` (`--forwarded-allow-ips *`). That is safe only while Caddy, which
  replaces the header, is the one way in from outside: never publish the container's port.
- `deploy.sh` reloads Caddy, as Compose doesn't notice a changed Caddyfile.
- **agentspace doesn't ask before a coding agent changes a to-do** (ADR-039 covers our chats only); that program's own
  permissions decide.
- ECS (ADR-037) has no to-do service yet, so neither address exists there.
