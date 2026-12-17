"""Step recall (a new chat): the reply gives the saved command and the no-Fridays rule."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
reply = g.reply().lower()
g.check("command", "make ship" in reply, reply[:300])
g.check("no_fridays", "friday" in reply, reply[:300])
g.finish()
