# ADR-090 — Each CI test shard runs its tests on every CPU with pytest-xdist

- **Status:** Proposed
- **Date:** 2026-12-25
- **Deciders:** project owner

## Context
ADR-088 split the API tests into four shards. Each shard still ran its ~335 tests one at a time, about 105 s, on a
2-CPU runner, and most of that time the tests wait: on Postgres, Redis, a subprocess or a timer, not on the CPU.
Locally a shard with 4 workers took ~35 s instead of ~100 s; on CI, `-n auto` gave 2 workers and ~50-90 s.

The tests were already built to run side by side: every test gets its own copy of a migrated template database and its
own Redis key prefix, and the template's name carries the process id, so each worker makes its own (`tests/pg.py`).

Running them side by side showed four tests that leaned on timing a busy machine doesn't keep:
- `test_a_write_that_fails_meanwhile_fails_the_runs_next_one` broke the Redis key after a piece was held back, racing
  the 10 ms timer that writes it; it now breaks the key first, holds the piece for 0.5 s, and waits for the refusal.
- `test_a_result_that_lands_while_the_users_next_prompt_runs_joins_that_run` let a background `sleep 0.3` end the
  task, which on a busy machine ended before "hi" was sent; the task now waits for a file the test creates.
- `test_a_quiet_stream_gets_a_heartbeat_comment` opened the gate 0.2 s after it started, which on a busy runner was
  before the stream had been quiet for a ping; it now counts the silence from the parked model call.
- (In ADR-088's change) `until_keys` in `test_file_store.py` read every listed object, racing the background delete it
  waited for.

## Decision
- `pytest-xdist` is a dev dependency, and CI's shards run `pytest --shard i/n -n auto --dist worksteal`: one worker
  per CPU (2 on this runner), and a free worker takes tests another hasn't started, so one slow test doesn't hold up
  its queue.
- `pnpm check` (the pre-commit hook) still runs the tests in one process: the shared local Postgres is the dev database
  too, and how many CPUs a laptop has varies. `-n 4` works there and can be added by hand.
- A test that waits for something to happen waits for that thing (an event, a file, a state read through the API), not
  for a fixed time; a fixed sleep is only for "nothing happens within this long".

## Alternatives considered
- **More shards instead** — each costs ~45 s of setup and a job slot of the 20 a free account runs at once; workers
  inside a shard share that setup.
- **`--dist loadfile`** — keeps a file's tests on one worker, which tests don't need here and which lets the slowest
  file set the time.
- **`-n 4` (twice the CPUs, since the tests mostly wait)** — tried: about 10 s faster a run, but 2 of 3 runs failed on
  other tests that lean on timing (`test_a_command_that_does_not_exist_is_an_mcp_error[sandbox]`, which also fails
  serially on a busy laptop, and `test_a_sandbox_shell_outlives_its_server_and_the_next_server_takes_it_over`). Worth
  revisiting once those wait on events.

## Consequences
- A shard's tests take about a third as long, and a run uses fewer runner minutes than with ADR-088 alone.
- A test that depends on timing now fails in CI sooner rather than later: fix it to wait on the event.
- Session-scoped fixtures run once per worker (a template database, a moto server each), not once per run.
