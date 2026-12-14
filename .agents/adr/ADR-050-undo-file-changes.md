# ADR-050 — Undo a turn's file changes

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 38: snapshot the workspace before each turn's writes, and let the
user roll a turn back. Step 39 (versioned workspace) builds on it later: browse,
diff and restore any version, with a line of versions per branch.

Constraints from earlier decisions:

- **Files may live in a Daytona sandbox** (ADR-034, ADR-035). The API server
  can't read them from its disk, so snapshots must work through the `Workspace`
  protocol, and in practice through `exec`.
- **Files survive deploys** (ADR-033), so snapshots must live with the files,
  not in a worker's memory or on its disk.
- **A sandbox sleeps** after 15 idle minutes (ADR-035). Listing what an undo
  would change must not wake it; the undo itself may.
- **One run per session** (ADR-029, ADR-037): a run's slot is the only lock a
  session has across servers.
- **`bash` can change anything**, and MCP servers run in the workspace too
  (ADR-036), so we can't know which files a turn will touch before it runs.

How the references do it:

- **opencode** (`packages/core/src/snapshot.ts`, `git.ts`) keeps a hidden git
  repository per project in its own data folder and runs git with
  `--git-dir <hidden> --work-tree <project>`. It writes a tree (`write-tree`)
  before and after each model step, skips untracked files over 2 MiB, follows
  the project's `.gitignore`, and restores each changed path from the earlier
  tree. It needs the project to be a git repository.
- **CompanyOS** keeps a session's sandbox files in Git itself: the agent works
  on a branch, and its "snapshots" are sandbox images, not undo points.
- **pi** has no equivalent.

## Decision
**In one line:** a shadow git repository per session, next to its workspace but
outside it, driven through `Workspace.exec`; a tree is written before a turn's
first write and after the turn ends, and an undo is its own kind of run that
puts the files back to the earlier tree.

### Snapshot method: a shadow git repository (`workspace/snapshots.py`)
- **Where:** `GIT_DIR` points outside the workspace folder, and `GIT_WORK_TREE`
  is the workspace. Local: `<data>/workspaces/.snapshots/<session_id>`.
  Sandbox: `<home>/.agentspace/snapshots`, next to the MCP logs. The user's own
  `.git` (at the root or in a cloned repository inside) is never read or written:
  git skips every path named `.git`.
- **Git config is ours alone:** `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`,
  no hooks, no `autocrlf`, `gc.auto=0`. The developer's or the image's git
  settings can't change what a snapshot holds.
- **What a snapshot holds:** every file and symlink under the workspace,
  binaries included, except:
  - anything inside a folder named `.git` or `node_modules`;
  - anything a `.gitignore` ignores, at any level, nested repositories' own
    `.gitignore` files included (`git check-ignore --no-index`);
  - files over **10 MiB** each.
  Files in a cloned repository inside the workspace *are* captured (we add paths
  one by one with `update-index`, so git never treats the folder as a submodule).
  Ignored, big and `node_modules` files are left alone by an undo too.
- **A capture** lists the files with `find`, filters them with `check-ignore`,
  writes a fresh index with `update-index --add`, and returns `write-tree`'s id.
  Each tree gets a ref (`refs/agentspace/<snapshot_id>/before|after`) so git
  never prunes it and step 39 can walk them.
- **Limits:** at most **20,000 files** and **200 MiB** in one snapshot, and
  **60 s** per git command. Over a limit, the turn gets no snapshot, says why,
  and runs anyway. The limits are checked on the file list, before any file is
  hashed.

### When: before a turn's first write (`undo/turns.py`)
- **A turn** here is one run of the session: the user's prompt and everything
  the agent did for it, steering included. It is what the UI shows as one block.
- **A write** is any tool call except the ones that only read: `read`, `ls`,
  `grep`, `find`, `todo`, `web_fetch`, `web_search`, `tool_search`. So `write`,
  `edit`, `bash` and every MCP tool count, and so does a tool added later until
  it is put on that list.
- The run's `before_tool_call` takes the "before" snapshot once, after the call
  was allowed (ADR-039) and before it runs. The loop clears every call of a
  batch before any runs, so parallel calls can't slip past it. A turn that only
  reads or chats never snapshots and never wakes a sandbox.
