# ADR-047 — MCP authorization: sign in to remote MCP servers with OAuth

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 50. A remote MCP server (ADR-036 §3) today takes only headers the user pastes, such as a bearer
token. Many hosted servers (Linear, Notion, Sentry, GitHub's) instead answer `401` and expect the client to
sign the user in with OAuth, as the MCP authorization spec (2025-06-18) says:

1. The `401` carries `WWW-Authenticate: Bearer resource_metadata="…"`. The client reads the server's
   **protected resource metadata** (RFC 9728) to learn its authorization server.
2. It reads the **authorization server metadata** (RFC 8414, or OpenID discovery) for its endpoints.
3. With no client id of its own, it **registers dynamically** (RFC 7591).
4. It sends the user to the authorization endpoint with **PKCE** (S256) and a `state`, and the `resource`
   (RFC 8707) it wants a token for. The user signs in there and comes back to our redirect URI with a `code`.
5. It trades the code for an access token and, usually, a refresh token, and refreshes when the token expires.

Our constraints:
- ADR-036: remote MCP is called **from our server**, through the address guard; tokens never reach the sandbox
  or the browser. Discovery and token requests are fetches of URLs a stranger's server names, so they need the
  guard too.
- ADR-025: users' secrets are encrypted at rest with their own key (`SecretBox`).
- ADR-024: users sign in with Supabase; the browser calls the API with a bearer token, not a cookie, so a plain
  browser navigation (the OAuth redirect) carries no proof of who it is.
- ADR-037: runs execute on worker processes, several at once, on several machines. Two of them can find the
  same token expired at the same moment.

**How the references do it:**
- **pi** (`packages/mcp/src/oauth/`) is a local CLI: it opens the browser and waits on a loopback port. Its
  `flow.ts` is the MCP SDK's `auth()` without the SDK: discovery with several well-known URLs, issuer check,
  dynamic registration, PKCE, `invalid_grant` → forget the tokens and start again. Its auth provider shares one
  in-flight refresh among concurrent 401s, and a request whose token was already replaced is only retried, since
  "with rotating refresh tokens, a second refresh with the old refresh token would fail".
- **opencode** (`packages/core/src/mcp/oauth.ts`) uses the MCP SDK, refreshes 30 s before expiry, and treats
  `invalid_grant`, `invalid_client` and `unauthorized_client` as "only a new login helps".
- **CompanyOS** (`apps/api/src/connectors/oauth2-*.ts`) is closest to us, a server with many users: it stores
  each pending sign-in as a row keyed by the **SHA-256 of `state`**, consumes it once (pending → consumed) on the
  callback, and locks credential rows with `pg_advisory_xact_lock` while it changes them. A disconnect revokes
  the tokens upstream (best effort) and always deletes them locally.

## Decision
**In one line:** the browser asks our API for a sign-in link, the user signs in at the MCP server's
authorization server, and its redirect comes back to our API's callback, which trades the code for tokens and
stores them encrypted on our server. Runs read them from there and refresh them under a row lock.

### 1. The flow goes through our API
- **Start:** `POST /mcp-servers/{id}/sign-in` (the owner only) discovers, registers if needed, makes a PKCE
  verifier and a `state`, saves a **pending sign-in** row, and returns the authorization URL. The page sends
  the browser there (same tab; no popup to be blocked).
- **Redirect URI:** `<web app>/api/mcp-oauth/callback`. The web app's `/api/*` rewrite carries it to the API, so
  it's on the web app's own origin. The web app's address is `AGENTSPACE_PUBLIC_WEB_URL`; unset, it's the
  `Origin` of the start request.
- **Callback:** `GET /mcp-oauth/callback?code&state&iss` needs no Supabase token: **`state` is the proof**. It's
  32 random bytes; the row is keyed by its SHA-256 (a database leak doesn't reveal live states), and it's
  taken with one `DELETE … RETURNING`, so it works once, even if two callbacks race. Pending rows live
  10 minutes. Then the API answers `303` to `/mcp?server=<id>&sign_in=<result>`, where result is a fixed word
  (`signed_in`, `cancelled`, `expired_link`, `wrong_browser`, `failed`), never free text from the URL. A failure's message is
  saved on the server's row, where the page reads it.
- **The PKCE verifier** is encrypted in the pending row; it never reaches the browser.
- **Bound to the browser that started it.** `state` alone proves the sign-in is one of ours, not that the
  person finishing it started it: someone could start a sign-in to their own server and get another person
  to approve it, which would put that person's tokens on the first one's server (login CSRF). So the start
  sets an HttpOnly, `SameSite=Lax` cookie `mcp_oauth_browser` (Secure on https, one per browser, 10 minutes),
  the pending sign-in keeps its hash, and a callback without the same cookie ends as `wrong_browser` before
  the code is used. Found by the security review after the first commit.
- **The callback redirects to a relative `/mcp?…`**, never to an address saved with the sign-in. The browser
  is already on the web app (it came through its `/api` rewrite), so no stored or forged `Origin` can turn
  our callback into an open redirect.
- Checks: the authorization endpoint must be `https` (it's a link we hand the browser); token, registration
  and revocation endpoints are reached through the guard, which already refuses anything but public
  addresses; an `iss` on the callback must match the issuer (RFC 9207); the discovered issuer must match the
  metadata URL it came from (RFC 8414 §3.3); the protected resource must be the server's own URL or a parent
  of it.

### 2. Discovery and dynamic registration; no pasted client id yet
- Discovery as pi: the `resource_metadata` URL from the `401` if any, else
  `/.well-known/oauth-protected-resource<path>`, then the root one. Then the authorization server's
  `/.well-known/oauth-authorization-server<path>`, `/.well-known/openid-configuration<path>` and
  `<path>/.well-known/openid-configuration`. A server with no protected resource metadata falls back to its
  own origin as the authorization server (the 2025-03-26 spec).
- **Dynamic registration** with our redirect URI, as a public client (`token_endpoint_auth_method: none`) if
  the server allows it. The client is saved with the redirect URI it was registered for and reused while it
  matches; another redirect URI (a new deploy address) registers again.
- **A pasted client id is not built.** Servers without dynamic registration fail with a message that says so.
  `shortcut: no pasted client id/secret; add a "client id" field to the server form when a user needs a server
  without dynamic registration.` Client ID Metadata Documents (a URL as the client id) need a public URL we
  host; not now either.

### 3. Tokens: encrypted per user, refreshed under a row lock
- A table `mcp_oauth` holds one row per remote server (so per user): `status`, the discovered endpoints, the
  client, the access and refresh tokens (encrypted for the user), `expires_at`, `scope` and the last `error`.
  `status` is one of `needs_sign_in` (the server asked for it), `connected`, `expired` (refresh refused or
  token revoked: only signing in again helps) and `error` (sign-in failed; the message says why). A check
  constraint keeps "connected" and "has an access token" in step.
- A table `mcp_oauth_pending` holds sign-ins in progress (section 1).
- **Refresh with a lock.** A worker refreshes inside a transaction that holds the row with `SELECT … FOR
  UPDATE`. After the lock, it looks again: if the stored token is no longer the one the server rejected (or
  is no longer about to expire), another worker already refreshed, and it uses that one. So two workers never
  spend the same refresh token, which a rotating server would treat as theft. The lock is held over one token
  request, with a 15 s time limit.
- **When:** before a request, if the token expires within 60 s (opencode uses 30 s; we add room for the
  request itself); and after a `401`, once per request.
- Each process keeps the latest token in memory and reads the database only when it's about to expire or was
  rejected.
- **Disconnect** revokes the refresh and access tokens at the server's revocation endpoint (best effort, 5 s)
  and always clears them here; the row goes back to `needs_sign_in`. Changing a server's URL deletes its row;
  deleting the server deletes it with it.

### 4. A token that expires or is revoked mid-run
- An expired token is refreshed and the request sent again, invisibly. A `401` means the server didn't act,
  so resending is safe, even for a tool call.
- When the refresh is refused (`invalid_grant`, `invalid_client`, `unauthorized_client`), or the server still
  answers `401` to a just-refreshed token (revoked), the row becomes `expired` and the call fails with a tool
  error that says "sign in again on the MCP page". The model sees it and can tell the user; the run goes on
  with its other tools. The next run doesn't get that server's tools until the user signs in.
- A refresh that fails for a passing reason (timeout, 5xx) leaves the row as it is and fails the call with
  "try again"; the next call tries again.
- A run never waits for a sign-in: it can't open the user's browser.

### 5. The address guard covers every fetch
Discovery, registration, the token exchange, refreshes and revocation all go through the same
`GuardedTransport` as the MCP requests, with redirects off: a metadata or token endpoint at a private address
is refused like an MCP URL.

## Alternatives considered
- **A popup window for the sign-in.** Nicer, but blockers stop popups not opened straight from a click, and
  ours opens after an API call. The same-tab redirect always works and returns to `/mcp`.
- **`state` in a signed cookie, or a signed `state` with no row.** No table, but the callback could be replayed
  until it expires, and the verifier would have to travel through the browser. A row taken with one `DELETE`
  is single-use by construction (CompanyOS does the same).
- **A Redis lock (or advisory lock) for refresh.** The token lives in Postgres already, so locking its row is
  the simplest correct lock, and it's released by the transaction even if the worker dies.
- **Tokens in the existing `headers` column as `Authorization`.** No new table, but headers are the user's to
  edit, a refresh token has no place there, and there'd be nowhere to keep the status the page shows.
- **Refreshing in the browser.** Rejected by ADR-036: tokens never reach the browser.
- **Skipping servers that need sign-in before connecting.** Saves one request per run, but needs the listing
  code that step 51 is changing at the same time. A `401` without a token costs one quick request.

## Consequences
- Hosted MCP servers that use OAuth work, per user, with tokens that never leave our server.
- `AGENTSPACE_PUBLIC_WEB_URL` pins the redirect URI to the address users open. Without it, the `Origin` of the
  start request is used, which browsers always send on a POST, so it works unset; setting it keeps one
  registered client per provider even if the app is reached under two names.
- Two new tables and a migration. Every row is scoped by `user_id`, and the routes check ownership as the
  server routes do.
- Not built: step-up authorization for `insufficient_scope` (a 403 with a wider scope; pi asks again with the
  old and new scopes), pasted client ids, Client ID Metadata Documents, and a sign-in started by a run.

## Build notes (2026-12-14)
- **Modules.** `mcp/oauth.py` holds the stateless requests (discovery, registration, PKCE, code exchange,
  refresh, revocation). `mcp/sign_in.py`'s `McpSignIn` holds the state: `start`, `finish`, `disconnect`,
  `states` and `auth_for(server_id)`. The MCP HTTP client takes an optional `HttpAuth` port with two methods,
  `token()` and `rejected(token, challenge)`, so it knows nothing about OAuth. The manager gets `auth_for`
  from `services.py`; nothing in the tool listing changed.
- **A 401 without a bearer challenge** still means "check the headers", as before. Only
  `WWW-Authenticate: Bearer` marks a server "needs sign-in", and its `resource_metadata` URL is saved for
  discovery.
- **A token that lives less than the 60 s refresh window** is used until it really expires, if this process
  just refreshed it. Otherwise every request would refresh it again (a test caught this).
- **A sign-in that fails never drops a working one**: the error is saved, and the status stays `connected`.
- **Tested against a real server:** `https://mcp.linear.app/mcp` answered 401 with a bearer challenge. The
  card showed "Sign-in needed"; **Sign in** found Linear's metadata, registered a client and opened Linear's
  sign-in page with PKCE, `state`, `resource` and our callback. The callback, through the web app's `/api`
  rewrite, finished a cancel and refused the same link a second time. We had no Linear account, so the code
  exchange and refresh were tested only against the fake server in `tests/test_mcp_oauth.py`, including two
  workers refreshing at once on real Postgres (it fails without the row lock).
