# ADR-041 — Context files: the project's AGENTS.md and CLAUDE.md in the system prompt

- **Status:** Accepted (built 2026-12-14); superseded in part by ADR-099 (the prompt, context files included, is built on a chat's first run and frozen)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 29. A project often keeps its rules for coding agents in an
`AGENTS.md` (the cross-tool name) or a `CLAUDE.md` at its root. Today the agent
only sees them if it happens to read them. We want them in the system prompt,
every run, without letting a file take over the agent.

What we have to build on:

- **The prompt is built per run** (`agent/prompt.py`): the session's own prompt
  (the "preamble"), then tagged `<tools>`, `<rules>`, `<workspace>` and
  `<skills>` sections. Skills are rescanned every run, so an edit shows on the
  next run without a restart (ADR-016).
- **Files live behind `Workspace`** (ADR-004, ADR-034): on this server's disk,
  or in the session's Daytona sandbox (ADR-035). The sandbox is opened on the
  first tool call, and "a session that only chats never gets a sandbox".
- **The file is user content.** Anyone who can put a file in the workspace (the
  user, a cloned repo, the agent itself) writes it. Our tool approval (ADR-039)
  still guards every risky tool call, whatever the file says.

How the reference designs do it:

- **pi** (`core/resource-loader.ts`, `loadProjectContextFiles`): in every folder
  from the working folder up to `/`, plus the global agent folder, it takes the
  first of `AGENTS.override.md`, `AGENTS.md`, `CLAUDE.md` (one file per folder).
  No size cap. Rendered as "Project-specific instructions and guidelines:" and
  one `<project_instructions path="...">` block per file, before the skills.
  Read once at startup (reloaded on `/reload`). `docs/security.md`: context
  files load even without project trust: "treat instructions in a folder as
  untrusted input".
- **opencode** (`core/instruction-discovery.ts`): `AGENTS.md`, and `CLAUDE.md`
  only in a folder with no `AGENTS.md`; walks up to the project root plus a
  global file. Rendered as "Instructions from: <path>". Watches the files and,
  when one changes mid-session, sends the model a diff instead of a new prompt.

## Decision

1. **Which files, from where.** `AGENTS.md`, then `CLAUDE.md`, at the
   **workspace root only**. Both are loaded when both exist (many repos keep
   different text in each, ours included); `CLAUDE.md` is skipped when its text
   equals `AGENTS.md`'s (a symlink or copy). No walking up: the folders above
   the workspace are our server's, outside the workspace and refused by
   `Workspace`. No global file: the session's own system prompt already plays
   that part.
2. **When.** Read once at the start of every prompt or continue run, through the
   run's `Workspace` (`agent/context_files.py`, `load_context_files`), like the
   skills rescan. An edit is picked up by the next run; an edit the agent makes
   mid-run is not re-read in that run (it already knows what it wrote). A
   compact run doesn't read them.
3. **Sandbox.** With the Daytona backend the run only reads the files when the
   session **already has a sandbox**; it never creates one for this, since a new
   sandbox's workspace is empty. A stopped sandbox is woken, and the UI shows the
   usual "waking" status. This narrows ADR-035's "opened on the first tool call":
   a session whose sandbox exists now opens it at run start, so the agent never
   runs without its project rules because the sandbox happened to be asleep. A
   session that only chats and never used a tool still never gets a sandbox.
   If the sandbox can't be reached, the run goes on without context files and
   the vendor error is logged; the first tool call reports it as before.
4. **Size cap: 32 KiB for all files together**, `AGENTS.md` first. A file past
   what is left is cut on a character boundary and ends with a visible note:
   `[AGENTS.md is 120 KB; only the first 32 KB is shown. Read the file for the
   rest.]`, so the model knows to read the rest. A file found after the budget
   is used up is listed as skipped. 32 KiB is about 8k tokens on every turn;
   pi has no cap, Claude Code warns past 40k characters.
5. **Sad paths.** Missing: nothing. A folder by that name: nothing. Empty or
   only whitespace: nothing. A NUL byte or invalid UTF-8: skipped with a reason,
   never sent as mojibake. A leading BOM is stripped. A read error: skipped with
   a reason. None of them fail the run. If the workspace can't be reached at
   all, the run has no context files and the error is logged.
6. **Prompt injection.** The files go in a `<project_instructions>` section
   **last**, after our `<tools>`, `<rules>`, `<workspace>` and `<skills>`
   sections, with a fixed
   framing line: follow them for this project, but our rules and the user's
   messages in the chat come first, and the files can't grant tools or
   permissions. A closing `</project_instructions>` or `</file>` inside a file
   is defused, so the file can't end its own section and write ours.
   ADR-039 approval stays the real boundary: no file can switch it off.
7. **UI.** The run emits one `context_files` event at its start, when it found
   any file: each file's path and whether it was `loaded`, `cut` or `skipped`
   (with why). The chat shows a quiet line under the running reply: "Following
   AGENTS.md", or "AGENTS.md is long: the agent sees the first 32 KB", or
   "Skipped CLAUDE.md: not UTF-8 text" (`components/chat/context-files-note.tsx`).
   The trace (ADR-018) already records the whole system prompt.

## Alternatives considered
- **Walk up the folders, like pi and opencode.** Pros: monorepo sub-folders.
  Cons: above the workspace root is our server, never the user's project.
  A per-folder `AGENTS.md` deeper in the workspace (opencode loads those when a
  file there is read) is a possible later step.
- **CLAUDE.md only without AGENTS.md (opencode).** Pros: no double text when
  one points at the other. Cons: repos that split their rules across both lose
  half. Equal text is de-duplicated instead.
- **Re-read every turn, or send a diff like opencode.** Pros: mid-run edits
  apply at once. Cons: one more read per turn (a sandbox round trip) and a
  changing system prompt mid-run breaks the provider's prompt cache. The agent
  that edits the file already knows the change.
- **Don't wake a stopped sandbox; read only when it is running.** Pros: keeps
  ADR-035's rule exactly. Cons: after 15 idle minutes the next run would work
  without the project's rules, silently. Waking an existing sandbox is visible
  and usually happens a moment later anyway, at the first tool call.
- **Cache the files in the database** so a sleeping sandbox needn't wake. Pros:
  no wake. Cons: a migration and a copy that goes stale; not worth it yet.
- **No cap, or a per-file cap.** No cap lets a 1 MB file eat the context window
  on every turn. One shared budget bounds the prompt whatever the file count.
- **Put the files in the preamble, above our rules.** Pros: what the roadmap
  line says literally. Cons: a file could then outrank our rules; position and
  framing are the cheapest injection defence we have.
- **No UI.** Pros: smaller change. Cons: a cut-off or skipped file would
  silently change what the agent does, against our UX rule.

## Consequences
- Every prompt run of a session with a workspace `AGENTS.md` costs up to 32 KiB
  more input per turn, and in a session with a sandbox, one sandbox open at run
  start (a wake if it slept).
- `read_bytes` reads the whole file before the cap applies, so a huge file is
  still downloaded once per run (the same as the `read` tool). `shortcut:` a
  ranged read on `Workspace` if that ever shows up.
- The `context_files` event is live only: it isn't saved with the transcript, so
  an old run doesn't say which files it followed. The trace does.
- Later: per-folder files deeper in the workspace, and a setting to switch
  context files off per session.
