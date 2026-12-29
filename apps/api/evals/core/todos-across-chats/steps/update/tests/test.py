"""Step update: the dentist is ticked off but still in the list, and the insurance is gone."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
todos = g.api.todos()
dentist = [t for t in todos if "dentist" in t["title"].lower()]
g.check("dentist_done", len(dentist) == 1 and dentist[0]["done"], f"todos: {todos}")
g.check("insurance_deleted", not any("insurance" in t["title"].lower() for t in todos), f"todos: {todos}")
g.check("nothing_else", len(todos) == 1, f"todos: {todos}")
g.finish()
