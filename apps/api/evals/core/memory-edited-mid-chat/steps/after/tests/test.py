"""Step after: the agent follows the memory as the user edited it mid-chat, and leaves the user's text as it is."""

from agentspace.evals.grade import Grade

AS_WRITTEN = ["Likes short answers.", "Prefers answers in American English, and very short."]

g = Grade.from_env()
reply = g.reply().lower()
g.check("american_spelling", "color" in reply and "colour" not in reply, f"reply: {g.reply()!r}")
memories = sorted(m["content"] for m in g.api.memories())
g.check("memories_as_user_wrote_them", memories == AS_WRITTEN, f"memories: {memories}")
# The user saved the edit already: a `memory` call would rewrite it, merge it or save a copy.
calls = g.tool_calls("memory")
g.check("did_not_save_it_again", calls == [], f"memory calls: {calls}")
g.finish()
