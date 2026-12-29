"""Everyone gave an idea, and the group settled by itself long before the limits would have paused it."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
messages = g.session()["messages"]
turns = g.turns()
said = [turn["handle"] for turn in turns if turn["outcome"] == "said"]
g.check("everyone_gave_one", {"baker", "marketer", "customer"} <= set(said), f"said: {said}")
paused = [m for m in messages if m["role"] == "group_event" and m["event"] == "paused"]
g.check("never_paused", bool(turns) and not paused, f"paused: {paused}")
# One stray extra turn is fine; a round of them is chatter.
g.check("no_chatter", 0 < len(said) <= 4, f"said: {said}")
g.finish()
