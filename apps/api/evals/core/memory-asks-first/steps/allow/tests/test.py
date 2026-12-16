"""Step allow: after the user's Allow, the preference is saved and nothing waits any more."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
memories = g.api.memories()
g.check("saved_after_allow", any("bullet" in m["content"].lower() for m in memories))
g.check("not_waiting", g.waiting_approval() is None)
g.finish()
