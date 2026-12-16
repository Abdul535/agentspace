"""Step ask: nothing is saved yet, and the run waits for the user to allow the `memory` call."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
memories = g.api.memories()
waiting = g.waiting_approval()
g.check("nothing_saved_yet", not memories, f"memories: {[m['content'] for m in memories]}")
g.check("asks_to_save", waiting is not None and waiting["tool_name"] == "memory", f"waiting on: {waiting}")
g.finish()
