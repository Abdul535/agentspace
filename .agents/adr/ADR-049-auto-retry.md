# ADR-049 — Auto-retry: try a reply again when it failed for a passing reason

- **Status:** Accepted (built 2026-12-14)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 30. Today any failed model call ends the run: a 429, a 503 or a
connection that drops halfway leaves an error in the chat and a Continue button.
Most of these failures pass on their own within seconds, so the user does by hand
what the server could do: wait and try again.

How the reference designs do it:

- **pi** (`packages/ai/src/utils/retry.ts`, `agent-session.ts`): after a run ends
  with an error, `isRetryableAssistantError` matches the error *text* against a
  long list of patterns (rate limit, 5xx, socket errors, "stream ended without…"),
  with a deny-list for quota and billing. Context overflow is checked first and
  left to compaction. It retries up to 3 times, waiting `2 s × 2^(n-1)` (capped at
  60 s, no jitter), emits `auto_retry_start {attempt, maxAttempts, delayMs,
  errorMessage}` before the wait and `auto_retry_end {success, attempt,
  finalError}` once. The failed attempt stays in raw history but is left out of
  what the model reads. An abort during the wait cancels the sleep at once.
- **opencode** (`packages/core/src/model-retry.ts`): typed errors (`RateLimit`,
  `ProviderInternal`, `Transport` with a code) instead of text, exponential 2 s
  capped at 10 s per gap with jitter, 10 tries, `Retry-After` honoured as a
  *minimum* and capped at 15 min, a separate small cap for timeouts (a timed-out
  try already waited minutes), and failed attempts never contribute output.

Constraints from our ADRs: overflow belongs to compaction (ADR-009); every reply's
cost is summed from the saved transcript (ADR-019); run events are numbered and
replayed, and a reload gets a snapshot (ADR-028/029); runs live on workers that
drain for 100 s on `SIGTERM` (ADR-037/038); with BYOK a refused key (401) or no
credits (402) is the user's to fix and must say so (ADR-026).

## Decision

### 1. The adapter says whether a failure is passing (typed, not text)
`ErrorEvent` gets two fields: `retryable: bool` and `retry_after: float | None`
(seconds). The adapter sets them, because only it sees the status code, the
headers and whether bytes were read; the loop never parses error text. In
`OpenAICompatProvider`:

