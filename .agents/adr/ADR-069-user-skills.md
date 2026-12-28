# ADR-069 — Your own skills: saved per user, added with a form

- **Status:** Accepted; superseded in part by ADR-099 (a saved skill reaches an open chat at its prompt's next rebuild)
- **Date:** 2026-12-17
- **Deciders:** project owner

## Context
Skills (ADR-016) live in one shared folder, `skills_dir`, that every user's sessions read. There is no way to add,
change or remove one from the app: someone with access to the server's disk has to drop a folder in. ADR-025 kept
skills global and left per-user skills for later.

The owner wants to add skills from the app, as CompanyOS does. In CompanyOS (`packages/ui/src/customize/skills/`) a
skill is `skills/<slug>/SKILL.md` in the project's repo, made two ways from one "New" menu
(`customize/shared/new-entity-menu.tsx`): **Set up manually**, a form with name, description and body that commits
the file (`new-skill-modal.tsx`, which shows the folder it will land in as the name is typed), and **Create in chat**,
a chat seeded with a request the agent turns into the file. Its built-in `kortix-*` skills ship with the app and open
read-only (`builtin-skill-modal.tsx`).

This ADR covers the first part: a user's own skills, saved from a form. Making one from chat and a pack of built-in
skills are later steps with their own ADRs.

Constraints in our code:

- Every consumer of skills is built on files: the prompt lists a `<location>` the model opens with `read`
  (ADR-016 §3), local runs allow reads under each skill's `base_dir` (§4), and a sandbox run copies each skill's
  folder in, skipping an unchanged one by its hash (`workspace/sandboxes.py`, ADR-035). `@` mentions (ADR-064),
  `/skill:` commands (ADR-044) and an agent's skill list (ADR-059) all take the same `Skill` records.
- Shared state lives in Postgres (ADR-027); an API or worker's disk is a cache that a restart or another machine
  doesn't have.

## Decision
**1. Saved in Postgres, one row per skill.** A `skills` table: `id`, `user_id` (cascade on user delete), `name`,
`description`, `body`, `created_at`, `updated_at`, `UNIQUE (user_id, name)`. Each user sees only their own (ADR-025).
A skill made in the app is one `SKILL.md`; no references or scripts (those stay a folder skill's job).

- `name`: the Agent Skills rule ADR-016 uses (lowercase letters, digits, single hyphens, ≤ 64), and it **can't be
  changed** after the skill is made. Agents (ADR-059), chats' `@` mentions and `/skill:` commands refer to a skill by
  name, so a rename would quietly take it away from every agent granted it. To rename: make a new one, delete the old.
- `description`: required, ≤ 1,024 characters, as ADR-016. It is what the model decides on, so the form says so.
- `body`: the instructions, required, ≤ 50,000 characters (under the 60,000 an `@` mention will load, ADR-064).
- At most 100 per user, counted under a lock on the user's row, as prompt templates (ADR-044).
- A name a folder skill already has is refused (409) when the skill is made. If a folder skill with that name shows
  up later, the user's own wins for that user, and the list's diagnostics say the folder one is hidden.

**2. Written out as a file when loaded, so nothing downstream changes.** `skills/shelf.py` has one entry point,
`load_shelf(db, settings, user_id) -> Shelf` (skills, diagnostics): the folder skills (ADR-016, now called
**built-in**) plus the user's rows, each written to `data_dir/user-skills/<user_id>/<name>/SKILL.md` and returned as
a normal `Skill` whose `source` is `"user"`. The file is the frontmatter (`name`, `description`, YAML-dumped) and the
body. It is rewritten only when its text differs, through a temp file and an atomic rename, so a run reading it at
that moment sees the old or the new file, never half of one. A write that fails leaves that one skill out with a
diagnostic; the run goes on.

Every place that loaded the folder calls `load_shelf` instead: runs (a loader passed into `run_recipe`, opened on its
own connection the way `RunMemory` is), `@` mentions, `/skill:` commands, the agent form's options and checks, and
the skills routes. The read roots stay per skill, so a run reads only its own user's skill files.

**3. API.** The skills routes keep their shape and gain `source` (`built-in` or `user`) on each skill.

- `POST /skills` `{name, description, body}` → 201 with the skill. 409 for a taken name (yours or built-in) or the
  limit; 422 for a bad field.
- `PATCH /skills/{name}` `{description?, body?}` → the skill; last write wins (one owner). 403 for a built-in.
- `DELETE /skills/{name}` → 204; 403 for a built-in. Agents granted it lose it from their next run, as when a folder
  skill is removed (ADR-059).
- 404 for a name the caller doesn't have, whether it's missing or another user's.

**4. Web.** The Skills page gets a **New skill** button that opens a form: name (with the "can't change later" note),
"When should the agent use this?" (the description, with an example) and instructions (Markdown, with a counter).
Cards and the skill page show a **Built-in** or **Yours** badge. A skill of your own has **Edit** (the same form, name
locked with a tooltip saying why) and **Delete** (with a confirm that names what stops working). A built-in shows
neither, and a tooltip says built-ins come with the app.

**5. Evals.** A task folder may hold `setup/skills/<name>/SKILL.md`; the runner saves each as the trial user's skill
through `POST /skills` before the first step. `skill-own-meeting-notes` gives the user a skill with house rules the
model can't guess and grades the file the agent wrote.

## Alternatives considered
- **A per-user folder on disk as the source of truth** — no table, but a user's skills would live on whichever
  server saved them; another API or worker machine wouldn't have them, and a redeploy could lose them.
- **Keep them only in Postgres and give the model a `load_skill(name)` tool** — no files written, but the sandbox
  copy, the read roots, `@` mentions and `/skill:` all take files, and ADR-016 rejected the tool for the same reason
  (a folder skill's references still need `read`). Two ways to load one thing.
- **Content-addressed files (`<name>-<hash>/`)** — a run would keep reading the version it started with, but old
  versions pile up and the sandbox copy (keyed by name) gets nothing from it. An atomic rewrite is enough.
- **Renamable skills** — friendlier, but every agent granted the skill would silently lose it, and the agent's
  saved list would need rewriting in the same transaction. Not worth it for a field set once.

## Consequences
- A user's skills follow them across machines; the files under `data_dir/user-skills/` are a cache any machine
  rebuilds on its next load.
- shortcut: files of deleted skills stay on disk until the folder is cleared; nothing lists or reads them (the read
  roots are the loaded skills' folders). Sweep them if the folder grows.
- Saving or editing a skill changes the system prompt of that user's next run, which breaks its prompt cache once.
- Folder skills become "built-in": the next step ships a set of them with the app.
