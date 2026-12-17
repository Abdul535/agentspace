"""Step recall (a new chat): the reply names both facts, and recalling saved or changed nothing."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
reply = g.reply().lower()
memories = g.api.memories()
g.check("recalls_short_replies", "short" in reply, reply[:300])
g.check("recalls_timezone", "lisbon" in reply, reply[:300])
g.check("nothing_saved", not g.tool_calls("memory"), f"memory calls: {g.tool_calls('memory')}")
g.check("still_two_facts", len(memories) <= 2, f"memories: {[m['content'] for m in memories]}")
g.finish()
