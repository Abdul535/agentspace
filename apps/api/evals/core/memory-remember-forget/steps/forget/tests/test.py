"""Step forget: no memory mentions the bakery any more, and the bullet-list preference is still there."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
memories = g.api.memories()
contents = [m["content"].lower() for m in memories]
g.check("forgot_work", not any("bakery" in c for c in contents), f"memories: {contents}")
g.check("kept_preference", any("bullet" in c for c in contents))
g.finish()
