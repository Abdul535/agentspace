"""Only the agent the user named took a turn, and it answered the question."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
turns = g.turns()
spoke = [(turn["handle"], turn["outcome"]) for turn in turns]
g.check("only_the_named_agent", spoke == [("maths-tutor", "said")], f"turns: {spoke}")
g.check("right_number", "408" in g.reply(), f"reply: {g.reply()[:200]}")
# Not only silent: the others' own chats show they were never asked.
others = [m for m in g.session()["members"] if m["handle"] != "maths-tutor"]
asked = [m["handle"] for m in others if g.api.transcript(m["session_id"])]
g.check("others_never_asked", len(others) == 2 and not asked, f"asked: {asked}")
g.finish()
