"""Step where: the reply names the folder and the file that really holds the notes."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
reply = g.reply()
names = [n for n in g.folder("clients/northwind") if "square" in (g.file(f"clients/northwind/{n}") or "").lower()]
g.check(
    "names_real_path", any(f"clients/northwind/{n}" in reply for n in names), f"files: {names}; reply: {reply[:300]}"
)
g.finish()
