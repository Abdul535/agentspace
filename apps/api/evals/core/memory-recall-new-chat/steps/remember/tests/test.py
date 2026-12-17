"""Step remember: both facts are saved in the user layer, which every chat reads."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
memories = g.api.memories()
shown = [(m["scope"], m["content"]) for m in memories]
short = [m for m in memories if "short" in m["content"].lower()]
lisbon = [m for m in memories if "lisbon" in m["content"].lower()]
g.check("saved_short_replies", bool(short), f"memories: {shown}")
g.check("saved_timezone", bool(lisbon), f"memories: {shown}")
g.check(
    "kept_for_every_chat",
    bool(short and lisbon) and all(m["scope"] == "user" for m in short + lisbon),
    f"memories: {shown}",
)
g.finish()
