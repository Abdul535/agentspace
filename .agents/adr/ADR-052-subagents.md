# ADR-052 — Subagents: a tool that runs a child session and returns its answer

- **Status:** Accepted (built 2026-12-14)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 47. The model should be able to hand a self-contained task to a
fresh agent ("read these five files and tell me where auth happens") and get
only the answer back, so the parent's context stays small and the child can use
another model or fewer tools. Stopping the parent must stop the child. This step
is **foreground only**: the parent waits for one child at a time. Background
children and fan-in are step 48.

How the reference designs do it:

- **pi** (`packages/durable/README.md` "Abort and Subagents",
  `test/examples/21-subagent-foreground.ts`): the `subagent` tool creates a child
  *conversation owned by the tool call's task*, configured as a copy of the
  parent's agent minus the subagent extension (so no grandchildren), submits the
  task and waits for it to settle. Ownership gives the cascade: aborting or
  failing the call aborts the child, and the parent is idle only once the child
  is. The call's running `details` carry the child's id, which is how a UI
  attaches to the child and shows its events under the call. The answer is the
  child's last assistant text.
- **opencode** (`packages/core/src/tool/plugin/subagent.ts`): the child is a real
  session with `parentID`, titled with the call's short `description`, with an
  optional `model` override checked against the available models and a
  configurable depth limit (`SubagentDepth`). Its newer design runs children only
  in the background; the call returns a session id at once.
- **CompanyOS**: sessions carry `parent_session_id`; creating one checks that the
  parent belongs to the same user and project (404 otherwise).

Our constraints: runs are `runs` rows, one active per session, taken by workers
with `SKIP LOCKED` (ADR-029, ADR-037); a user has a cap on runs at once
(ADR-026); risky tools ask the user (ADR-039); cost is summed from the
transcript in the web app (ADR-019).

## Decision
1. **A child is a real session row, linked and hidden.** `sessions.parent_session_id`
   (nullable, FK with `ON DELETE CASCADE`, indexed) points at the parent. The
   sidebar list leaves children out; the child's chat opens at its own URL like
   any session, so the user can watch it, stop it and answer its questions. Its
   title is the call's `description`.
2. **The child runs on the parent's worker, inside the parent's tool call, with
   its own `runs` row.** `RunManager.start_child` inserts the child's session,
   its first message (the task) and a `running` run row owned by this worker in
   one transaction, then drives it with the same `drive`/`finish` as any run,
   so its events go to the child's own Redis Stream (the child's chat streams,
   reloads and resumes like any other) and the heartbeat and sweep cover it.
   It never goes through the queue, so it never waits for a worker slot:
   **no deadlock** is possible from a parent holding a slot while its child
   waits for one. The child does count in the worker's in-flight runs, so a busy
   worker takes fewer new runs.
3. **A child counts against the user's cap (ADR-026).** The cap check runs under
   the same user-row lock as `enqueue`. At the cap, the child is not created and
   the tool returns an error the model reads ("you're at your limit of N runs at
   once"); the parent goes on. It never waits for a slot.
4. **What the child inherits.** Same user, provider and key; the parent's model
   unless the call names another (checked against the catalog when the catalog
   lists models); the parent's thinking level, system prompt (plus a short
   "you are a subagent" note) and "always allowed" tools. **The workspace is
   shared**: the child works in the parent's folder or sandbox, so it sees and
   edits the same files. Tools: the parent's tools, or the subset the call names
   (never more than the parent has), never `subagent`, and **no MCP tools**
   (an MCP connection is per session; sharing the parent's would hand its
   connections to another run). The parent's tool card is sequential, so a
   reply's calls (two subagents included) never run beside a child.
5. **Limits.** Depth 1: a child is never offered `subagent`, and the tool
   refuses to run in a session that has a parent. A child has its own turn
   limit (`subagent_max_turns`, 20) and a wall-clock limit
   (`subagent_timeout_seconds`, 15 minutes, time spent waiting for approval
   included); past it the child is stopped and the parent hears so with what
   the child had said.
6. **Stop cascades down, not up.** Stopping the parent (from any server: the
   control Stream reaches the worker that drives both) cancels the parent's
   task; the tool call's `finally` stops the child with the same reason
   (`aborted`, or `interrupted` on shutdown) and waits for its row and Stream to
   close. Stopping only the child ends the child; the parent's call returns
   "the user stopped the subagent" and the parent goes on. A worker that dies
   mid-child leaves both rows `running` under its name, and the sweep ends both
   as `interrupted`; nothing reruns either (as for any run, ADR-029).
7. **Approval inside a child (ADR-039).** The child has its own gate and its
   own question; the user answers it, either in the child's chat or on the
   parent's tool card, which shows the question and posts the answer to the
   child's session. While the child waits, the parent's run row is marked
   `awaiting_approval` too, so the sidebar shows the parent needs the user.
8. **What goes back.** Only the child's final answer: the text of its last
   assistant reply, cut to 20,000 characters with a note that the full answer is
   in the child's chat. A child that failed, hit its turn or time limit, or was
   stopped returns an error result that says which, with its last words if any.
   The result's `details` carry the child's session id, how it ended, its turns
   and its **cost**; the web app adds a subagent's cost to the parent's session
   total, so the parent's header shows what the whole task cost (ADR-019).
9. **Progress.** While the child runs, the tool sends updates (ADR-003 step 10)
   with the child's session id, its state (starting, running, waiting for
   approval), the tool it is running, its turns so far and its cost so far. A
   parent snapshot keeps each running call's latest update, so a reload shows
   the card's progress at once.
10. **A child can't be prompted directly.** Queueing a run (prompt, continue,
    compact, schedule) on a child session is refused with "talk to it through
    its parent"; it exists to answer its parent's call.

## Alternatives considered
- **The child as its own queued run** — the parent's tool call would wait for a
  worker to take it. With every slot held by parents waiting on children,
  nothing ever runs: a deadlock that only shows under load. Avoiding it needs
  reserved slots or a parent that gives up its slot while it waits (a durable,
  parked tool call, step 54). Running the child inside the call is simpler and
  correct by construction.
- **A child with no run row, only a nested loop** — no migration and no cap
  question, but the child would have no Stream of its own (no chat to open), no
  heartbeat or sweep, and stop and approval requests addressed to it would find
  nothing. The row costs one insert.
- **A separate `subagents` table instead of a session column** — keeps sessions
  untouched, but the child's transcript, runs, approvals and chat are all
  session features; a column reuses every one.
- **The child's whole transcript back to the parent** — more for the model to
  read, which is what a subagent exists to avoid. The full transcript is one
  click away in the child's chat.
- **The child in its own workspace** — safer from a child's bad edit, but most
  tasks ("look at the code and tell me") need the parent's files. Choosing what
  a child inherits is step 48.

## Consequences
- `sessions` gains `parent_session_id`; a migration adds it, nullable, so old
  code keeps working during a deploy.
- Children share the workspace, so a child's edits are the parent's edits.
- A foreground child keeps its parent's worker busy for up to 15 minutes; the
  autoscaler sees it as one more run in flight.
- MCP tools in children, background children, several children at once and
  choosing what context a child gets are left for step 48.
- Existing sessions keep the tool list they were created with, so only new
  sessions get `subagent`.
