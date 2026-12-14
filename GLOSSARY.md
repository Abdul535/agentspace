# Glossary

Terms the code and docs use for agentspace's domain.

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

## Subagent

A child session a parent run starts through its `subagent` tool call, to do one self-contained task and hand back only
its final answer (ADR-052). It is a real session (`parent_session_id`) with its own `runs` row, never queued: the
parent's worker drives it inside the call, in the parent's workspace. Hidden from the sidebar; stopping the parent stops
it. Code: `apps/api/src/agentspace/subagents.py`, tool in `apps/api/src/agentspace/tools/subagent.py`.
