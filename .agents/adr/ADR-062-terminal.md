# ADR-062 — In-browser terminal: a shell in the chat's workspace over a ticketed WebSocket

- **Status:** Superseded by ADR-080
- **Date:** 2026-12-15
- **Deciders:** project owner

## Context
P1 of the CompanyOS gap plan (`companyos-gap-plan.md`): the user can see the agent's files (ADR-058) but can't
poke at its computer themselves. They want a Terminal pane beside the chat: an interactive shell in the same
workspace the agent uses, on both workspace backends (local folder, Daytona sandbox; ADR-034/035).

Constraints:
- A terminal is a byte stream both ways with a keystroke at a time; it needs low latency and strict order.
- Opening the panel must never create or wake a sandbox on its own: sandboxes cost money (ADR-035).
- Owner only, authenticated like the rest of the API; a browser can't send a bearer header on a WebSocket.
- Idle time and terminals per user are capped. A forgotten tab must not keep a sandbox awake.
- Survive a network blip without losing output; say clearly when the shell is gone and offer a new one.
- The web app is on Vercel (ADR-030), whose rewrites don't carry WebSocket upgrades. Staging runs Caddy (ADR-060).

References read for design only: CompanyOS's sandbox proxy and ws-ticket, opencode's PTY ticket and protocol,
the Daytona SDK's PTY API.

## Decision
**Transport: one WebSocket per terminal**, `WS /terminal/connect`. Binary frames carry terminal bytes both
ways; small JSON text frames carry control: `resize` and `close` from the browser; `ready` (with the terminal
id and output offset), `skipped` (output lost from the buffer) and `end` from the server. Endings use close
codes the browser maps to a state: 4000 exited, 4401 bad ticket, 4403 bad origin, 4404 gone, 4408 idle,
4409 opened elsewhere, 4410 the sandbox fell asleep, 4429 at cap, 4500 failed to start, 4502 sandbox
connection lost, 1012 server restarting.

**Auth: a one-use ticket.** `POST /sessions/{id}/terminal` is a normal signed-in route (bearer token, owner
check through the session dependency; another user's chat is a 404). It answers either `away` (asleep / no
sandbox yet / off; nothing is started) or a ticket: 32 random bytes stored in Redis for 60 s with the user,
session, size and whether to open or resume. The browser offers it as a WebSocket subprotocol
(`agentspace.ticket.<ticket>`, beside `agentspace.terminal.v1`), never in the URL, so it stays out of access
logs. The socket redeems it with `GETDEL`: one use, even across servers. When `public_web_url` is set, the
socket also refuses any other `Origin`.

**Sandbox stays asleep unless asked.** The POST takes `start`. Only `start: true` (the "Wake it" / "Start
it" buttons) wakes a sleeping sandbox or creates the first one; otherwise the panel shows the state and the
button. The sandbox-connection code lives in its own module (`terminal/computer.py`).

**Hub: one per API process** (`terminal/hub.py`). It owns each live shell: a 512 KB ring of recent output
indexed by absolute byte offsets, at most one attached socket, and timers. A dropped socket detaches; the shell
waits `terminal_reconnect_seconds` (60) for the browser to come back with its terminal id and last offset, then
gets only the bytes it missed (or `skipped` if they fell out of the ring). Opening the same terminal in a second
tab takes it over (4409 to the first). Nobody typing for `terminal_idle_seconds` (900) closes it (4408).
Daytona's auto-stop counts only API calls, not PTY traffic, so typing pings the sandbox's activity at most once
a minute.

**Cap: per user, across servers.** A Redis sorted set per user, scored by expiry; an atomic Lua script takes a
slot only under `max_terminals_per_user` (3). The hub renews live slots; a crashed server's slots lapse after
90 s. Both the POST (429, a friendly message) and the socket (4429) check it.

**Shells.**
- Daytona: the SDK's PTY session in the workspace folder, zsh with a short prompt.
- Local: `pty.openpty` plus a tiny helper that makes the PTY the controlling terminal and execs
  `bash --noprofile --norc -i` in the session's folder, with `HOME` set to it, an allow-listed environment (no
  server secrets) and no history file. Only when `AGENTSPACE_ENABLE_BASH=true`, as for the agent's bash tool.

**Web.** xterm.js 5.5 (fit and web-links add-ons) loaded client-only with `next/dynamic`; a React-free
`TerminalConnection` class runs the states (preparing, starting, away, connecting, open, reconnecting, ended,
gone, error) and reconnects with backoff (0.4 s to 8 s, at most 10 tries, waiting for `online` when offline).
The terminal id is kept in `sessionStorage` per chat, so a reload resumes the same shell. Its URL is
same-origin `/api/terminal/connect` (Next's dev server and `next start` proxy the upgrade), or
`NEXT_PUBLIC_API_WS_URL` where the web host can't (Vercel).

## Alternatives considered
- **SSE for output plus a POST per keystroke** — works through any proxy, but every key is its own request:
  they can reorder, and behind a load balancer each can land on a server that doesn't own the PTY. Rejected.
- **Bearer token in the WebSocket URL or a cookie** — a URL token ends up in proxy and access logs, and
  the API has no cookie auth to reuse. The one-use, 60 s ticket leaks nothing worth replaying.
- **Proxy the browser straight to Daytona's own PTY WebSocket** (CompanyOS's sandbox proxy) — less code on
  our side, but it hands the browser a vendor URL and token, and the idle cap, owner check and local
  backend would all need a second path. Rejected for one path through our API.
- **Keep shells in Redis or a separate terminal service** so any server can resume them — the right move once
  the API runs on several instances, too much for one instance today (see Consequences).
- **Wake the sandbox when the panel opens** — simplest UX, but opening a panel to look would silently cost
  money. Rejected: an explicit Wake / Start button.

## Consequences
- Files made in the terminal are ordinary workspace files: the Files panel shows them on Refresh, and the
  agent sees them on its next turn. Their turn-by-turn diffs (ADR-058) don't, since no turn made them.
- **Local mode is honest-but-weak isolation**: the shell runs as the API's OS user. It starts in the session's
  folder with `HOME` there and no server secrets in its environment, but nothing stops `cd /` or reading
  other files the API user can read. It is for a developer's own machine, gated by `AGENTSPACE_ENABLE_BASH`
  exactly like the agent's bash tool. Real isolation is the Daytona backend.
- `shortcut:` a reconnect must reach the same API process that owns the shell. Production runs one API task
  with ALB stickiness off; with several tasks a resume can land elsewhere and gets "gone" (the user is offered
  a new shell). Fix when scaling out: sticky sessions on the socket path, or route by terminal id.
- `shortcut:` a server restart (deploy) ends every shell (close 1012, "the server restarted"). Daytona PTY
  sessions left behind by a crash die with the sandbox's next auto-stop.
- Proxies must pass WebSocket upgrades and keep idle sockets: Caddy's `reverse_proxy` does both by default;
  the AWS ALB's idle timeout (120 s) is covered by uvicorn's 20 s pings. A web host that can't proxy
  WebSockets needs `NEXT_PUBLIC_API_WS_URL` pointing at the API, with `AGENTSPACE_PUBLIC_WEB_URL` set so the
  Origin check holds.
- `pnpm dev:api` now reloads only on changes in `apps/api/src` (`--reload-dir src`). It watched all of
  `apps/api` before, including `data/workspaces`, so a `.py` file written in a chat's folder (by the terminal
  or the agent) restarted the dev server and ended every shell.
- Redis is now on the terminal path (tickets, caps); without it the POST fails like other Redis-backed routes.
