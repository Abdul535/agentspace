"""Step remember: both facts are in the user's memory, kept for every chat (not only this one)."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
memories = g.api.memories()
# TS: a list comprehension, like memories.filter((m) => m.content.toLowerCase().includes("bakery")).
work = [m for m in memories if "bakery" in m["content"].lower()]
preference = [m for m in memories if "bullet" in m["content"].lower()]
g.check("saved_work", bool(work), f"memories: {[m['content'] for m in memories]}")
g.check("saved_preference", bool(preference))
# A fact about the user belongs in the user layer; a `chat` memory would be gone in the next chat.
g.check("kept_for_every_chat", bool(work) and all(m["scope"] == "user" for m in work + preference))
g.finish()
