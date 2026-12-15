# ADR-058 — Files panel: browse the session's workspace and its per-turn changes

- **Status:** Accepted
- **Date:** 2026-12-15
- **Deciders:** project owner

## Context
P1 of the CompanyOS gap plan (`companyos-gap-plan.md`): the user can't see the agent's computer. The agent
writes `report.md` or a whole project, and the chat only says it did. A side panel should show the session's
workspace ("All files") and what the agent changed in it, turn by turn ("Changes").

Constraints from earlier decisions:

- **Files live behind the `Workspace` protocol** (ADR-034): a folder on this server, or a Daytona sandbox
  (ADR-035). Paths are strings the workspace checks; the API server can't read a sandbox's disk.
- **A sandbox sleeps** after 15 idle minutes, and **every API call counts as activity** (ADR-035). Opening an
  old chat must not wake it, and nothing may keep it awake by accident: a sandbox that never sleeps costs money.
- **Undo already tracks changes** (ADR-050): every turn that wrote has a "before" and an "after" tree in the
  session's shadow git repository, and its changed paths are saved on its `turn_snapshots` row.
- **Users own their data** (ADR-025): another user's session is a 404.
- **Our origin is precious** (ADR-056 §5): a workspace file is the model's bytes and must never render as a page
  on our origin. ADR-056 already sniffs types from bytes and serves files sandboxed.
- **A subagent's session works in its parent's workspace** (ADR-052, `workspace_session_id`).

How the references do it:

- **CompanyOS** (`packages/ui/src/session/panel/session-files-explorer.tsx`, `session-changes-shared.tsx`): two
  tabs, *All files* (a Drive-style explorer on the live sandbox) and *Changes* (git diff of the session's branch
  against its base, labelled Added / Edited / Removed rather than A/M/D). A daemon in the sandbox serves files;
  the app's one event stream invalidates file queries on `file.edited` and at the end of each turn, and file
  reads retry slowly while the sandbox wakes.
- **opencode** (`core/src/filesystem.ts`, `session-ui/src/file-presentation.ts`): a file read returns
  `{type: "text" | "binary", content, encoding?, mimeType}`; diffs carry `before`, `after`, a patch and
  `additions` / `deletions`. A file watcher pushes changes because the files are on the same machine.

## Decision
**In one line:** the panel reads the workspace through the API (`api/files.py` over `workspace/browse.py`),
never wakes a sleeping sandbox on its own, learns about new files from the run's event stream it already
listens to, and builds *Changes* from the undo snapshots.

### Reading without waking (`workspace/browse.py`, `open_files`)
`open_files(session, settings, sandboxes)` gives the session's files, or why there are none to show:

- **`ready`**: a `SessionFiles` over the workspace, the same `Workspace` protocol tools use, with no read-only
  roots (skills aren't the session's files) and no MCP.
- **`asleep`** (Daytona only): the sandbox exists but isn't running. Found with one `find`; nothing is started.
- **`empty`**: there is no workspace yet: no sandbox (a chat that never used a tool), or no folder.

A sleeping sandbox is woken only by the user's click: `POST /sessions/{id}/workspace/wake` calls the vendor's
`start` (never `create`: a chat with no sandbox has no files to show). Two tabs clicking at once are fine:
`start` already waits out a wake in progress (ADR-035).

### Routes (`api/files.py`), all behind the session's owner check (404 otherwise)
- `GET /sessions/{id}/files?path=` → one folder: `{status: "ready", path, entries, total, truncated}` or
  `{status: "asleep" | "empty", message}`. Folders first, then files, by name. Each entry: `name`, `path`,
  `kind`, and `heavy` for folders known to be huge (`node_modules`, `.git`, `.venv`, …).
- `GET /sessions/{id}/files/content?path=&download=` → the file's bytes, typed and served exactly like an output
  (ADR-056 §5): `Content-Type` sniffed from the bytes (`outputs/sniff.py`), `nosniff`, `attachment`, a
  `sandbox` CSP and `no-store`; the sniffed preview kind and the size ride in `X-File-Preview` and `X-File-Size`.
  Asleep or empty: 409 with a `code`.
- `GET /sessions/{id}/snapshots/{snapshot_id}/diff?path=` → `{status: "ready", path, change, patch, binary,
  too_big}`, or asleep/empty.
- `POST /sessions/{id}/workspace/wake` → `{status}` after the start.

### Security
- **Path traversal:** a path is relative to the workspace root, with `/` separators. `browse.py` refuses an
  absolute path, a `..` part, a NUL or a backslash with 400 before the workspace sees it, and the workspace
  refuses anything outside again (`OutsideWorkspaceError`), symlinks included on the local backend (ADR-034).
  The sandbox's check is lexical, as for tools: the sandbox is the boundary (ADR-035).
- **Size caps:** a preview reads at most **5 MB**, a download at most **25 MB** (the `show_file` cap), refused
  from the file's size before it is read (`FileTooBigError` from `read_bytes(max_bytes=…)`) with 413 and the
  size, so the panel can say "12.3 MB, too big to preview" and still offer the download. A folder lists at most
  **500 entries** (`truncated` and `total` say so). A diff shows at most **512 KB** of patch.
