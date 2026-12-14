# ADR-057 — Playbooks: saved steps a run feeds the agent one at a time

- **Status:** Accepted (playbooks built 2026-12-14; skill authoring and packages decided here, built in a follow-up)
- **Date:** 2026-12-14
- **Deciders:** project owner (prediction step skipped by the owner)

## Context
ADR-014 step 49: *playbooks*, saved multi-step recipes that a run follows and that can embed one another, and
*skill authoring*, skills written by chatting with the agent and moved between installs as packages. Needs step
23 (skills, ADR-016), which is built. This step is split: this PR builds playbooks; skill authoring and packages
are decided in §8–§9 and built on their own branch, since each needs its own tools, validation and UI.

How the reference designs do it:

- **pi** has no playbooks. Its nearest things are prompt templates (one prompt, `$1` arguments) and skills, whose
  `SKILL.md` lists steps in prose that the model reads and follows by itself in one turn (`docs/skills.md`). Its
  durable package (`packages/durable`) checkpoints each *task* step so a restart resumes from the last one, which
  is the property we want per playbook step. Packages (`docs/packages.md`) are npm/git/local folders with
  conventional `skills/`, `prompts/`, `extensions/` folders or a `pi` key in `package.json`, identified by name
  (npm), URL (git) or path; they can run extension code, so pi says "review third-party package source".
- **opencode** commands (`packages/core/src/config/plugin/command.ts`) are a template, optionally an agent, a model
  and `subtask: true` to run as a subagent. One command is one prompt; there is no list of steps.
- **CompanyOS** calls its runbooks "playbooks" (`templates/marketplace/runtime/skills/nda-playbook/SKILL.md`), but
  they are skills: a `<workflow>` of "Step 0 … Step N" in prose, followed by an agent in one session.

So every reference puts the steps in one prompt and trusts the model to walk them. That is what we avoid: a long
list in one message gets skipped, merged or reordered, nobody can see which step the agent is on, and a failure
halfway leaves no clean place to resume.

