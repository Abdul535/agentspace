# ADR-059 — Custom agents: saved instructions and least-privilege allow-lists, picked per chat

- **Status:** Accepted; §2 superseded in part by ADR-099 (an edit to the instructions alone reaches an open chat at its prompt's next rebuild)
- **Date:** 2026-12-15
- **Deciders:** project owner (prediction step dropped by the owner)

## Context
P1 of the CompanyOS gap plan (`companyos-gap-plan.md`): a user saves their own agents (a name, a one-line
description, instructions, a default model, and which tools, skills and MCP servers it may use), and picks one when
a chat starts. ADR-058 is left free for the roadmap document that plan becomes.

What already decides what a run can do: a session stores its own `system_prompt`, `tools` (built-in names) and
`model` (ADR-005, ADR-013); every skill in the shared folder is listed (ADR-016); every enabled MCP server of the
user joins any session with a write tool (ADR-017); risky calls ask first (ADR-039); MCP tools can wait behind
`tool_search` (ADR-048); a subagent gets at most its parent's tools (ADR-052); a playbook step may narrow the tools
for that step and refuses the rest with a reason the model reads (ADR-057 §2).

How the reference designs do it:

- **pi** has no saved agents in the app. Its subagent example (`examples/extensions/subagent/agents/*.md`) is a
  Markdown file per agent: frontmatter `name`, `description`, `tools: read, grep`, `model`, and the body is the
  system prompt. A missing `tools` means all of them.
- **opencode** (`packages/schema/src/config/agent.ts`): an agent is config (`system`, `description`, `model`,
  `mode: primary | subagent`, `permissions`). When it builds a run's tools, a tool its rules deny for every
  resource is left out of the set the model sees (`tool.ts`, `whollyDisabled`), and skills are filtered by the same
  rules (`skill.ts`). Calls that slip through still pass the permission check at execution.
- **CompanyOS** (design only): agents live in `kortix.yaml`; the "New agent" modal
  (`packages/ui/src/customize/agents/create-agent-modal.tsx`) has three starts, *describe it* (its own agent drafts
  the instructions and grants only the access the work needs), *start blank* (written with `tools: none`: deny by
  default) and *duplicate*. A grant can never add what the writer doesn't hold (`iam/agent-grant-ceiling.ts`).

## Decision

### 1. An agent is a per-user row
An `agents` table: `id`, `user_id` (FK, cascade), `name`, `description`, `instructions`, `model`, `tools`,
`skills`, `mcp_servers` (JSONB lists), `version`, `created_at`, `updated_at`; `UNIQUE (user_id, name)`.

- **Name** 1–60 characters, trimmed, unique per user (a 409 names the clash). **Description** at most 200, one line.
  **Instructions** 1–20,000: they are the agent's system prompt preamble; an agent with none has no point.
  **Model** 1–200, the default for its new chats.
- **Tools** are names from the grantable list: every built-in tool, `subagent` and `show_file`. Two helpers come
  with what they serve and are never listed: `task` with `bash` or `subagent` (ADR-055), `tool_search` with MCP
  (ADR-048). An unknown name is a 422 that names it.
- **Skills** are skill names; an unknown one is a 422 on save. A skill removed from the folder later just drops out.
- **MCP servers** are server ids (a rename never breaks a grant, as playbook embeds use ids). An id that isn't one of
  the caller's servers is the same 422 as a missing one. A deleted server just drops out.
- Lists are explicit: an empty list is *none*. There is no "all" wildcard, so a new tool, skill or server never
  reaches an agent nobody re-checked (least privilege; CompanyOS's deny by default).
- At most 50 agents per user, counted under a lock on the user's row (as playbooks, ADR-057 §1).
- **Versioned:** every save sends the version it edited; the update is conditional on it (`WHERE version = :seen`),
  zero rows is a 409 that says to reload (ADR-057 §1).

The **built-in default agent** is not a row: a chat with no agent runs exactly as before (`settings.default_*`).
`GET /agents/default` describes it, so it can be duplicated into a custom one.

### 2. A chat points at its agent, live
`sessions.agent_id` (FK `ON DELETE SET NULL`, indexed) and `sessions.agent_name`, with a check that an id has a
name. Three states: no agent (both null: the default), an agent (both set), and a **deleted agent** (name only).

- The run reads the agent each time it starts, so an edit (better instructions, one more tool) applies to the
  chat's next run. A run that is already going keeps what it read at its start, like skills (ADR-016) and the
  model (ADR-005).
- The chat's `model` is set from the agent's default when the agent is picked; the model picker then changes the
  chat's model as today. Thinking level, "always allow" and the transcript stay the chat's.
- A rename updates `agent_name` on the agent's chats in the same transaction, so the header never shows an old name.
- **Deleting an agent** never widens a chat: `SET NULL` keeps the name, the API refuses new runs of such a chat
  (409 `agent_deleted`, "start a new chat"), and the worker checks again when it takes a run (a delete can land
  after the queueing), ending it with a message saying why. Undo of file changes still works. Falling back to the
  default agent was rejected: it would silently give a restricted chat every tool.
- **Picking:** the agent is chosen in the composer of a chat that has no messages yet (`PATCH /sessions/{id}` with
  `agent_id`, null for the default). The update is one statement conditional on the transcript being empty, so a
  first message racing the switch can't run under the old agent and be shown under the new one (409). After the
  first message the chat keeps its agent; the header shows it.
- A **branch** (ADR-054) and a **subagent's child** (ADR-052) copy `agent_id` and `agent_name`, so they run under
  the same agent and its limits.

### 3. Enforcement is on the server, in the run
The worker loads the agent with the session and builds an `AgentPolicy` (`agents/policy.py`), one module that
holds every rule. The run recipe asks it four things:

1. **The preamble:** the agent's instructions (a child keeps its stored prompt, which is them plus the subagent note).
2. **The tools:** the session's tools that the agent also allows, built-ins only built when allowed. A top-level
   agent chat stores every tool, so the intersection is the agent's list and an edit that adds a tool applies; a
   child stores its subset (ADR-052), so it never gets more than its parent call gave it.
3. **Skills and servers:** only the allowed skills are listed and readable (their folders are the only read roots,
   ADR-016 §4), and only the allowed MCP servers are connected. A granted server joins even an agent without write
   tools: the grant is the user's explicit choice, where ADR-017's "read-only gets no MCP" guessed for them.
4. **A final filter** over the run's whole tool list (built-ins, `subagent`, `task`, `show_file`, MCP) before the
   tools are offered or the approval gate is built, so anything a later change appends is filtered too.

**The model only sees allowed tools**: the list, the system prompt's `<tools>` section and `tool_search` are all
built from the filtered set. **A call to any other tool fails cleanly**: the loop gets an optional
`LoopConfig.unknown_tool` hook for the error text of a call to a tool the run doesn't have, and the policy answers
`This agent (Researcher) can't use bash. Its tools are: read, grep, web_search.` with `details.refused =
"not_allowed"` so the UI marks it. Disallowed tools are never constructed, so no hook failure can run one.

### 4. "Describe it": an LLM drafts, the user reviews
`POST /agents/draft {description}` (10–2,000 characters) asks the model once, with the user's own key (ADR-026)
and the default model, to fill one `draft_agent` tool call: name, description, instructions, tools, skills and MCP
servers, picked from the lists of what exists (each tool's one-line snippet, each skill's description, each server's
name). The prompt says to pick only what the work needs. The answer is validated at the boundary: unknown tools,
skills and servers are dropped, lengths are cut, and `task`/`tool_search` never appear. Nothing is saved: the form
opens with the draft, marked as drafted, and the user edits and saves it like any agent. A model that answers
without the tool call, is cut off, or fails is a 502 that says to try again or start blank; a missing key is the
usual 409. The call is capped in time (60 s) and output tokens.

### 5. The API
`GET /agents`, `GET /agents/default`, `POST /agents`, `GET /agents/{id}`, `PATCH /agents/{id}` (with `version`),
`DELETE /agents/{id}`, `POST /agents/draft`, `GET /agents/options` (the grantable tools, skills and the caller's MCP
servers, for the form). Another user's agent is the same 404 as a missing one, also when picked for a chat.
`SessionCreate` and `SessionUpdate` take `agent_id`; `SessionPublic` carries `agent_id`, `agent_name` and
`agent_deleted`.

### 6. The UI
- An **Agents** page (sidebar link): the default agent first (read-only, can be duplicated), then the user's agents
  with their access summary; edit, duplicate and delete (confirm says the chats that use it stop).
- **New agent** dialog with three starts: *Describe it* (textarea, then a review form filled by the draft),
  *Start blank* (no access ticked) and *Duplicate an agent* (pick one, the default included; its copy is named
  "… copy").
- The form: name, description, model (the catalog picker), instructions, and checkboxes for tools, skills and MCP
  servers, each with its one-line help. A 409 version conflict says to reload.
- In a chat with no messages, the composer shows an **agent picker**; after the first message it becomes a label.
  The chat header always shows the agent, or "Agent deleted" with a tooltip, and the composer of such a chat is
  replaced by a note with a "New chat" button.

### 7. Not built now
Per-agent thinking level and approval rules (allow/ask/block per tool), agents as subagent targets (`subagent`
naming an agent), tool-level MCP grants, scheduled runs (ADR-046) and playbooks under a chosen agent, sharing agents
between users, and version history (`shortcut:` notes mark each).

## Alternatives considered
- **Snapshot the agent into the chat** — the chat copies instructions and lists when it starts; deleting or editing
  the agent never touches it. Simple, but fixing an agent's instructions never reaches the chats that need the fix,
  and the chat no longer knows which agent it is.
- **`ON DELETE SET NULL` alone** — the chat would fall back to the default agent and quietly gain every tool.
- **Pass every tool to the loop and refuse in `before_tool_call`** (as playbook steps do) — one hook, but a
  disallowed tool is built and one bug away from running; leaving it out is the stronger guarantee.
- **An "all" wildcard for skills and servers** — convenient, but a newly added server would join every such agent
  without anyone choosing it.
- **The draft writes the agent directly** — faster, but the user never sees what access it granted before it can act.

## Consequences
- An `agents` table and two `sessions` columns; old code ignores them, so the API and worker can deploy in any order
  (an old worker would run an agent chat as its stored session, the default agent: deploy the worker with the API).
- Least privilege is enforced in one module, `agents/policy.py`; its tests prove a refused call, a hidden tool, a
  deleted agent and another user's agent.
- The run reads one more row per run.
