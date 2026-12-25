# ADR-055 — Async tasks: slow work in the background, its result back as a message

- **Status:** Accepted (built 2026-12-14); §4 superseded in part by ADR-079 (a server checks in only for the tasks it drives, on its heartbeat's own connection; a task is swept only once Redis no longer hears from its server either); its consequence "runs poll one indexed query per turn" superseded in part by ADR-094 (a run reads results only once its chat has a task open or it starts one)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 46. Today every tool call holds its turn until it ends: a 10-minute build or a subagent
(ADR-052) freezes the conversation. The model should be able to start slow work, get a task id back at
once, keep working, and read the result when it lands; it can also check on or stop the task. Step 49
(playbooks) will likely run its steps as these tasks, so the task API must be usable without a tool call.

How the reference designs do it:

- **pi** (`packages/durable/README.md`, "Tools that park"): a tool returns a *park* instead of a result
  and holds no process while it waits; a signal (a webhook, a child's `SubmissionSettled`) wakes the call,
  which runs again with its checkpoint. The turn stays open: the conversation waits for the parked call.
  That needs durable runs (step 54), which we don't have.
- **opencode** (`packages/core/src/job.ts`, `job/`, `tool/plugin/shell.ts`, `subagent.ts`): a *job* per
  background shell command or subagent, kept in a `job` table with a `recovery` record so a restarted server
  can take it over. The call returns at once ("you will be notified, do not poll"); when the job settles,
  a *synthetic* message is posted to the session, which starts the agent again if it is idle. Each job's
  notification has a fixed id, so posting it twice is harmless.
- **CompanyOS**: one queue table, rows taken with `SKIP LOCKED`, which is what our `runs` already are.

Our constraints: runs are `runs` rows, one active per session (a unique index), taken by workers with
`SKIP LOCKED`, checked in by heartbeat and swept when their worker goes silent, never run twice
(ADR-029, ADR-037); a busy worker is protected from scale-in (ADR-038); `bash` runs through the
workspace, in the session's sandbox in production (ADR-034, ADR-035); queued user messages go in as
steering or follow-ups (ADR-003 step 14); users have a cap on runs at once (ADR-026); risky calls ask
first (ADR-039); a turn's file writes can be undone (ADR-050).

## Decision
1. **A task is a `tasks` row, driven in-process by the worker that started it.** The row holds the session,
   user, the tool call that started it, its `kind` (`bash` or `subagent`), a short `label` (the command, or
   the subagent's description), `status` (`running`, then `done`, `failed`, `stopped`, `timed_out` or
   `interrupted`), its `owner` and `heartbeat_at` like a run, an `output_tail` (the last 4 KB, written at most
   every 2 s), the final `result` (what the model reads plus details), the child session of a subagent,
   and `delivered_at`. The work itself is an asyncio task in `TaskManager` (`tasks/manager.py`), the same
   process that ran the tool call: a command already running in that process (or its sandbox) can't move to
   another worker, so a separate queue would only add a hand-off. The task outlives the run that started it.
2. **The run doesn't wait.** When the model ends its reply with tasks still going, the run ends as usual and
   the session is idle: the user can chat meanwhile. A finished task's result is a `task_result` message
   (an app message, ADR-008) that the model reads as a user message saying, from the app, which task ended
   how and with what output. It arrives one of two ways, whichever comes first:
   - **A run of the session is going** (the model mid-turn, the user's next prompt, anything): the run's
     steering and follow-up polls read the session's undelivered results from Postgres, so the model sees it
     after its current turn.
   - **Nothing is running**: the worker that ended the task queues a `continue` run of the session, which
     saves the result first. The chat's task list sees the task end and the chat attaches to that run.
3. **Exactly once, and never racing a user message.** Only the holder of the session's run slot (the unique
   active-run index) writes results into the transcript, and it marks a task delivered in the same
   transaction that saves its message. `RunManager.enqueue` saves pending results first, then the user's
   prompt, under the slot it just took; a running run saves them as its polls return them. So a result and a
   user message land in the order they reached the slot, never twice, never lost: one read but not saved
   (the run hit its turn limit first) is still undelivered, and the task's delivery queues a run for it once
   the slot frees. The delivery loop retries while the session is busy or the user is at their run cap, for
   up to `task_delivery_wait_seconds` (an hour); after that, or if its worker dies, the result waits for the
   session's next run, which saves it before anything else. A prompt sent in the moment a delivery run took
   the slot gets the usual "busy" answer, as with any run the user didn't start; the chat attaches to the
   running delivery run, where the composer queues messages as usual. (Turning that prompt into steering was
   rejected: a run past its last poll drops steering silently.)
4. **A dead worker's task ends `interrupted`, never runs again.** Every process with a `TaskManager` checks in
   for its tasks and sweeps tasks whose owner has been silent for `run_stale_seconds`, as for runs; the
   sweeper delivers their "the server stopped before it finished; it may have been cut off" result. On a
   deploy, tasks get the shutdown grace period, then their work is killed and the sweep reports them.
   A local command dies with its process group. In a sandbox the command may keep running after the worker
   is gone; the result says to check before running it again.
5. **The tools.** `bash` and `subagent` take `background: true` (default false), so the model learns one flag,
   not a second set of tools. The call still asks for approval first (ADR-039); then it starts the task and
   returns at once with its id and "you'll get the result as a message; don't poll". One `task` tool, offered
   with either, has `action: "status"` (one task by id, or all of this chat's recent ones: status, elapsed
   time, output tail; a finished task's full result, which counts as delivered) and `action: "stop"`.
   Background tasks aren't available inside a subagent: its run ends when it answers, so nobody would read
   the result.
6. **Limits.** At most `max_tasks_per_session` (4) and `max_tasks_per_user` (8) tasks running at once, checked
   under the user's row lock so two calls can't both take the last one; at the cap the call fails and says
   so. A background subagent is a run too, so it also counts against the user's run cap (ADR-026), as a
   foreground one does. A background command gets `task_timeout_seconds` (30 minutes), or the call's own
   `timeout` if shorter, then is killed (`timed_out`). Its output is shaped like a foreground command's (the
   last 2,000 lines or 50 KB for the model, the full output saved in the workspace up to 10 MB), and a
   command whose output passes `task_output_max_bytes` (50 MB) is killed (`failed`). A background subagent
   keeps ADR-052's 20 turns and 15 minutes, and its answer is cut to 20,000 characters.
7. **Stopping.** The task list's stop button, the `task` tool's `stop` and the session's Stop all stop tasks,
   on whichever worker drives them (its control Stream, as for runs; a silent owner's task is swept as
   `stopped`). Stop on the session stops its run and every task of it. A stopped task's result never starts
   a run on its own (the user pressed stop; the agent shouldn't wake up): it goes in with the next run.
   A task the model stopped is marked delivered, since the `task` result already told it.
8. **A background subagent** is ADR-052's child, started the same way (its own session and run row, claimed by
   this worker, counting against the cap), but owned by the task instead of the tool call: the parent's run
   can end while the child works, and Stop on the parent stops it through its task. Its progress (turn, tool,
   a question waiting for approval) shows on the task card, which links to its chat, where the question is
   answered. Its answer, cost and turns are the task's result.
9. **Undo (ADR-050).** A background command started in a turn is covered by that turn's snapshot, which is
   taken before the call. Files it writes after the turn ended belong to no turn, so an undo doesn't put them
   back; undo is refused while a task of the session is running, so it can't race one that is still writing.
10. **Scale-in (ADR-038).** A worker with a task running counts as busy, like one with a run.
11. **UI.** A task panel above the composer lists the chat's tasks: kind, label, status, a ticking elapsed
    time, the output tail, a stop button, and for a subagent a link to its chat. It polls
    `GET /sessions/{id}/tasks` every 2 s while a task runs, and refreshes the session when one ends, so the
    chat attaches to the run that delivers it. A `task_result` message shows in the transcript as a marked
    "background task finished" divider with the result, so the user can tell it from their own messages.

## Alternatives considered
- **Park the turn until the task ends (pi)** — the model's call would look synchronous and no follow-up run is
  needed, but a parked call needs durable runs (step 54) and keeps the session busy, which is what this step
  exists to avoid.
- **The run waits for its tasks before it ends** — no new runs, but the session stays busy (no prompts, a
  worker slot held) for as long as the slowest task.
- **A separate task queue that any worker takes** — a command already running can't move between processes,
  and a queued subagent could deadlock on slots as ADR-052 explains; it only adds a hand-off.
- **Results delivered through the in-memory follow-up queue** — the run on another worker wouldn't see them,
  and a run that already made its last poll would drop them. Reading them from Postgres under the slot is
  correct on every worker.
- **Separate `bash_background`, `task_status` and `task_stop` tools** — more tools in every prompt for the
  same thing; one flag plus one `task` tool reads the same to the model.

## Consequences
- A `tasks` table and a `task_result` message role; old code ignores both during a deploy (the role only
  appears once the new code saves one).
- Runs poll one indexed query per turn for results.
- A finished task can start a run the user didn't ask for; the chat shows it like a scheduled run.
- Playbooks (step 49) can run steps as tasks through `TaskManager.start` with their own `work` function.
- Background subagents with fan-in (step 48) can build on this; several children's results arrive as
  separate messages today.
