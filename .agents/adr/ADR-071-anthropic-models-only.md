# ADR-071 — Offer only Anthropic models, by name

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** project owner

## Context
The model picker listed every tool-capable model on OpenRouter (ADR-005), each row with its name, id, context size,
price and capability icons (ADR-063), plus a legend. That is too much to read to pick a model, and the owner wants to
stick to Anthropic models for now. T3 Code's picker shows one line per model: its name, and a check on the current one.

## Decision
- **The API says what is offered.** `GET /models` returns `offered`: the ids to show, in order. It holds OpenRouter's
  `anthropic/…` models without variants (`:batch`) and `~anthropic/…-latest` aliases. `AGENTSPACE_FAVORITE_MODELS`
  come first, then newest first. `offered` replaces `favorites`.
- **`models` stays the full list.** Chats already on another model keep their name, window size, image support and
  cost estimates, and go on working.
- **A row is a name.** The chat picker and the agent form share one list (`model-list.tsx`): search, names, a check.
  Ids, prices, context sizes, icons and the legend are gone. Thinking levels explain themselves in tooltips.
- This replaces the parts of ADR-005 and ADR-063 about which models the picker lists and what a row shows.

## Alternatives considered
- **Filter in the web app** — less code, but every client would repeat the rule.
- **Filter the catalog itself** — runs read prices and window sizes from it, so older chats would lose compaction
  and cost estimates.
- **Refuse other models in the API too** — stricter, but it would break existing agents and schedules, and evals that
  compare models. Add it if this becomes a policy and not a default.

## Consequences
- New Claude models show up by themselves, within the catalog's hour-long cache.
- The picker no longer shows prices; the chat header's cost does.
- Offering another maker again is a change to `OFFERED_VENDOR` in `ai/catalog.py`.
- A model id sent straight to the API, or a subagent asked for another model by name, is still accepted.
