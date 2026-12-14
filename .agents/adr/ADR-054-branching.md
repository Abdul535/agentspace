# ADR-054 — Branching: a new chat from any message

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-003 step 25: start a new line of conversation from any earlier message, keeping
the old one. Messages already link to the one before through `parent_id` (ADR-001),
so the transcript is a chain that could become a tree.

Constraints from earlier decisions:

- **One active run per session** (ADR-028, ADR-029): the run slot is a session's only
  lock across servers, and the snapshot of a running session comes from its Stream.
- **A session's files live in its own workspace**: a folder here, or one Daytona
  sandbox per session (ADR-035). A sandbox may be asleep.
- **Undo snapshots** (ADR-050): every turn that wrote has a "before" and an "after"
  tree in the session's shadow git repository, kept by a ref and never pruned.
- **Users own their data** (ADR-025): another user's session is a 404.
- **Subagents** (ADR-052) already use `parent_session_id` for "the chat that started
  this one". A branch is not a child: it is the user's own chat, it runs, it shows
  in the sidebar and it has its own workspace. The two links must stay apart.
- **Compaction** (ADR-009) keeps the whole transcript and adds a summary message whose
  `kept` counts positions *before* it.
- **Step 39** (versioned workspace) later gives each branch its own line of versions.
- **Step 43** (multimodal output) builds on the message model next.

How the references do it:

- **pi** (`core/session-manager.ts`) keeps one session file as a tree: every entry
  has a `parentId`, the session has a movable leaf, and `branch(id)` moves the leaf so
  the next entry becomes a sibling. `/tree` navigates it inside one session.
  `createBranchedSession(leafId)` copies the root-to-leaf path into a **new** session
  file whose header names the parent session. Editing a user message moves the leaf
  to its parent and puts the text back in the editor. Files are not touched.
- **opencode** (`packages/core/src/session.ts`, `fork`) makes a **new** session that
  copies the messages before (or through) a message and points at its parent. Files
  stay as they are: every session shares the one project folder.

## Decision
**In one line:** a branch is a new chat that copies the source's messages up to the
chosen one and starts with the source's files as they were at that point, copied from
its undo snapshots by a short run of the new chat.

### A new session, not a second leaf
A branch is a new `sessions` row with its own id and URL (`/sessions/<id>`), and its
own copy of the messages. The sidebar lists it like any chat, with a branch icon and a
"Branched from …" tooltip; the chat header shows a "Branched from <title>" link back to
the source, and a divider after the copied messages says "Branched here". The source
shows a "1 branch" link on the message it branched from, so either way is one click.

Why: everything that works per session keeps working unchanged: the run slot, the
event Stream, the snapshot of a running chat, the cost, export, archive, undo, and the
workspace. A leaf inside one session would need a "current leaf" on the row, every
read of the transcript to walk the tree, and the run slot, snapshots and workspace to
be per leaf; two leaves of one session could not run at once, and they would share one
workspace and its files.

Copying, not sharing: the copied messages are new rows of the new session (new ids, a
fresh `parent_id` chain, the same `seq` positions and the same JSON). The source is
append-only, so a copy never goes stale, and archiving or deleting the source leaves
the branch whole. The cost is the duplicated JSON of the copied prefix.

The new session records where it came from (`sessions` columns):

- `branched_from_session_id`: the source chat; set to null if the source is deleted.
- `branched_from_message_id`: the source's last copied message (a node of its
  `parent_id` chain); null if it is gone.
- `branched_at`: how many messages were copied, which is also the position in the
  source where the branch starts. Non-null means "this chat is a branch", even after
  the source is gone.
- `branch_files_tree`: the source's tree the branch's files were copied from; null when
  there was nothing to copy. Step 39 starts the branch's line of versions there.

Not copied: the source's turn snapshots (an undo in the branch only reaches back to the
branch's own turns), its runs and its "always allow" list (a branch asks again; the
model, thinking level, tools and system prompt are copied).

### Where a branch starts: `keep`
`POST /sessions/{id}/branches` takes `keep`, how many messages to copy:

- **Branch from message i** copies `keep = i + 1`.
- **A tool call** is never cut from its results: when the last kept message is an
  assistant message with tool calls, or one of their results, `keep` grows over the
  results that follow, so the branch never ends with a call that has no answer.
- `keep` must be from 1 to the transcript's length (0 only with `prompt`, below);
  anything else is a 422.

### Files: restored from the undo snapshot of that point
The branch gets its own workspace, starting with the files as they were when the source
had `keep` messages. They come from the source's turn snapshots (ADR-050), worked out
from the database alone, in `branching/files.py`:

- Each snapshot row gives the files at its turn's start (the "before" tree), and at its
  end (the "after" tree); an undo gives the restored tree at the position after its
  `file_undo` message (a new `undo_index` column on `turn_snapshots`, set as the undo
  finishes). The files at `keep` are those of the latest such point at or before it.