- When the run ends (done, stopped or failed), the "after" snapshot is taken and
  the changed paths are saved on the row, so the confirm can list them without
  waking the sandbox. A worker that dies mid-turn leaves the row without an
  "after"; the undo still works from the "before" tree.
- **A snapshot that fails** (git missing, a limit, a timeout) never fails the
  turn: the row says `unavailable` with the reason, and the tool runs.
- **A subagent (ADR-052)** takes no snapshots of its own. It works in its
  parent's workspace, inside the parent's turn, and `subagent` is a write, so
  the parent's "before" was taken before the child started. Undoing the
  parent's turn puts back what the child wrote too. A child's session shares the
  parent's shadow repository and sandbox (`workspace_session_id`).

### Storage: `turn_snapshots`
One row per turn that wrote: session, run, the transcript position the turn
starts and ends at, the two tree ids, the changed paths (`added`, `modified`,
`deleted`), a status (`recording`, `ready`, `unavailable`, `undone`) and the
reason when unavailable. The trees themselves are in the shadow repository.

### Undo is a run (`kind = "undo"`)
- `POST /sessions/{id}/snapshots/{snapshot_id}/undo` queues a run like
  `/compact` does and streams it. The run's slot is the lock: **while a run is
  going the undo is refused** (409, "Wait for the agent to finish…"), and no
  prompt can start while an undo is restoring files.
- The claim happens in the same transaction that queues the run (a new `claim`
  hook on `RunManager.enqueue`): it locks the snapshot row, checks it can be
  undone, and records the undo's run id on it. A second click or a second tab
  gets 409 or 422.
- A worker runs it. It opens the workspace the way a turn does, so a **sleeping
  sandbox is woken** behind the usual "Starting this session's computer" state.
  It never needs the model or the user's key.

### Undoing an older turn
Undo is a stack: undoing turn K puts the files back to how they were **before
turn K**, so the turns after K that changed files are undone too. The confirm
says so and lists every file that will change. Undoing a turn's changes alone
while keeping later ones would need a merge, and a merge can conflict; that is
step 39's job, if anyone's.

### Restoring
The undo captures the workspace now, diffs it against the "before" tree, removes
the files that weren't there before (and the folders that leaves empty), then
checks out the changed and deleted ones from the tree. Only those paths are
touched: files the snapshot never held (ignored, big, `node_modules`) stay as
they are. The rows of K and every later turn become `undone`.

### What the model is told
The undo run saves a `file_undo` message with the restored and removed paths.
The UI shows it as a divider. The model gets it as a short user message,
"(From the app, not a request: the user undid …)", placed before the next
prompt; while it is the last message it isn't sent, so it never makes the agent
reply on its own or shows the Continue button. A failed undo saves a notice
instead, which only the user sees.

## Alternatives considered
- **Copy changed files aside before each write tool** — simple for `write` and
  `edit`, but `bash` and MCP tools can change anything, so it can't cover them.
- **A tarball of the workspace per turn** — no git needed, but every turn costs
  the whole workspace in storage, and there is no diff or history for step 39.
- **The user's own git repository** (opencode) — needs the workspace to be a
  repository, and stashing or committing there would change their history.
- **Undo in the API request itself** — faster to answer, but the API has no lock
  against a run starting halfway, and it would wake sandboxes from the API.
- **Undo one turn only, keeping later turns** — a three-way merge per file,
  with conflicts to show. Left for step 39.
- **Daytona's own snapshots** — whole-machine images: slow, vendor-specific and
  nothing for the local backend.

## Consequences
- The sandbox image needs `git` (Daytona's default image has it). Without it,
  turns run as before and say why they can't be undone.
- A capture rehashes every included file (no stat cache between captures):
  bounded by the limits, about a second at the top of them.
  `shortcut: rehash on every capture; keep the index between captures when step 39 snapshots more often.`
- The shadow repository grows with every turn and is never pruned. Step 39
  decides how much history to keep.
- Undo has no redo. Step 39's history will make the "after" trees restorable.
- A program the turn started that keeps running (a dev server) is not stopped
  by an undo; only files go back.
