# ADR-071 — A run starts on Composio's remembered tools and connects in the background

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** project owner

## Context
MCP connections are per session (ADR-017), so every new chat's first run connected to Composio (ADR-067) and listed its
tools before calling the model. Measured on 2026-12-19: 0.6 s for the handshake and 0.3 s for the list, on every new
chat, also when no app is used.

## Decision
`HttpServer` gets `remember_tools`, set only by the built-in `composio` server, like `unasked_tools`. `McpManager` keeps
the tools such a server last offered, by its whole config (a user's own session address and key included, so users never
share a list). The next run takes that list at once and connects in the background; a call made before the connect is
done waits for that same connect.

- Every run refreshes the list, so a change on Composio's side joins the run after.
- A failed refresh forgets the list: the next run asks and waits, and goes on without Composio if it is down.
- A list older than an hour is not used, and a process keeps 500 at most.

## Alternatives considered
- **Connect when a chat is opened.** The API and the worker are separate processes in production (ADR-037), so it would
  warm the wrong one. It would also connect for chats nobody writes in.
- **Remember every server's tools.** A user's own server can lose its sign-in (ADR-047) or change often; its tools should
  say what is true now.
- **Share one connection between a user's chats.** Saves the same time, but gives up ADR-017's one connection per session.
- **Keep the list in Redis or Postgres.** Would also cover each worker's first chat per user; more to keep correct for 1 s.

## Consequences
- The first chat of a user on each worker process still waits, as does the first after a restart or a quiet hour.
- If Composio goes down, one run may be offered tools whose calls then fail with the reason.
