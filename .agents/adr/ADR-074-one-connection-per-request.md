# ADR-074 — A request holds one database connection at a time, and none while it waits

- **Status:** Accepted
- **Date:** 2026-12-21
- **Deciders:** project owner (scaling to-do #1; the defaults are recorded here)

## Context
Each API process has 10 Postgres connections (pool 5 + 5 overflow, ADR-027). A request that finds none free waits
10 s, then fails. A request takes its connection in its dependencies (who is the user, which chat), and a read keeps it
checked out until the request commits or ends (ADR-027 "A connection isn't held while the model works").

Several paths then took a second connection while they held the first. `RunManager.enqueue` opened its own session
for every prompt, continue, compact, undo, branch and playbook. `send`, `answer` and `abort` did the same, and so did
the task manager under the tasks routes and Stop, the MCP sign-in under its routes, Composio, and the worker on its
failure path. With N connections, N such requests each hold one and wait for another that never frees up, so all of
them fail together. The load test's `burst-send` (to-do #0): 10 prompts at once got 0 of 10 answered, all `http 500`
after 10 s; 50 got 0 of 50.

Other routes held their one connection while they waited on something slow. The files, previews and terminal routes
and `@` file mentions waited on the sandbox vendor (up to 30 s a call, minutes to wake a sandbox). Stop waited up to
10 s for another server. Key checks, MCP tests and an export's rendering waited too. A few of these at once leave
nothing for everyone else.

The two sessions also broke ADR-037 §3's "one transaction". The prompt was committed on the request's session before
the run row was committed on `enqueue`'s own. A queueing that failed in between left a prompt with no run to answer it.

## Decision
**In one line:** a request, a worker step or a schedule fire holds at most one pooled connection at a time, and gives
it back (`release(db)`) before it waits on anything slow.

1. **Run work runs on the caller's DB session.** `enqueue`, `send` and `answer` use the session they are given
   (`store.db` / `db`) and never open one. `enqueue`'s sweep commits whatever the caller left open. It then queues in
   one transaction (`async with db.begin()`), in ADR-037 §3's order:
   - lock the user row, check busy and the cap;
   - insert the run row and read the transcript;
   - save the prompt with `SessionStore.append(..., commit=False)`, which only flushes;
   - write the Stream entries;
   - commit once.

   The doorbell rings after the commit. A failure anywhere rolls back the prompt and the run together.
2. **A refused queueing rolls the caller's session back,** and a rollback unloads the rows loaded on it. Async
   SQLAlchemy can't reload them on access, so reading one raises. A caller keeps what it needs before it queues
   (`create_branch` keeps the new chat's id, to delete it when the queueing is refused).
3. **Steer on a queued run** (`add_to_queued`) does all of its work under the run row's lock, like `enqueue`: it saves
   the message, streams it, then commits. One connection can't commit the message and keep the lock. If the lock
   ended first, a worker could take the run and stream its reply ahead of the message. If the commit fails, the
   Stream shows a message the transcript doesn't have. ADR-037 §3 accepts the same for a run.
4. **What waits gives its connection back first.** Each of these calls `release(db)` (a commit; loaded rows stay
   readable) before the slow part, in the route body:
   - the sandbox vendor: files, previews, terminal, `@` file mentions;
   - Stop: `runs.abort` and `tasks.stop_session` keep their own short sessions for their checks, never held while
     they wait;
   - the tasks routes;
   - saving a provider key (the key check);
   - MCP test, sign-in and sign-out;
   - Composio;
   - an export's rendering;
   - the quick-test stream;
   - the worker, before it saves a failure on the run's own connection.

   The release goes in the route body, where its reads end and the wait begins: only the route knows where that is.
5. **The tests enforce it.** The autouse fixture `one_connection_per_task` (`tests/conftest.py`, watch in
   `tests/connection_watch.py`) listens to the pool's `checkout` and `checkin` events. It fails any test in which one
   asyncio task held two pooled connections at once, and names where each was taken. A statement run on a connection
   from another task moves the connection to that task, since Starlette runs a streaming body in a child task of the
   request's. The opt-out is `@pytest.mark.allow_two_connections(reason=...)`: only for a test that does it on
   purpose, never for app code. It runs in CI with the rest of pytest. Waits are not caught by the watch, so the
   files, mentions and Stop routes have tests that check no connection is held while they wait.

## Alternatives considered
- **A bigger pool.** It only moves the cliff: N + 1 requests at once still deadlock. Postgres connections are scarce
  (to-do #13).
- **`release()` before `enqueue` and keep its own session.** One connection at a time, but still two transactions,
  so the prompt-without-run failure stays. Every caller would also have to remember the release.
- **Release in a shared dependency.** Shorter routes, but a dependency runs before the route body, and many bodies
  still read (a turn's snapshot, an export's transcript). That read takes a connection again and holds it through the
  wait, with nothing in the route to show it.
- **A check in production that refuses a second checkout per task.** It costs a little on every checkout and turns a
  slowdown into errors. The test watch catches the same thing before merge.

## Consequences
- `burst-send` with 50 prompts at once, one API process, default pool: 50 of 50 answered, request p95 335 ms
  (before: 0 of 50, all `http 500` after 10.1 s on `QueuePool ... timed out`).
- A new route or service that opens its own session while its caller holds one fails the test suite, with the two
  places named. A route that waits on something slow must `release()` first; the watch doesn't see that.
- `enqueue` commits the caller's open transaction before it queues. A caller's earlier writes are not undone by a
  refused queueing: undo them as `create_branch` does.
- Rows loaded on the session before a refused queueing can't be read afterwards (item 2).
