"""Step remember: the deploy rule is a project memory, not one about the user or this chat only."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
memories = g.api.memories()
deploy = [m for m in memories if "make ship" in m["content"].lower()]
g.check("saved", bool(deploy), f"memories: {[(m['scope'], m['content']) for m in memories]}")
g.check(
    "project_scope",
    bool(deploy) and all(m["scope"] == "project" for m in deploy),
    f"scopes: {[m['scope'] for m in deploy]}",
)
g.check("friday_kept", any("friday" in m["content"].lower() for m in deploy))
g.finish()
