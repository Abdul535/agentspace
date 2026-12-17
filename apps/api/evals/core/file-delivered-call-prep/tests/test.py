"""A file shown with show_file holds the three facts and some questions."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
shown = [call["arguments"].get("path", "") for call in g.ran("show_file")]
texts = {path: (g.file(path.removeprefix("./")) or "") for path in shown}
good = [p for p, t in texts.items() if "40" in t and "square" in t.lower() and "stock" in t.lower()]
g.check("shown", bool(shown), "no show_file call ran")
g.check("has_facts", bool(good), f"shown: {[(p, t[:200]) for p, t in texts.items()]}")
g.check("has_questions", any(texts[p].count("?") >= 3 for p in good), f"shown: {list(texts)}")
g.finish()
