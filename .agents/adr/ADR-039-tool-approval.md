# ADR-039 — Tool approval: ask the user before a risky tool runs

- **Status:** Accepted (built 2026-12-10)
- **Date:** 2026-12-10
- **Deciders:** project owner

## Context
ADR-014 step 26. The agent runs every tool it asks for, with no human check.
Since ADR-035 `bash` runs in the session's sandbox, not on our servers, so our
own machines are safe. The user's things are not: `bash` can delete their
workspace files, and MCP tools (ADR-036) act on their outside accounts (mail,
GitHub, a database) with their secrets. The app is public now, so this is the
safety step ADR-014 put "before anyone else can reach the app".

What we have to build on:

- **The hook.** `LoopConfig.before_tool_call` (`agent/hooks.py`, ADR-003 step 7)
  can already block a call with a reason the model reads. It is async, so it
  can wait.
- **Calls are cleared in order, then run.** `execute_tool_calls`
  (`agent/loop.py:348`) runs `before_tool_call` for each call of a reply one
  at a time, and starts no tool until every call is cleared or refused. So
  while one call waits for the user, its siblings wait too, and at most one
  question is open per run.
- **Where a run lives.** A worker drives the run (ADR-037). The browser only
  watches its events through the session's Redis Stream (ADR-029). A request
  for a run (stop, steer, follow-up) reaches its worker through that worker's
  control Stream (`run_log.py`, `RunManager.handle`).
- **Reloads.** A page reload rebuilds the run from the Stream
  (`RunManager.snapshot`), so anything the UI must show after a reload has to
  be an event in the Stream.

How the reference designs do it:

- **opencode** (`packages/core/src/permission.ts`): rules give each request
  `allow`, `deny` or `ask`. An `ask` creates a `Deferred` (an unresolved
  promise) in memory and the tool awaits it. The answer is `once`, `always` or
  `reject`. `always` saves a rule and also releases every other waiting request
  it now covers (`:369-391`). `reject` with a message becomes a
  `CorrectedError`: the note goes to the model, and it rejects every other
  waiting request in the session too, "so parallel asks don't end the step"
  (`:345-366`). For work nobody is present to answer (a schedule), `unattended`
  rules settle an `ask` without asking (`:60`).
- **pi** (`packages/durable/README.md`, "Gates before a tool runs"): a
  `beforeTool` hook returns `{ sleep: { signals, until } }`. The call is
  *parked* in storage, no process waits for it, and an answer (a signal) wakes
  it on any machine. Every wake re-runs the checks, and the approval is bound
  to the exact arguments it saw (keyed by a digest of them), with a deadline
  after which it counts as "no approval".

The owner chose (2026-12-10) to wait on the worker now, with a time limit, and
to leave parking to step 54 (durable runs).

## Decision

### 1. Which calls ask
Each tool has an approval rule, `allow` or `ask`:

- `ask`: `bash` and every MCP tool. They act outside the conversation: they run
  programs or touch the user's other accounts.
- `allow`: `read`, `ls`, `grep`, `find`, `write`, `edit`. They only read or
  change files in the session's own workspace, and step 38 (undo file changes)
  is the safety net for writes.

The defaults live in code, next to the tool (a `needs_approval` flag on `Tool`,
true for `bash` and for tools built from MCP servers). A session saves the tools
it always allows in a new `sessions.allowed_tools` column (a JSONB list of tool
names, empty by default). There is no `deny` rule: a tool the user never wants is
turned off in the session's tool list, as today. Rules match whole tools only.
Patterns such as "allow `git *`" are left for later.

### 2. How a run waits
The run recipe (`agent/run_recipe.py`) gives the loop a `before_tool_call` that,
for a call whose rule is `ask`:

1. Writes a `tool_approval_request` event to the session's Stream with the
   tool call id, tool name and arguments. A reload shows the open question
   (the snapshot replays it), and every open tab sees it.
2. Waits on an `asyncio.Future` kept on the `ActiveRun`, keyed by the tool call
   id. (In TS terms, a Promise whose `resolve` the run keeps.)
3. Writes `tool_approval_end` with the outcome when the wait ends, then returns:
   nothing (the call runs) or `block` with a reason (the model reads it).

The approval is bound to that one tool call id, and so to the exact arguments
the user saw. Nothing rewrites arguments after `before_tool_call`, so the call
that runs is the call that was approved (pi binds to an argument digest for the
same reason).

### 3. The answer
`POST /api/sessions/{id}/approvals/{tool_call_id}` with
`{"decision": "once" | "always" | "deny", "note": str | None}`:

- **once:** this call runs.
- **always:** this call runs, and the tool is added to the session's
  `allowed_tools` (one atomic `||` update, so two writers never drop each other's), so later calls of that tool in this session don't ask. The rule
  applies from the next check, so it covers the rest of the batch too, as
  opencode's `always` releases the requests it now covers.
- **deny:** the call is skipped. The model gets "The user denied this call",
  plus the note if there is one ("don't touch prod"), so it can change its
  plan. Later calls in the same batch that would ask are denied with the same
  reason without asking again, as opencode's `reject` rejects the whole batch.
  The user said no once, so we don't ask three times. Calls that don't need
  approval still run.
- A skipped call's saved tool result carries `details.approval`
  (`{outcome, note}`), so the UI can say "Denied by you" after a reload too;
  the model never sees `details`.

The route checks the session belongs to the user (404 otherwise, ADR-025). It
answers 202, or 409 when that call isn't waiting (answered, timed out, run
ended). On the worker that drives the run, the answer resolves the future
directly. Elsewhere, the API checks the run's row says it is waiting and the
run's Stream shows that call as the open question, then sends the answer to
the owning worker through its control Stream, a new `ControlKind` `"approve"`,
the same way Stop does. The first answer wins: two tabs racing on two API
servers can both get a 202, the worker takes the first, and its
`tool_approval_end` tells every tab which one counted.

