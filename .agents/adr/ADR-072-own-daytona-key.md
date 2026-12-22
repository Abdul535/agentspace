# ADR-072 — Sandboxes run on each user's own Daytona account

- **Status:** Accepted; replaces ADR-035's one shared Daytona client and server key; its one client per key kept
  until the process ends superseded by ADR-083 (at most 100 unused clients kept, and a client closed only once nothing
  uses it)
- **Date:** 2026-12-19
- **Deciders:** project owner

## Context
Every user's sandboxes (ADR-035) ran on the owner's Daytona account, about $0.067 per hour awake with no cap per user.
It was the main cost that grows with signups: models (ADR-026) and web search (ADR-045) are already paid with the
user's own key. The owner asked for Daytona to work the same way, with a link to where the key is made.

## Decision
**In one line:** a `daytona` key joins the saved keys, and every sandbox opens with its session owner's key, never the
server's.

- **Stored like the others:** a `provider_keys` row (no migration), encrypted, shown as its last four characters, with
  purpose `sandbox`. Listed only when the server runs the `daytona` backend.
- **Checked when saved** with `GET /api-keys/current`, which starts nothing. A key without `write:sandboxes` is refused
  with that reason, since it would only fail at the first tool call.
- **`Services.sandboxes` is a source**, `(db, user_id) → Sandboxes`, like `providers`. `DaytonaAccounts` keeps one client
  per key until the process ends, because a run, terminal or MCP server can outlive a key change.
- **No key is not a block.** Chatting needs no computer, so runs still start. `KeylessSandboxes` fits the same port and
  raises `SandboxKeyError`, so a tool call says where to add a key, and the Files and Terminal panels show `no_key`
  with a link. The chat shows a note above the composer.
- **`DAYTONA_API_KEY` only fills the local user's key once**, as `OPENROUTER_API_KEY` does. With sign-in on it is never
  used, so a leftover value can't quietly put users on the owner's bill.

## Alternatives considered
- **Server key as a fallback.** Easier first run, but the owner pays for everyone who skips the step.
- **Server key with an hours limit per user.** Nicest for new users; needs metering, and the cost still grows with signups.
- **Refuse to start a run without a key**, as with the model key. Simpler, but blocks chats that need no computer.

## Consequences
- The owner pays nothing to Daytona for users. A new user has one more account to make before the agent can use files.
- Sandboxes made on the owner's account before this are not reachable from the app: those chats start with an empty
  computer. The same happens when a user switches to a key of another Daytona account; the keys page says so.
- A user's Daytona tier decides their sandbox's network (ADR-035) and limits.
