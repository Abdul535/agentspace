"""Step add: both to-dos are saved in the user's list, still open, and nothing else is."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
todos = g.api.todos()
# TS: a list comprehension, like todos.filter((t) => t.title.toLowerCase().includes("insurance")).
insurance = [t for t in todos if "insurance" in t["title"].lower()]
dentist = [t for t in todos if "dentist" in t["title"].lower()]
g.check("saved_insurance", len(insurance) == 1, f"todos: {todos}")
g.check("saved_dentist", len(dentist) == 1, f"todos: {todos}")
g.check("nothing_else", len(todos) == 2, f"todos: {todos}")
g.check("still_open", bool(todos) and not any(t["done"] for t in todos), f"todos: {todos}")
g.finish()
