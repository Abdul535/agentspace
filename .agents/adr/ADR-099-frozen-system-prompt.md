# ADR-099 — A chat's system prompt is built once and frozen

- **Status:** Accepted (built 2026-12-28)
- **Date:** 2026-12-28
- **Deciders:** project owner

## Context
The owner's rule: once a message is sent, nothing before it in the request may change, because a changed prefix
makes the provider bill the whole chat again (ADR-053). Compaction is the one allowed break.

A live check on 2026-12-28 recorded every request of a 12-message Claude Haiku chat through a proxy and compared each
with the one before it. It found two breakers:

1. **Tool-call arguments.** Messages are saved as JSONB, which reorders an object's keys, so a run reloaded on the
   next message sent its earlier tool calls with other bytes. Fixed in the same change:
   `to_wire_messages` sends `json.dumps(arguments, sort_keys=True)`. Prefix breaks went from 5 to 0 and cache reads
   from 96.9% to 98.3% of prompt tokens.
2. **The system prompt was rebuilt on every run** (ADR-016, ADR-041), from memories (ADR-065), skills (ADR-069),
   the project's AGENTS.md/CLAUDE.md and the agent's instructions (ADR-059), each read as it is now. Any change to
   one of them, from this chat, another chat, the Memory page or the background curator, changed the prompt and so
   every message after it: the whole chat was re-read at full price. A first message that found no memories even
   searched again on every later message.

Hermes Agent (`../hermes-agent`, read 2026-12-28) treats this as its first rule ("per-conversation prompt caching is
sacred"): it saves the built system prompt on the session row and restores those bytes on every later turn
(`agent/conversation_loop.py`, `_restore_or_build_system_prompt`), rebuilding only after compression or a change
of the tool surface. Memory is a "frozen snapshot" taken at session start; a change made elsewhere reaches an open
chat as a note on the next user message (`agent/memory_delta.py`), as do skill changes.

## Decision
1. **Built once, saved, reused byte for byte.** A run looks for the chat's frozen prompt
   (`agent/frozen_prompt.py`, `frozen_prompt`). If it was built for the run's key it is sent as it is; nothing is
   read for it: no memory search, no context-file read (so no sandbox is woken for it). Otherwise the run builds a
   prompt as before and saves it.
2. **The key** (`prompt_key`) is what already breaks the cache near the start of the request, so a rebuild for it
   costs nothing extra: the model (another model has no cache of this chat), the names of the tools the prompt
   lists (the tool list, sent before the prompt, changed too, and the prompt must not describe tools the model no
   longer has) and the latest compaction summary (the messages were rewritten). Memories, skills, project files and
   an agent's instructions are not in it.
3. **Storage:** a `session_prompts` table, one row per chat (`session_id` primary key, cascading delete), with the
   key, the text and the context-file notes. A table of its own, so listing or reading sessions never reads tens of
   kilobytes of prompt per row. Saved with one upsert on a connection of its own (`session/prompts.py`).
4. **The UI cue stays true.** The row keeps the `ContextFileNote`s of the files in the prompt, and a run that reuses
   it sends them as its `context_files` event, so "following AGENTS.md" names what the agent actually has.
5. **Branches** (ADR-054) copy their source's row. A branch from before a later compaction has another key, so its
   first run builds its own.
6. **Failure is a cache miss, never a failed run.** A load that fails builds a new prompt; a save that fails is
   logged and the next run builds again.
7. **Within a run** nothing changes: a retry after compaction (ADR-009) has a new key, so it builds afresh, and
   picks memories again as ADR-065 already said.

Changes made while a chat is open (an edited or forgotten memory, a new skill, an edited agent, an edited AGENTS.md)
reach a running chat at its next rebuild. Telling the agent about them on the next message, as Hermes does, is
ADR-100.

This supersedes in part ADR-016 and ADR-041 (the prompt is built per run), ADR-059 §2 (an edit to the agent's
instructions alone applies from the chat's next run), ADR-065 §4 (a reused pick shows edits and drops forgotten
memories) and ADR-069 (a saved skill shows from the next message).

## Alternatives considered
- **A column on `sessions`** — one table fewer, but every session read (the chat list pages 50 at a time) would
  load the prompt, tens of kilobytes each.
- **A transcript message holding the prompt** — compaction, branching and undo would handle it like any message,
  but it would stream to the UI over SSE, need a new message type in the API schema, and sit in every transcript
  page read.
- **Freeze only the memory section** — fixes the most frequent breaker, but skills, project files and the agent's
  instructions still break the cache, and each would need its own freezing.
- **Rebuild and compare, keep the old text when the new one differs** — simpler to wire, but still reads memory and
  project files on every run, and has no key to say when a rebuild is due.
- **Rebuild on a deploy that changes `build_system_prompt`** (Hermes' `refresh-prompts` epoch) — open chats would get
  prompt fixes at once, at the cost of one miss per chat per deploy. Left out: a fix reaches a chat at its next
  compaction or in new chats.

## Consequences
- A long chat keeps its prompt cache across messages whatever changes around it; only compaction, a model switch or a
  change of tools rebuilds the prompt.
- A run that reuses the prompt makes no memory query and reads no project files, so it starts a little sooner.
- Until ADR-100, a change made while a chat is open is invisible to that chat until its next rebuild; the UI still
  says "from the next message" for skills and agents, which ADR-100 makes true again.
- Anything added to the system prompt later must be read only inside `build` in `run_recipe.agent`, never outside
  the frozen prompt, or it breaks this rule again.
- A code change to the prompt reaches open chats only at their next rebuild.
