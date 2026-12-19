# ADR-070 — Composio sign-ins start only when the user wants one

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** project owner

## Context
Asked "Is my Gmail connected?", the agent started a Gmail sign-in and sent a link nobody asked for (eval
`connector-status-truth`, failed on 2026-12-17 and 2026-12-19 with Claude Haiku 5.5).

The cause is Composio's own text (ADR-067), which the model reads as the tools' descriptions:
- `COMPOSIO_MANAGE_CONNECTIONS` both checks a connection and starts a sign-in when there is none, and says "Always use
  this to verify connection status".
- `COMPOSIO_SEARCH_TOOLS` says "If no active connection exists, you MUST initiate a new connection". Its results
  repeat that in `status_message`, but also carry `has_active_connection`, which answers the question on its own.

In "Ask first" mode the approval card stops the call. With Full access (ADR-063) nothing does.

## Decision
`HttpServer` gets `tool_notes`: our own words, added after a tool's description. Only a built-in server sets it, like
`unasked_tools`. The `composio` server's notes on the two tools above overrule Composio's text:
- Whether an app is connected is read from `COMPOSIO_SEARCH_TOOLS`, never found out by starting a sign-in.
- A sign-in starts only when the user asked to connect the app or said yes to the agent's offer. A task that needs an
  unconnected app gets what can be done without it, what is missing, and the offer.

This changes ADR-067 §4 (the agent called `COMPOSIO_MANAGE_CONNECTIONS` by itself); the rest of it stands.

## Alternatives considered
- **A rule in the system prompt.** Composio's tools usually load on demand (ADR-048), so the rule would sit in every
  prompt, also where the tools never load. A note travels with its tool.
- **Replace Composio's descriptions.** They also explain the arguments and change on Composio's side; a copy goes stale.
- **Refuse the call in code unless the user asked.** Code can't tell "connect my Gmail" from "is my Gmail connected?".
  Approvals stay the hard stop.

## Consequences
- A task that needs an unconnected app takes one more message: the offer, then the yes.
- It is guidance to a model, not a guarantee. The evals `connector-status-truth`, `connector-task-offers-first`,
  `connector-signin-asks-first` and `web-lookup-no-app-connect` watch it.
- The notes name Composio's tools and the `has_active_connection` field. If Composio renames them, the notes stop
  applying and those evals fail.
