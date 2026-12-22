# ADR-075 — One Redis read per server for every Stream it follows

- **Status:** Accepted; §7 superseded in part by ADR-087 (the rate limiter has a Redis client of its own, 4
  connections, so an API server holds at most 8)
- **Date:** 2026-12-21
- **Deciders:** project owner (scaling to-do #2; the defaults are recorded here)

## Context
ADR-029 §2 gave every open SSE stream its own `XREAD BLOCK 5000` loop on the session's Stream, and every server one
more on its control Stream (30 s, ADR-030 §6). A blocked read holds its Redis connection while it waits. The process
had one redis-py client for everything, whose pool opens at most 100 connections and fails the 101st command at once
(`MaxConnectionsError`, "Too many connections"). Past about 100 open streams on one API server, new streams were cut,
and so was everything else that needs Redis there: queueing a prompt, Stop, steer, terminals. ADR-029 left room for
this: "one shared reader per session per task can come later if connection counts ever matter".

The load test (`open-streams`, 150 streams on 150 running chats, 2 users starting and stopping runs meanwhile) on
62e9078: 99 of 150 streams held and 51 cut; of 66 prompts sent meanwhile, 4 ran and were stopped, 62 got `http 500`.
The API process had 100 Redis connections and logged 112 `MaxConnectionsError`.

Each stream also asked Postgres whether its run was still going whenever a read came back empty: one query per stream
every 5 s, which is 200 a second for 1,000 quiet streams on one server.

## Decision
**In one line:** each process reads every Stream it follows with one blocking `XREAD` on one connection, the stream
hub (`agentspace/stream_hub.py`), and hands the entries to its listeners in memory.

1. **One read for all.** The hub's task runs `XREAD BLOCK 30000 COUNT 500` over every key that has a listener, plus
   the process's wake key. Run events (`RunLog.follow`), the control Stream (`RunLog.requests`) and the test page's
   number streams all read through it. A listener is a `Feed`, iterated with `async for`, from `hub.follow(key,
   after)`. Reads are at least 20 ms apart, so however many Streams are busy, a server makes at most 50 reads a
   second, and each takes in all that came meanwhile. A read listing 1,000 keys takes about 2 ms locally.
2. **Joining, exactly.** A new listener first reads what it missed itself, 500 entries at a time, without blocking,
   from its own position (its `Last-Event-ID`, or the snapshot's id). A page that comes back short reached the end of
   the Stream: the listener joins the live feed right there, with no `await` in between. If the hub has already handed
   out entries past that point, the listener reads that gap itself too. It drops any live entry whose id is not newer
   than the newest it has, since Stream ids are ordered. So every entry comes once, in order, however a join and a
   read interleave.
3. **Waking: a wake Stream per process.** A read lists its keys when it starts. When a key is added (a new listener),
   or dropped (its last listener left), while a read waits, the hub `XADD`s one entry to `<prefix>hub:<random>:wake`
   (`MAXLEN 1`, expires an hour after the last wake). Every read lists that key, so the wait ends and the next read
   lists the new keys. At most one wake per read, however many keys change meanwhile.
4. **Slow listeners are cut.** A listener with 1,000 live entries waiting is dropped. It still gets the entries it
   had, then `FeedCut`, and never holds up the others or grows memory without bound. The SSE route ends the response
   cleanly. The web client already treats a stream that ends without `agent_end` as a dropped connection and follows
   again with `Last-Event-ID` (`use-agent-run.ts`), so it resumes after its last event with nothing lost or repeated.
   Ids, event order, keep-alives, end-of-run handling and resume are unchanged.
5. **Failures.** A failed read is tried again after a pause that doubles from 0.1 s up to 5 s, with jitter, from the
   same position in every Stream, so nothing is lost. If the reading task ever ends while the hub is open, it is
   started again after 1 s. On shutdown the hub closes after the runs drain; every listener still open is cut, so its
   browser follows again on another server.
6. **Lost end markers: one query per heartbeat.** A stream still ends at its run's end marker. For a marker Redis lost
   (a failover), each server's heartbeat (every 5 s) asks Postgres once which of the runs its streams follow are still
   `queued` or `running` (`RunManager.end_lost_streams`). A run found over at two beats in a row has its streams
   ended, after the events they already have. Two beats, so a run that just ended has time to write its marker.
7. **Two Redis clients per process.** Commands (queueing, stop and steer, catch-up reads, snapshots, terminals, the
   wake) use a `BlockingConnectionPool` of `AGENTSPACE_REDIS_MAX_CONNECTIONS` connections (default 3): a burst waits
   up to 5 s for a free one instead of failing, and a reply may take 10 s. Reads that block (the hub's, and an idle
   worker's doorbell `BLPOP`) use their own client, at most 2 connections, with a 40 s reply timeout, longer than the
   30 s block. An API server holds at most 4 Redis connections however many streams it serves; a worker at most 5.
8. **No cap on open streams per server, for now.** Answering 503 with `Retry-After` when a server is full was
   considered. The web client treats any non-OK answer as final (`HttpError`, not retried), so the user would see an
   error instead of a reconnect. A cap waits until the web retries on 503.

## Alternatives considered
- **A short block (say 1 s) instead of a wake key.** No wake writes, but an idle server would read 60 times a minute
  instead of twice, against ADR-030 §6's few commands a minute on hosted Redis, and a new listener could still wait
  up to the block for its first live entry. The wake Stream costs two commands per change, only while a read waits.
- **`CLIENT UNBLOCK` to wake the read.** No extra key, but it needs the reading connection's id, kept up to date
  across reconnects, and a `CLIENT` command that hosted Redis may not allow.
- **Pub/sub for live events, the Stream only for resuming** (the to-do's alternative). One connection too, but a
  message published while the subscriber reconnects is lost, and the hand-over between a snapshot and a subscription
  is the gap problem again, without ids to close it.
- **One reader per watched session per server** (ADR-029's note). Simpler joins, but still one connection per
  session being watched: 1,000 open chats are 1,000 connections.
- **A bigger pool, or a blocking pool for the old reads.** Moves the wall without removing it: every waiting stream
  is still a connection on the server and on Redis, and with a blocking pool the 101st stream waits for someone else
  to leave.
- **Consumer groups (`XREADGROUP`).** Made to share work out, each entry to one consumer; every listener here needs
  every entry.

## Consequences
- **Measured** (`apps/api/loadtest`, one API server and one worker on this machine, Redis and Postgres local):
  - `open-streams` 150: 150 of 150 streams held to the end (before: 99, 51 cut), 34 of 34 prompts sent meanwhile ran
    and were stopped (before: 4 of 66), API process 4 Redis connections (before: 100), no exceptions logged.
  - `open-streams` 1,000 (1,000 running chats, opened over 5 s, held 30 s): 1,000 of 1,000 held; 34 of 34 prompts
    ran and were stopped (prompt p95 65 ms, Stop p95 65 ms); API process 4 Redis connections, CPU 83% at peak and
    24% on average. Redis ran 2,528 `XREAD`s in all, against 36,352 `XADD`s.
  - `steady` 20 users for 60 s: no errors, 174 replies as before, p95 14 to 25 ms per route (before 20 to 31), first
    piece of a reply p95 117 ms (before 106: a busy server waits up to 20 ms between reads), 81 Redis commands per run
    (before 114).
  - An idle server: 4 Redis commands a minute (two reads and two expiry renewals of its control Stream), as before.
- A process's Redis connections no longer grow with its streams, and the per-stream "is my run alive?" queries are
  gone. Commands from a burst queue for one of 3 connections; a server that needs more sets
  `AGENTSPACE_REDIS_MAX_CONNECTIONS`.
- Every stream on a server now depends on one task and one connection. A stuck read is bounded by the 40 s socket
  timeout, then retried; a dead task is restarted. `tests/test_stream_hub.py` covers joins racing a read that runs
  ahead, waking, dropping keys, slow listeners, failed reads, a dead task, closing, and 300 listeners on one
  connection.
- A stream whose run's end marker was lost ends 5 to 10 s after the run (two heartbeats), about as before (one 5 s
  read, then a check).
- Each read lists every followed key, and Redis registers the blocked client on each of them. That is cheap at a few
  thousand keys per server. Far beyond that, split the keys over several hub tasks.
- Supersedes in part ADR-029 §2 (each stream's own `XREAD BLOCK 5000` loop, and the empty reads that check the run)
  and §3 (the control Stream's own blocking loop), and ADR-030 §6's 5 s event reads.
