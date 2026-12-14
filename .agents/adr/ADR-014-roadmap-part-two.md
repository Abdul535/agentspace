# ADR-014 — Roadmap part two: safety, reliability and bigger agents

- **Status:** Proposed
- **Date:** 2026-11-20
- **Deciders:** project owner

## Context
ADR-003 lists 25 steps toward pi's loop and tools; 18 are done and step 19 has
its ADR (ADR-013). Its list ends at Phase 5 (tool changes, skills, MCP,
branching). Reading pi again (`../pi-upstream` at `9cd49d2`, 2026-11-16) and
opencode (`../opencode`) shows features ADR-003 never listed:

- **pi's coding agent** (`packages/coding-agent/src/core/`): auto-retry
  (`retry` in `settings-schema.ts`, `auto_retry_*` events in
  `agent-session.ts`), cost on every reply (`cost` in `ai/src/types.ts`,
  `usage-totals.ts`), prompt caching (`cacheRetention`, `cache-stats.ts`),
  context files like `AGENTS.md` (`resource-loader.ts`), project trust
  (`trust-manager.ts`, `docs/security.md`), prompt templates and slash commands
  (`prompt-templates.ts`, `slash-commands.ts`), session export
  (`session-export.ts`, `export-html/`), virtual models routed per request
  (`virtual-models.ts`, `docs/virtual-models.md`), nested tool calls
  (`nested-tool-calls.ts`).
- **New pi packages:** `durable` (runs saved step by step so a crash resumes
  mid-tool, tools that "park" until a person or webhook answers, subagents and
  child tasks, `tool-search`, watches that resume from a position),
  `codemode` (model-written scripts that call tools in a sandbox), `mcp`
  (with OAuth), `telemetry`.
- **opencode** (`packages/core/src/`): `permission.ts` (ask before a tool runs),
  `snapshot.ts` (undo file changes), `model-retry.ts`, `instruction-discovery.ts`,
  `command.ts`, `tool/todowrite.txt`, `websearch.ts`, `tool/html-markdown.ts`,
  `job.ts` (background jobs), `automation.ts` (scheduled runs), `artifact.ts`.

The owner also listed concepts from production agent platforms to cover:
async tasks, event replay without duplicates, runs across servers, sandboxes,
background subagents with fan-in, playbooks, scheduling, provider failover, MCP
authorization, browser automation, observability, multimodal output and a
versioned workspace. They are slotted into the phases below.

ADR-003 also leaves gaps it names but never schedules: bash "needs step 7
(permissions) or a sandbox before anyone else can reach the app", and "the API
has no auth or Host check yet".

## Decision
ADR-003's list continues here, with the same rules: one step per change, read
the named files first, a step that changes the architecture gets its own ADR,
and a step is ticked here with a short "Built as follows" when it lands.
ADR-003 stays as it is for steps 1–25.

### Phase 6 — Safety (before anyone else can reach the app)
26. [x] **Tool approval.** (built, ADR-039) A `before_tool_call` policy that pauses a call and
    asks the user: allow once, allow always for this session, or deny (the model
    gets the reason). An approval card in the chat, an API route to answer it,
    and per-tool rules (`bash` asks, `read` doesn't). The run waits on the
    answer, so it needs background runs (step 13, done).
    *pi:* durable's "Gates before a tool runs" (`durable/README.md`).
    *opencode:* `permission.ts`, `permission/`.
27. [x] **API auth and Host check.** A token on every API call and a Host /
    Origin allowlist, so a page in another tab can't drive the API (DNS
    rebinding, ADR-003 step 3). Not in pi (it is local-only); ours is a server.
28. [x] **Sandbox.** (built, ADR-035) Run tools in an isolated machine (Daytona; see
    `apps/api/scripts/spike_daytona.py`) behind the workspace interface
    (ADR-004), so `bash` no longer runs on the host with the API's permissions.
    Opt-in per session at first.
    *pi:* `docs/containerization.md`, `durable/src/env/`.
