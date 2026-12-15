# ADR-064 — `@` mentions (files, skills, agents) and the session Context panel

- **Status:** Accepted (built 2026-12-16)
- **Date:** 2026-12-16
- **Deciders:** project owner

## Context
P1 of the CompanyOS gap plan. Two gaps:

1. The user can't point the agent at something. To say "use `notes/plan.md`" they type the path and hope the agent
   reads it; to use a skill they type `/skill:name` (ADR-044); a custom agent (ADR-059) can only be picked before the
   chat's first message.
2. The user can't see what the chat put in front of the model: how full the window is, which files were read or
   written, which tools ran how often, which skills were loaded, what was shown. Activity (a timeline) and Files
   (ADR-058, the workspace) each show a slice.

Constraints from earlier decisions:

- Paths are checked against the workspace root; the API never wakes a sleeping sandbox on its own (ADR-058).
- A custom agent's allow-lists are enforced on the server, in the run (ADR-059 §3); a chat keeps its agent after its
  first message (ADR-059 §2); a deleted agent never widens a chat.
- A subagent gets at most its parent's tools and runs in its parent's workspace (ADR-052); ADR-059 §7 listed
  "agents as subagent targets" as not built.
- The transcript is what the model reads, and a prompt cached at the provider stays valid only if old messages
  never change (ADR-053).

How the reference designs do it:

- **opencode**: an `@file` becomes a file part whose contents the server reads when the prompt is sent and adds as
  synthetic text ("Called the Read tool with …"), so the transcript keeps what was read then. An `@agent` adds an
  agent part plus a synthetic instruction to call the `task` tool with that subagent: the model makes the hand-off.
- **CompanyOS** (design only, Elastic License): the composer's mention sources (`drive-mentions.ts`) feed a picker;
  the session panel has a *Context* card ("what the agent looked at": sources, files read, one aggregated Tools
  row, `context-card.tsx`), an *Outputs* card, and a context meter of the last reply's measured tokens against the
  model's window, red from 85% (`context-meter.tsx`). All of it is derived from the session's messages.

## Decision

### 1. A mention is resolved when the prompt is sent, and saved in it
`POST /sessions/{id}/messages` takes `mentions: [{kind: "file", path} | {kind: "skill", name} | {kind: "agent", id}]`
(at most 10). The route resolves them in `mentions.py` (`resolve_mentions`, ports for the workspace, the skills
shelf and the agent lookup) before it queues the run, and the user message gets one `MentionContent` block per
distinct mention after its text: `{type: "mention", kind, name, text, agent_id?, size?, attached}`. `text` is what
the model reads; `convert_to_llm` swaps each block for a text block (`as_model_text`), compaction counts it, export
shows only its name.

- **File:** read through the files panel's `SessionFiles` (`clean_path`, then the workspace's own check, symlinks
  included). Text is attached fenced in `<mentioned_file path size>`, at most **50,000 characters** (the cut is
  noted with the full length, "read the rest with your tools"); all files of one prompt share **120,000**. A binary
  file, one over **1 MB** (refused from its size, never read), or one past the shared budget is only *named*
  (`attached: "reference"`) with why, so the model can open it itself. A closing tag inside the file is defused.
- **Skill:** the same `<skill>` block `/skill:` expands to (ADR-044), at the location the run's tools reach it (in
  a sandbox, its copy). Only a skill the chat's agent allows.
- **Agent:** a note asking the model to call `subagent` with `agent="<name>"`; see §2.

