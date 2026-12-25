# ADR-079 — Heartbeats on a connection of their own, a 90 s stale window, and a second witness in Redis

- **Status:** Accepted; §1 superseded in part by ADR-082 (an API server that drives no runs opens no heartbeat connection; its sweeps use its pool) and by ADR-093 (the ping before use has a 5 s timeout)
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #7; the defaults are recorded here)

## Context
ADR-029 §1 has each server check in for its runs every 5 s (`beat`), and any server mark a run `interrupted` once its
check-ins have stopped for 30 s (the sweep); the owner then finds the run gone and stops it. ADR-055 §4 does the same
for background tasks. The check-in ran on the app's pool (5 connections + 5 overflow, a 10 s wait for one, ADR-027)
with the app's 25 s statement timeout. A slow database fills that pool with requests waiting for answers, so the
check-in waited behind them, failed, and tried again 5 s later; 30 s of that, and a server whose own pool was fine
ended every run in flight, though the server driving them was healthy. Nothing counted sweeps, so nobody would know.

Two more holes showed up on the way. The check-in renewed every row the server owned, so a run whose end it couldn't
save (its `finish` timed out on the same slow database) stayed `running` for as long as that server lived: its chat
busy, Stop unable to end it. Tasks had the same hole.

## Decision
**In one line:** heartbeats get a connection of their own with short timeouts, a run or task is swept only after 90 s
without a check-in *and* once Redis no longer hears from its server, and every sweep is logged with its server and
counted in a metric that alarms.

1. **A connection of its own.** `create_heartbeat_engine` (`session/db.py`): one connection, no overflow, a 5 s wait
   for it, 5 s to connect, a 5 s statement timeout, pinged before use. The run and task check-ins, the sweeps in their
   beats and the beat's lost-stream query use it (`RunManager.beat_db`); user traffic never does. One more Postgres
   connection per process, API and worker alike.
2. **Stale after 90 s** (`run_stale_seconds`, was 30): far above how far apart a healthy server's check-ins get.
   They come every 5 s; one that fails gives up within 5 s (wait) + 5 s (connect) + 5 s (statement), and the next
   comes 5 s later, so once a frozen database answers again a check-in lands within 20 s. After a 40 s freeze that
   is 5 + 40 + 20 = 65 s since the last one at most, 25 s short of 90.
3. **A second witness, in Redis.** While a process drives a run or a task (`RunManager.busy`), it keeps the key
   `<prefix>server:<owner>:alive`, each word lasting `run_stale_seconds` (`keep_saying_alive`, task `runs:alive`).
   It says so within a heartbeat of taking work, long before that work can go stale, then every third of
   `run_stale_seconds`, so two lost renewals in a row still leave it standing. A sweep reads the distinct owners of
   its stale rows, commits (ADR-074), asks Redis about all of them in one `MGET` (`RunLog.still_alive`), and ends
   only the rows whose server's key is gone. The `UPDATE` checks staleness again, so a row that checks in meanwhile
   is left alone. Neither store can end a live server's work alone: a database too slow for check-ins leaves the
   Redis key standing, and a Redis that lost its keys leaves the check-ins fresh.
   - Its own key, not the control Stream's expiry (ADR-075): a stop sent to a dead server renews that Stream.
   - Only while busy: an idle process has nothing to sweep, so an idle server keeps ADR-030 §6's 4 Redis commands a
     minute. A busy one adds 2 a minute, and a sweep that finds stale rows of other servers one `MGET`.
   - A process deletes its key when it shuts down, after its runs have ended.
4. **Check in only for what it drives.** The run beat renews `id IN (its runs)`, the task beat its live tasks. A row
   it owns but no longer drives (its end couldn't be saved) goes stale, and the owner's own sweep ends it, frees the
   chat and closes its streams, whatever Redis says; the owner never sweeps a row it drives.
   `RunManager.silent` builds the filter for both tables, so runs and tasks are judged alike.
5. **Sweeps are visible.** Each swept run is logged as `Run <id> of session <id> ended as interrupted: its server
   <owner> was silent for <n> s` (tasks alike). With `AGENTSPACE_WORKER_METRICS=cloudwatch`, now set for the API as
   well as the workers, each sweep that ends runs writes one Embedded Metric Format record, `RunsSwept`, with no
   dimensions, so any process's sweeps add up to one metric (`metrics.py`). The `runs_swept` alarm (`workers.tf`)
   emails when 5 minutes hold one or more: a healthy server's runs are no longer swept, so the usual count is 0.

## Alternatives considered
- **Only the wider window.** Rides out a 40 s freeze, but a pool starved for longer still ends live runs, and
  every second added to the window delays the end of a dead server's runs.
- **Only the connection of its own.** User traffic can't starve it, but a database too slow to answer it at all
  still ends live runs after the window.
- **The control Stream as the witness.** It exists already, but anyone sending a stop renews its expiry, so it can
  outlive its server; and its reader's blocked read is invisible to other servers without `CLIENT LIST`, which hosted
  Redis may not allow.
- **Redis alone decides.** Sweep whoever's key is gone, without waiting for stale check-ins: a Redis failover that
  loses keys would end every run at once.
- **Renew the key whether busy or not.** Simpler, but 2 more commands a minute per idle server take staging's two
  idle servers past Upstash's free 500K commands a month (ADR-030 §6).
- **A Terraform log metric filter on the sweep's log line** instead of a metric from the code. No code, but a reworded
  log line would silently break the alarm; the workers already report their queue the same way (ADR-037 §10).
- **A client-side timeout (asyncpg `command_timeout`) on heartbeat statements.** It would also bound a connection
  that hangs without any answer, but cancelling a statement on a server that doesn't answer has its own failure modes;
  the Redis witness keeps the runs safe meanwhile. Not done.

## Consequences
- **Measured:** `tests/test_heartbeats.py`, two servers on this machine; A drives a run, B takes no runs and sweeps.
  A freeze takes every connection A's pool has, and the heartbeat's own one too, for 40 s, with A's Redis key gone so
  the stale window alone must carry the run. At production timings (`AGENTSPACE_TEST_TIME_SCALE=1`: 5 s beats):
  before this change B ended A's run as `interrupted` 30 s into the freeze; after it the run ended `done` (the test
  took 40.3 s). The suite runs the same test at a 20th of production's time. A's pool alone taken for 2 s with B
  sweeping after 1 s: before, B swept A's live run; after, A's check-ins went on through the heartbeat's connection.
- **A dead server's runs and tasks end later:** within about 90 s of its last check-in, not 30. Its chats stay busy
  that long, and Stop on one of them answers "stopping" until then, as it did for the first 30 s before.
- **One more Postgres connection per process,** for the connection budget (scaling to-do #13).
- **A server that reaches Redis but not Postgres** keeps its runs from being swept by others for as long as it lives;
  they can't save anything meanwhile either. Its own sweep ends what it no longer drives once Postgres answers.
- **With Redis down, nothing is swept** (each sweep asks it). Runs can't stream then anyway (ADR-029).
- **The heartbeat's statement timeout is the server's.** A connection that hangs without any answer holds the
  heartbeat until TCP gives up; the Redis key keeps the runs alive meanwhile.
- Swept tasks are logged like runs but not counted in the metric.
- **Supersedes in part** ADR-029 §1 (the check-in renews only the runs a server drives; stale after 90 s; a sweep
  needs Redis to agree), ADR-037 (stale after 90 s, not 30) and ADR-055 §4 (tasks are judged as runs are, here).
