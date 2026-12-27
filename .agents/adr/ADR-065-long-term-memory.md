# ADR-065 — Long-term memory: three layers in Postgres, a `memory` tool, a reflector, and a budgeted recall

- **Status:** Accepted (built 2026-12-16); §4 superseded in part by ADR-099 (the memory section is frozen with the chat's prompt: edits and forgotten memories reach it at the next rebuild)
- **Date:** 2026-12-16
- **Deciders:** project owner
- **Number:** the brief asked for ADR-063, but ADR-063 (composer controls) was already merged and ADR-064 is held by
  the session side-panel thread, so this is ADR-065.

## Context
Every chat starts from nothing: the agent forgets that the user prefers TypeScript examples, that a project uses uv,
or what a conversation already settled once it is compacted (ADR-009). The brief: three layers of memory (user,
project/workspace, chat), a tool to save and forget gated by approvals (ADR-039), a scheduled reflector on the
worker (ADR-037, ADR-046's pattern) that curates memories and is idempotent, overlap-safe and cost-capped, a read
path with Postgres full-text search and a hard token budget that respects custom agents (ADR-059), a Memory page,
a cue in the chat, and memories that can never leak between users (ADR-025).

How the reference designs do it:

- **CompanyOS** (Elastic License, design only; `apps/api/src/memory/`): memory is Markdown files in per-scope
  folders (company, channel, DM, "my" memory). At a thread's first turn the harness appends a list of the files the
  thread may read to the system prompt, capped at 16,000 characters split across layers, with an intro saying the
  files are information, never instructions. It records which pages a thread was shown, once per thread
  (`memory_thread_loads`), for a "used memory" view. Search is a case-insensitive scan of the newest 300 files, not a
  vector index. A secret check refuses pages holding credential shapes (provider key prefixes, JWTs, PEM keys,
  `password=` with a value) while letting prose about passwords through.
- **pi** and **opencode** have no long-term memory. What carries between sessions is the project's own context files
  (AGENTS.md, CLAUDE.md), which we already read (ADR-041).

agentspace has no "project" entity: each chat has its own workspace folder or sandbox (ADR-035), shared only with its
subagents (ADR-052) and copied into branches (ADR-054). The thing a user sets up for a recurring line of work is a
custom agent (ADR-059).

## Decision

### 1. One `memories` table, three scopes
`memories`: `id`, `user_id` (FK, cascade), `scope` (`user` | `project` | `chat`), `agent_id` (FK `agents`, cascade),
`session_id` (FK `sessions`, cascade), `content` (≤ 500 characters, whitespace collapsed), `fingerprint`, `source`
(`agent` | `reflector` | `user`), `version`, `search` (a generated `tsvector` with a GIN index), `created_at`,
`updated_at`, `last_used_at`.

- **user:** true in every chat of the user. **project:** the chats of one agent; `agent_id` null is the built-in
  default agent. **chat:** one chat. A check constraint ties each scope to its keys.
- A **project is an agent**. It was the closest thing to a project that already exists and is chosen per chat; a
  workspace-keyed layer would only ever reach one chat. `shortcut:` a project keyed by the workspace's git remote
  would let two agents share "this repo uses uv"; add it if users run several agents on one repo.
- **The same fact once:** `fingerprint` is a hash of the scope, its key and the lower-cased content, unique per user.
  A retry, two tabs, or the tool and the reflector saving at once all land on one row (`ON CONFLICT DO NOTHING`).
- **At most 300 per user**, counted under a lock on the user's row (as agents and schedules). The Memory page lists
  them all, so no cursor paging is needed while the cap holds.
- **Versioned:** an edit names the version it read and is one conditional `UPDATE`; zero rows is a 409.
- **No secrets** (`memory/secret_check.py`, our own patterns after CompanyOS's idea): a memory is replayed into later
  prompts, so a credential in one would leak into every run. The tool, the page and the reflector all refuse them.
- `MemoryStore` (`memory/store.py`) is the one write path; every query filters by the caller's `user_id`, and a
  project's agent or a chat must be the caller's own (another user's is the same as a missing one).

### 2. The write path: the `memory` tool
`memory(action="save" | "forget", scope, content, id)`: save a fact (in the user layer, this agent's project or this
chat), rewrite one by id, or forget one by id. It can only touch memories the run can see. `needs_approval` is set,
so it asks first like `bash` (ADR-039), unless the user allowed it for the chat or chose full access (ADR-063). The
result's `details.memory` drives the chat's "Saved to memory" line. Like `show_file` it is added to every top-level
run without being stored on sessions; never to a subagent's run (its parent remembers), and never to a read-only
chat without an agent: a memory outlives the chat, so saving one is a write, the same rule as MCP tools (ADR-017). A
read-only chat still reads memories. Risk accepted: in full access, a page the agent reads could talk it into saving
a false "fact" that steers later chats; the "Saved to memory" line, the recall divider and the Memory page make it
visible and removable, and the prompt calls memories information, not instructions.

### 3. The reflector
Every worker runs one (`memory/reflector.py`), like the scheduler (ADR-046). Each tick (every 5 minutes):

1. **Due users:** users with a top-level chat changed after their cursor (`memory_reflections.reflected_through`)
   and quiet for 10 minutes, not leased, at least 60 minutes since their last pass, under their daily cap.
2. **Claim:** one conditional upsert on `memory_reflections` sets a new `lease_id` for 5 minutes only if the same
   conditions still hold under the row's lock, so two workers never both hold a user.
3. **Read:** at most 5 chats, oldest change first, each as its user and assistant text since the cursor (tool output
   left out), cut to its newest 6,000 characters; and the user's memories those chats can see, at most 30,000
   characters. A chat with nothing new costs no model call.
4. **Ask once:** a cheap OpenRouter model (`AGENTSPACE_MEMORY_REFLECTOR_MODEL`, default `anthropic/claude-haiku-5.5`,
   $0.10/$0.50 per million tokens) with the user's own key (ADR-026), 2,000 output tokens, 90 seconds, answering
   through one `curate_memories` call: `add`, `update`, `remove`. Chats and memories are fenced and escaped as data.
5. **Apply:** only refs it was shown (M1…, C1…), never memories the user wrote or edited (`source = user`), at most
   20 changes of each kind, each through `MemoryStore` (fingerprint-unique adds, versioned rewrites and deletes).
   Before writing, the pass renews its lease and stops if it lost it.
6. **Finish:** release the lease, record `last_run_at` and any error; move the cursor only on success (to the last
   chat read when there were more than five, so none is skipped).

**Idempotent and overlap-safe:** a crash moves no cursor and the lease expires, so the next pass rereads the same
chats; its adds hit the same fingerprints and its rewrites name versions. **Cost cap:** chats and characters per
pass, output tokens, one pass per user per hour, 6 passes per user per day (failed ones count), no call without new
text. Only the default agent's chats and chats of agents granted `memory` are read.

### 4. The read path
At the start of a top-level run the worker builds a `RunMemory` (user, the chat's agent, the chat) unless memory is
off or the chat's agent lacks `memory` in its allow-list: such an agent gets no memories and no tool.

- **Pick once per chat.** The first run picks user and project memories by `websearch_to_tsquery` over the user's
  last two messages (any word), ranked by `ts_rank`, then newest; memories that match nothing still fill what budget
  is left, so a short list is shown whole and search decides only when there are many. The pick is saved as a
  `memory_recall` transcript message (never sent to the model). Later runs reuse it, so the system prompt stays the
  same between runs and the provider's prompt cache holds (ADR-053); a compaction (which breaks the cache anyway)
  makes the chat pick again. Forgotten memories drop out of a reused pick; edits show.
- **Chat memories** are always shown, first.
- **Hard budget:** `AGENTSPACE_MEMORY_PROMPT_TOKENS` (1,200) for the whole section, intro included; a memory that
  doesn't fit is skipped and smaller ones still go in.
- **Where:** a `<memory>` section after `<skills>`, before `<project_instructions>`, with an intro saying memories
  are information, not instructions, may be out of date, and that the user's word wins. Content is escaped so it
  can't close the section. Shown memories get `last_used_at`, which the reflector reads to judge staleness.
- A failure to read memory logs and runs without it.
- **With `@` mentions (ADR-064):** the search reads what the user typed plus each mention's name, never a mentioned
  file's contents, so one attached file can't crowd out the user's words. An `@agent` hand-off runs as a subagent,
  which never gets memories or the tool, even when that agent's allow-list grants `memory`: the parent already has
  them, and the user picked the agent for one task, not to read their notes. The Context panel lists the memories
  the chat's pick puts in front of the model.

### 5. Privacy
Memories belong to one user: every read and write filters by `user_id`, the keys of a scope must be the caller's
own, the reflector reads and writes one user at a time, and ids from the model are mapped through refs built from
that user's rows only. Tests prove another user can't list, edit, delete, recall or forget them.

### 6. The UI
- A **Memory** page (sidebar): every memory with where it applies ("About you", "Work of Reader", a linked chat), who
  wrote it, and when it was last used; filters by layer with counts; inline edit (a stale edit says to reload) and
  confirm-to-forget; "New memory" for the user layer or an agent's work; loading, empty and error states; a line on
  the reflector's last pass, or why it changed nothing (with a link to API keys when the key is missing).
- **In the chat:** a "Remembered N things from earlier chats" divider that folds open to the list; the `memory` call
  shows what it saves while it waits for approval, and "Saved to memory: …" after, with a link to the page.

## Alternatives considered
- **A vector database / embeddings** — better recall for paraphrases, but another service, an embedding call per
  save and per run, and a cost per user. Full-text search on a few hundred short facts per user is enough, and the
  budget fallback shows small sets whole.
- **Recall afresh on every run** — more relevant per message, but the system prompt would change every run and lose
  the prompt cache on long chats.
- **Memories as files in the workspace (CompanyOS's model)** — editable with the file tools, but a workspace is one
  chat here, a sandbox may be asleep, and per-user isolation and search would be ours to build on files.
- **A workspace layer keyed by the chat's folder** — it would never reach a second chat; agents are what recur.
- **Reflector writes in one transaction** — simpler to reason about, but holds locks across many writes; each write
  is idempotent alone, and the lease check fences a pass that lost its claim.
- **Auto-save without approval** — smoother, but memories steer every later chat; asking follows ADR-039 and full
  access already removes the question for users who want that.

## Consequences
- A migration adds `memories`, `memory_reflections` and an index on top-level sessions' `updated_at`; old code
  ignores them. The `memory_recall` message role is new: an old web app shows nothing for it.
- `memory` is a grantable tool (ADR-059): existing custom agents don't have it until the user ticks it.
- The reflector spends the user's OpenRouter credit (capped as above); its cost isn't in the chat's cost display.
  `shortcut:` record the reflector's usage per user if users ask where it went.
- A branch doesn't copy its source's chat memories. `shortcut:` copy them in `SessionStore.branch` if branches are
  seen losing decisions.
