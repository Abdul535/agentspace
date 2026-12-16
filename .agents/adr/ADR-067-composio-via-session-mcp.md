# ADR-067 — Composio: every user's runs get a built-in Composio MCP server

- **Status:** Accepted (step 1 built 2026-12-16)
- **Date:** 2026-12-16
- **Deciders:** project owner

## Context
The agent can reach a user's outside apps only through MCP servers the user adds by hand (ADR-017, ADR-036,
ADR-047). Most people don't have an MCP server for Gmail, Calendar or Notion, and setting one up is the hard part.

[Composio](https://docs.composio.dev) holds ready-made sign-ins and actions for about 1000 apps. We keep one project
key (`COMPOSIO_API_KEY`). Each of our users is a Composio *user id*, and Composio keeps that user's app logins
(OAuth tokens). A Composio **session** belongs to one user and does not expire. Created with `mcp=True`, it gives an
MCP address: `session.mcp.url` plus `session.mcp.headers`, which hold our project key as `x-api-key` (docs:
`/docs/sessions-via-mcp.md`, `/reference/sdk-reference/python/session.md`, read 2026-12-16). By default the session
offers a few meta tools instead of 1000 actions:

- `COMPOSIO_SEARCH_TOOLS`: find the action for a task ("send an email").
- `COMPOSIO_GET_TOOL_SCHEMAS`: read an action's arguments.
- `COMPOSIO_MANAGE_CONNECTIONS`: return a sign-in link (a Connect Link) when the user hasn't connected the app yet.
- `COMPOSIO_WAIT_FOR_CONNECTIONS`: wait until that sign-in finishes.
- `COMPOSIO_MULTI_EXECUTE_TOOL`: run one or more actions.
- `COMPOSIO_REMOTE_WORKBENCH` and `COMPOSIO_REMOTE_BASH_TOOL`: Composio's own sandbox, removed by
  `sandbox={"enable": False}`.

**How CompanyOS does it** (`apps/api/src/connectors/composio.ts`, `gateway.ts`, `mcp/connectors.ts`): it doesn't use
Composio's MCP. A connector row per app holds the `connectedAccountId`, and the agent gets four tools of CompanyOS's
own (`list_connectors`, `search_connector_actions`, `describe_connector_action`, `call_connector`). Every call goes
through one gateway that looks up the login on the server, applies policy rules, runs the action through Composio and
audits it. Composio doesn't say which actions are risky, so CompanyOS guesses from the action name: a read verb runs,
anything else asks. Composio is one of 8 connector providers there (MCP, OpenAPI, GraphQL, HTTP, …). About 48k lines
in all, for many teams and years of edge cases. pi and opencode have no Composio support.

Constraints:
- ADR-036 §3: a remote MCP server is called from our server only. Its headers never reach the sandbox or the browser.
- ADR-039: an MCP tool asks the user before it runs. Full access (ADR-063) skips the asking.
- ADR-048: big tool sets wait behind `tool_search`.
- The owner uses Composio's **free plan** for now. Its limits can refuse calls, and the agent must be told why.

## Decision
**In one line:** when the server has `COMPOSIO_API_KEY`, every user's runs get one extra remote MCP
server named `composio`, built from that user's Composio session. Nothing else in the MCP path changes.

### 1. One Composio session per user, made on first use
- A new table, `composio_sessions` (`user_id` primary key → `users.id`, `ON DELETE CASCADE`; `session_id`;
  `mcp_url`; `key_fingerprint`; `created_at`), keeps each user's session. It holds no secret: the MCP address is
  useless without our project key, which comes from settings and is never saved.
- The Composio user id is our `users.id`. It is stable and never shown, and one user's logins never mix with
  another's.
- On a user's first run, `POST https://backend.composio.dev/api/v3.1/tool_router/session` with
  `{"user_id": …, "workbench": {"enable": false}}` and header `x-api-key`. The answer's `session_id` and `mcp.url`
  are saved. Later runs read the row and call Composio no more. The MCP address must be on Composio's API host, or it
  is refused: our key goes with every MCP request (their SDK checks the same).
- **Two first runs at once:** both create a session. The insert is an upsert that changes nothing when the saved
  row has the same key fingerprint, so both runs read back the first saved session. The other session is never
  used again. Sign-ins belong to the Composio user id, not the session, so either would have worked.
- **Another project key:** the saved row's `key_fingerprint` (a SHA-256 prefix of the key) differs, so a new session
  is made and replaces it. The old session belongs to the old project, where our new key can't reach it.

### 2. It joins runs like any remote MCP server
- The worker (`worker.py`) appends an `HttpServer(id="composio", name="composio", …)` after the user's own servers
  when Composio is configured and MCP is on (`settings.mcp_on`). It does so after releasing its database connection,
  since a first run waits on Composio's network (up to 15 s).
- The rules for other MCP servers apply unchanged: none in a read-only session, none in a subagent, the address
  guard, idle close. Its tools are named `mcp__composio__<tool>`.
- The name `composio` is reserved: the settings page refuses a user server with that name (409), so tool names
  can't clash.
- **Custom agents (ADR-059) don't get it in this step.** `AgentPolicy` keeps only the server ids an agent was granted,
  and the agent editor doesn't list `composio` yet. The worker doesn't even make a session for an agent's chat.
- **If Composio fails** (bad key, outage, a free-plan limit), the run goes on without it. A log line explains why,
  as for any server that won't connect. A refusal during a call comes back as the tool's error text, so the agent
  can tell the user.

### 3. What asks before it runs
`needs_approval` becomes a per-instance value for MCP tools instead of one class-wide `True`. `HttpServer` gets
`unasked_tools`, empty for every user's server. On the `composio` server,
these tools run without asking, because they only read Composio's catalog or wait:
`COMPOSIO_SEARCH_TOOLS`, `COMPOSIO_GET_TOOL_SCHEMAS`, `COMPOSIO_WAIT_FOR_CONNECTIONS`. Every other tool asks,
including `COMPOSIO_MULTI_EXECUTE_TOOL`, which runs every real action on the user's apps, and
`COMPOSIO_MANAGE_CONNECTIONS`: with `reinitiate_all: true` it replaces a working connection with a new sign-in
(found by a security review, 2026-12-16), so a prompt-injected call could break the user's connections unasked.
Asking costs one click per connect, and the card shows which apps. The approval card shows its arguments, so the user sees which action and what data.
This is an allow-list: a tool Composio adds later asks.

### 4. Connecting an app happens in chat
The agent calls `COMPOSIO_MANAGE_CONNECTIONS` (the user allows it), gets a Connect Link and shows it. The user signs in on the app's own
page (Google's, Notion's) in a new tab. Composio keeps the token, so we never see it. The agent waits with
`COMPOSIO_WAIT_FOR_CONNECTIONS`, or the user says "done". We build no OAuth flow and no web UI in this step.

### 5. Settings
- `COMPOSIO_API_KEY` (unset = off), in `apps/api/.env` locally and the deployment's secrets in production. Like
  `DAYTONA_API_KEY`, it has no `AGENTSPACE_` prefix: it is the provider's own name for the key.
- **No Composio SDK.** `composio` 0.36 brings the OpenAI SDK, a websocket client and a JSON-schema stack along, for
  the one request we make. `agentspace/mcp/composio.py` calls the REST endpoint with httpx (15 s timeout), as the
  SDK's `composio_client` does. The MCP connection itself is our own client (ADR-017).

### 6. No eval task in this step
The owner chose (2026-12-16) not to add an eval task yet. A real app sign-in can't run unattended, and the free plan
limits calls. Unit and API tests cover the session table, the config list, the race and the approval allow-list,
with a fake Composio. This is an exception to the ADR-066 rule, to be revisited when step 2 adds an Integrations page.

## Alternatives considered
- **CompanyOS's way: our own four tools, a gateway and a connector table.** It gives per-action risk ("reads run,
  writes ask"), policy rules, an audit and app-level UI. But it means many new modules and endpoints before the user
  sees one email. Kept as a later step if approving every `MULTI_EXECUTE` call turns out to be too much.
- **Composio's `direct_tools` preset (every action of chosen apps as its own tool).** Per-action approval for free,
  but someone has to pick the apps in advance, and the tool list grows to hundreds. Rejected for step 1.
- **The user pastes a Composio MCP URL into the settings page themselves.** No code at all, but each user needs their
  own Composio account and key. Rejected: the point is zero setup.
- **Pipedream Connect,** the other hosted-integration service. CompanyOS dropped it on 2026-12-03. Composio's
  session MCP fits our existing MCP path with no new parts.

## Consequences
- Users get about 1000 apps with no setup. The agent finds and connects them in chat.
- We depend on an outside paid service, which sees the arguments and results of every action. It goes on the list of
  services that handle user data. If the key is unset, nothing changes.
- Every real action asks, unless the session runs with Full access. That's safe but can be tiring, and step 3 can
  add per-action risk.
- Our MCP code gains its first *built-in* server (no settings row). The agent editor and settings page don't show it
  yet. Showing it, with each app's connection state and a Disconnect button (`session.toolkits()`), is step 2.
- Step 2: an Integrations page. Step 3: per-action risk or a gateway. Later: Composio triggers ("new email" wakes the
  agent), alongside tier-3 webhook triggers.
