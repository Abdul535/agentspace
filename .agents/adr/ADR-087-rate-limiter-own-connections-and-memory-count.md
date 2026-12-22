# ADR-087 — The rate limiter's own Redis connections, and each server's own count when Redis can't answer

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** project owner (follow-up to scaling to-do #11; supersedes in part ADR-085 §4, and the Redis connection
  counts of ADR-075 §7 and ADR-082 §7)

## Context
ADR-085 §4 lets every request through uncounted when Redis can't count it within 0.2 s, and the next 5 s of requests
on that server too. The 0.2 s also covered the wait for one of the 3 connections of the shared command pool (ADR-075
§7), so a flood could switch the limits off. One user's script fills the pool, the limiter's own wait runs out, and
nobody on that server is counted for 5 s, the flooder included.
- `flood` with Redis about 7 ms away (a proxy adding 2.5 ms each way): the script got 4,279 answers in 30 s against a
  budget of about 600, and the server warned three times that it stopped counting. The people's p95 was 384-810 ms.
- With every command connection held (a burst of run starts, Stops and terminals), a user whose budget allows one
  request got five 200s in a row (a test reproduces it).

## Decision
**In one line:** the limiter counts on 4 Redis connections of its own, and only Redis failing makes it stop asking.
Every request is first counted in the server's own memory, so when Redis can't answer, the limits are looser, never off.

1. **A Redis client of the limiter's own** (`limiter_client` in `rate_limits.py`), with 4 connections apart from the
   command client. A flood waits for these, never for the connections that run starts, Stop and terminals need.
2. **Two waits, timed apart.** A semaphore gives one permit per connection, so a call holding a permit always finds a
   connection free, and the wait for a permit is the whole wait for the pool.
   - A call waits up to 0.1 s for a permit (`QUEUE_WAIT_SECONDS`). Then Redis has 0.2 s (`REDIS_TIMEOUT_SECONDS`),
     timed from that moment.
   - The 0.2 s covers a new connection's handshake: TCP and TLS, then redis-py 8.2's `HELLO`, `CLIENT
     MAINT_NOTIFICATIONS` and `CLIENT SETINFO`, three round trips before the first command.
   - Only a Redis failure starts the 5 s skip: a connection error, an error reply, or no answer within 0.2 s.
   - redis-py's own pool timeout can't tell the two waits apart. `BlockingConnectionPool` raises the same
     `ConnectionError` for "no connection free in time" as for a failed connect, and the connect after the wait isn't
     under that timeout.
3. **A request that finds no permit within 0.1 s goes on this server's own count** (item 5), and the server logs it
   at most once a minute.
   - It doesn't get a 429 or a 503. A full queue means the server is busy or Redis is slow, not that the user is over
     a budget, and refusing then would turn a slow Redis into an outage for people.
   - The web app handles a 503 `busy` only for transfers (ADR-086).
4. **At most 64 of one user's requests wait for Redis on a server** (`IN_FLIGHT_PER_USER`).
   - Their next request is refused at once with a 429 (`retry_after` 1 s). It touches neither Redis nor the queue, and
     its token goes back in memory.
   - Why 64: it is more than a page sends at once (10-60), so opening a chat never meets it, however slow Redis is.
     Measured on one server, with one user sending at once and Redis about 2.5 ms or 7 ms away:
     - A page's 60: a cap of 32 refused 6 and 25, and a cap of 64 refused none.
     - 150 (five tabs restored, over two servers): 32 refused 18 and 42, and 64 refused none.
     - 300 at once on one server meets 64 only when Redis is slow: 1 refused at 2.5 ms, 53 at 7 ms.
   - The cap matters less than it would on its own. A user over budget is refused in memory before reaching the queue
     (item 5), so the cap only bounds how much of the queue a user's burst within budget holds.
   - A request cancelled while it waits gives its place back.
