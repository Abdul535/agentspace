# ADR-044 — Prompt templates and slash commands: per-user rows, expanded on the server

- **Status:** Accepted (built 2026-12-14)
- **Date:** 2026-12-14
- **Deciders:** project owner (prediction step skipped by the owner)

## Context
ADR-014 step 37: the user saves prompts and types them in the composer as
`/name args`; they are expanded before they become a user message. Skills
(ADR-016) can show up in the same list. Everything a user saves is theirs alone,
and another user's item is a 404 (ADR-025).

How the references do it:

- **pi** (`coding-agent/src/core/prompt-templates.ts`): templates are `.md`
  files in `~/.pi/agent/prompts/` and `.pi/prompts/`, named after the file,
  with an optional `description` and `argument-hint` in frontmatter (else the
  first line, cut at 60 characters). `parseCommandArgs` splits arguments
  bash-style (quotes group words). `substituteArgs` replaces `$1`, `$2`…,
  `$@`/`$ARGUMENTS` (all of them), `${N:-default}` and `${@:N:L}` slices in one
  pass, never recursively; a missing argument becomes an empty string. An
  unknown `/name` passes through as plain text. `/skill:name args` expands
  (`agent-session.ts` `_expandSkillCommand`) to
  `<skill name=… location=…>References are relative to <dir>.\n\n<body></skill>`
  followed by the arguments. Expansion happens in the session, before the
  message is queued, so steering and follow-ups expand too.
  `slash-commands.ts` lists the built-in commands next to templates and skills.
- **opencode** (`core/src/config/plugin/command.ts`): commands come from config
  or `command/*.md` files. `$ARGUMENTS` is the raw input; `$N` takes one word,
  except the highest-numbered one, which takes the rest; a template with no
  placeholder gets the input appended after a blank line. It can also run
  `!`shell`` snippets, pick an agent or model, and run as a subagent.

Our constraints: many users on shared servers, sessions in sandboxes that may
be asleep (ADR-035), and no test runner in the web app, so rules that need
tests belong in Python.

## Decision

### 1. Templates are per-user rows in Postgres
A `prompt_templates` table: `id`, `user_id` (FK to `users`, cascade), `name`,
`description`, `body`, `created_at`, `updated_at`, with
`UNIQUE (user_id, name)`. Every query filters by the caller (ADR-025); another
user's template is the same 404 as a missing one. Not workspace files: a
template belongs to the person, not to one session's folder, and reading a
file would wake a sleeping sandbox just to open the menu.
`shortcut: no project templates from the workspace (.agents/prompts), add them
when a user asks for per-project commands`.

### 2. Names and limits
- **Name:** lowercase letters, digits and single hyphens (`review`,
  `fix-tests`), at most 32 characters, as skill names (ADR-016). No `:`, so a
  template can never clash with `skill:<name>`.
- **Body:** 1 to 10,000 characters. **Description:** at most 200 characters,
  optional; the menu shows the body's first line when it is empty, as pi does.
- **Count:** at most 100 per user. The create locks the user's row
  (`SELECT … FOR UPDATE`) before counting, so two creates at once can't both
  pass at 99.
- **Duplicate name:** the unique constraint is the truth; the API turns its
  error into a 409 that names the clash, on create and on rename.
- **Edits:** last write wins. A template belongs to one person, and two tabs
  saving the same template is rare and harmless.
- **The expanded prompt** is at most 100,000 characters (a big skill plus
  arguments); past it the expansion is refused with a 422. The cap is checked
  while the placeholders are filled, not after: a body repeating `$ARGUMENTS`
  thousands of times with long arguments stops at the cap instead of building
  hundreds of megabytes first.

### 3. Argument syntax (pi's, minus slices, plus opencode's leftovers)
Arguments are split bash-style (pi's `parseCommandArgs`): spaces separate,
`"two words"` or `'two words'` is one argument.

| In the body | Becomes |
|---|---|
| `$1`, `$2`, … | that argument |
| `$ARGUMENTS`, `$@` | everything after the name, as typed (may be empty) |
| `${2:-text}` | argument 2, or `text` when it is missing or empty |
| `${ARGUMENTS:-text}` | everything, or `text` when nothing was typed |
| `\$` | a literal `$` (so `\$5` is five dollars) |

- **A missing argument is an error, not an empty string.** `$2` with one
  argument typed refuses the command with "/review needs 2 arguments, got 1.
  Usage: /review <1> <2>", and nothing is sent. A chat costs money per
  message; sending a half-filled prompt silently is worse than asking. A
  default (`${2:-…}`) makes an argument optional.
- **Extra arguments** go into the highest-numbered placeholder (opencode), so
  `Translate $1` with `/translate hello world` gets `hello world`. Not when
  the body also uses `$ARGUMENTS`, which already shows everything.
- **No placeholder at all:** anything typed after the name is added after a
  blank line (opencode), so a plain template still takes extra context.
- Substitution is one pass over the body: argument text containing `$1` is
  never expanded again.
- Each template's **usage hint** (`<1> <2>`, `[2]` when it has a default,
  `[text]` for `$ARGUMENTS`) is worked out from its body and shown in the menu
  and on the templates page, so a stray `$5` shows up there.

