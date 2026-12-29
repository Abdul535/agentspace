# ADR-107 — A to-do MCP server of our own

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** project owner

## Context
The owner asked for a to-do MCP server: create, read, update and delete; to-dos saved in the same database as the
user's other data; access by a random key we generate; our agent as its client; deployed with Docker Compose next to
the workers; built on a library. Until now we were only an MCP *client* (ADR-017), written by hand. The `todos` table
already exists, for the `/test` page.

This is not the agent's `todo` tool (ADR-042), which is its plan for one chat. These to-dos are the user's and last
across chats.

## Decision
- **A separate process** (`agentspace.todo_mcp.server`), from the same image and on the same database as the API. It
  speaks stateless Streamable HTTP at `/mcp`, so any copy can answer any request, and has `/health`.
- **The official `mcp` SDK, for this server only.** It handles the protocol: versions, schemas from type hints, errors.
  Our client stays our own code (ADR-017), and the agent loop still uses no framework.
- **One random key per user.** `todo_` + 32 random bytes, sent as `Authorization: Bearer`. The server finds the user by
  the key's SHA-256 hash (`mcp_servers.todo_key_hash`); a fast hash is enough for a key this random. The key itself is
  kept only encrypted, in the row's headers, like any server's. Every query is scoped to the key's user, and no tool
  takes a user id.
- **Added with one click.** `POST /mcp-servers/todo` makes the key and an ordinary remote server row named `todos`, so
  connecting, approvals and the on/off switch are what every MCP server has. It needs no MCP admin token: the address
  comes from our settings, not from the user. Deleting the row ends the key at once; the to-dos stay.
- **Reading runs without asking; changes ask first** (ADR-039).
- **One exception in the address guard.** The guard refuses private addresses, and this server has one. It lets through
  exactly the URL in `AGENTSPACE_TODO_MCP_URL`, compared whole, so another path or port on that host is still refused.
- **Private on the Compose network** for our API and worker. The key is checked all the same. ADR-108 opens one path of
  it to users' own programs.

## Alternatives considered
- **`fastmcp` (third party).** More features (proxies, OAuth providers, a CLI), and many more dependencies, for five
  tools.
- **The SDK's own auth.** It is OAuth: its 401 tells clients to start a sign-in, so our app would show a "Sign in"
  button that leads nowhere. A small middleware checks the key instead.
- **One shared key in `.env`.** Simpler, but the server couldn't tell whose list to open.
- **A table for this key.** Our own agents need one key, and it lives and dies with its server row. Keys for other
  programs do have a table (ADR-108).
- **Built-in tools with no MCP.** Less to run, but not what was asked.

## Consequences
- One more container on the VPS: about 117 MB of memory, and up to 4 database connections, all through the
  transaction pooler (ADR-081).
- Where `AGENTSPACE_TODO_MCP_URL` is unset, the app doesn't offer the list. **That is so on ECS (ADR-037):** its
  Terraform has no service for this yet.
- The address is copied into the row when the list is added. If the setting changes later, the user deletes and adds
  the list again; the to-dos stay.
- The `/test` page and this server use the same table through one module (`todos.py`), so each shows the other's
  changes.
- The eval task `todos-across-chats` covers it; the eval server runs the to-do server inside itself.
