# ADR-048 — Tool search: offer large MCP tool sets on demand

- **Status:** Accepted (built 2026-12-14)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 51. Every run sends the model the full schema of every tool it has
(`loop.py` builds `tool_specs` once per run). Built-in tools are few and small,
but MCP servers (ADR-017, ADR-036) can bring dozens of tools each, with long
descriptions and schemas. A few big servers cost thousands of input tokens on
*every* model call, crowd the context window, and make the model pick worse
(more look-alike tools to choose from).

How the reference designs do it:

- **pi** (`packages/coding-agent/src/extensions/tool-search/tool.ts`, copied in
  `packages/durable/src/tool-search/`): a tool has an *exposure*; `deferred`
  tools are not declared to the model. One `tool_search` tool ranks the deferred
  tools with BM25 over their name, description and schema text, and the matches
  are *activated* (`setActiveTools`): declared from the next model call on.
  Activation is recorded in the transcript like any other tool change, so it
  survives resume, fork and compaction. The tool's description is fixed and
  lists no tools, so it does not change while MCP servers connect.
- **opencode** has no deferred tools: every MCP tool is declared every call.
- **Anthropic's tool search** (API-side, for ideas only): tools marked
  `defer_loading` are not sent; a search tool (regex or BM25) returns
  *references* that the API expands into full definitions inside the messages,
  so the tool list and the cache prefix never change. A call to a deferred tool
  that was never found is an error. Their guidance: worth it from about ten tools
  or ~10k tokens of definitions.

Our constraints:

- **ADR-003 step 22** (changing tools mid-session) was skipped: we never tell the
  model the tool set changed. Loading a tool mid-run changes the set, and the
  next run (a resume, a retry, a run after compaction) must offer it again, or
  the transcript shows calls to a tool the model no longer has.
- **ADR-039**: an MCP tool asks the user before it runs. Loading must not change
  that.
- **Step 50** (MCP OAuth) is changing `mcp/` at the same time, so this step
  touches only how tools are *offered*, not how they connect.
- **Step 36** (prompt caching) comes later; we should not make it harder.

## Decision

### 1. When tools are deferred
Per run, after MCP servers joined: if the deferrable tools' definitions
(name + description + JSON schema, characters ÷ 4 like our other estimates)
add up to more than `tool_search_threshold_tokens` (default **10,000**, an env
setting; 0 defers whenever there is any), *all* deferrable tools are deferred
and the run gets the `tool_search` tool. Below it, nothing changes: every tool is
offered as today and there is no `tool_search`.

Token size, not tool count: one server with five huge schemas costs more than
thirty one-liners. All-or-nothing, not "defer the biggest": the model learns one
rule ("MCP tools: search first").

### 2. Which tools are always loaded
Built-in tools (`read`, `bash`, `edit`, `todo`, …) and `tool_search` itself. Only
tools with a `source` (today: MCP tools, `source` = server name) can be
deferred. `Tool.source` is new; built-ins leave it `None`.

### 3. Search
`tool_search(query, limit=5)` (limit 1–20, query 1–500 characters) ranks the
deferred tools that are not loaded yet with our own BM25, after pi's ranker:
name terms weigh 3× a description mention, a tool matching more query terms
beats one matching fewer, an exact name (or its last `__` part) ranks first.
The text is the description plus the schema's property names and descriptions.
No embeddings. The matches are loaded and the result lists them with their
first description line; no match says how many tools are not loaded and from
which servers, so the model can try other words.

### 4. Loaded for the rest of the session
A load takes effect from the next model call of the run. The `tool_search`
result saves `details.loaded` (the names), and the transcript is the record:
each run rebuilds its loaded set from every successful `tool_search` result in
the session's *full* transcript (compaction keeps the whole transcript and only
changes what the model reads, ADR-009), so a resumed run, a retry after an
overflow and a run after compaction all offer the same tools. No new column, no
migration. This is the minimal step 22 we need: the result message *is* the
"tools changed" record the transcript replays. A loaded tool whose server was
removed since is skipped; a call to it gets the loop's "not found" error.

### 5. A call to a tool that is not loaded
Refused by a `before_tool_call` check, before approval, with a result that says
how to fix it: `Tool X is not loaded yet. Call tool_search with the query "X"
to load it, then call it again.` (An exact name ranks first, so that query
works.) We don't auto-load: the model has not seen the schema, and a refusal
keeps "what the model sees" and "what runs" the same.

### 6. Approval
`ApprovalGate` is built from every tool of the run, deferred ones included, so a
loaded MCP tool still asks (ADR-039). `tool_search` never asks: it only changes
what the model is offered.

### 7. Prompt-cache friendliness
- `tool_search`'s description is fixed and lists no tools.
- The system prompt lists only the always-loaded tools, plus one fixed line
  naming the deferred servers and their tool counts. Loading a tool never
  changes the system prompt; the loaded tool's own definition carries its
  description.
- The offered list is always-loaded tools first, then loaded tools in the order
  they were loaded, so a load only *appends* to the tool list.
- A load still changes the tool list once, which breaks a provider cache that
  starts with the tools. That is one miss per load, against paying for every
  deferred definition on every call. Anthropic's "references inside the
  messages" trick avoids even that, but needs provider support we don't have on
  OpenRouter; step 36 can revisit it.

### Where it lives
`agent/tool_search.py`: the ranker, the `tool_search` tool and `ToolOffer` (a
run's tools split into offered and deferred). The loop gains one optional hook,
`LoopConfig.get_tools`, asked before each model call for the tools to offer;
calls are still looked up in the run's full tool list. The run recipe builds a
`ToolOffer` per run and wires it in.

## Alternatives considered
- **Defer by tool count** (e.g. more than 20 MCP tools) — easy to explain, but
  blind to schema size, which is what costs tokens.
- **Store loaded tools on the session row** — one query to read, but a second
  record that can disagree with the transcript (a failed save, a fork later) and
  a migration while step 50 also edits the MCP area. The transcript already
  holds the facts.
- **Auto-load a deferred tool when the model calls it by name** — saves a turn,
  but runs a call whose schema the model never saw.
- **Embeddings for search** — better on vague queries, but needs a model and an
  index per run. BM25 over names and descriptions works for tool names, which
  are mostly the words the model will use. The ranker is one function, so it can
  be swapped.
- **A full step 22 (system messages announcing tool changes)** — more general,
  but nothing else changes tools mid-session yet.

## Consequences
- A session with big MCP servers sends far fewer tokens per call; the model
  spends one extra turn to search before using an MCP tool the first time.
- The loaded set depends on `tool_search` results in the transcript: anything
  that rewrites or drops old messages (none today) must keep them.
- If the deferral decision flips between runs (servers added or removed), a tool
  the model used earlier without searching may now need a search first; the
  refusal says how.
- `LoopConfig.get_tools` is the seam a future step 22 or code mode (step 53)
  can reuse to change the offered tools mid-run.
