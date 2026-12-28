"""Step before: the agent follows the memories the user had when the chat began (they are in the frozen prompt)."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
reply = g.reply().lower()
g.check("british_spelling", "colour" in reply, f"reply: {g.reply()!r}")
g.finish()
