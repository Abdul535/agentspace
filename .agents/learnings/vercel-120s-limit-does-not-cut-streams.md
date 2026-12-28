# Vercel's 120 s proxy limit does not cut a flowing stream

**Date:** 2026-12-28

## Symptom
None seen: this was a worry. Vercel's limits page says a proxied request (our `/api/*` rewrite) may take at most
120 s, and agent replies run longer. ADR-030 §8 left it to check whether Vercel cuts a long reply, with calling the
API directly for streams (behind CORS) as the way out.

## Cause
The limit counts **silence**, not total time. Vercel's changelog
(https://vercel.com/changelog/cdn-origin-timeout-increased-to-two-minutes): "After the initial byte is received, your
backend can take longer than two minutes to complete the request, as long as it continues sending data at least once
every 120 seconds." The limits page leaves that part out.

TS comparison: like a `setTimeout` that every chunk clears and starts again, not one `AbortSignal.timeout(120_000)`
for the whole `fetch`.

Our streams are never silent that long: FastAPI's `EventSourceResponse` sends the headers at once and a `: ping` after
every 15 s without an event (ADR-028).

## Checked
On staging, in a signed-in browser on `agentspace-dev.hackerlab.network` (Vercel, then Caddy, then the API): one
`GET /api/quicktest/streams/{id}/events` with 100 numbers, one every 2 s. All 100 arrived on one request, which closed
normally at 200.3 s; numbers 60 and 70 came at 120.2 s and 140.2 s. The response said `server: Vercel`.

Not checked: production, a stream kept open by pings alone, and a real model's reply.

## Fix
Nothing to build: chat streams stay on the same-origin rewrite (ADR-002). Going direct would add a CORS preflight for
nearly every stream (browsers cache them per URL, and each chat has its own) and a second host that some networks
block.

To run the check again, `POST /api/quicktest/streams` with `{"number": 1, "count": 100, "delay_ms": 2000}` and read
its `events` stream through Vercel. The `/test` page itself always uses 300 ms, which ends after 30 s.

Look at going direct again if replies start being cut at about 120 s, every time.

## Not a bug
- **A stream cut during a deploy or a scale-in.** The API task holding it stops (ADR-082); the chat reconnects with
  `Last-Event-ID` and loses nothing. Going direct would not change that.
- **`ROUTER_EXTERNAL_TARGET_ERROR` after 120 s.** That is an API that sent nothing at all for that long, such as a
  slow plain JSON route. Those do have the limit.
- **Terminals connect to the API directly.** That is because Vercel's rewrites don't carry WebSockets (ADR-062), not
  because of this limit.