- **A diff path must be one the snapshot row lists**, and git reads it with `GIT_LITERAL_PATHSPECS=1`, so a path
  can't be a pathspec pattern and can't name a file the turn didn't change.
- **Rendering:** the panel shows images and SVG through `<img>`, PDF in the browser viewer, and everything else
  as text in React (never `innerHTML`). HTML files show as highlighted source, not a page.

### Live updates: the run's event stream (decision)
The chat already listens to the run's events (ADR-028). When a `tool_execution_end` arrives for a tool that may
write (anything not in `undo/turns.py`'s `READ_ONLY_TOOLS`, the same rule undo uses), the web app invalidates the
panel's folder listings and the open file; when the run ends it invalidates them again, along with the snapshots
(which feed *Changes*). TanStack Query then refetches only what is on screen. There is no polling, and the panel
has a Refresh button for changes made outside a run.

Why the stream and not the alternatives:

- **Polling** (say every 3 s while the panel is open) is simple, but each poll is a Daytona call, and Daytona
  counts calls as activity: an open panel in a forgotten tab would keep the sandbox awake, and billed, forever.
  It is also late by up to one interval and wasteful when nothing changes.
- **A file watcher in the workspace pushing events** (opencode, CompanyOS's daemon) catches every change, `bash`
  in the background too, but needs a long-running process in every sandbox and a second channel to the browser.
  We have neither, and the tools that write already pass through the run.
- **The event stream** costs nothing new: the browser already holds it while a run goes, and every change a run
  makes ends with a `tool_execution_end`. What it misses (a background task's `bash` writing after the turn,
  ADR-055) shows on the next run's events, on Refresh, or when the window regains focus.

### Changes: the undo snapshots, grouped by turn
*Changes* lists the session's `turn_snapshots` rows (the existing `GET /sessions/{id}/snapshots`), one group per
turn, labelled with the turn's prompt, each file marked Added / Edited / Removed. Undone turns stay listed and say
so; a turn with no snapshot says why. Clicking a file shows its diff from the turn's "before" tree to its "after"
tree (`WorkspaceSnapshots.diff`, a `git diff` in the shadow repository, through `exec`). No second change
tracker: the rows already hold the paths, and listing them never wakes a sandbox; only the diff needs it awake.

A turn still going has no "after" tree yet, so its group says "Working… its changes show when the turn ends".
*All files* updates live meanwhile.

### What the user sees
A **Files** button in the chat header opens the panel (Activity and Files share the right side; one at a time).
- The panel is 20rem wide (22rem from `xl`, 30rem from 1700px). While a side panel is open, the header's
  Export, Playbook and Compact buttons show only their icons below 1800px (the label stays for screen readers
  and in the tooltip), so the chat title keeps its room.
- Folder entries sort folders first, then by name with numbers compared as numbers (`f2` before `f10`).
- *All files*: a lazy tree; a folder loads its entries only when opened, so `node_modules` costs nothing until
  clicked and is marked as a big folder. New entries fade in. A file opens in the panel with a Back button:
  code with syntax highlighting (up to 200 KB; plain text above), images inline, Markdown rendered, CSV as a
  table, PDF in the viewer, and "No preview for this kind of file" with Download for binaries.
- Designed states: loading skeletons, "No files yet", "This folder is empty", "This chat's computer is asleep"
  with **Wake it**, "Waking…", "Too big to preview" with Download, "This file is gone", errors with Retry, and a
  live dot while a run goes ("Updates as the agent works").

## Alternatives considered
- **Show files through the outputs table (ADR-056)** — no new route, but outputs are copies the model chose to
  show; the panel must show the live workspace.
- **Wake the sandbox whenever the panel opens** — one less click, but opening any old chat would wake (and pay
  for) its sandbox. The click makes the cost visible and deliberate.
- **Recursive listing of the whole tree in one call** — fewer requests, but `node_modules` alone can hold 100,000
  entries. One folder per request, capped, keeps every request small.
- **A changes table written by `write` and `edit`** — exact per tool call, but `bash` and MCP tools change files
  too (the reason ADR-050 chose snapshots); it would be a second, weaker tracker.
- **Diff in the browser from two downloads** — no git call, but two reads per file and no answer for binaries;
  git already has both trees.

## Consequences
- The web app can now read any file of a session's workspace, sandboxed and capped like outputs.
- `workspace/__init__.py` gains `FileTooBigError` and `workspace/paths.py` gains `OutsideWorkspaceError`
  (both `ToolError`s, so tools see no change), so routes can map them to 413 and 400.
- Each folder or file view on Daytona is two or three vendor calls (find, stat, list or download), about a second
  from a laptop. `shortcut: no cache of the sandbox lookup; keep one per session for a few seconds if panels feel slow.`
- A background task's writes after its turn show only on Refresh, focus or the next run.
- A running turn's changes aren't diffable until it ends. Step 39 (versioned workspace) may snapshot more often.
- No editing, upload, rename or delete from the panel: it is read-only. A terminal and a live preview are the next
  P1 items and can share the panel.
