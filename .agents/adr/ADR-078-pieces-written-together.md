# ADR-078 — A run's text and thinking pieces go to Redis together, at most every 100 ms

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #6; the defaults are recorded here)

## Context
ADR-029 §2 has the server driving a run `XADD` every event its loop emits to the session's Stream, one entry each.
A model streams its reply in small pieces, a token of a few characters every 10 to 30 ms, and each piece is an event
(`message_update` with a text or thinking delta). So a 1,600-character reply at 65 tokens a second was 400 `XADD`s
in 6 s, and every server following the session read each of them (ADR-075). Redis commands grew with every token.

The load test hid this: its fake model's default reply was 40 pieces of 20 characters every 50 ms, a fifth of the
pieces a real model sends for that text, hence ADR-075's 81 commands per run. With 400 pieces every 15 ms
(`steady`, 20 users for 60 s, on a3e79a7), a run cost 454 Redis commands, 411 of them `XADD`.

What must not change: `Last-Event-ID` resume stays exact and Stream ids stay in order (ADR-028, ADR-029); the web
appends each piece to the reply it shows (`use-agent-run.ts`), and a snapshot joins consecutive pieces of one kind
into one block (`ActiveRun.track`), so bigger pieces must read the same; and a reply must still stream smoothly.

## Decision
**In one line:** each run writes its events through one `RunWriter` (`run_log.py`), which holds back the text and
thinking pieces that come within 100 ms of its last write and writes them as one piece, in the same round trip as
whatever comes next.

1. **When pieces go out.** A piece that comes when no piece went out in the last `PIECE_SECONDS` (0.1 s) is written
   at once, so a reply starts as soon as before. The ones after it are held back and written `PIECE_SECONDS` after
   that write (a timer on the event loop), or as soon as they reach `PIECE_BYTES` (2 KB of UTF-8), whichever comes
   first. 100 ms is about where a wait starts to show, and opencode batches its deltas at 100 ms too
   (`publish-llm-event.ts`). 2 KB keeps a joined entry small, however fast a model or a burst sends text.
2. **What joins.** Only pieces of one kind (text, or thinking) with nothing between them, joined into one
   `message_update` whose delta is their text in order. Anything else (a piece of the other kind, a tool call's end,
   a tool update, `message_end`, a checkpoint, the run's end) writes the held pieces first, then itself, in one
   pipeline. Our pieces carry no block index or offset (pi's `contentIndex`), so a joined piece reads exactly as the
   pieces it replaces, to the web and to a snapshot.
3. **Order.** Every write is a task that waits for the one before it, so the Stream's order is the loop's order even
   when a timer's write and the loop's next one overlap, or two tools report at once. A write takes the held pieces
   the moment it is queued, so a later piece never lands before an earlier one. A pipeline without `MULTI`
   (`transaction=False`) is enough: one connection runs its commands in order.
4. **Backpressure.** A piece that is held returns at once. An event, or a piece that queues a write, waits for that
   write to land, as `append` did, so a slow Redis slows the run's loop instead of piling writes up.
5. **The run's end.** However the run ends (its loop's own end, Stop, a crash, a shutdown),
   `RunWriter.end(closing)` waits for the writes on their way, then writes the held pieces, the closing event if
   any, the end marker and the expiry in one transaction (`RunLog.end`): held text is never lost or put after the
   end. A run a sweeper has already ended (its row no longer ours) drops its held pieces instead (`abandon`): nothing
   may follow an end marker. A write after either raises.
6. **Cancellation and failures.** A write under way is shielded from the run's cancellation (Stop), so it is never
   cut in half or overtaken by the end. A failed write (Redis down) fails the run's next write with the same error, as
   a failed `XADD` failed the run before, even when it was a timer's write nobody waited for.
7. **Constants, not settings.** `PIECE_SECONDS` and `PIECE_BYTES` live in `run_log.py`, each with its reason.
   No deployment needs other values today.
8. **The load test streams like a real model.** The fake model's default reply is now 400 pieces of 4 characters
   every 15 ms (`--piece-chars` is new); `burst-send` keeps its 10 pieces of 20 characters.

## Alternatives considered
- **Hold every piece, then write on a 100 ms timer** (opencode's way). Simpler, but the first piece of every reply,
  and the first after every tool call, would wait up to 100 ms more. Writing the first piece at once keeps the time
  to the first piece unchanged.
- **50 ms.** Within the to-do's range, but at a model's 15 ms between pieces it joins 3 pieces per entry, not 6 or 7:
  twice the entries of 100 ms. The web already fades each new word in one after another, so 100 ms steps don't show.
- **One writer task per run, fed by a queue.** The same order, but a long-lived task to start, drain and cancel for
  every run, and a bounded queue for backpressure. A chain of short write tasks gives both with nothing left running.
- **Join tool updates too.** A tool update replaces the one before rather than adding to it, and `bash`, the tool
  that sends them often, already sends at most one every 100 ms (`tools/bash.py`).
- **Write on a shared clock grid**, so all runs' writes land together and each server's hub takes them in one read.
  It would cut the hub's reads under load, but it ties every worker's timing to the wall clock, and the hub's reads
  are already capped at 50 a second per server (ADR-075 §1).
- **`Settings` fields for the two values.** Nothing to tune per deployment yet; moving them there later is easy.

## Consequences
- **Measured** (`apps/api/loadtest`, one API server and one worker on this machine, Redis and Postgres local; a3e79a7
  against this change):
  - `steady` 20 users for 60 s, 400 pieces every 15 ms: 454 → 115 Redis commands per run (3.9×). `XADD` 411 → 75
    per run (5.5×): about 64 piece entries per reply instead of 400. A run whose reply is one piece costs 31
    commands, so the streamed reply itself went from about 423 to 84 (5.0×). `XREAD` hardly moves (30 → 27 per run):
    the hub reads at its cap of 50 a second either way. First piece p50 68 ms (66 before); run ended p50 6.3 s
    (6.7 s: the loop no longer waits a Redis round trip per piece); CPU on average API 13% (15%), worker 9% (12%).
  - `steady` 2 users: 696 → 169 commands per run (4.1×); `XREAD` 268 → 73 per run, now that fewer entries wake it.
  - In the web app, a 1,600-character reply at that pace grew in about 70 steps, about 100 ms apart and never more
    than 126 ms, some 24 characters (6 pieces) each, every word faded in: no visible stutter.
- Piece entries drop by about `PIECE_SECONDS` over the model's time between pieces: about 6× at 15 ms, 10× at 10 ms,
  3× at 30 ms. A model that sends a big piece every 100 ms or more is written as before, one entry each. Commands per
  run drop less than piece entries, since each run also has fixed costs (its other events, queueing, the end).
- Text reaches the Stream up to 100 ms after the model sent it, but never after the next event or the run's end.
- A worker killed outright, without its shutdown, loses the text it held back (100 ms of it at most) from what
  watchers see. A reply cut off that way was never saved anyway, and the run is still ended as interrupted.
- Fewer, bigger entries: the 10,000 entries a Stream keeps (`REPLAY_SIZE`) hold about 6 times more of a reply, so a
  client must miss more before it needs a snapshot.
- Ids, resume and the web are unchanged: the entries are the same events, some joined, in the same order.
- `tests/test_runs.py` covers joining, the boundaries between kinds and events, a pause, the size limit, a run ending
  with pieces held (Stop, crash, shutdown), order under random timing with two writers at once, a failed write, a
  write under way when the run is stopped, and a run ended elsewhere.
- Supersedes in part ADR-029 §2 ("the owner publishes one event at a time"): consecutive pieces of one kind can now
  share an entry.
