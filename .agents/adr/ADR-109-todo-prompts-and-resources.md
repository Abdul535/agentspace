# ADR-109 — The to-do server has prompts and resources for users' own programs

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** project owner

## Context
MCP has three things a server can offer: tools, which the agent calls; resources, data the user attaches to a message;
and prompts, requests the user picks. The to-do server (ADR-107, ADR-108) had only tools. The owner wants the other two
as well, to try them out.

## Decision
- **Two resources, `todos://open` and `todos://done`**: the user's list as `list_todos` gives it, in JSON, at most 100.
  A longer list carries the `next_cursor`, which works in `list_todos`, so the agent can read on.
- **They come from the SDK's `ResourceProvider`**, which gets the request and so knows whose list to read.
- **Three prompts**: `plan_my_day` (optional: how many), `save_open_points` and `tidy_list`. They only say what to do, with
  our tools; they read nothing and hold no to-do's text. None needs an argument, so each works from a plain menu.
- **Key, owner check and limits are the ones the tools have**: they sit in front of the whole server.

## Alternatives considered
- **`@server.resource`** with a fixed address isn't told whose request it answers. With a variable in the address it is,
  but it is then a template, which isn't in the list of resources.
- **A template for one to-do, `todos://todo/{todo_id}`.** Built and removed: Claude Code puts it first in its `@` menu,
  and picking it attaches nothing, as nobody knows the id by heart. `get_todo` does this for the agent.
- **Put the to-dos in the prompt's text.** Saves the agent one call, but they would be old by the next message.

## Consequences
- **agentspace's own agents don't use them**: our MCP client has only tools (ADR-017, step 6, is the plan for resources).
- `ResourceProvider` is marked provisional in the SDK: a new minor version may change it. `uv.lock` pins ours, and the
  tests read both lists over HTTP.
