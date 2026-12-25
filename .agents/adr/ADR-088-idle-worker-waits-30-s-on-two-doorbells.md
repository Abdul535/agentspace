# ADR-088 — An idle worker looks at the queue every 30 s, and waits on a doorbell for each priority

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner (asked for the idle worker's Redis and database cost to come down; the defaults are
  recorded here; supersedes in part ADR-037 §6 and ADR-084 §3)

## Context
An idle worker waits on the queue's doorbell (`BLPOP`) for `AGENTSPACE_WORKER_POLL_SECONDS`, **2 s** (ADR-037 §6), and
then looks at the queue anyway (the `take` query) in case a ring was lost. Measured over 60 s on one idle API with
its embedded worker: 33 Redis commands, 29 of them that `BLPOP`, and 320 Postgres statements, 32 of them the `take`,
each in its own transaction (about 5 statements per look with `BEGIN`, `COMMIT` and the session's close). Staging, on
Upstash's pay-per-command plan, shows about 31 commands a minute while idle, 1.3M a month against the free tier's
500K; ADR-030 §6 had counted about 4 a minute.

The 2 s look only matters for a ring that never arrives. Every queued run rings: runs are queued only by
`RunManager.enqueue` (a person's request through `queue_run`, a schedule's fire, a background task's result), and it
rings after its commit. Subagents are never queued (ADR-052), a swept run is ended, never queued again (ADR-037 §5),
and nothing else inserts a `queued` row.

A longer look alone would break one promise of ADR-084 §3. There was one doorbell for both priorities, and a worker
whose background share is full takes only people's runs. When it popped a background run's ring it took nothing, and
the run waited for some worker's next look: 2 s then, 30 s with a longer look. It also waited only on the doorbell,
so when one of its own background runs ended it found the next background run at its next look, not then.

## Decision
**In one line:** an idle worker looks at the queue every 30 s; people's and background runs ring separate doorbells,
and a worker waits only on the ones whose runs it can take, and also for the end of one of its background runs while
those fill their share.

1. **A look every 30 s.** `AGENTSPACE_WORKER_POLL_SECONDS` defaults to 30 and may be at most 30, so the blocking
   Redis client's 40 s reply timeout (ADR-075 §7) always outlasts the wait. A ring still wakes a worker at once.
2. **Two doorbells.** A person's run rings `<prefix>runs:doorbell`, the key there was before, and a background run
   `<prefix>runs:doorbell:background` (`RunLog.ring(priority)`, still after the commit). A worker with room for any
   run waits on both in one `BLPOP`, people's key first; one whose background share is full waits on people's only
   (`wait_for_ring(people_only=True)`). A background ring therefore only wakes a worker that can take that run.
3. **A full share also waits for its runs to end.** While its background share is full, an idle worker waits on
   people's doorbell and on the end of each of its background runs (their subagents included), whichever comes
   first; an end makes room, so it looks at once and takes the next background run. A cut-short `BLPOP` closes its
   connection, and the next opens another (about 3 commands: `HELLO`, two `CLIENT SETINFO`); that happens once per
   background run that ends while the share is full.
   The worker decides what it has room for before its take, and a run can end during that query: before it waits
   it checks its room again, and looks at once if that changed.
4. **Unchanged:** a full worker waits only on its own runs' ends (`slot_freed`); a closing worker stops waiting at
   once; a lost ring costs at most one look's wait.

**Deploys.** People's key is the old key, so an old API and a new worker, or the reverse, still wake each other for
people's runs. An old API rings people's key for a background run too; a new worker whose share is full may pop that
ring and take nothing, and the run waits for a look, at most 30 s, only while both versions run. An old worker
doesn't hear background rings and finds those runs at its 2 s look.

## Alternatives considered
- **A longer look on one doorbell** — the smallest change, but a full worker swallows background rings, and those
  runs wait 30 s instead of 2 s (ADR-084 §3).
- **Re-ringing a background ring a full worker popped** — keeps one key, but two full workers would pass the ring
  back and forth, a command each time, until someone with room hears it.
- **Waking a full worker through a key of its own** (as the stream hub's wake does, ADR-075), instead of cutting its
  `BLPOP` short — no reconnect, but a key per worker to create, renew and clean up, and a stale wake to handle, to
  save about 3 commands per background run's end.
- **Postgres `LISTEN/NOTIFY`** — still needs a dedicated connection the pooler doesn't give (ADR-037 §6).

## Consequences
- Measured on one idle API with its embedded worker, over 60 s, before → after: Redis commands 33 → 6 (`BLPOP` 29 →
  2; the control Stream's 2 `XREAD` and 2 `EXPIRE` are unchanged); Postgres statements 320 → 158 (`take` 32 → 2 or 3).
  On Upstash's pay-per-command plan that is about 260K commands a month per idle server instead of 1.4M. Production
  is planned on a Fixed plan (ADR-030 §6), so the money is saved mainly on staging and dev; the database work is saved
  everywhere.
- A prompt still starts at once: POST → `agent_start` median 197 ms before, 109 ms after (10 prompts each, 5 s
  apart, the difference is noise). `schedule-burst --workers 2` (500 schedules at once, 4 people typing): 24 of 24
  prompts started in both runs, and the scheduled runs ended at 468 queued, 8 running, 24 done in both.
- ADR-084 §3's "within 2 s" for a background run whose ring a full worker heard no longer applies: that worker never
  hears it. A background run starts as soon as a worker with room hears its ring, or a full one's background run ends.
- A rare case is left: a subagent that starts under a background run while its worker waits with room for any run
  can fill the background share; if that worker then pops a background ring, it finds it may take only people's
  runs and takes nothing. Another idle worker finds that run at its next look, within 30 s (2 s before). Subagents
  of background runs start mid-run, rarely while their worker is idle with a background ring waiting.
- A ring lost for good (Redis failover) now costs up to 30 s instead of 2 s; the `runs-waiting` alarm (over 60 s) is
  unchanged.
- Tests (`tests/test_worker.py`), each seen red: a person's run is taken within a second while the worker is between
  its 30 s looks (red with the ring removed); with a full worker and a free one idle, a background run is taken by the
  free one at once (red with one doorbell for both); a full worker whose background run ends takes the next
  background run at once (red without waiting for the end); a closing worker stops waiting at once, idle and full
  (red without `until`, 29.6 s); a background run that ends during the worker's take still lets it take the next
  background run at once (red without the room check before waiting). `test_runs.py` still checks the blocking client's timeout outlasts the wait.