5. **Each server counts in its own memory first, and Redis can still refuse** (`MemoryBuckets`, the same GCRA as the
   script).
   - A request over a budget in this server's memory is refused without asking Redis. Otherwise Redis counts what every
     server let through, and its refusal stands.
   - A token Redis refused stays taken in memory, so this count runs at most one token ahead of Redis's, and only for a
     user Redis is refusing. If Redis goes down mid-flood, the flooder gets no new burst.
   - When Redis can't answer (during the skip, or with the queue full), the memory's answer stands. With N servers (2 to
     `api_max`, ADR-082) a user can then get up to N times a budget. That is per process by design: no server has to
     reach another to count.
   - A bucket is dropped once full again, at most 30 s after its user's last request at the default budgets. A server
     keeps at most 20,000 buckets (`MEMORY_BUCKETS`, about 250 bytes each, 5 MB), and past that the longest unused
     goes, which gives its user a full bucket on that server.
6. **Every budget, `cheap` included, is counted in memory when Redis can't answer.**
   - ADR-085 let `cheap` through so that a Redis outage wouldn't become the whole app's. The memory count can't cause
     that: it never refuses a person, whose budgets sit far above what a person sends (ADR-085 §1).
   - `cheap` is also the budget a flood spends. A server whose CPU is pegged can miss the 0.2 s while Redis is fine,
     and leaving `cheap` uncounted then would leave the flood's own budget open.
7. **Redis connections: up to 8 per API process** (1 for the stream hub, 3 for commands, 4 for the limiter), from 4.
   - At `api_max` 6 and 4 workers of 5, that is 68 in all, from 44.
   - Upstash's pricing page (checked 2026-12-22) lists no connection limit per plan, only commands a second (10,000;
     16,000 on the largest plans), and in a flood this change lowers the commands (Consequences).
   - Taking the 4 from the command pool instead would leave either the flood or the commands short.

## Alternatives considered
- **A 429 or a 503 for a request that finds the queue full:** it refuses people whenever Redis is slow or the server
  is busy, through no fault of theirs, while memory already counts their budget.
- **A cap of 32:** a flood would hold less of the queue, but a person opening a chat met the cap whenever Redis was a
  few ms away (item 4).
- **Keep the shared command pool and time its wait apart:** this separates the waits, but a flood still holds the
  connections that run starts, Stop and terminals wait for, up to 5 s each (ADR-075 §7).
- **A larger command pool:** more connections, but still one pool for a flood to fill.
- **Copy Redis's count into memory once it answers:** requests still waiting for Redis aren't in memory yet. When the
  wait runs out, each goes ahead on a count that doesn't include the others, so a flood that piled up while Redis was
  slow gets through. Counting in memory first closes the gap.
- **Count `runs` and `sandbox` in memory but let `cheap` through, as before:** a flood spends `cheap`, so a Redis that
  only looks slow would still switch its limit off.
- **Give a Redis-refused token back to memory:** memory would then match Redis exactly, but if Redis went down, a user
  it was refusing would get a fresh burst on every server.

## Consequences
- `flood` (one API, one worker; the script asks 500 times a second, 64 at once, for 30 s):
  - **Redis about 7 ms away:** the script got 599 answers out of 13,369 (before: 4,279 out of 7,353), and the server
    never stopped counting (before: three warnings). The people's p50 is 11-53 ms (before: 182-291 ms) and their p95
    49-184 ms (before: 384-810 ms); a prompt's start has a p95 of 102 ms (before: 810 ms). The API's CPU averaged 22%
    (before: 42%).
  - **Local Redis:** the script got 598 answers out of 13,396 (before: 599 out of 13,311). The people's p95 is 26-183
    ms (before: 34-273 ms). Redis ran 6,750 commands (before: 32,139), since most refusals no longer reach Redis.
- When Redis is gone, requests are still counted in each server's memory: a test expects a 200 and then 429s.
- When Redis is healthy, people see nothing new. Memory refuses a request Redis would accept only for a user Redis is
  already refusing, and then by one token at most.
- Each API process holds up to 4 more Redis connections, which ADR-075 §7 ("at most 4") and ADR-082 §7 (the
  per-process count) no longer show.
- A new connection costs four round trips before its first answer, plus TCP and TLS. The 0.2 s covers that as long as
  a round trip is under about 30 ms (Upstash in the region: a few ms, ADR-030).
