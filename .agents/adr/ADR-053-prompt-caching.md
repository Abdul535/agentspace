# ADR-053 — Prompt caching through OpenRouter

- **Status:** Accepted (built 2026-12-14)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 36. Every turn of a run sends the whole request again: system prompt,
tool definitions and the transcript so far. Most of it is the same bytes as the
turn before. Providers can keep that repeated start (the *prefix*) in a cache and
bill it at a fraction of the input price, but only if the bytes really repeat and,
for some models, only where the request says so.

Step 36 was meant to follow step 20 (a direct Anthropic adapter). The owner has
since decided OpenRouter stays the only provider, so step 20 won't be built and
caching goes through our one adapter, `ai/providers/openai_compat.py`.

What OpenRouter does (its prompt-caching and usage-accounting docs, read 2026-12-14):

- **Anthropic (Claude)** caches only up to a `cache_control: {"type": "ephemeral"}`
  marker on a content part (or on a tool), at most **4 markers** per request. Its
  cache runs tools → system → messages. Writing costs 1.25x the input price (5-minute
  TTL; `"ttl": "1h"` costs 2x), reading costs 0.1x. Below a model's minimum (512 to
  4,096 tokens depending on the model) nothing is cached, without an error.
- **OpenAI, DeepSeek, Grok, Moonshot, Groq, Z.AI** cache a repeated prefix by
  themselves (OpenAI from 1,024 tokens). Gemini 2.5+ also caches implicitly; its
  explicit markers use only the last one and add storage cost.
- The usage chunk reports `prompt_tokens` (all of them) and
  `prompt_tokens_details: {cached_tokens, cache_write_tokens}`. `cost` is the billed
  amount with the discount already in it.
- OpenRouter keeps a conversation on the same upstream provider ("sticky routing")
  keyed by a hash of the first system and first non-system message, so a session's
  requests land where its cache is without us sending anything.
- `/models` lists `input_cache_read` and `input_cache_write` per token.

How pi does it (`packages/ai/src/api/openai-completions.ts`): for an OpenRouter
model id starting `anthropic/` it marks the system prompt, the last tool and the
last user, assistant or tool message with text (`applyAnthropicCacheControl`);
`cacheRetention` ("none" / "short" / "long") picks no marker, 5 minutes or 1 hour,
and `sessionId` is passed for session-keyed caching. Its `Usage` has `cacheRead` and
`cacheWrite` and *subtracts* both from `input`; `cache-stats.ts` reports misses.

## Decision
1. **Breakpoints, Claude only.** For a model id whose vendor is `anthropic`
   (`~anthropic/...` aliases too), `ai/providers/prompt_cache.py` marks three places:
   the last tool, the system prompt and the newest message that has text. That is
   under Anthropic's limit of 4. The newest-message marker moves forward every turn,
   so each turn reads the whole previous request back and writes only what is new.
   A message without text (a reply that only calls tools, an empty tool result) can't
   hold a marker, so the one before it does. Every other model is sent unmarked and
   relies on its automatic caching. Gemini is left unmarked: its implicit cache needs
   nothing and explicit markers add storage cost.
2. **5-minute TTL**, the default `{"type": "ephemeral"}`. A run's turns are seconds
   apart; 1 hour doubles the write price for a gap only a returning user hits.
3. **No session id sent.** OpenRouter's default sticky key (first system + first
   user message) is already stable per session.
4. **A byte-stable prefix.** Nothing in the system prompt or tool list changes
   between turns: no timestamps; skills are listed in sorted order; context files in
   a fixed order (ADR-041); tools loaded by `tool_search` are appended (ADR-048). One
   gap was fixed: MCP tools came in the order a worker process first met each server,
   which differs between workers, so `McpManager.tools_for` now lists them in the
   configs' order (by server name).
5. **Counting.** `Usage.cache_read` and `Usage.cache_write` are new token counts,
   **inside** `input` rather than subtracted from it as pi does, so `input + output`
   stays the context size compaction measures (ADR-009) and old rows keep their
   meaning. `Price` gains `cache_read` and `cache_write` from the catalog; the
   estimate prices fresh, read and written tokens each at their own rate (a missing
   cache price falls back to the input price). `Cost.cache_saved` is what the cache
   saved against the full input price, from the catalog prices, kept even when
   OpenRouter's billed `cost` wins as the total (the bill has the discount in it but
   doesn't say how much). It is negative on a turn that only wrote the cache.
6. **Display.** The chat header's cost becomes a real tooltip (it was a `title`):
   the reply count and source, plus "Prompt cache: N tokens reused, saving ≈$X", or
   "N tokens stored for the next reply" before anything was reused.
7. **Off switch.** `AGENTSPACE_PROMPT_CACHING=false` stops the markers. Automatic
   caching by OpenAI and others can't be turned off from our side; its tokens are
   still counted.
8. **Compaction** (ADR-009) rewrites everything after the system prompt, so the
   message part of the cache misses once and is written again from the summary on;
   the tools and system prompt markers still hit.

## Alternatives considered
- **Anthropic's top-level automatic `cache_control`** — one field instead of three
  markers, but OpenRouter documents it only for some Anthropic routes and it gives no
  separate tools/system breakpoint. Explicit markers work on every route.
- **Mark Gemini too** — only the last marker counts and it adds storage cost, while
  2.5+ already caches implicitly. Left out.
- **Subtract cached tokens from `input` like pi** — matches pi, but changes what
  `input` means for every saved row and for compaction's context-size check.
- **A per-user setting in the UI** — nobody needs to turn caching off for
  themselves; a server setting is enough until someone does.
- **pi's cache-miss report (`cache-stats.ts`)** — useful for debugging, not needed
  to get the saving. Left for later.

## Consequences
- A long Claude run costs far less: in the live check below, the second turn of a
  Claude session cost about a ninth of the first. A one-reply session costs a little
  more (the write premium), which pays back from the second reply.
- Loading a tool with `tool_search` changes the tool list, which comes first in
  Anthropic's cache, so that one turn misses everything and writes it again.
- Anything later added to the system prompt or tool specs must stay deterministic
  (no clock, no unordered sets), or every turn becomes a cache miss. The test
  `test_the_prefix_is_the_same_bytes_on_the_next_turn` guards the adapter side.
- New vendors that need markers join `EXPLICIT_VENDORS` in `prompt_cache.py`.

## Live check (2026-12-14, real OpenRouter key)
| Model | Turn | Prompt tokens | Read from cache | Written | Cost |
|---|---|---|---|---|---|
| anthropic/claude-sonnet-4.5 | 1 | 4,031 | 0 | 4,028 | $0.015579 |
| anthropic/claude-sonnet-4.5 | 2 | 4,073 | 4,028 | 42 | $0.001855 (≈$0.0127 uncached) |
| openai/gpt-5-mini (automatic) | 1 | 3,098 | 0 | 0 | $0.001066 |
| openai/gpt-5-mini (automatic) | 2 | 3,151 | 3,072 | 0 | $0.000272 |
| anthropic/claude-haiku-5.5, in the app | 1 | 4,468 | 0 | 4,464 | $0.000599 |
| anthropic/claude-haiku-5.5, in the app | 2 | 4,566 | 4,464 | 98 | $0.000065 |
