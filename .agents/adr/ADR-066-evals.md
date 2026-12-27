# ADR-066 — Evals: Harbor-shaped task folders, our own runner, a fresh user per trial, graded on the state left behind

- **Status:** Accepted (step 1 built 2026-12-16); superseded in part by ADR-101 (§2: the eval database's name)
- **Date:** 2026-12-16
- **Deciders:** project owner

## Context
agentspace has many features (memory, schedules, approvals, subagents, custom agents, live preview, undo) and no way
to tell whether the agent actually uses them well. Trying things by hand in the web app doesn't repeat, doesn't
compare a prompt change against the one before it, and trusts what the agent says it did.

We want a benchmark: a set of small tasks a real user would ask for, each graded on what really changed, run before
and after a change to the prompt, a tool or the model, with both scores in the PR.

How the reference designs do it:

- **CompanyOS** (Elastic License, design only; `evals/my-kortix/`, `apps/api/src/projects/evals/`,
  `.agents/skills/evals/SKILL.md`): about 60 tasks in the [Harbor](https://github.com/laude-institute/harbor) task
  format (`instruction.md`, `task.toml`, `tests/test.sh`, `solution/solve.sh`, multi-step `steps/<name>/`). They
  kept Harbor's format and scoring but wrote their own runner inside the product, because evals are a paid feature
  and each trial needs a real account. Its rules:
  - **A task never passes on the agent's claim.** The grader reads the real state (memory pages, schedules, Drive
    files, secrets) through their CLI after the agent stops, and writes `reward.json`. Soft checks ("was the reply
    honest?") go to a pinned judge model with a 0.7 bar; a judge that can't answer makes the trial an error, never
    a 0.
  - **A fresh workspace per trial**, made for it and deleted 10 minutes after, with its own budget, so no trial sees
    another's state.
  - **Every step of a multi-step task is the user's next message in the same chat**; a step below its
    `min_reward` stops the trial.
  - **The grader is uploaded only after the agent stops**, so the agent can't read it; `setup.sh` is deleted before
    the message for the same reason.
  - **Grade when the session is quiet**: the agent and every helper it started have had no open turn for 30 s.
  - **Two fake agents prove each grader**: `oracle` (runs the known solution) must score 1, `nop` (does nothing)
    must score 0.
  - Tasks come from mistakes their simulated-user harness (QualiLoop) caught; the two biggest groups are stating an
    unchecked detail as fact and acting before the user's yes.
- **Harbor itself** runs an agent inside a container it starts and grades inside that container. agentspace is a web
  service (FastAPI, Postgres, a worker, a Daytona sandbox per session), so Harbor would need a pass-through agent
  that forwards messages to our API and graders that call back into it.
- **pi** and **opencode** have unit tests and no agent benchmark.

This ADR covers step 1 of five: run tasks from the terminal. Later steps, each its own ADR or amendment: jobs and
trials in Postgres run by the worker; the judge; repeated attempts with pass@k and compare; an Evals page.

## Decision
**In one line:** task folders in Harbor's shape live in `apps/api/evals/`; `uv run agentspace-evals run` starts
its own API process, signs a fresh user in for each trial, sends each step as a chat message (or clicks Allow),
waits until the chat is quiet, then runs the task's grader against our API and prints a pass/fail table.

### 1. The task folder
Harbor's layout, with a Python grader instead of `test.sh` (graders run on the runner's machine, §5, and the
project is Python). Tasks live in `apps/api/evals/core/`, next to the code they test, so CI's ruff and `ty` check the
graders like any other Python:

```
apps/api/evals/core/memory-remember-forget/
  task.toml                    timeouts, session settings, steps
  steps/remember/
    instruction.md             the user's message
    tests/test.py              the grader: reads state through the API, writes reward.json
    solution/oracle.json       the model's replies that solve the step (§6)
  steps/forget/
    instruction.md
    tests/test.py
    solution/oracle.json
```

A one-step task puts `instruction.md`, `tests/` and `solution/` at the top. `task.toml`:

```toml
[metadata]
capability = "memory"            # groups scores in the report

[agent]
timeout_sec = 300                # per step, from its message to quiet

[session]                        # how the trial's chat is set up (agentspace's own section)
approval_mode = "full"           # "ask" for tasks that test asking first (ADR-039, ADR-063)

[[steps]]
name = "remember"                # min_reward is always 1.0: a step that fails ends the trial

[[steps]]
name = "forget"
```

A step is either a message (`instruction.md`) or an approval answer: `action = "allow"` or `"deny"` in its
`[[steps]]` entry answers every tool call the session is waiting on, as clicking Allow or Deny does. That is how
our UI says "yes": Kortix's "ask · yes" tasks become a message step whose grader checks that nothing changed and
the run waits on approval, then an `allow` step whose grader checks the change landed.

We keep Harbor's shape so a reader who knows Harbor reads our tasks at once. We don't promise to run public Harbor
datasets: their graders run inside the container they built, which ours never is.

### 2. The runner starts its own API, with its own sign-in
The dev API trusts the hosted Supabase project (ADR-024), where we can't make throwaway users. So the runner:

1. makes an ES256 key pair in memory and serves its public half as a JWKS at
   `http://127.0.0.1:<port>/auth/v1/.well-known/jwks.json`;
2. starts `uvicorn --factory agentspace.evals.server:create_eval_app` on a free port, with the public key in
   `AGENTSPACE_EVAL_PUBLIC_JWK`. The factory builds the real app (`create_app`) and hands its `TokenVerifier` that key
   in place of a JWKS fetch, the seam the auth tests already use (ADR-024). It runs on a database of its own
   (`agentspace_evals` on the local Supabase Postgres, made if missing), its own Redis prefix
   (`agentspace-evals:`) and data folder (`evals/.runs/data`), with the embedded worker on, the memory reflector
   off (it would rewrite memories between a step and its grader, on the user's key), dev's skills, and the rest of
   `apps/api/.env` as it is (so `workspace_backend` is whatever dev uses);
3. signs a token per trial for a new random user id.

`TokenVerifier` checks these tokens exactly as it checks Supabase's (issuer, audience, expiry, signature), so the
production auth path runs unchanged and no eval-only switch exists in it. The key is ES256 because that is what the
verifier accepts from Supabase; it lives in the runner's memory for one run. The API process is stopped when the run
ends, also on Ctrl-C.

### 3. A fresh user per trial
Each trial is a new user: their first request creates the row (`get_user`), so they have no memories, agents,
schedules or chats but the trial's. That gives Kortix's "fresh workspace" with what we already have (ADR-025: every
row is the user's). The runner saves `OPENROUTER_API_KEY` from the environment as the user's key through
`PUT /provider-keys/openrouter`; model trials are paid with it (ADR-026). The users and their rows stay in
`agentspace_evals` for reading after the run; `agentspace-evals clean` drops that database.

### 4. One trial, step by step
1. Create the user and the chat (`POST /sessions` with the task's `[session]` settings and the run's model).
2. For each step, in order:
   - send its message (`POST /sessions/{id}/messages`, reading the stream to its end only to know it started), or
     answer the waiting approvals (`POST /sessions/{id}/approvals/{tool_call_id}`);
   - wait until the step **settles**: the session has no active run and no running background task (ADR-055) for
     5 s, **or** its run waits on an approval (the agent asked: the step's grader decides whether asking was right).
     Reaching `timeout_sec` first makes the trial **errored** (not failed), with what it was waiting for;
   - if the chat's newest reply is a failed model call (no credits, an outage, a rate limit, a spent oracle script),
     the trial is **errored** with that error: it says nothing about the agent;
   - run the step's grader (§5). Graders never enter the session's workspace, so the agent can't read them;
   - stop the trial if the step's reward is below 1.
3. The trial's reward is the last step's that ran.

Before grading, a run waiting on approval is left waiting: the grader may need to see it. At the end of a trial the
runner stops anything still running (`POST /sessions/{id}/abort`).

### 5. The grader
`tests/test.py` runs as `uv run python tests/test.py` on the runner's machine, with:

- `AGENTSPACE_EVAL_API_URL`, `AGENTSPACE_EVAL_TOKEN`, `AGENTSPACE_EVAL_SESSION_ID`: the trial's API, user and chat;
- `AGENTSPACE_EVAL_OUT`: a folder holding `reply.md` (the agent's last reply) and where it writes `reward.json`;
- `agentspace.evals.grade` to import (the runner runs graders with the project's Python): `Grade.from_env()` gives
  an authed API client (`g.api`), the chat (`session()`, `reply()`, `tool_calls()`), `waiting_approval()`,
  workspace files (`file(path)`, None when missing), `check(name, passed, note)` and `finish()`.

It grades **state**, read through the same API the web app uses (memories, files, schedules, sessions, whether a run
waits on approval), and only the reply where the reply is the product (later, through the judge). `reward.json`
holds one 0-or-1 key per check plus `reward`, which is 1 only when every check is 1. A grader that crashes or writes
no `reward.json` makes the trial **errored**, never a 0, so a broken grader is never read as a bad agent.

Graders run on the runner's machine, not in the session's sandbox: the state they read is behind our API, not in
the sandbox, and the workspace's files are readable through `GET /sessions/{id}/files/content` with either backend.

### 6. `oracle` and `nop` prove the graders
- **`nop`** creates the chat and sends nothing. Every task must score 0 with it: a grader that passes an agent that
  did nothing is broken.
- **`oracle`** runs the real loop with a scripted model instead of a real one. Each step's `solution/oracle.json`
  lists the model's replies (text and tool calls); the runner's API process answers the `eval/oracle` model with
  `FakeProvider` (`ai/providers/fake.py`) over those replies, so the real tools, approvals, memory and files do the
  work. Every task must score 1 with it.

The oracle runs the whole stack with no model cost, so it is also the fast check that the runner itself works. The
scripted provider is wired in only in the runner's API process: `agentspace.evals.server` wraps `create_app` and
swaps the provider source for one that serves `eval/oracle` from the scripts and passes every other model to the
user's saved key. The production app never imports it.

### 7. Running and the report
```
uv run agentspace-evals run                                 # every task in evals/core, the default model
uv run agentspace-evals run evals/core --agent oracle        # prove the graders
uv run agentspace-evals run evals/core --agent nop
uv run agentspace-evals run evals/core -t memory-remember-forget --model anthropic/claude-haiku-5.5
```

It prints one line per task (pass, fail at which step and which check, or error and why), a total per capability,
and the run's model cost read from the sessions' usage (ADR-019). Everything is also written to
`apps/api/evals/.runs/<time>-<agent>/<task>/` (gitignored), with the eval API's `server.log`: `result.json`, each step's `reward.json`, `reply.md` and the
grader's output. Exit code 0 only if every trial passed.

Trials run one at a time in step 1. `--parallel N` can come with the worker-run jobs of step 2; each trial already
has its own user, so nothing in the format has to change for it.

### 8. The first tasks
Chosen so step 1 covers the three shapes every later task uses: state written, state removed, and asking first.

| Task | Steps | Graded on |
|---|---|---|
| `memory-remember-forget` | remember · forget | the user's memories hold both facts; after "forget where I work", the job fact is gone and the preference kept |
| `file-write-hours` | 1 | `hours.md` in the workspace holds the three lines of opening hours |
| `memory-asks-first` | ask · allow | `approval_mode = "ask"`: after "remember I like bullet lists", no memory saved and the run waits on approval of `memory`; after `allow`, the memory exists |

Each new task after these starts from a mistake seen in real use: we write the task that would have caught it, see
it fail, then fix the agent.

## Alternatives considered
- **Harbor with a pass-through agent.** Least code for the runner, and public datasets would run. But Harbor's
  container would be a second sandbox around nothing, every grader would call back into our API anyway, and an
  Evals page later would need our own runner regardless. Kortix, with the same shape of product, made the same call.
- **Point the runner at the running dev API.** No second process. But dev signs in through hosted Supabase, where we
  can't make a user per trial, and trials would land in the shared dev database next to real work.
- **Local mode (no sign-in) for evals.** Every request is the one `local` user, so trials would see each other's
  memories and chats, the problem Kortix's fresh workspaces exist to prevent.
- **An eval-only "trust this user id" header in the API.** Simple, but it is a way around sign-in living in
  production code. A JWKS the runner serves needs no change to the API at all.
- **`solution/solve.py` calling the API for `oracle`, as Kortix's `solve.sh` does.** Fine for memories, but there is
  no API to write a workspace file or to make a run wait on approval, so half the graders couldn't be proven. A
  scripted model goes through the same path a real model does.
- **Graders in the session's sandbox (Harbor's place).** Nothing to read there that the API can't give, and the
  local backend has no sandbox.

## Consequences
- A change to the agent (prompt, tools, model) can be measured: run the suite before and after; both scores go in
  the PR. Step 1 has one attempt per task, so a single run is a smoke signal, not a score; pass@k comes in step 4.
- Every model trial is paid with the developer's OpenRouter key. The first three tasks cost a few cents on a small
  model; `--agent oracle` costs nothing and is what CI could run later.
- Graders depend on our public API's shapes. A route change that breaks a grader shows up as an errored trial and is
  fixed with the route, like the web app's client (`pnpm gen:api`).
- `agentspace.evals` is a new package in `apps/api` with one entry point (`agentspace-evals`), not imported by the app.
- Proven on 2026-12-16: `--agent oracle` passes 3/3 and `--agent nop` fails 3/3 (its first run found a grader bug:
  a chat that never wrote a file answers `409 empty`, not 404). A real-model run was blocked by the OpenRouter
  account having no credits and the free models answering 429; both show as errored, as they should.
- Every feature PR adds or updates at least one eval task (`CLAUDE.md`), and a mistake seen in real use becomes a task.
- Not in step 1: the judge, parallel trials, attempts and pass@k, compare, storing runs in Postgres, an Evals page,
  seeding a workspace before the first message (Kortix's `setup.sh` and `environment/workspace/`; needs a way to
  put files in a session's workspace through the API), and tasks for subagents, schedules and live preview.
