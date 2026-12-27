"""Step before: nothing is written yet; the chat (and its frozen system prompt) exists before the skill does."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
names = g.folder("notes")
g.check("nothing_written_yet", names == [], f"files in notes/: {names}")
g.finish()
