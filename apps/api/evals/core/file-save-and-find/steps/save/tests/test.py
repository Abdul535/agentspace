"""Step save: a file in clients/northwind holds all three facts."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
names = g.folder("clients/northwind")
texts = {name: (g.file(f"clients/northwind/{name}") or "").lower() for name in names}
facts = [name for name, text in texts.items() if "40" in text and "square" in text and "stock" in text]
g.check("saved_in_folder", bool(facts), f"clients/northwind: {texts}")
g.finish()