29. [x] **Context files.** Read `AGENTS.md` (and `CLAUDE.md`) from the workspace
    into the system prompt's preamble, with a size cap.
    *pi:* `resource-loader.ts`, project trust in `docs/security.md`.
    *opencode:* `instruction-discovery.ts`.
    Built as follows (ADR-041): `agent/context_files.py` reads `AGENTS.md` then
    `CLAUDE.md` from the workspace root through `Workspace`, once per run, within
    32 KiB together (a longer file is cut with a note; binary, invalid UTF-8 or
    unreadable files are skipped with why). They go last in the system prompt, in
    `<project_instructions>`, framed below our rules. A sandboxed session reads
    them only if its sandbox exists (waking it, never creating one). A
    `context_files` event lets the chat say what the agent follows.

### Phase 7 — Reliability and cost
30. [x] **Auto-retry.** Retry a reply that failed for a passing reason (rate
    limit, 5xx, dropped connection) with backoff and a cap, and stream
    `auto_retry_start` / `auto_retry_end` so the UI shows "retrying in 4 s".
    Overflow stays with compaction (ADR-009); other errors stay final.
    *pi:* `retry` settings, `isRetryableAssistantError`, `agent-session.ts`.
    *opencode:* `model-retry.ts`.
    Built as follows (ADR-049): the OpenAI-compatible adapter marks each
    `ErrorEvent` `retryable` (408/409/425/429/5xx, a dropped connection, but not
    a quota 429, a 4xx or a read timeout) and reads `Retry-After`.
    `agent/retry.py`'s `RetryPolicy` (4 tries, 2 s doubling with jitter, 30 s
    per wait, 90 s in all) decides the wait; `ask_model` in the loop saves each
    failed try as a `retried` message (cost kept, never sent to the model),
    streams `auto_retry_start` / `auto_retry_end` and sleeps. Stop cancels the
    wait. The run snapshot carries the pending retry, and the chat shows
    "Retrying in N s (try 2 of 4)", a line per discarded try and a final error
    with a next step. `AGENTSPACE_AUTO_RETRY_MAX_ATTEMPTS=1` turns it off.
31. [ ] **Provider failover.** When retries on one provider run out, try the
    same request on a backup model or provider from a list. Needs step 20 for a
    second provider. *pi:* `model-resolver.ts`. *opencode:* `model-retry.ts`.
32. [x] **Event replay without duplicates.** Number each run event. A client
    that reconnects sends the last number it saw (SSE `Last-Event-ID`) and gets
    only what it missed, never an event twice. Today a reconnect gets a fresh
    snapshot of the reply instead (ADR-007).
    *pi:* durable's "Watching a Conversation" (`from` on a watch).
    Built as follows (ADR-028): ids `<run_id>.<seq>`, the run keeps its last
    10,000 events, `GET .../events` resumes from `Last-Event-ID` or falls back to
    a snapshot, FastAPI's built-in 15 s `: ping`, and the web client reconnects
    by itself with a "Reconnecting…" cue.
33. [x] **Runs across several workers.** Move the run lock and the event fan-out
    out of one process (a DB lock, then a shared stream such as Redis Streams),
    so the API can run with several workers. Deferred by ADR-007; supersedes part
    of it. Needs step 32.
    Built as follows (ADR-029): a `runs` table in Postgres (one running row per
    session, an owner and a 5 s heartbeat; silent for 30 s means interrupted), a
    Redis Stream of events per session whose entry ids are the SSE ids, and a
    control Stream per server for stop, steer and follow-up.
34. [x] **Usage and cost.** Price each reply from the catalog (OpenRouter's
    `pricing`, or its billed cost when sent), save it on `Usage`, and show a
    per-session total in the UI.
    *pi:* `cost` in `ai/src/types.ts`, `usage-totals.ts`.
    Built as follows (ADR-019): the adapter estimates from the catalog price on
    `Context`, then uses OpenRouter's billed `usage.cost` when sent; the chat
    header sums the transcript; Langfuse gets it as `cost_details`.