### 4. What counts as a command
Text is a command only when its very first character is `/` and its first
word is a template name or `skill:<name>`, followed by a space, a newline or
the end: `^/([a-z0-9][a-z0-9-]*|skill:\S+)(\s|$)`. So `/etc/hosts is broken`
is plain text (the word holds a `/`), and so is anything starting with a space.
A name in that shape that the user hasn't saved is an **unknown command**: it
is refused with "No command /foo. Type / to see yours, or start the message
with a space to send it as text." Nothing is sent and the composer keeps the
text. pi passes unknown names through, but in a chat that bills per message a
typo should not become a prompt.

### 5. Expanded on the server, before sending
`POST /commands/expand {text}` returns `{text, command}`: the prompt to send
and the command it came from. The browser calls it on send when the text looks
like a command, then sends the result through the existing prompt, steer or
follow-up route. Why:

- **The rules live in Python**, where pytest covers them; the web app has no
  test runner. The browser only repeats the one-line regex of §4 to know when
  to ask.
- **The send path is untouched.** `sessions.py`, `runs.py` and the agent loop
  don't change, steering and follow-ups expand the same way, and a refused
  command never creates a run.
- **The transcript holds the expanded text**, which is what the model read
  (pi does the same). The chat shows a skill command as a folded "Skill:
  <name>" block with the typed arguments, not the whole `SKILL.md`.

The cost is one extra request per command (a few milliseconds), and an API
client that sends `/review` straight to the prompt route gets it as plain text.
Expansion is a convenience, not a gate.

### 6. Skills in the menu
Every skill from the shared folder (ADR-016) is a command `/skill:<name>`,
listed after the user's templates, with its description. It expands like pi's:

```
<skill name="pdf-tools" location="/abs/…/SKILL.md">
References are relative to /abs/…/pdf-tools.

<SKILL.md without frontmatter>
</skill>

<the typed arguments, if any>
```

Attribute values are XML-escaped. The model can then read the skill's other
files through its read-only access (ADR-016 §4). Skills take no placeholders.

### 7. The API
- `GET /prompt-templates` (sorted by name), `POST /prompt-templates`,
  `PATCH /prompt-templates/{id}`, `DELETE /prompt-templates/{id}`. Each
  response carries the derived `argument_hint`.
- `GET /commands`: the composer's menu, templates then skills, each with
  `name`, `description`, `kind` (`template` | `skill`) and `argument_hint`.
  A broken skill folder leaves skills out; templates still list.
- `POST /commands/expand`: §5. 404 for an unknown command, 422 for missing
  arguments, a body that's too big, or text that isn't a command.

### 8. The web app
- **Composer menu.** Typing `/` as the first character opens a list above the
  input, filtered as the name is typed (names that start with it first). ↑/↓
  move, Enter or Tab picks (it fills `/name ` and keeps typing going), Escape
  closes; the mouse works too. It shows a loading row, an empty state that
  links to the templates page, and an error row with Retry. It closes once a
  space is typed after the name.
- **Sending.** While the command expands, the send button shows a spinner and
  sending is paused. A refused command shows its reason under the input, with
  the text kept; editing the text clears it.
- **A Prompt templates page** (`/templates`, "Templates" in the sidebar): a
  list with each command, its hint and description; a form to create and edit
  with live validation and a syntax cheat sheet; delete with a confirm step;
  designed loading, empty and error states.

## Alternatives considered
- **Templates as files in the workspace (pi, opencode).** Fits a local tool
  with one project; here a sandbox may be asleep, and a template would follow
  the session's folder rather than the person. Can be added later beside the
  rows.
- **Both rows and files.** Two sources and precedence rules before anyone has
  asked for the second.
- **Expand in the browser.** No extra request, but the rules would live in
  TypeScript with no tests, and skills would need their whole `SKILL.md`
  shipped to the browser.
- **Expand inside the prompt route.** No extra request, but it changes the
  shared send path (`sessions.py`, and `runs.py` for steering) that four other
  features are editing at the same time, and a refusal would arrive mid-send.
- **Missing arguments become empty strings (pi, opencode).** Simpler, but sends
  a broken prompt the user pays for.
- **Pass unknown `/names` through as text (pi).** Silent typos; refused here
  with an escape hatch (a leading space).

## Consequences
- A new table and migration, a new module (`agent/prompt_templates.py`, the
  pure parsing and expansion) and a new route module
  (`api/prompt_templates.py`).
- The transcript shows the expanded prompt; there's no record of the typed
  `/name args` beyond what the expansion contains.
- Not built: built-in commands (`/compact`, `/model`), shell snippets and
  per-command model or agent (opencode), argument slices `${@:N:L}`, project
  templates from the workspace, sharing templates between users.