Why resolve at send time and not in the run: a bad mention is then a clear 4xx before anything is saved or queued
(the composer gets the text and chips back), the transcript holds exactly what the model read (a later edit or
delete of the file doesn't rewrite history, and the prompt cache stays valid), and the worker needs no new step.

### 2. `@agent` hands the turn over as a subagent of that agent
The `subagent` tool gains `agent: str | None`. With it, the child runs **as that agent**: its instructions (plus the
subagent note) and default model, `agent_id` set so the worker applies its `AgentPolicy`. The child stores the
parent's tools (ADR-052), and the policy intersects them with the agent's, so a hand-off never gives more than both
the chat and the agent allow. The tool accepts only an agent the user `@`-mentioned in this chat (looked up from the
transcript's mention blocks by name, then loaded by id and owner); the model can't pick the user's agents on its own.

Why a subagent and not switching the chat's agent for the turn: ADR-059 keeps one agent per chat so the header,
the allow-lists and the transcript never disagree. A per-turn switch would mix two agents' instructions and tools
in one transcript, and a narrow chat could gain a wide agent's tools mid-conversation. A subagent keeps each agent
in its own session and its own limits, reuses the child UI, approvals and stop (ADR-052), and finishes ADR-059 §7's
"agents as subagent targets". The model makes the call (as opencode does) rather than the server faking one: a
synthetic tool call would need an invented assistant message, and the model can write the task with the context.

### 3. What is refused, and how
| Case | Status | Message names |
| --- | --- | --- |
| Absolute path, `..`, backslash, NUL, symlink out | 400 | the path |
| File gone, a folder, no workspace yet | 422 | the path |
| Skill not on the shelf, or unreadable | 422 | the skill |
| Agent missing, deleted or another user's (same answer) | 422 | — |
| Skill the chat's agent doesn't allow | 403 | the agent and its skills |
| Agent hand-off from a chat whose agent lacks `subagent`, from a subagent's chat, or to the chat's own agent | 403 | the agent |
| Sandbox asleep | 409 | "Wake it in Files" (never woken here) |
| More than 10 mentions, skill over 60,000 characters | 422 | the limit |
| Workspace failed | 502 | the error |

An edit-and-resend (branch, ADR-054) refuses mentions: the new chat's files aren't copied yet.

### 4. The `@` picker
`@` after a space or at the start opens a keyboard-driven menu (↑↓, Enter/Tab, Esc) in three groups:
**Files** (`GET /sessions/{id}/files/search?q=`: `rg --files` over the workspace, `.gitignore` respected, at most
20,000 paths read and 50 returned, name matches first; asleep and empty say so and never wake), **Skills** and
**Agents**. A row the chat can't use (a skill its agent lacks, a hand-off it can't make, its own agent) stays listed,
locked, with the reason written in the row. A pick leaves `@name` in the text and a chip above the input; deleting
either drops the mention. A refused send puts the text and chips back. Sent prompts show their mentions as chips
whose tooltip says what the model got (attached, cut, named only, skill loaded, handed to the agent).

### 5. The Context panel
A **Context** button (gauge icon) joins Files, Terminal and Activity in the chat header: icon-only like them, and
its tooltip says how full the window is. The panel (20rem, 22rem from `xl`) shows, from the transcript the chat
already holds (saved plus live events), so it needs no route and updates with every event:

- **Context window:** a meter of tokens vs the model's `context_length` from the catalog. Tokens are the last good
  reply's reported input + output plus an estimate (characters ÷ 4) of what came after, over what the model reads
  after compaction, as `context_tokens` counts on the server (ADR-009). Red from 85%, with a pointer to Compact.
  States: empty, catalog loading, catalog error with Retry, unknown window (tokens only).
- **Outputs:** the files `show_file` showed (ADR-056); a click scrolls to the card.
- **Files:** what `read`, `write` and `edit` touched and what the user mentioned, with counts; a click opens it in
  the Files panel.
- **Tools:** each tool with its call count, failures and a spinner while one runs.
- **Skills:** mentioned, run as `/skill:`, or loaded by the agent reading a `SKILL.md`.

Each section has a designed empty line saying what will show there; the panel shows skeletons while the chat loads.

## Alternatives considered
- **Resolve mentions in the run** (store only `{kind, path}`) — no read in the request, but a missing file would fail
  mid-run instead of as a 4xx, a sandbox would be woken by the run anyway, and the model would read different bytes
  on every rerun, breaking the prompt cache.
- **Mentions as plain text in the prompt** (`<mentioned_file>` inside the text block) — no new block type, but the
  chat would show the whole file in the bubble, titles would include it, and nothing could tell a mention from text.
- **Hand the turn to the agent** (run this one turn under its policy) — see §2: two agents in one transcript and a
  way to widen a narrow chat.
- **A server route for the Context panel** — exact, but a second source of truth that must be pushed live; the
  transcript and the event stream already carry everything.
- **Polling the window size from the provider** — exact for the next request, but costs a call per update; the last
  reply's reported usage is exact up to it.

## Consequences
- `UserContent` has a fourth block type (`mention`); code that walks blocks picks by type (export and compaction now
  handle it). The web API types are regenerated. No migration: mentions live in the messages' JSON.
- A prompt with mentions costs up to ~30k more tokens; the caps keep one prompt from filling the window.
- The `subagent` tool's schema has one more optional field: a few prompt tokens, cached (ADR-053).
- The picker's file search reads up to 20,000 paths per keystroke pause (debounced 150 ms); `shortcut: no index of
  workspace paths; cache one per session if search feels slow on big workspaces`.
- The Context panel's token count before the first reply leaves out the system prompt and tool definitions, and says
  it is an estimate.
