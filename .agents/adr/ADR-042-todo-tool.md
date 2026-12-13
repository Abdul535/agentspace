# ADR-042 — Todo tool: the model's task list, kept in the transcript

- **Status:** Accepted (built 2026-12-14)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 40. On a long job the user sees a wall of tool calls and can't tell
how far along the agent is, and the model itself loses track of what is left.
A short task list that the model writes and the web app shows next to the chat
fixes both.

Constraints from what we already have:

- **A run lives on a worker** (ADR-037). The browser only reads the session's
  Redis Stream (ADR-028/029), which replays from `Last-Event-ID` after a drop
  and from a snapshot after a reload. Anything the UI shows must reach it
  through that stream or the saved transcript.
- **One run per session at a time** (ADR-007/029), so two writers of the same
  session's list never race.
- **Tool approval** (ADR-039): a tool asks only if `needs_approval` is set.
- Two other branches (steps 29 and 44) change the loop, `runs.py`, the prompt
  and the chat page at the same time, so this step should touch them little.

How the reference designs do it:

- **opencode** (`packages/core/src/tool/plugin/todo.ts`, `tool/todowrite.txt`):
  `todowrite` takes the **whole list** each call (`content` plus `status`:
  `pending`, `in_progress`, `completed`, `cancelled`) and keeps **no server
  state**: the app rebuilds the list from the input of the latest completed
  `todowrite` call in the transcript (`app/src/session/composer/todos.ts`). The
  tool returns a one-line summary to the model ("2/5 completed. In progress: …").
- **pi** (`coding-agent/examples/extensions/todo.ts`): a `todo` tool with
  actions (`add`, `toggle`, `clear`), and the full list stored in each tool
  result's `details`; on load it replays the results to rebuild the list. Its
  comment gives the reason: state in the transcript is right for every branch.

## Decision

### 1. Where the list lives: in the transcript
The list is the `details.todos` of the **latest successful `todo` tool result**
in the session's transcript. No table, no column, no migration.

- **Reload:** `GET /sessions/{id}` returns the transcript, so the list comes
  back with it.
- **Worker change, deploy, crash:** the tool result is a saved message like any
  other (`message_end` is where messages are saved), so any worker or API
  server reads the same list. A run cut off before the result was saved simply
  shows the list before that call.
- **Races:** none to handle. One run per session writes the transcript, and
  results of one batch are saved in call order, so "the latest" is well
  defined even if the model sends two `todo` calls in one reply.
- **Branching later** (pi's reason): the list is right for whatever point of
  the transcript is shown.

### 2. The tool's shape: the whole list every call
`todo(todos: [{content, status}])` replaces the list, as opencode does. Status
is one of `pending`, `in_progress`, `completed`, `cancelled`. An empty list
clears it. Writing the whole list keeps the tool stateless: it never reads the
old list, so it can't conflict with it, and a malformed call can't leave half
an edit. Lists are short, so the extra tokens are small.

The tool returns a one-line summary to the model ("Todo list updated: 2/5
completed, 1 in progress. In progress: \"Run the tests\"") and the validated
list in `details.todos` for the UI. It touches no workspace and never asks for
approval (`needs_approval` stays false). It is in every tool preset, including
`read_only`, since it changes nothing outside the conversation.

### 3. How the UI learns about changes: the tool result's `message_end`
No new event type. The result arrives as the `message_end` of the tool result,
which the chat already adds to its messages, and which the stream replays after
a drop (ADR-028) and the snapshot includes after a reload. The web app finds the
list with one function over the messages it already holds
(`apps/web/src/lib/todos.ts`), so the saved transcript and the live run go
through the same code, and the panel can't drift from the chat.

### 4. Limits
- At most **20 items**, each **1–200 characters** after trimming whitespace.
  A longer list or text is refused with a validation error the model reads, and
  the UI keeps the last good list.
- These are checked where the model's arguments enter (the tool's Pydantic
  model). The web app still re-checks what it parses, since `details` is untyped
  JSON.

### 5. What the user sees
A **Tasks** panel docked above the composer, on every screen width:

- Header: progress ("2 of 5 done"), a thin progress bar, and the task in
  progress. It collapses to that one line; the list opens below it.
- Items: a circle (pending), a spinner while the run is going or a filled dot
  when it stopped (in progress), a check (completed), a struck-out line
  (cancelled).
- **Empty:** no panel. A chat the model didn't plan shows nothing extra; the
  panel appears with a short fade when the first list arrives, and leaves when
  the model clears it.
- **Updating:** no separate state. The call does no I/O and finishes at once,
  so an "Updating…" label would only flash.
- **Error:** if the latest `todo` call failed, a warning icon with a tooltip
  says the update was refused and why, and the panel shows the last list that
  worked. If the very first list is refused there is nothing to show yet; the
  model reads the error and retries, and the tool call in the chat says
  "failed".
- **Loading:** the panel waits for the session's transcript like the chat does
  (the chat shows its skeleton), so it never appears empty first.
- **Stopped:** when no run is going and items are unfinished, the header says
  "Stopped" so a frozen spinner never suggests work that isn't happening.

## Alternatives considered
- **A column on the session row (JSONB):** one cheap read, but it needs a
  migration, a write outside the transcript (two writes per call that must
  agree), and a new event so the UI hears about it. Today it buys nothing the
  transcript doesn't give.
- **A table of its own (`session_todos`):** per-item updates and queries across
  sessions, which nobody needs yet. The name `todos` is also already taken by
  the test page (`6b25facb9151_add_todos.py`).
- **Patch actions (pi's `add`/`toggle`/`clear`):** smaller calls, but the tool
  must read the old list, ids must stay stable, and a wrong id is a new error
  mode. opencode's whole-list write is simpler for the model and for us.
- **A `todo_update` run event:** would duplicate what `message_end` already
  carries, and the snapshot would have to replay it too.
- **A third right-hand panel next to Activity:** hidden below `lg` and off by
  default, so a phone user would never see the plan. The dock above the
  composer works at every width.

## Consequences
- Sessions made before this step keep their stored tool list and don't get
  `todo`; new sessions do (presets are expanded when a session is created).
- **After compaction** (ADR-009) the model no longer sees older `todo` calls,
  so it may not remember its list, while the panel still shows it (the UI
  scans the whole transcript). Its next `todo` call replaces the list anyway.
  `shortcut:` noted in `tools/todo.py`; fix by adding the current list to the
  compaction summary if models are seen redoing finished work.
- Session export (step 44) can render the list from the same `details.todos`.
- The list is per session, not per run: a new prompt sees the old list until
  the model writes a new one.
