# ADR-080 — Terminals any API server can serve: one server runs the shell, Redis carries it to the others

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #8; supersedes ADR-062's hub, which kept each terminal in one server's
  memory)

## Context
ADR-062 kept each terminal (its shell connection, a ring of recent output, its timers) in the memory of the API
process that opened it. The load balancer doesn't pin a browser to a task (stickiness is off), so once the API runs
on two tasks (scaling to-do #3), a reconnect or a reload lands on the other task about half the time. That task
didn't know the terminal and answered "gone": the load test `terminal-reload` (20 reloads across 2 API servers) got
the same shell back 10 times out of 20. A deploy also ended every shell (close 1012).

A spike against Daytona (SDK 0.232.0, its daemon's PTY code): a PTY session outlives its WebSocket;
`connect_pty_session(id)` reattaches to a running one by id; several connections can be attached at once, each
getting the output; nothing printed while no connection was attached is replayed; a killed or unknown session fails
with "PTY session … not found", and a kill reaches every connection as exit 137.

A shell of the local backend is a process of the API server itself: it can't outlive that server.

Constraints: a keystroke must still echo at once; output stays in order; a reconnecting browser's missed output
must come from somewhere every server can read, never from one server's memory; a terminal whose server died must
fail clearly, as a designed state that offers a new shell, and never hang; Redis is Upstash, billed per command.

## Decision
**In one line:** the server whose socket opened a terminal runs it and copies its output into a Redis Stream; any
other server serves the terminal's sockets from that Stream and sends their keys back through a second one; a server
that stops hands its sandbox shells to the next server that needs them, which reconnects to the PTY by name.

1. **One server runs each terminal** (`terminal/hub.py`): it holds the shell's connection, the idle and reconnect
   timers, and a lease in Redis, renewed every sweep (5 s) and lasting three sweeps. Every write it makes goes through
   one Lua script that first checks the terminal's **fence**, a number that grows each time another server takes the
   terminal over; a server that stalled past its lease learns from the answer (`fenced`) that it was replaced, stops,
   and tells its sockets `moved` (close 4503), leaving the shell running for the new server.
2. **Four keys per terminal** (`terminal/store.py`):
   - its record (a hash): owner, chat, workspace, the sandbox's name for the shell (`agentspace-<terminal id>`; empty
     for a local shell), how far its output got, the fence, how it ended;
   - its lease;
   - its **log**, a Stream of the shell's output and events: an output entry's id is the byte offset its bytes end at
     (`<end>-0`), its bytes Latin-1 text; events sit between them (`<end>-<n>`): a socket took the terminal (`watch`),
     the server stopped and left the shell running (`moved`), another server took it over (`adopted`), it ended
     (`end`). Trimmed by offset to the newest 256 KB;
   - its **queue**, a Stream of what sockets on other servers send: keys, sizes, `watch`, `leave`, `close` (at most
     about 100 entries, living no longer than the record, so a socket typing into a dead server can't keep it alive).
3. **Two kinds of socket, the same protocol** (`terminal/attachment.py`). A socket on the server that runs the shell
   reads the ring in memory and types straight into the shell (`DirectAttachment`), as before. A socket anywhere else
   follows the terminal's log from its cursor through its server's stream hub (ADR-075: no Redis connection of its
   own) and queues what it sends (`terminal/relay.py`). It is `ready` only once the running server has written its
   `watch` back into the log, so nobody types into a server that isn't there; a later `watch` from any server
   supersedes it (4409). It may get the output it missed before its `ready`.
4. **The log writer** (`terminal/log.py`) sends output at once when it comes rarely (a keystroke's echo), else in
   rounds at least 50 ms apart and at most 256 KB a second, each round one script call. A round that fails is sent
   again with backoff; output written twice is skipped by its offset. What waits meanwhile is bounded to 256 KB, the
   oldest dropped, which a reader shows as skipped output. The ring is 256 KB too (was 512 KB), so a replay is the
   same wherever the socket lands.
5. **A server that stops** (a deploy) hands its sandbox shells off: it closes its PTY connection without killing the
   session, logs `moved` and drops the lease. Shells on its own machine end as `shutdown` (1012), their output still
   readable. uvicorn closes the sockets (1012) before the app's shutdown runs, so the browser reconnects on a 1012
   that came without an `end` message, and learns there what became of the shell.
6. **Taking over** (`TerminalHub.take_over`): a socket that finds no lease (when it attaches, on seeing `moved`, or
   when it checks after 2 s without an answer it expects, or once a lease length when all is quiet) has its server
   claim the terminal: one atomic script, so of two servers trying one wins, with a new fence. The winner reconnects
   to the sandbox's PTY by name, prints a dim note that output in between is missing, and logs `adopted`, on which
   sockets queue their `watch` again. It reads the queue only from its claim on, so keys meant for the old server are
   never typed twice. A terminal whose shell was on the old server's machine can't be taken over: the claim ends it
   as `orphaned` (4502, "The server running this shell stopped, so the shell ended.") and frees its slot. A shell the
   new server can't reach (the sandbox fell asleep) ends `lost`.
7. **Never hang.** A socket whose `watch` isn't written back within two lease lengths, while some server holds the
   lease, gives up as `lost`. Keys with no echo never count: a program that prints nothing isn't a dead server.
8. **Web** (`lib/terminal/connection.ts`): 4503 reconnects; 1012 reconnects when no `end` came, else ends as before.
9. **No traffic between servers**, so nothing changes in Terraform; ALB stickiness stays off.

## Alternatives considered
- **Sticky load-balancer sessions on the terminal path** (to-do option 3) — the least code, but the ALB's cookie must
  ride a WebSocket opened from the Vercel origin (a third-party cookie, which browsers increasingly drop), the spread
  gets uneven, and a deploy still ends every shell. Rejected.
- **Route by terminal id** (to-do option 2): the wrong server forwards the socket to the one running the shell —
  servers would need to reach each other (a security-group rule, task addresses, a proxy hop per socket), and a dead
  server still loses its shells. Rejected: Redis already connects every server.
- **Move the shell to whichever server the socket lands on**, reattaching the PTY on every reload — no relaying, but
  every reload pays a Daytona reconnect, two servers race for the shell on two tabs, and local shells can't move.
  Used only to take over from a server that stopped.
- **Everything through Redis, even sockets on the running server** — one path instead of two, but every keystroke
  on the common path (the socket that opened the shell) would pay two Redis hops. Rejected.
- **tmux in the sandbox for the replay** — the screen comes back on reattach, but it needs tmux in every sandbox
  image and the local backend still can't outlive its server; the log gives both backends the same replay.
- **A separate terminal service** — another deployable to run for one feature. Rejected.

## Consequences
- With 2 API servers, `terminal-reload` gets the same shell back 20 times out of 20 (`ready` p95 about 46 ms, the
  shell's answer p95 about 90 ms on one machine), and so does the test
  `test_reloading_gets_back_the_same_shell_whichever_server_the_page_lands_on`. A deploy no longer ends sandbox shells.
- Redis cost per terminal: a renewal per sweep (5 s); while its shell prints, up to 20 script calls and 256 KB a
  second; up to 256 KB of log and the queue's few entries in memory. Each socket on another server adds its keys to
  its server's stream-hub read, and a record read once a lease length when quiet.
- A socket on another server sees output and echoes a couple of Redis hops later (a few ms in one region).
- Output printed while no server was connected (between a crash or a hand-off and the takeover) is lost; the note
  says so. After a crash the terminal freezes until the lease lapses (up to 15 s), then the next server takes over;
  keys typed meanwhile are dropped rather than risk typing them twice.
- New endings: `orphaned` (close 4502) and `moved` (close 4503).
- `shortcut:` a sandbox PTY whose server crashed, and that nobody comes back to before its record expires (the
  reconnect window after the lease), runs on until the sandbox's auto-stop. Upgrade with a sweep of a sandbox's PTY
  sessions against the records, if sandboxes ever stop auto-stopping.
