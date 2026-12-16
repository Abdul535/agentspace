# ADR-068 — An Apps page to connect and disconnect Composio apps

- **Status:** Accepted (built 2026-12-17)
- **Date:** 2026-12-17
- **Deciders:** project owner

## Context
ADR-067 gave every user's runs a built-in Composio MCP server, but the only way to connect an app was to ask the agent
in chat, which hands back a sign-in link (§4). A user can't see which apps exist, which ones they've connected, or
remove one. CompanyOS has a catalogue page for this (its "Add connector" dialog lists Composio's apps with a button
each); the owner asked for the same: a page that lists Composio's apps and connects them from there.

Composio's session API already has what the page needs, per user, checked live on 2026-12-17:
- `GET /api/v3.1/tool_router/session/{id}/toolkits` lists the ~2,500 apps, most used first, in pages (`cursor`,
  `limit`), with `search`, `toolkits=<slug>` and `is_connected=true` filters. Each item has its logo, description and
  the user's `connected_account` (null, or `{id, status: "ACTIVE", …}`).
- `POST /api/v3.1/tool_router/session/{id}/link` with `{"toolkit": slug}` returns a `connect.composio.dev` sign-in
  page (`redirect_url`), the same kind the agent gets from `COMPOSIO_MANAGE_CONNECTIONS`.
- `DELETE /api/v3/connected_accounts/{id}` removes one sign-in; a second delete answers 404.

## Decision
1. **Three routes under `/composio/apps`, signed in, per user** (`api/composio_apps.py`): `GET` a page of apps (`search`,
   `connected`, `cursor`, 30 a page), `POST /{slug}/connect` returning `{url}`, and `DELETE /{slug}/connection`
   (204, or 404 when the user had none). Every call goes through the caller's own session (`Composio._session`, made
   on first use as in ADR-067 §1), so a user only lists and removes their own sign-ins: `disconnect` looks the account
   id up through that session rather than taking one from the browser.
2. **The key stays on our server.** The browser gets only app data and Composio's sign-in address. A Composio failure
   is a 502 whose message never names the key; no key on the server is `status: "not_configured"` on the list and a
   503 on connect and disconnect, so the page can say how to set it up.
3. **Only safe addresses reach the browser.** A logo that isn't `https://` is dropped, and a sign-in address that
   isn't `https` is a 502, so a bad answer can't become a `javascript:` link. Slugs must match `^[a-z0-9_-]{1,64}$`
   before anything is sent to Composio.
4. **Connecting opens Composio's page in a new tab.** The page opens the tab before asking for the address (so a popup
   blocker allows it), then checks the list again when the user comes back to our tab; the card shows "Waiting for
   sign-in" with a "Check again" button until then.
5. **Disconnecting asks to confirm**, since the agent loses that app at once, and the user would have to sign in again.
6. **No caching.** Each page view asks Composio; the list is per user and changes on every connect.
7. **No eval task**, by the owner's choice (as ADR-067 §6): the page changes how a user signs in, not what the agent
   can do.

## Alternatives considered
- **Composio's global `GET /api/v3/toolkits`** — the same apps, but without the user's connection state, so a second
  call per app would be needed. The session list carries both.
- **A link the agent gives in chat only (ADR-067 §4)** — kept, but a user can't browse or disconnect that way.
- **Composio's hosted Connect page for everything** — leaves our app; the user can't see what the agent can reach.
- **Our own record of connected apps** — a copy of Composio's state that can drift; asking Composio is always right.

## Consequences
- Each page view costs Composio calls on the free plan's quota; fine at our size, cache the catalogue if it isn't.
- A connection made here is the same one the agent sees: its next run can use the app, and actions still ask first
  (ADR-067 §3).
- A user whose Composio session is gone at Composio (deleted there) sees a 502 until a key change makes a new one;
  handling that is left for when it happens.
