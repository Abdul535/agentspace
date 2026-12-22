# ADR-083 — Daytona clients: a bounded cache, each client closed only once no lease on it is alive

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #9; supersedes in part ADR-072, which kept one client per key until the
  process ended)

## Context
ADR-072 runs every user's sandboxes on their own Daytona key, and `DaytonaAccounts` kept one `AsyncDaytona` client per
key until the process ended, also after the key was replaced, because a run, a terminal or an MCP server can outlive
a key change. A client isn't small: its two TLS contexts load the CA bundle (1.4 MB of memory), building one takes
about 17 ms of CPU, and it keeps its connection to Daytona open for 30 s after each call. In a soak with real SDK
clients against a stand-in for Daytona's API on this machine (a new key every 20 ms, each finding a sandbox once),
memory grew 1.42 MB per key, to 2.9 GB at 2,000 keys, with up to 1,517 sockets open and every client alive. A 1 GB
task would run out of memory after about 600 keys.

What uses a client, and for how long: a request (the files panel, previews) for its length; a run for its length, and
its MCP servers and background tasks after it (the MCP manager keeps a run's workspace until the server has been idle
10 minutes); a terminal for as long as it runs, possibly hours. Each holds the `DaytonaSandboxes` that `for_key`
returned, or a box or terminal made through it. None has one scope an `async with` could wrap. Closing a client under
any of them breaks its calls and its terminals' sockets, which share the client's HTTP session.

A closed client's memory comes back only with a full garbage collection: the SDK keeps its TLS contexts in reference
cycles, and Python's collector, which counts objects rather than bytes, let 1.5 GB of closed clients wait in the same
soak before it ran.

## Decision
**In one line:** `DaytonaAccounts` keeps one client per hash of a key and counts the leases on it that are alive; it
closes a client only when nothing uses it and more than 100 are unused or it has been unused for 10 minutes, and runs
a full garbage collection after every 50 it closes.

1. **A lease is the `DaytonaSandboxes` that `for_key` returns.** Every box and terminal made through it holds it, and
   so does a box's background session delete, so the lease lives as long as anything that can call its client.
   Callers don't change: a request, a run, an MCP server, a background task or a terminal keeps it exactly as long as
   it keeps what it uses. A `weakref.finalize` on the lease counts it gone. The garbage collector may free a lease on
   any thread, so the count changes only on the event loop's (`call_soon_threadsafe`).
2. **A client with no live lease is idle.** Idle clients are kept, least recently used first, up to
   `IDLE_CLIENTS_KEPT` (100, about 140 MB of a 1 GB task; a key whose client was closed pays about 17 ms of CPU and a
   TLS handshake on its next call), each for at most `CLIENT_IDLE_SECONDS` (600, as long as an idle MCP server is
   kept). A client in use is never closed before shutdown, however many there are: what uses them bounds them (a
   worker's 8 run slots and what its runs leave running, the terminals an API server runs). The checks run when a key
   is used and when a lease goes, so with no traffic, idle clients wait for the next call. By then they hold no
   sockets: the SDK closes an idle connection after 30 s, and its event socket 30 s after its last listener.
3. **A replaced key's client ages out** like any other: once nothing uses it, within 10 minutes, sooner under the cap.
4. **The cache's index is a SHA-256 of the key**, never the key, so no dictionary of raw keys exists for a debugger, a
   repr or a log to print. A failed close is logged with the hash's first 8 characters.
5. **Closing** runs in a task the cache owns, bounded at 10 s, with a failure logged. **Every 50 closes run
   `gc.collect()`**, so at most about 70 MB of closed clients wait for it; a collection pauses the event loop about
   50 ms in a process of 300,000 objects.
6. **Shutdown** closes every client, in use or not, after the runs, MCP servers and terminals have stopped (as
   before), and waits for the closes already under way.

## Alternatives considered
- **An `async with` lease around each use** (the to-do's suggestion) — explicit, but nothing that uses a client has
  one scope: an MCP server and background tasks outlive the run that made them, a terminal outlives the request that
  opened it. The lease would have to be passed through the worker, the terminal hub and the MCP and task managers; a
  release missed somewhere keeps a client forever, and a hold missed somewhere closes one under a live terminal.
  Rejected for leases held by what uses the client.
- **Never close; let a dropped client be garbage** — the SDK logs "Unclosed client session" for each, and its event
  socket's tasks keep it alive meanwhile. Rejected.
- **Close a dropped client after a grace period, used or not** — a terminal lasts hours, and closing its client cuts
  it. Rejected.
- **Break the SDK's reference cycles on close instead of collecting** — frees the memory at once with no pause, but
  depends on private SDK internals (breaking the first cycle found freed one of a client's two TLS contexts). A
  collection works whatever the SDK does inside. Rejected for now.
- **One TLS context shared by every client** (set on the SDK's REST clients after building them) — about 25 KB per
  client instead of 1.4 MB, so a far bigger cache would fit, but it also reaches into private internals. A follow-up
  if 100 idle clients turn out too few.

## Consequences
- Measured with real SDK clients against a stand-in for Daytona's API on this machine, a new key every 20 ms: over
  5,000 keys, memory handed out by malloc stayed at 166 MB (25 MB before the first key), TCP sockets at 100 and live
  clients at 100, from the 250th key to the last; shutdown brought memory back to 25 MB. Before: 1.42 MB more per key,
  2.9 GB at 2,000 keys, up to 1,517 sockets, every client alive.
- `tests/test_daytona_accounts.py` covers it with fake clients: 5,000 keys keep 100 clients open, a client with a
  live terminal is never closed, an idle one closes after 10 minutes, a lease freed on another thread counts, and
  closed clients are freed with Python's own collections off. One real SDK client, pushed out of the cache, closes its
  connection to the stand-in API.
- A lease caught in a reference cycle (an exception's traceback, say) counts until Python frees it, so a client can
  stay open a little past its last use, never the other way round.
- A user idle for 10 minutes, or one of more than 100 idle users of one process, waits about 17 ms of CPU and a TLS
  handshake longer on their next sandbox call.
- A collection pauses the event loop about 50 ms per 50 clients closed: rare at real churn; the soak's 5,000 keys ran
  99 of them in 100 s, no slower than before.
