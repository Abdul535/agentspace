# Evals

Small tasks a real user would ask for, each graded on what the agent really changed (ADR-066). Run them before and
after any change to the agent (prompt, tools, model) and put both scores in the PR.

```bash
uv run agentspace-evals run                          # every task in evals/core, the default model
uv run agentspace-evals run --model <openrouter id>  # another model
uv run agentspace-evals run -t file-write-hours      # one task (repeatable)
uv run agentspace-evals run --agent oracle           # the scripted solutions: every task must pass (free)
uv run agentspace-evals run --agent nop              # nobody answers: every task must fail (free)
uv run agentspace-evals run -j 1                     # one trial at a time (default 4 side by side)
```

It needs the local Postgres and Redis (`bash ../../scripts/db.sh --server`) and, for a model, `OPENROUTER_API_KEY` in
`apps/api/.env` with credits on it. Each trial is a fresh user on its own eval API and database (`agentspace_evals`,
or `<own>_evals` after `pnpm db:own`, so a branch's migrations don't break other checkouts' evals; ADR-101); reports, logs and the eval API's `server.log` land in `evals/.runs/<time>-<agent>/`.

A trial **passes** when every step's checks are 1, **fails** when the agent got a check wrong, and is **errored** when
something else broke (the model call failed, a grader crashed, a step ran past its timeout). Errored says nothing
about the agent.

## Writing a task

Start from a mistake you saw the agent make, or from a feature you just built. One folder per task:

```
evals/core/<task-name>/
  task.toml
  instruction.md          the user's message
  tests/test.py           the grader
  solution/oracle.json    the scripted model's replies that solve it
```

A task that needs the user to have skills of their own (ADR-069) puts them in `setup/skills/<name>/SKILL.md`; the
runner saves each one through `POST /skills` before the first step. Files the user already has go in
`setup/workspace/` (e.g. `setup/workspace/old-plan.md`); the runner copies them into the first chat's workspace
before the first step. That needs the `local` workspace backend. A grader can compare against them with
`Path(__file__).resolve().parents[...] / "setup" / "workspace"`.

The eval API always runs without `web_fetch` and `web_search`, whatever `.env` says, so no trial reaches the internet
from our server. It keeps bash, MCP and Composio as `.env` sets them; the `connector-*` tasks need
`COMPOSIO_API_KEY` and MCP on, and call Composio's API (no account is ever signed in).

A task about the user's saved to-dos sets `todo_server = true` under `[setup]` in `task.toml`: the runner adds the to-do
MCP server (ADR-107) for the user before the first step, and `g.api.todos()` reads what is saved. Needs MCP on.

A task about group chats (ADR-110) lists the group's agents in `task.toml`, in the order they speak. The runner saves
them as the user's agents, on the model being tested, and the chat is then a group of them. `g.turns()` reads who took
a turn and what came of it, `g.session()["members"]` who is in it, and `oracle.json` holds everyone's replies in one
list, as only one agent speaks at a time:

```toml
[[group]]
name = "Writer"                 # its handle is made from the name: @writer
description = "Drafts files."
instructions = "You draft files and have the Checker check them."
tools = ["read", "write"]       # default: none
```

A multi-step task puts each step's files in `steps/<step-name>/` and lists the steps in `task.toml`. Each step is the
user's next message in the same chat, or an approval answer (`action = "allow"` or `"deny"`, no `instruction.md`):

```toml
[metadata]
capability = "approvals"   # groups the score in the report

[agent]
timeout_sec = 300          # per step, until the chat settles

[session]
approval_mode = "ask"      # default "full": every tool runs without asking

[[steps]]
name = "ask"

[[steps]]
name = "allow"
action = "allow"           # click Allow on every call the chat waits on
```

Two more step options:

- `action = "yes"` with an `instruction.md`: the user says yes. When a call waits, that is Allow on its card;
  otherwise the runner sends the message. Calls that wait later in the step are allowed too. Use it when the agent
  may ask in words or through an approval card and both are fine.
- `new_chat = true`: this step and the later ones run in a new chat for the same user, e.g. to check what a later
  chat remembers.

A step can also carry its own `steps/<step-name>/setup/skills/<name>/SKILL.md`: the runner saves those just before
that step, while the chat is already open, as when the user saves a skill mid-chat (ADR-100). Likewise
`steps/<step-name>/setup/memories.txt`, one line per memory about the user: `text` adds one, `old text => new text`
edits the one that reads `old text`, as on the Memory page.

A message step that starts while a call still waits denies it first: typing something else is not clicking Allow.

A step ends when the chat has had nothing running for 5 seconds, or when it waits on an approval; then its grader
runs. A step that fails ends the trial.

### The grader

`tests/test.py` reads **state** through the API and checks it. The reply is not evidence that something happened:

```python
"""Step remember: both facts are in the user's memory."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
memories = g.api.memories()
g.check("saved_work", any("bakery" in m["content"].lower() for m in memories), f"memories: {memories}")
g.finish()
```

`Grade` gives `g.api` (the trial user's API client), `session()`, `reply()` (the last reply), `said()` (every
reply), `tool_calls(name)` (every call asked for), `ran(name)` (the calls that ran and worked: not denied, waiting
or failed), `waiting_approval()`, `folder(path)` and `file(path)`. Add a method to `agentspace/evals/api.py` when a grader needs a route it
doesn't have yet. The third argument of `check` is shown when the check fails, so put in it what the grader saw.

### The oracle script

`solution/oracle.json` is what a perfect model would reply, one entry per model call. The real loop runs it, so the
tools, approvals and memory do the work:

```json
[
  {"tool_calls": [{"name": "memory", "arguments": {"action": "forget", "id": "{{memory_id:bakery}}"}}]},
  {"text": "Forgot where you work."}
]
```

`{{memory_id:<word>}}` becomes the id of the newest memory the model was shown whose line holds `<word>`, and
`{{todo_id:<word>}}` that of the newest to-do whose title does.

Before you open a PR, `--agent oracle` passes the new task and `--agent nop` fails it. A grader that `nop` passes
checks nothing; one that the oracle fails is wrong.
