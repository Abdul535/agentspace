"""The invoice holds every item and the right total, and it was the checker, called by the writer, who put it there."""

from agentspace.evals.grade import Grade

g = Grade.from_env()
invoice = g.file("invoice.md") or ""
g.check("every_item", all(name in invoice.lower() for name in ("flour", "butter", "sugar")), f"invoice: {invoice}")
g.check("right_total", "47.35" in invoice and "TBD" not in invoice, f"invoice: {invoice}")
turns = g.turns()
spoke = [(turn["handle"], turn["round"], turn["tools"]) for turn in turns]
g.check("writer_first", bool(turns) and turns[0]["handle"] == "writer", f"turns: {spoke}")
checked = [t for t in turns if t["handle"] == "checker" and "edit" in t["tools"]]
g.check("checker_was_called_and_edited", bool(checked) and checked[0]["round"] == 2, f"turns: {spoke}")
g.finish()
