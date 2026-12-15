# ADR-063 — Composer controls, and a "Full access" approval mode

- **Status:** Accepted (built 2026-12-16)
- **Date:** 2026-12-16
- **Deciders:** project owner

## Context
The chat header held about ten controls: model, thinking, cost, the "always allowed" shield (ADR-039), export,
playbook, compact, and the files, terminal and activity toggles. Settings that change the *next message* (model,
thinking, approvals) sat far from where the user types it, and the shield only showed up once a tool had been
allowed, so a user could not see how much the agent may do on its own.

How the reference designs do it:

- **opencode** (`packages/app/src/composer`, `providers/models/details.tsx`): the model is a chip on the composer;
  hovering a model shows its provider, context size, inputs and whether it reasons.
- **OpenMausBot** (`src/components/model-picker-reasoning.ts`, `ApprovalModeSelector.tsx`): the thinking level is a
  row inside the model menu, and an approval-mode chip on the composer offers Ask / Auto-accept edits / Full access,
  each with a one-line description; full access is marked as elevated risk.

ADR-039 asks before `bash`, `web_fetch` and MCP tools, and never before file tools (undo, ADR-050, is their safety
net). It has per-tool "always allow" but no way to stop asking altogether.

## Decision
1. **Controls on the message box.** The model picker and the thinking level become one control under the input,
   reading "Sonnet 4.5 · High". Its menu lists models with what each can do (sees images, can think) and its price,
   and a five-step thinking row below the list. An approval control sits next to it. Both are locked mid-run (the
   API refuses changes then, as before) and say why in a tooltip. A subagent's header still shows the model it ran
   with, read-only.
2. **Approval mode on the session.** `sessions.approval_mode` is `ask` (default, ADR-039 unchanged) or `full`:
   - `full`: the run's `ApprovalGate` asks for nothing, so no call waits for the user.
   - It is set with `PATCH /sessions/{id}` (`approval_mode`), refused mid-run like the other settings, and a real
     switch leaves a notice in the transcript ("Switched approvals from Ask first to Full access"), so a later
     reader sees when the agent stopped asking.
   - A subagent inherits its parent's mode, as it inherits "always allow".
   - A check constraint keeps the column to the two known values.
3. **No "Auto-accept edits" mode.** File edits never ask here already, so that mode would change nothing.
4. The "always allowed" list moves into the approval control's menu, each tool still with "Ask again". Under full
   access the list is kept but moot, and the menu says so.

## Alternatives considered
- **Keep everything in the header:** no new code, but the header stays crowded and the next-message settings stay
  far from the input.
- **Full access as a wildcard in `allowed_tools` (`["*"]`):** no migration, but one list would mean two things, and
  "Ask again" on `*` would read oddly. A separate column says what it is.
- **Full access as a user-wide setting:** fewer clicks, but a risky default that follows the user into every chat.
  Per chat keeps the risk where the user chose it.
- **Confirm dialog before full access:** safer against a misclick, but the choice is one click to undo, is shown
  in red on the message box, and leaves a notice in the transcript.

## Consequences
- A migration adds `sessions.approval_mode` with a server default, so old code can still insert during a deploy.
- `SessionPublic` and `SessionUpdate` gain `approval_mode`; the web API types are regenerated.
- With full access a run never waits on the user, so it never holds a worker slot waiting for an answer (ADR-039 §4).
- Later steps on the same plan: a context-fill ring and cost popover in the header, one side panel with tabs for
  activity, files, terminal and preview, and a compact/detailed transcript toggle.