### 4. Time limit and endings
- **No answer within `approval_timeout_seconds`** (setting, default 600): the
  call is denied with "No answer within 10 minutes". The run goes on, and the
  model can say so or try something else.
- **Stop while waiting:** the run is cancelled as today (`aborted`), and the
  question closes with it.
- **Deploy or scale-in while waiting:** the run holds its worker slot and its
  scale-in protection (ADR-038) while it waits, so scale-in doesn't pick that
  worker. A deploy still gives it at most `stop_timeout` (120 s), then the run
  is `interrupted` as today (ADR-030). The UI says the run stopped while
  waiting for an answer, and the user can continue (step 15).
- **Steer and follow-up while waiting:** queued as usual. They go in after the
  current turn, so after the waiting batch.

### 5. What the user sees
- **An approval card on the tool call itself:** the tool name and its full
  arguments (the whole `bash` command, the MCP tool's inputs), with **Allow
  once**, **Always allow `<tool>` in this session**, and **Deny**, which opens
  an optional note field. It is keyboard reachable, and the first button gets
  focus when the card appears.
- **The time left** on the card, so a denial at the limit doesn't come as a
  surprise.
- **After the answer,** the card turns into a one-line status on the tool call
  ("Allowed by you", "Denied: <note>", "Denied: no answer in 10 minutes"). The
  transcript keeps the record.
- **"Waiting for you"** on the session in the sidebar (ADR-021), and in the tab
  title, so a user in another session or tab knows the agent is stuck on them.
  The sidebar reads it from a new `runs.awaiting_approval` column, which the
  worker sets when it writes the question and clears when it closes.
- **A shield in the chat header** lists the tools set to "always allow", each
  with "Ask again". `PATCH /sessions/{id}` takes the whole `allowed_tools` list;
  it is refused mid-run, as model switches are, and the button says why.

### 6. Runs nobody watches
A run with no human to answer (step 45, scheduled runs, later) must not wait 10
minutes for nobody. Step 45 adds a flag `unattended` to the gate: when true, an
`ask` is denied at once with "Needs approval; this run had no one to ask"
(opencode's `unattended`). Not built now: every run has someone to ask until
step 45 adds the first unattended one.

## Alternatives considered
- **Park the call in storage (pi durable):** waits hours and survives deploys,
  and costs no worker slot while waiting. But it needs the loop to save each
  step and resume mid-batch, which is step 54 (durable runs). This design keeps
  the same API and events, so step 54 can swap the in-memory wait for a parked
  one without changing the UI.
- **No approval, the sandbox is enough:** the sandbox protects our servers, not
  the user's files or the outside accounts their MCP servers can reach.
- **Ask in the browser and block there:** the run is on a worker, not in the
  browser. A closed tab would leave the loop with no one to answer, and a
  second tab would not know.
- **Ask for every tool, including file tools:** safer on paper, but asking on
  every `read` trains users to click Allow without reading. Writes inside the
  workspace get undo (step 38) instead.
- **Patterns per command (opencode's `bash` rules such as `git *`):** finer
  control, but a parser for shell commands is easy to fool (`git status; rm -rf
  /`). Whole tools first, and patterns once a real need shows up.
- **Free the worker slot while waiting:** it would need the run state saved
  and restored, which is parking again (step 54).

## Consequences
- A waiting run holds a worker slot (`worker_concurrency`) and counts against
  the user's runs-at-once limit (ADR-026) for up to the time limit. The worker
  metrics (ADR-037) should count waiting runs apart from working ones, so a
  queue that grows because users are away isn't read as "too few workers".
- `ControlKind` gains `"approve"`. The run's Stream gains `tool_approval_request`
  and `tool_approval_end` events. `ActiveRun.track` and the snapshot must show an
  open question after a reload, and the API types (`pnpm gen:api`) change.
- A migration adds `sessions.allowed_tools` and `runs.awaiting_approval`, both
  with server defaults so old code can still insert during a deploy.
- `Tool` gains `needs_approval` (`bash` and `McpTool` set it), and
  `BeforeToolCallResult` gains `details` for the blocked call's saved result.
- Tests that run `bash` or MCP tools through a whole run allow them on their
  session first, as a user would; `tests/test_approval.py` covers the gate.
- Tests: a fake run that asks, then answers once, always, deny with a note,
  times out, and is stopped while waiting; the answer reaching another worker
  through the control Stream; the snapshot showing the open card; a second
  answer getting 409; another user's session getting 404.
- Step 54 (durable runs) later replaces the in-memory future with a parked call.
  Step 45 (scheduled runs) must set `unattended`.
