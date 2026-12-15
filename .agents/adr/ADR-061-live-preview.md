# ADR-061 — Live app preview: an app the agent starts shows in a pane beside the chat

- **Status:** Accepted
- **Date:** 2026-12-15
- **Deciders:** project owner

## Context
P1 of the CompanyOS gap plan ("Files panel, terminal, live preview"). When the agent builds a web app and starts its dev
server, the owner should see it running in a pane beside the chat. Today they can't: the app runs on this server
(local backend) or inside a Daytona sandbox (ADR-035), and nothing gives the browser a way to it.

What we build on:

- **How an app keeps running.** `bash` kills every process a command started when it returns (ADR-004), so a server
  started in the foreground dies with its call. `bash` with `background: true` (ADR-055) runs it as a task for up to
  `task_timeout_seconds` (30 minutes). That is how a dev server stays up; nothing new is needed to run one.
  (`tasks/port.py` is the background *port* in the ports-and-adapters sense, not network ports: there was no port
  detection to reuse.)
- **Our origin is precious (ADR-056).** The web app keeps the Supabase session in cookies on its own origin, readable
  by script. App code the model wrote must never run on that origin, or anywhere that shares its cookies.
- **Files panel (ADR-058):** owner-only routes, a sleeping sandbox is shown as asleep and woken only by the user's
  `POST /workspace/wake`. Previews follow both rules and reuse that route.
- **Staging (ADR-060)** runs Daytona; the local backend runs only on a developer's machine (`bash` is off by default
  there, ADR-003).

How the references do it:

- **CompanyOS** (`apps/api/src/sandbox-proxy/preview-hosts.ts`, `preview-origin.ts`, `preview-session.ts`,
  `preview-state-page.ts`; web `p/[port]`): every preview gets **its own origin**, `p{port}-{sandbox}.localhost:{api}`
  locally and a wildcard domain when deployed. A path prefix (`/p/{port}/…`) can't work for a browser: an app emits
  root-absolute URLs (`/src/main.tsx`, `fetch('/api')`, `new WebSocket('/hmr')`) that escape any prefix, and it would
  put app code on the API's origin. Auth there is a one-shot ticket that becomes a signed cookie (two copies, one
  `Partitioned` for third-party iframes). Errors are a small "state page" served in the app's place.
- **Daytona** (`AsyncSandbox.create_signed_preview_url`): a URL `https://{port}-{token}.daytonaproxy01.net`, the token
  in the host, valid for a chosen time. Our spike (2026-12-15): it is its own origin per port, it needs no header, and it
  reaches an app bound to `127.0.0.1` as well as `0.0.0.0`. A real browser first gets Daytona's "Preview URL
  Warning" page (a script skips it with the `X-Daytona-Skip-Preview-Warning` header, which an iframe can't send);
  clicking its Continue inside our iframe works and the app loads (checked end to end, 2026-12-15). We accept that
  one click on the hosted backend: an org can turn the warning off in Daytona's settings, and proxying Daytona
  traffic just to add the header would put every byte through our API again.

## Decision
**In one line:** the API lists the ports that processes *in the session's workspace* listen on, and hands the owner a
signed link to one; the link is a host of its own (Daytona's signed URL, or `<signed label>.localhost` served by our
local proxy), shown in a sandboxed iframe in a side pane.