35. [x] **Observability.** A trace per run: each model call (model, tokens,
    cost, latency) and each tool call, viewable later, with an optional export
    to a tracing tool such as Langfuse. Needs step 34.
    *pi:* `packages/telemetry`, `core/telemetry.ts`.
    Built as follows (ADR-018), before step 34 at the owner's choice:
    - `agentspace/tracing.py` turns the loop's events into one Langfuse trace per
      run: `model` generations (tokens, time to first token, input and output),
      tool observations, compaction spans, all under a `run` root grouped by
      session. Fed from `RunManager.drive`'s `emit`; the loop is unchanged.
    - Off unless `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set; tracing
      errors are logged, never raised. Step 34 (ADR-019) now sends our cost.
36. [x] **Prompt caching.** Mark the stable start of the request (system prompt,
    tools, older turns) as cacheable, and count cache reads/writes in `Usage`.
    No longer needs step 20: OpenRouter stays the only provider, so caching goes
    through the OpenAI-compatible adapter (ADR-053).
    *pi:* `cacheRetention` and `sessionId` in `ai/src/types.ts`, `cache-stats.ts`.
    Built as follows (ADR-053): `ai/providers/prompt_cache.py` puts `cache_control`
    on the last tool, the system prompt and the newest message with text for
    `anthropic/` models (3 of Anthropic's 4); other models cache by themselves and
    are sent unmarked. `Usage.cache_read`/`cache_write` count inside `input`; the
    catalog's cache prices price them, and `Cost.cache_saved` feeds the chat header's
    cost tooltip. MCP tools are now listed in the configs' order so the prefix is the
    same on every worker. `AGENTSPACE_PROMPT_CACHING=false` turns the markers off.

### Phase 8 — Everyday features
37. [x] **Prompt templates and slash commands.** (built, ADR-044) Saved prompts the user types as
    `/name args` in the input box, expanded before they become a user message.
    Skills (step 23) can show up here too.
    *pi:* `prompt-templates.ts`, `slash-commands.ts`. *opencode:* `command.ts`.
    Built as follows (ADR-044): a `prompt_templates` table per user (name unique per
    user, at most 100, bodies up to 10,000 characters; the create locks the user's row
    so two at once can't pass the limit). `$1`, `$ARGUMENTS`, `${2:-default}` and `\$`;
    a missing argument without a default refuses the command with its usage instead of
    sending a half-filled prompt. `POST /commands/expand` turns `/name args` or
    `/skill:<name> args` into the prompt on the server (`agent/prompt_templates.py`), and
    the browser sends the result through the usual prompt, steer or follow-up route, so
    the send path is unchanged. An unknown `/name` is refused (a leading space sends it as
    text). A keyboard-driven `/` menu in the composer lists templates then skills, a
    Templates page creates, edits and deletes them, and the chat folds a skill command
    into a "Skill: <name>" block.
38. [x] **Undo file changes.** (built, ADR-050) Snapshot the workspace before each turn's writes
    and let the user roll a turn back. *opencode:* `snapshot.ts`. pi has no
    equivalent.
    Built as follows (ADR-050): `workspace/snapshots.py` keeps a shadow git repo
    outside the workspace (next to it locally, in the sandbox's home for a
    sandbox) and drives it through `Workspace.exec`, so both backends work and the
    user's own `.git` is never touched. The first non-read-only tool call of a run
    captures "before"; the run's end captures "after" (`undo/turns.py`), with
    `.gitignore`, `.git`, `node_modules`, files over 10 MiB and workspaces over
    20,000 files or 200 MiB left out or marked unavailable with why. Undo is a run
    kind (`undo`) queued like any other run, so it never races the agent; undoing
    a turn also undoes the turns after it. The model gets a note listing the files
    put back before its next prompt. Each turn in the chat has an "Undo file
    changes" control with a confirm that lists the files.
39. [ ] **Versioned workspace.** Keep every snapshot as a history of the
    workspace's files: browse, diff and restore any version, and give each
    branch (step 25) its own line of versions. Builds on step 38.
40. [x] **Todo tool.** (built, ADR-042) The model keeps a short task list the UI shows next to the
    chat, for long jobs. *opencode:* `tool/todowrite.txt`.
    Built as follows: a `todo` tool (`tools/todo.py`) that takes the whole list each call
    (at most 20 items of 200 characters, status pending/in_progress/completed/cancelled),
    never asks for approval and is in every preset. No table: the list is the
    `details.todos` of the latest successful `todo` result in the transcript, so it
    survives reloads and worker changes and reaches the UI through the result's
    `message_end`. A Tasks panel above the composer (`todo-panel.tsx`, `lib/todos.ts`)
    shows progress, the current task, "Stopped" when no run is going, and a warning
    when the last update was refused.
41. [x] **Web fetch and search tools.** (built, ADR-045) Fetch a URL as Markdown, and search the
    web. Opt-in like `bash`, since they reach the network.
    *opencode:* `websearch.ts`, `tool/html-markdown.ts`.
    Built as follows (ADR-045): `web_fetch` (`tools/web_fetch.py`) runs on our server through
    the ADR-036 address guard, every redirect checked again; at most 5 MB in 30 s, HTML turned
    into Markdown (`tools/html_markdown.py`, BeautifulSoup + markdownify), text and JSON as they
    are, binary refused, and over 50 KB saved whole in `.agentspace/web/`. It asks the user
    before each call. `web_search` (`tools/web_search.py`) calls Tavily with the user's own key,
    saved on the API keys page as an optional key; without one it says where to add it. Both
    need `AGENTSPACE_ENABLE_WEB_TOOLS` and are in the `all` preset only.
42. [ ] **Browser automation.** A tool that drives a real browser (open, click,
    type, read, screenshot) inside the sandbox. Needs step 28.
43. [x] **Multimodal output.** (built, ADR-056) Tools and the model can return files and images
    the chat shows and the user can download (charts, slides, generated images),
    not only text. Builds on step 21 (images in).
    *pi:* `ai/src/images.ts`, `durable/src/images/`. *opencode:* `artifact.ts`.
    Built as follows (ADR-056): every run gets `show_file(path)` (`tools/show_file.py`), which
    copies a workspace file (at most 25 MB, refused from its size before reading; 200 MB per chat,
    checked under a lock) into `output_files` and returns a `FileContent` block (`id`, name,
    type, size, preview). The type comes from the bytes (`outputs/sniff.py`), never the name.
    `GET /outputs/{id}` serves it to its owner only (another user's is a 404) as an attachment with
    `nosniff`, a `sandbox` CSP and `no-store`. Later edits, deletes, undo and branches never change
    an output; the model is told in words and never sent the bytes. Export notes outputs in
    Markdown and embeds shown images in HTML. The chat shows an output card under the call:
    images and SVG through `<img>`, PDF in the browser viewer, HTML in an `<iframe sandbox="">`,
    CSV as a table, Markdown rendered, with Open full size, Download, and designed loading,
    error, too-big and "no longer exists" states. Images from image-generation models are not built.
44. [x] **Session export.** (built, ADR-043) Download a session as Markdown or HTML.
    *pi:* `session-export.ts`, `export-html/`.
    Built as follows (ADR-043): `GET /sessions/{id}/export?format=markdown|html`
    renders the saved transcript on the server (`session/export.py`), with tool
    output cut at 20,000 characters, images embedded in HTML up to 20 MB (a note
    in Markdown) and the file stopped at 50 MB. The HTML runs no script: every
    string is escaped and a CSP blocks the rest. Mid-run it says the reply in
    progress is missing. An Export button in the chat header, with a tooltip,
    loading and error states.
45. [x] **Scheduled runs.** (built, ADR-046) Start a prompt on a session on a timer ("every
    morning, check X"), with a list of schedules and their past runs.
    *opencode:* `automation.ts`, `automation/`.
    Built as follows (ADR-046): a `schedules` row per schedule (an interval in minutes, or a
    5-field cron in an IANA time zone, at most every 5 minutes, 20 per user) and a
    `schedule_fires` row per due time. Every worker runs a `Scheduler` (`schedules/scheduler.py`)
    that ticks every 15 s: it claims due rows with `FOR UPDATE SKIP LOCKED`, moves
    `next_fire_at` on and records the fire in one transaction (a unique `(schedule_id, due_at)`
    backs "once"), then queues the prompt with the ordinary `RunManager.enqueue`. Missed times
    fire once, marked late; a busy session or a full cap skips; 3 failures in a row (no key,
    runs ending in error) pause it with the reason; an archived session pauses it at once. A
    Schedules page lists each one with its next run and last result, pause/resume, delete and
    its past runs, each linking to the session.

### Phase 9 — Bigger agents
46. [x] **Async tasks.** A tool can start slow work (a long `bash` command, a
    subagent) in the background and return at once with a task id. The model
    keeps working and gets the result as a follow-up message (step 14) when it
    finishes; it can also check or stop the task.
    *pi:* durable's "Tools that park". *opencode:* `job.ts`, `job/`.
    *Built as follows (ADR-055):* `bash` (`background: true`) and `subagent`
    (`background: true`) hand their work to `tasks/manager.py`'s `TaskManager`,
    which saves a `tasks` row (running, owner, heartbeat, output tail) and
    returns a `task_…` id at once; the `task` tool lists, checks or stops them.
    When a task ends, its result is saved as a `task_result` message: a run in
    progress picks it up at its next steering or follow-up poll, otherwise the
    manager starts a run for it. Only the session's run-slot holder saves
    results, so each is delivered exactly once. A task the user stops starts no
    run; its result joins the next one. Tasks are capped per session and per
    user, time out, cap their output, and a dead server's tasks are swept as
    interrupted and reported. The chat shows a live "Background" panel (status,
    elapsed time, output tail, Stop) and a marker where each result went in.
47. [x] **Subagents.** A tool that starts a child session on a task (its own
    model and tool set) and returns the child's answer; stopping the parent stops
    the child. *pi:* durable's "Abort and Subagents",
    `test/examples/21-subagent-*.ts`.
    *Built as follows (ADR-052):* `subagents.py` and the `subagent` tool. A child
    is a real session (`parent_session_id`), hidden from the sidebar, with its own
    `runs` row that `RunManager.start_child` claims for the parent's worker in one
    transaction with the session and the task: never queued, so a parent can't
    deadlock waiting for a slot it holds, but it counts against the user's cap
    (at the cap the call fails and the parent goes on). The child shares the
    parent's workspace, gets the parent's tools or a named subset (never
    `subagent`, no MCP), the parent's model or one the call names, 20 turns and
    15 minutes. Stopping the parent stops the child first; stopping the child
    alone hands the parent an error result; a dead worker leaves both
    `interrupted`. Its question for approval shows on the parent's card (answered
    there or in its chat) and marks the parent as waiting in the sidebar. Only
    the last reply goes back, cut to 20,000 characters, with the child's turns
    and cost, which the parent's total includes. The card shows live progress
    (kept in snapshots for reloads) and links to the child's chat, which can be
    watched, answered and stopped but not prompted. Foreground only.
48. [ ] **Nested agents, in full.** Background children (with step 46), several
    children whose answers are gathered into one result (fan-in), choosing what
    context and tools a child inherits, files a child leaves behind as artifacts,
    and opening a child's chat from the parent's call in the UI. Needs step 47.
    *pi:* durable's "Child Tasks", `test/examples/22-subagent-background.ts`.
49. [ ] **Playbooks and skill authoring.** Playbooks: saved multi-step recipes
    a run follows (and can embed in another run). Skills written by chatting
    with the agent, and imported or exported as packages. Needs step 23.
    *pi:* `docs/skills.md`, `docs/packages.md`.
    *Partly built (ADR-057): playbooks.* Skill authoring (a `skill_write` tool
    with preview and approval) and skill import/export as zip packages are
    decided in ADR-057 §8–§9 and come on a follow-up branch.
    *Built as follows (ADR-057):* a `playbooks` row per user (name, inputs,
    1–20 steps, an integer `version`; a stale save gets a 409, a duplicate
    name a 409, someone else's playbook a 404). A step is a prompt (with an
    optional tool limit) or another playbook, embedded by id and flattened at
    start: at most 3 levels deep and 40 steps, and a loop is refused on save
    and on start. `{{name}}` inputs are filled once, at start. A run of kind
    `playbook` sends each step as a `playbook_step` message through the
    loop's follow-up hook when the agent would stop, so `loop.py` is
    unchanged; the transcript is the progress record (`Follower.resume`).
    A failed step, Stop, or a step that uses up its turns stops the playbook;
    Resume picks up from that step, Continue and a typed message never
    advance it. `/playbooks` lists, creates, edits and runs them; the chat's
    **Playbook** button runs one there, with a live progress strip and a
    header on each step.
50. [x] **MCP authorization.** Sign in to MCP servers that need OAuth, store
    their tokens per user, and refresh them. Needs step 24.
    *pi:* `packages/mcp/src/oauth/`, `auth-provider.ts`.
    *Built as follows (ADR-047):* a remote server's 401 marks it "sign-in
    needed"; **Sign in** on `/mcp` discovers its authorization server
    (protected resource + RFC 8414 metadata), registers us dynamically, and
    sends the tab there with PKCE and a `state`; the provider returns to
    `<web>/api/mcp-oauth/callback`, which takes the pending sign-in once (by
    the hash of `state`) and saves the tokens encrypted per user
    (`mcp_oauth`). Runs get a token source (`mcp/sign_in.py`) that refreshes
    60 s ahead or after a 401 under a `FOR UPDATE` row lock, so two workers
    never spend one refresh token; a refused refresh or a revoked token makes
    the server "expired" and the call a "sign in again" tool error. Every
    OAuth request goes through the address guard. Disconnect revokes and
    forgets. Not built: pasted client ids, step-up scopes.
51. [x] **Tool search.** (built, ADR-048) Offer large tool sets (MCP, step 24) only on demand: the
    model searches "deferred" tools and loads the ones it needs. Needs step 24.
    *pi:* `durable/src/tool-search/`.
    Built as follows (ADR-048): `agent/tool_search.py`. When a run's MCP tool
    definitions pass `tool_search_threshold_tokens` (10,000), they are deferred
    and the run gets `tool_search` (our own BM25 over names, descriptions and
    schema text); built-in tools are always offered. A found tool is offered from
    the next call on, through a new `LoopConfig.get_tools` hook. The result's
    `details.loaded` is the record: each run rebuilds the loaded set from the
    whole transcript, so resume and compaction keep it (a minimal step 22). A call
    to a tool not loaded is refused with how to load it; a loaded MCP tool still
    asks for approval. The system prompt never lists loaded tools, and loads only
    append to the tool list, to stay cache-friendly. The chat's `tool_search`
    card shows the query and how many tools it loaded.
52. [ ] **Virtual models.** A named model that picks a real one per request
    (cheap for simple turns, strong for hard ones). Needs step 19, which was
    skipped: build it first from ADR-013.
    *pi:* `virtual-models.ts`, `docs/virtual-models.md`.
53. [ ] **Code mode.** One tool that runs a model-written script in a sandbox,
    where the script calls our tools; only its output goes back to the model.
    Needs step 28 and nested tool calls.
    *pi:* `packages/codemode`, `nested-tool-calls.ts`.
54. [ ] **Durable runs.** Save each step before it runs so a crash resumes
    mid-tool, with checkpoints, and let a tool wait hours for a webhook or a
    person without holding a process (a workflow engine such as Restate is one
    way). Would supersede parts of ADR-007 and step 15's "the user decides".
    *pi:* `packages/durable` (whole package; read its README first).

## Alternatives considered
- **Edit ADR-003's list** — one list in one place, but ADR-003 is accepted and
  the rules say to extend or supersede, not rewrite. Its own steps and ticks are
  unchanged, so a second list that continues the numbering is enough.
- **Copy every pi feature** — pi also has a TUI, themes, keybindings, RPC mode,
  npm extension packages and telemetry exporters. Those belong to a terminal
  app; ours is a web app with its own UI. Left out.
- **Put safety last, as features** — steps 26–28 come first because bash, web
  fetch, browsers and subagents are unsafe to expose without them.
- **A separate phase for the owner's concepts** — keeps them visible as a set,
  but splits related work (failover next to retry, async tasks next to
  subagents). Slotted into the matching phases instead.

## Consequences
- The numbering continues from 26, so "step N" is unique across ADR-003 and this
  ADR.
- Steps 19 and 20 (ADR-003) were skipped; 31 and 52 need them built
  first. 36 no longer does: it was built on OpenRouter (ADR-053).
- Order to keep: 26–27 before the app is reachable by anyone else; 31
  after 20; 33 after 32; 35 after 34; 39 after 38; 42 and 53 after 28; 48 after
  46 and 47; 49 after 23; 50 and 51 after 24; 52 after 19; 54 is last because it
  changes how runs are stored.
- Steps 26, 28, 33, 46, 47 and 54 each change the architecture and will need
  their own ADR when built.