- **A branch in the middle of a turn that wrote** (from one of its tool calls) gets the
  files from the **end of that turn**: no snapshot exists between tool calls, and the
  end is closer to what the copied messages say happened than the start.
- **No point before `keep`**: nothing had written yet, so the branch starts empty.
- **Unknown** (the point's turn had no snapshot, or its worker died before the "after"
  tree, or an undo predates `undo_index`): the branch starts empty and its chat says why
  in a notice. We don't capture the source's files live: they may have moved on since
  (a later turn, another branch's copy), and a tree is the only exact record.

Why not keep the current files: they belong to the source's latest message, not to the
point the user branched from, and on Daytona there is no "current files" to share: each
session has its own sandbox. Why not ask: the snapshot is the exact answer when there is
one, and when there isn't, the notice says so; a question would only add a step.

The copy is a run of the new chat (`kind = "branch"`), queued with it, so its slot
keeps a prompt from running before the files are there. A worker opens the source's
workspace (waking its sandbox behind the usual "Starting this session's computer"
state), writes the tree with `git archive` into a tar, and unpacks it in the new
workspace (`branching/copy.py`, through `Workspace.exec` and `update_file`, the same
for a folder and a sandbox). The run saves a notice: "Copied N files from <title>." or
"Couldn't copy the files: … This branch starts with no files." It needs no model key.
The tar is held in memory, bounded by the snapshot limits (200 MiB).

### Forking while a run is going: refused
A source with a run queued or going is a 409: "Wait for the agent to finish, then
branch." Its unsaved reply and its open snapshot would make the branch point unclear.
The check is a read, not a lock: a run that starts just after it only appends after
`keep`, and the trees at or before `keep` never change, so the branch is still exact.

### Across a compaction
Branching after a summary copies the summary too; `kept` counts positions before it,
and the copied positions are the same, so the branch's model reads the same context.
Branching **before** a summary copies the full messages without it: the branch's model
reads them in full, and if they no longer fit, the branch's next run compacts them the
usual way (ADR-009).

### Edit and resend: a branch with a prompt
"Edit" on user message i opens its text in place; "Resend" makes a branch with
`keep = i` (everything before it) and `prompt` (the edited message, text and images as
`POST .../messages` takes them). The prompt is saved as the branch's first new message
and the same `branch` run answers it after copying the files, so it streams like any
prompt. It needs the provider key, checked before anything is saved (409 like a prompt).
Editing the first message is `keep = 0` with a prompt.

### Cost and usage
Each copied assistant message keeps its `usage`: it is the record of that reply. The
cost is the source's: the branch's header adds up only the replies after `branched_at`,
and its tooltip says the copied ones were paid for in the source. The `branch` run's
copy uses no model.

### Sad paths
- Another user's session, or an unknown one: 404 (ADR-025).
- A subagent's session: 422; it is part of its parent's chat (ADR-052).
- At the run cap: 429; the new session made for it is deleted again, so no half-made
  branch is left.
- The source is deleted before the copy runs: the run's notice says the files couldn't
  be copied. After that, the branch keeps working; its header says "Branched from a
  deleted chat".
- Git or `tar` missing in a workspace, a timeout, or a sandbox that won't start: the
  copy's notice says so and the branch starts without files.

## Alternatives considered
- **One session, many leaves (pi's tree)** — no copied rows, and siblings sit side by
  side. But every per-session thing (run slot, Stream, snapshot, workspace, undo, cost,
  export) would need to become per leaf, and the sidebar and URL would need a way to
  name a leaf. Two branches couldn't run at once.
- **Share the source's workspace** (opencode) — no copy. But two chats running at once
  would write over each other's files, and each undo would roll back the other's work.
- **Copy the source's current files** — simple, but wrong for a branch from an older
  message, and a live capture races with the source's own runs.
- **Ask the user what to do with the files** — an extra step for a question the
  snapshot answers.
- **Point at the source's messages instead of copying them** — no duplicated JSON,
  but every transcript read would join across sessions, and deleting the source would
  break the branch.

## Consequences
- A branch duplicates the JSON of its copied messages. Long chats branched many times
  cost storage; nothing prunes it.
- The copy holds the tar in memory and goes through the worker, up to the snapshot
  limits. `shortcut: tar in memory; stream it between workspaces if the limits grow.`
- A server that dies between making the branch and queueing its copy leaves a branch
  with no files and no notice. `shortcut: no retry of a lost copy; branch again.`
- Undo in a branch reaches back only to its own first turn.
- Step 39 can start each branch's line of versions at `branch_files_tree`.
- Step 43 adds message types; a branch copies every message's JSON as it is, so new
  types need nothing here.