1. **Which ports are the workspace's.** A listening TCP socket counts when the process holding it runs in the workspace
   folder (its current directory is the root or below). That keeps out this API, other chats' apps and Daytona's own
   daemons (they listen from `/home/daytona`, beside the workspace; ports 2280, 22220, 22222, 33333 in the spike).
   - Local: `psutil` over this user's processes, in a worker thread (~15 ms for 700 processes).
   - Daytona: one shell command reads `/proc` in the sandbox (`ports.py`'s script: each workspace process's cwd,
     command line and socket inodes, then `/proc/net/tcp{,6}`'s listeners), so one round trip; no tools needed.
   - A process's command line names the app ("Vite app", "Next.js app", "Python server", …) and its folder is shown.
   - `PortWatch` keeps each workspace's answer for 2 s and runs one scan at a time per workspace (its own task, so a
     caller that leaves doesn't cancel it for the others): a page load's 50 proxied requests and several tabs' polls
     share one scan.
2. **Routes** (`api/previews.py`, owner only: another user's session is a 404, as everywhere):
   `GET /sessions/{id}/previews` → `{status: "ready", apps}` or `{status: "asleep", message}`, never waking the
   sandbox; `POST /sessions/{id}/previews/{port}/link` → `{url, expires_at, app}`, or 409 `not_listening` / `asleep`.
   A link is minted only for a port listening in the workspace at that moment.
3. **Daytona:** the link is Daytona's signed preview URL (`Box.preview_url`, the one addition to the `Box` port). Its
   proxy serves the app; no app bytes pass through our API.
4. **Local:** the link is `http://<label>.localhost:<api port>/`. The label (52 base32 characters, inside DNS's 63) is
   version + session id + port + expiry, sealed with a 72-bit HMAC under a key derived from the server secret
   (`links.py`). `*.localhost` resolves to loopback in browsers without any DNS setup. `PreviewProxy`, an ASGI
   middleware ahead of every route, answers any request whose host is a valid-looking label:
   - forged or expired → a "link expired" state page (403);
   - the label's port no longer listening in the label's workspace → "Port N isn't answering. Start the app, or try
     again" (502). The connection goes to the address the scan found for that process: **the target never comes from
     the request**, and a request target that isn't a plain path is refused, so it is not an open proxy;
   - otherwise HTTP is forwarded and streamed, and WebSockets (hot reload) are tunnelled message by message.
   - The app sees `Host: localhost:<port>` and its own `Origin`, which dev servers check (Vite's allowed hosts, Next's
     cross-origin dev check). Redirects to `localhost:<port>` are rewritten onto the preview origin.
   - **Caps:** request body 10 MB (413), response 50 MB (refused up front when declared, cut off when streamed past),
     WebSocket messages 8 MB; connect 5 s, read 120 s (a dev server's first compile is slow).
   Other hosts pass straight through, and with the Daytona backend the middleware isn't installed.
5. **Why the credential is in the host, not a cookie.** The pane is a cross-site iframe (`localhost:3000` embedding
   `x.localhost:8000` are different sites), where a `SameSite=Lax` cookie is never sent and `SameSite=None` needs
   HTTPS; CompanyOS's two-cookie scheme exists to work around exactly this. A host credential travels with every
   request: iframe, new tab, `fetch`, WebSocket. It matches Daytona's own model, so both backends behave the same.
   Links last `preview_link_seconds` (8 h, about a work day); the pane renews one within 10 minutes of expiry when
   it reloads.
6. **Isolation.** The app runs on its own origin, never ours, so its script can't read the web app's cookies or
   storage. The iframe is `sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-modals
   allow-downloads"`: `allow-same-origin` means the *app's* origin (its own storage works), not ours; there is no
   `allow-top-navigation` (it can't navigate our page) and no `allow-popups-to-escape-sandbox` (a popup can't reach
   back to us through `opener`). The proxy also strips `Domain=` from the app's cookies (so it can't set one for every
   `localhost`), drops `X-Frame-Options` and CSP `frame-ancestors` (so the pane can frame it), and sends
   `Referrer-Policy: no-referrer` (the host is the credential; it must not leak to sites the app loads from).
7. **UI.** A "Preview" strip above the composer lists running apps ("Vite app :5173 site/") with Show and Open in
   new tab; it polls every 3 s while the agent works, a task runs or the pane is open, and polling pauses in a hidden
   tab (so a forgotten tab lets the sandbox sleep). The pane is a third right-hand panel (with Activity and Files): an
   address bar (path within the app; Enter goes), Reload, Open in new tab, Close; states for loading (with a "dev
   servers can be slow" note after 15 s), "Port isn't answering" with Try again, "The app stopped" (it left the list
   while open: crashed, stopped or past the 30-minute task limit), asleep with Wake, and a failed link. Below `lg`
   the pane is hidden like the others and an app opens in a new tab instead.
8. **Agent awareness:** one sentence on `bash`'s `background` flag says a dev server run that way shows in the user's
   Preview pane. Static text, so it costs nothing per turn and keeps the prompt cache (ADR-053). Rejected: a note in
   the tool result when a port opens (the port opens after the call returned, so it would need a watcher and a
   follow-up message) and a `preview` tool (nothing for the model to do; the user opens the pane).

## Alternatives considered
- **Proxy under a path, `/api/sessions/{id}/preview/{port}/…`** — no host setup, but root-absolute URLs escape the
  prefix (a Vite app doesn't load), and app code would run on the web app's origin, next to the Supabase session.
  Rejected; this is the main reason for separate origins.
- **Signed cookie per preview host (CompanyOS)** — no credential in the URL, but in a cross-site iframe it needs
  `SameSite=None; Secure; Partitioned` and HTTPS; over plain `http://localhost` it falls back to Lax and isn't sent.
  More moving parts for the same guarantee in a local-only proxy.
- **Our proxy for Daytona too** — one code path, and the response caps would apply, but every byte of every app
  would go laptop → our API → Daytona, and the app would need a wildcard domain and certificate on our side when
  deployed. Daytona's signed URL is already a separate origin.
- **Detect ports by process ancestry (children of the task's shell)** — exact for background tasks, but misses a
  server started with `setsid`/`nohup` and needs task bookkeeping in both backends; the cwd rule needs neither.
- **`lsof`/`ss` instead of psutil and `/proc`** — slower (`lsof` takes ~0.5 s on macOS) and not in every image.

## Consequences
- New dependencies: `psutil` (local scans) and `websockets`, now declared (it was only transitive via uvicorn).
- **The link is the credential.** Anyone holding it can see that app until it expires (8 h). Locally that is only
  people on this machine (`*.localhost` is loopback). With Daytona the URL is public on the internet, so the pane's
  footer and the new-tab tooltip say not to share it. Revoking early (Daytona's `expire_signed_preview_url`) isn't
  wired up.
- **Residual risks, accepted for now:** app script on `x.localhost` can still set a cookie for `localhost` through
  `document.cookie` (we only strip it from headers), so it could overwrite (never read) a web-app cookie locally;
  Daytona previews live on Daytona's domain, which avoids this. And the app can't see where it is navigated within
  the frame: the address bar shows the path we sent, not one the user clicked to (`shortcut:` a postMessage bridge
  injected into HTML, as CompanyOS's `preview-bridge.ts`, when it matters).
- **An open pane keeps the sandbox awake:** each poll runs one command in it, which Daytona counts as activity.
  Polling stops in a hidden tab and when the pane is closed and nothing runs.
- **Apps die with their task.** A dev server lives as long as its background task (30 minutes, ADR-055) or until the
  sandbox sleeps; the pane says so when the app stops. Longer-lived servers would need a task kind with no timeout.
- **Deploying the local backend** would need a wildcard domain and certificate for previews; `local_preview_origin`
  only accepts `localhost`. Not planned: deployed environments use Daytona.
- `pnpm dev:api` sets `AGENTSPACE_LOCAL_PREVIEW_ORIGIN` from the worktree's `API_PORT`.