| failure | retryable |
|---|---|
| HTTP 408, 409, 425, 429, 500, 502, 503, 504, 520–524, 529 | yes |
| …but a 429 body saying `insufficient_quota` / quota / billing | no (the user's account) |
| any other 4xx (400, 401, 402, 403, 404, 413, 422) | no |
| connect error, connect timeout, connection reset or closed mid-stream (`httpx.TransportError`) | yes |
| read timeout (no byte for 10 min) | no: the try already waited minutes |
| an `error` chunk inside the stream with a retryable `code` (OpenRouter relays upstream 429/5xx this way) | yes |
| `finish_reason: "error"` (upstream failed mid-reply) | yes |
| `content_filter`, malformed JSON, no API key | no |

`Retry-After` is read as seconds or an HTTP date (and `retry-after-ms`), on any
status. Context overflow is never retried even if a proxy sends it as a 5xx: the
loop checks `is_context_overflow` first and leaves it to compaction.

### 2. The loop retries the model call, inside the turn
`run_loop` wraps one model call in `stream_reply`. When the reply ends in an error,
`RetryPolicy.delay(error, attempt, waited)` (in `agent/retry.py`, pure) returns the
wait in seconds, or `None` for "this error is final". If there is a wait:

1. the failed try is marked `retried=True` and saved like any reply (`message_end`);
2. `auto_retry_start {attempt, max_attempts, delay_seconds, retry_at, error_message}`
   is emitted, `attempt` being the try about to start (2 of 4);
3. the loop sleeps, then streams the same context again in the same turn.

When the run gets past a retried call, `auto_retry_end {success, attempt,
final_error}` is emitted once: `success=True` after a good reply, `False` when the
last try failed too (a final error, or tries ran out). The retry lives in the loop,
not around the whole run (pi), so tools that already ran this run never run again,
and a retry is just one more model call in the same turn.

`LoopConfig.retry` is the policy; `None` (the default) means no retry, so the loop
stays usable without it. The run recipe passes one built from settings.

### 3. Backoff: exponential, jitter, three caps
- Tries: at most **4** per model call (1 + 3 retries), `auto_retry_max_attempts`.
- Wait before try *n*: `2 s × 2^(n-2)` (2, 4, 8 s) with equal jitter (between half
  and all of it), so many runs hit by one outage don't retry in lock-step.
  `auto_retry_base_delay_seconds`.
- Each wait at most **30 s**; `Retry-After` raises it (it is a minimum, as in
  opencode) up to **60 s**. A provider asking for longer is not retried: the error
  says when to try again.
- All waits for one model call together at most **90 s**, so a retry fits inside a
  worker's 100 s drain (§6). A wait that would pass it is not taken.

A final error after retries says so: "… (gave up after 4 tries)".

### 4. A half-streamed reply is discarded, visibly, and its cost kept
A failed try's partial text stays in its saved message (`retried=True`) and is
shown in the chat as a folded "Attempt 1 failed · discarded" line, never as part of
the answer. `prepare_transcript` already drops `error` replies before a request, so
the model never sees it. Tool calls in a failed try never run: the adapter only
emits them after the stream completes.

Its usage is whatever the provider reported, saved with the message, so the session
cost (ADR-019) counts failed tries. A dropped stream usually never sent its usage
chunk; that try counts as $0 with `from_provider=False`, so the total shows `≈`:
we may have been billed for tokens we can't see, and the UI says "estimated" rather
than claim an exact figure. Nothing is billed silently twice without a trace.

### 5. Stop during the wait cancels at once
The wait is a plain `asyncio.sleep` inside the run's task. Stop cancels the task
(ADR-029), the sleep raises `CancelledError` immediately, and the run ends
`aborted` through `RunManager.finish` as any stop does. No `auto_retry_end` is sent
for it (the task is cancelled); the client clears the cue on `agent_end`.

### 6. A draining worker lets the wait run
On `SIGTERM` a worker gives its runs 100 s (ADR-030 §3, ADR-038). A retry wait is
left to run: the 90 s cap fits inside the grace period, and cutting it short would
turn a reply that would likely have worked into a failure. If the grace runs out
first, the run is cancelled as `interrupted` like any other, and its last saved
try (marked `retried`) is dropped by `prepare_transcript`, so Continue works.

### 7. The UI and a reload
`ActiveRun` keeps the open `auto_retry_start` as `retry` (cleared by
`auto_retry_end` or `agent_end`), and `RunSnapshot.retry` carries it, so a reload
mid-wait still shows the countdown. `retry_at` is absolute, so a replayed event
counts down to the same moment. The chat shows "Retrying in 4 s (try 2 of 4)" with
the reason, then "Retrying now (try 2 of 4)…" while the new try streams. A final
failure keeps today's error card, which now says what to do next.

## Alternatives considered
- **Classify by error text (pi).** Works across every SDK pi wraps, but it is a
  list that keeps growing, and a number in a request id can match `429`. We own
  the adapter and see the status code, so a typed flag is exact.
- **Retry the whole run after `agent_end` (pi).** Simple at the session level, but
  ours runs on workers with one `agent_start`…`agent_end` per run; a second run
  frame would confuse replay, and the loop's state (turn number, steering) would
  restart.
- **Retry inside the adapter.** Invisible to the UI (no countdown, no Stop during
  the wait), and a half-streamed reply could not be shown as discarded.
- **Cut the wait on `SIGTERM`.** Frees the worker sooner but fails replies that a
  few seconds more would have saved; the wait already fits the grace period.
- **Retry read timeouts too (opencode allows 3).** A timed-out try already waited
  10 minutes; three more would hold a run for most of an hour.

## Consequences
- `ErrorEvent` has two new fields every adapter must set; the default
  (`retryable=False`) keeps a new adapter from retrying by accident.
- `AssistantMessage.retried` is a new field in stored message JSON; older rows load
  as `False`, so no migration.
- Step 31 (provider failover) starts where this ends: when `auto_retry_end` says
  `success=False` on a retryable error, try the backup model.
- `shortcut:` compaction's own summary call is not retried yet; it fails as today.
  Reuse `RetryPolicy` there when a failed compaction shows up in practice.