Our constraints: runs are `runs` rows driven by a worker (ADR-037), the loop asks for follow-up messages when it
would stop (ADR-003 step 14), app messages in the transcript are converted before the model reads them (ADR-008),
everything a user saves is theirs (ADR-025), and edits to the shared run files stay small (this batch's rule).

## Decision

### 1. A playbook is a per-user row with ordered steps and named inputs
A `playbooks` table: `id`, `user_id` (FK, cascade), `name`, `description`, `inputs` (JSONB), `steps` (JSONB),
`version`, `created_at`, `updated_at`, with `UNIQUE (user_id, name)`. Not files: like templates (ADR-044 §1), a
playbook belongs to the person, and listing one must not wake a sandbox.

- **Name:** as template names (lowercase letters, digits, single hyphens), at most 40 characters.
  **Description:** at most 200.
- **Inputs:** at most 10, each `{name, description, default}`; a name is `[a-z][a-z0-9_]*`, at most 32. An input
  with no default must be given when the playbook starts.
- **Steps:** 1 to 20, each one of
  - `{"kind": "prompt", "title", "prompt", "tools"}`: a title (1–80), a prompt (1–4,000), and optionally the tools
    the step may use (a subset of the session's; null means all of them);
  - `{"kind": "playbook", "playbook_id"}`: embed another of the user's playbooks here (§4).
- **Placeholders:** `{{name}}` in a prompt is an input. A placeholder naming no declared input is refused on save
  (422 that names it), so a typo shows at once, not mid-run. Values are put in one pass; a value holding `{{x}}`
  is never expanded again.
- **Per user:** at most 50 playbooks, counted under a lock on the user's row (ADR-044 §2).
- **Versioned:** `version` starts at 1 and goes up by one on every save. A save sends the version it edited, and
  the update is conditional on it (`WHERE version = :seen`); zero rows means another tab saved first, a 409 that
  says to reload. A run records the version it started from in its first step (§2). Old versions are not kept.
  `shortcut: no version history, add a playbook_versions table when someone asks to see or roll back an old one.`
- **Delete:** refused (409, naming them) while another playbook embeds it, so an embed never dangles silently.

### 2. A run follows it step by step, through the loop's follow-ups
Starting a playbook flattens it (§4) into a **plan**: the list of prompt steps with inputs filled in, at most 40.
The plan is saved in the transcript, not in a new table:

- A `playbook_step` app message (ADR-008) per step: the playbook's id, name and version, a `run` id shared by the
  steps of one start, the step's `index` and the `total`, its `title`, `prompt` and `tools`, and the playbook it
  came from (an embedded step names its own). The first step's message also carries the whole `plan`. The model
  reads each as a user message, `Playbook "name", step 2 of 3: Title` and then the prompt.
- Starting queues a run of a new kind, **`playbook`**, with step 1's message as its prompt, exactly as a prompt is
  queued (ADR-037). The run recipe sees the kind and wraps the loop's hooks:
  - **follow-ups:** when the agent would stop, the user's queued follow-ups go first; with none, the next step's
    message is returned, so the loop goes on with it. After the last step, the run ends as usual.
  - **tools:** a step with `tools` is offered only those, and a call to any other is refused with a reason the model
    reads, so it can't use a tool the step didn't allow.
  - **turns:** each step gets `max_turns` turns. A step that uses them all ends the run with a notice that says so.

The loop itself does not change. The transcript is the progress record: a reload, another tab, an export and a
resume all read the same messages, and saving them goes through the path every message already uses.

### 3. Failure, stop and resume
- **A failed step stops the playbook.** Passing errors are retried inside the turn already (ADR-049); what still
  fails ends the run, and the steps after it are never sent. There is no automatic retry of a whole step (it may
  have half-done side effects) and no "ask": the chat says which step failed and offers **Resume**, the user's call.
- **Stop** stops the run like any other (ADR-007); the steps not yet sent stay unsent.
- **Resume** (`POST /sessions/{id}/playbook/resume`) queues another `playbook` run from where the transcript
  stopped: it re-asks the step that failed or was stopped, or, when that step had answered, sends the next one.
  It is refused (422) when the latest playbook finished, or when the user wrote a message after its last step,
  since the conversation has moved on.
- A `continue` run (Continue, a background task's result, ADR-055) never advances a playbook; only `playbook` runs
  do, so a task that lands after a Stop can't restart one.

### 4. Embedding
A `playbook` step is replaced, when the plan is built, by the embedded playbook's steps, recursively.

- **Inputs** pass by name: an embedded playbook's `{{version}}` gets the top playbook's `version` value, or its own
  default; an input with neither is a 422 at start that names both playbooks.
- **Depth:** at most 3 levels (a playbook, one it embeds, and one that embeds). Deeper is refused.
- **Cycles:** refused on save (an embed that would lead back to the playbook being saved, 422 naming the loop), and
  checked again when the plan is built, since a later edit of another playbook can close a loop.
- An embed refers to the playbook's id, so renaming it never breaks the embed.

### 5. The API
- `GET /playbooks`, `POST /playbooks`, `GET /playbooks/{id}`, `PATCH /playbooks/{id}` (with `version`),
  `DELETE /playbooks/{id}`. Another user's playbook is the same 404 as a missing one, also as an embed target.
- `POST /sessions/{id}/playbook` `{playbook_id, inputs}` starts one in a chat and streams the run like
  `POST .../messages`; `POST /sessions/{id}/playbook/resume` resumes and streams. Busy, cap and key refusals are
  the usual 409/429.

### 6. The UI
- A **Playbooks** page (sidebar link): the list with step counts and inputs, a form to create and edit (steps in
  order, moved up and down, an embed picker), delete with confirm, and **Run**, which asks for the inputs and opens
  a new chat that starts it.
- In the chat, the composer's menu gets **Run playbook**, with the same inputs dialog.
- Each `playbook_step` message shows as a marked step header ("Step 2 of 3 · Title", from which playbook), not as
  the user's own message. Above the composer, a progress strip lists the plan's steps: done, running, failed,
  stopped or waiting, with **Resume** when it stopped short.
- Empty, loading and error states are designed for the page, the dialog and the strip.

### 7. Not built now
Per-step models (one run has one model and one prompt cache; a step on another model is a subagent step, after
step 48), starting a playbook from a schedule (ADR-046) or as a `/name` command (ADR-044), steps that run as
background tasks (ADR-055), playbooks shared between users, and version history.

### 8. Skill authoring (follow-up branch)
The agent writes a skill through a `skill_write` tool, never by `write` into the skills folder (which stays
read-only, ADR-016 §4). The tool validates the frontmatter (name, description) and the folder as the loader does,
and returns a **preview**; nothing is saved until the user approves the call (ADR-039, always asked). Authored
skills are per user (ADR-025's split: shared shelf plus a user's own folder), and a name clash with a skill the
user can already see is refused.

### 9. Import and export (follow-up branch)
A package is a `.zip` of one or more skill folders plus a `manifest.json` (`name`, `version`, `skills`). Export
zips the user's skills. Import reads the archive without extracting it blindly: every entry's path must stay inside
its skill folder (no `..`, no absolute paths, no symlinks), at most 200 files, 1 MB per file and 10 MB in all
(checked while reading, not from the headers), a valid `SKILL.md` per folder, a duplicate name is a 409 unless
"replace" is chosen, and nothing in it is executed or made executable on import.

## Alternatives considered
- **One prompt that lists every step (pi skills, CompanyOS)** — no new run kind, but the model skips or merges
  steps, progress can't be shown, and a failure leaves nowhere clean to resume.
- **One run per step, queued by the previous one** — every step is its own row, but each step pays the queue and a
  cold start, and the chain lives in the worker between runs, where a crash loses it.
- **A `playbook_runs` table holding the plan and the current step** — a second record of what the transcript
  already says, which can disagree with it after a crash between the two writes.
- **Each step as a subagent (ADR-052)** — a step could pick its own model and tools, but it would not see the
  earlier steps' conversation, which is most of what a later step needs.

## Consequences
- A `playbooks` table, a `playbook` run kind and a `playbook_step` message role; old code ignores the new kind
  only if no such run is queued during a deploy, so the API ships with the worker.
- A playbook's prompts are the user's own words, sent as user messages: a playbook can do anything a user can type.
- The first step's message holds the whole plan (at most 40 × 4,000 characters).
