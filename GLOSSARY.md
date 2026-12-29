# Glossary

Terms the code and docs use for agentspace's domain.

## Session

One conversation with an agent, with its own computer (sandbox). Code, the database and the API say `session`; the UI
says **chat** ("New chat", "Untitled chat", "this chat"), the word people use for it. Code:
`apps/api/src/agentspace/api/sessions.py`.

## Run recipe

What a run of a given kind does, built from a taken run; driven by the run manager.
The kinds are a continue run (answers the transcript; a new prompt is saved into it first) and a compact run (only
summarizes). Code: `apps/api/src/agentspace/agent/run_recipe.py`.

## Queued run

A run the API has accepted but no worker has taken yet: a `runs` row with status `queued` (ADR-037). It holds its
session's slot and counts against the user's cap; Stop ends it, steer and follow-up add to its transcript.

## Worker

A process (or the API itself, in dev) that takes queued runs oldest first and drives them, up to its concurrency
(ADR-037). Code: `apps/api/src/agentspace/worker.py`; command `agentspace-worker`, locally `pnpm dev:worker`.

## To-do server

Our own MCP server (ADR-107): tools to add, list, read, update and delete the user's saved to-dos (the `todos` table),
let in by a random key. Added on the MCP page as `todos` for the user's agents; the same page makes named keys for their
own coding agents, which come in through its public address (ADR-108). For those programs it also has prompts, requests
picked as slash commands, and resources, the open and the finished list to attach to a message (ADR-109). Not the `todo` tool, which is the agent's plan for
one chat (ADR-042). Code: `apps/api/src/agentspace/todo_mcp/`, locally `pnpm dev:todo-mcp`.

## Subagent

A child session a parent run starts through its `subagent` tool call, to do one self-contained task and hand back only
its final answer (ADR-052). It is a real session (`parent_session_id`) with its own `runs` row, never queued: the
parent's worker drives it inside the call, in the parent's workspace. Hidden from the sidebar; stopping the parent stops
it. Code: `apps/api/src/agentspace/subagents.py`, tool in `apps/api/src/agentspace/tools/subagent.py`.

## Group

A chat with several of the user's agents in it (ADR-110): a session of kind `group`, whose transcript is the shared
conversation. Each agent in it is a **member**, with a **handle** (`@sales-writer`) and a hidden chat of its own, a
session of kind `member`, where it does its work. One message of the user's is one run of the group, a **discussion**:
it gives members a **turn** each until nobody is left to speak (it settles) or a limit is hit (it pauses). Not a subagent, which
answers one tool call and never sees the conversation. Code: `apps/api/src/agentspace/groups/`.

## Eval task

A small job a real user would ask for, as a folder in `apps/api/evals/core/` (ADR-066): the user's message (or
several steps, each a message or an approval answer), a grader that checks the state the agent left behind through
the API, and an oracle script that solves it. Run with `uv run agentspace-evals run`. Code: `apps/api/src/agentspace/evals/`.

## Trial

One run of one eval task, as a fresh user in its own chat on the eval API. It **passes** when every check of every
step is 1, **fails** when the agent got a check wrong, and is **errored** when something else broke (the model call,
the grader, a timeout).

## Oracle

The eval agent that plays a task's `solution/oracle.json` through the real loop instead of calling a model: every task
must pass with it, and `nop` (nobody answers) must fail every one. Together they prove a grader checks what it claims.
