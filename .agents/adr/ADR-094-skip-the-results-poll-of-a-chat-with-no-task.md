# ADR-094 — A run reads background results only when its chat can have one

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
ADR-055 §2 has every run read the session's undelivered background results (`pending_results`) at each steering
and follow-up poll, so a result that lands mid-run reaches the model after its current turn. Its consequence says
"runs poll one indexed query per turn". Since ADR-081 that query costs a transaction of its own: `BEGIN`,
`SET LOCAL statement_timeout`, the `SELECT`, then the rollback that ends the session, or 6 round trips on the
transaction pooler (2 for each statement). It sits between a tool's result and the next model call, so the user
waits for all of it. Most chats never start a background task, so the read nearly always finds nothing.

Measured (`tests/`, a scratch test counting SQLAlchemy's `begin`, `commit`, `rollback` and `before_cursor_execute`
events, round trips counted as 1 per `BEGIN`, `COMMIT` or `ROLLBACK` plus 2 per statement): one run with 3 tool calls
and 4 model turns polled 6 times, 36 of its 232 round trips. At staging's 127 ms a round trip that is about 4.6 s.

Who can make a result appear: a task is started only by a tool call of the run holding the session's slot (`bash`
and `subagent` with `background: true`, both through `TaskManager.start`); a subagent's run starts none (ADR-055 §5).
A task started by an earlier run can still be running when the next run starts, and end during it.

## Decision
A run reads results at its polls only once `ActiveRun.expects_results` is on, and it never turns off during the run:

1. **At the start**, `RunManager.take` sets it from one `EXISTS` (`has_open_tasks`, `tasks/store.py`): a task of the
   session still running, or ended with its result not yet in the transcript (`delivered_at IS NULL` covers both).
   It runs in the transaction that already reads the run's history, so it costs one statement, not a transaction.
2. **When the run starts a task**, `TaskManager.start` turns it on (`RunManager.expect_results`) before the task's
   row is written, so no result can land that the run won't read. A start refused at a cap leaves it on: a few
   empty reads, never a missed one.
3. A subagent's run (`start_child`) and an undo run leave it off: neither starts a task nor reads results.

If it were ever off when it should be on, nothing is lost: the task's own delivery (`TaskManager.deliver`) queues a
run once the slot frees (ADR-055 §3), so the result comes after the run instead of during it.

## Alternatives considered
- **Keep the read, but in the transaction that saves the turn's message** — no extra transaction, but it ties the
  poll to a write that the steering poll doesn't have, and still reads on every turn.
- **A process-memory flag set when a task ends** — tasks end on whichever worker drives them, not the run's; it
  would need Redis, a second witness that can disagree with Postgres.
- **A partial index on `session_id WHERE delivered_at IS NULL`** for the start check — exact, but a migration for a
  query `tasks_by_session` already answers in 0.06 ms with 500,000 rows (a session has few tasks).

## Consequences
- **Measured**, same counting, one run with 3 tool calls:

  | Run | Transactions | Statements | Round trips (transaction pooler) |
  |---|---|---|---|
  | No background task, before | 26 | 90 | 232 |
  | No background task, after | 20 | 79 | 198 |
  | First call starts a background task, before | 29 | 98 | 254 |
  | First call starts a background task, after | 28 | 97 | 250 |

  The run with no task saves 34 round trips, about 4.3 s at staging's latency. The run that starts a task still
  reads at every poll after its start; it only skips the poll before it.
- **Supersedes in part** ADR-055's consequence "runs poll one indexed query per turn": a run whose chat has no task
  open, and that starts none, makes one indexed `EXISTS` at its start and none per turn.
- A new way for a run to start background work must go through `TaskManager.start`, or turn the flag on itself.
- `tests/test_tasks.py`: `test_a_run_whose_chat_has_no_task_reads_tasks_once_whatever_its_turns` counts the reads;
  `test_a_result_that_lands_mid_turn_goes_into_the_same_run` fails without step 2, and
  `test_a_result_that_lands_while_the_users_next_prompt_runs_joins_that_run` fails if step 1 skips running tasks.
