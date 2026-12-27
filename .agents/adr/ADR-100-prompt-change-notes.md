# ADR-100 — What changed in an open chat reaches it as a note on the next message

- **Status:** Accepted (built 2026-12-28)
- **Date:** 2026-12-28
- **Deciders:** project owner

## Context
ADR-099 freezes a chat's system prompt so its prompt cache holds. That leaves a chat blind to what changes while it is
open: a memory edited or forgotten on the Memory page, a skill saved or edited (ADR-069), an agent's instructions
edited (ADR-059), an AGENTS.md or CLAUDE.md written (ADR-041). The UI promises skills and agent edits "from the next
message".

Hermes Agent (`../hermes-agent`, read 2026-12-28) keeps its prompt frozen the same way and tells an open chat about
changes with a short note on the next user message, listing only what was added, removed or changed
(`agent/memory_delta.py`, the skills note in `user-guide/features/skills.md`). What the model was told is not stored
separately: it is worked out each turn from the prompt and the transcript, so a resume, an undo or a compaction start
from the truth. Changes the conversation's own agent made with the `memory` tool get no note.

## Decision
1. **What the agent knows is a `PromptState`**, fingerprints of what it was shown: each memory's text by id, each
   listed skill's `<skill>` entry by name, each project file's text by path, and the instructions. The frozen prompt
   keeps the state it was built from, its own `id` and the transcript position it was built `at` (new columns on
   `session_prompts`; `FORMAT` in `prompt_key` makes prompts saved before them build again once).
2. **Known = the prompt's state, then the transcript after it** (`agent/prompt_changes.py`, `known_state`): a note
   for this prompt replaces the state; the agent's own successful `memory` writes update it (a chat memory always,
   a user or project memory only when the prompt shows it), since the tool's result already told the agent.
3. **Now** is read on every run that reuses the frozen prompt: the instructions, the chat's memories plus the picked
   ones still saved (`RunMemory.current`), the skills the prompt would list, and the project files. A run that builds
   the prompt needs no note: the change is in it.
4. **The note** (`PromptChangeMessage`, role `prompt_change`) lists only the differences, each as it reads now: a
   memory with its layer and id, a skill's full `<skill>` entry, a file's full `<file>` block, the instructions
   whole; a removed one is named. It starts "(From the app, not a request.)", like the undo and task notes, says the
   changes are already saved and are not to be saved, merged or reworded with a tool (told of an edited memory, the
   model otherwise saved it again "to confirm", in its own words), and escapes text that could close its elements. Its `state` is the agent's knowledge after reading it, and its `text`
   is saved, so later requests send the same bytes even if the wording code changes.
5. **Where the model reads it:** `convert_to_llm` appends it to the user message it follows (as one more text part
   when that message has images), so the model reads it as context for that message, not as a turn of its own; with
   no user message before it (a Continue run), it is a user message by itself.
6. **The chat shows it** as a divider, "Told the agent about N changes", that folds open to the list
   (`prompt-change-cue.tsx`), so the person knows what the agent now works from. Exports print one line.
7. **Never fails the run.** Reading what changed is skipped on an error, with a log; nothing was noted, so the next
   run tries again.
8. **Evals:** a step of a multi-step task can carry `setup/skills/` and `setup/memories.txt` (add, or `old => new`
   to edit), saved just before that step while the chat is open. `skill-saved-mid-chat` failed with notes off and
   passed with them on; `memory-edited-mid-chat` failed 3/3 (a second `memory` save) until the note said the change
   is already saved, then passed 5/5.

## Alternatives considered
- **Rebuild the prompt when something changed** — the pre-ADR-099 behaviour: always correct, but each change makes
  the provider re-read the whole chat at full price, the cost this rule exists to avoid.
- **Keep what the agent knows on the `session_prompts` row** — no transcript walk, but an undone note would leave the
  row saying the agent knows what it no longer read.
- **Put the note before the user's message** — reads like Hermes' order, but the API saves the user's message when
  it queues the run, before the run can see what changed, and inserting before it would rewrite saved positions.
- **A note for new user and project memories too** — the chat's pick is made once by relevance (ADR-065); new
  memories reach new chats, and the open chat at its next rebuild.

## Consequences
- An open chat keeps its prompt cache and still works from the latest memories, skills, files and instructions.
- A run that reuses the prompt reads memories and project files again, as every run did before ADR-099; only the
  note, a few lines, is new in the request.
- A change shows in an open chat only once the user sends a message; a run already going keeps what it read.
- A new kind of thing in the system prompt must join `PromptInputs` and `prompt_change_note`, or changes to it stay
  invisible to open chats.
