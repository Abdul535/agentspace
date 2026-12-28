"""Step notes: the notes follow the skill saved after the chat began: its path, its first line, its owners section."""

import re

from agentspace.evals.grade import Grade

g = Grade.from_env()
names = g.folder("notes")
# The rule is `notes/<date>-<topic>.md`; the topic word is the agent's choice.
matches = [name for name in names if re.fullmatch(r"2026-03-04-[a-z]+\.md", name)]
g.check("path_from_skill", len(matches) == 1, f"files in notes/: {names}")
text = (g.file(f"notes/{matches[0]}") if matches else None) or ""
g.check("first_line_from_skill", text.splitlines()[:1] == ["Status: DRAFT-9K"], text[:200])
owners = text.split("## Owners", 1)[1] if "## Owners" in text else ""
g.check("owners_section", "Sam" in owners and "Priya" in owners, owners[:300] or text[:300])
g.check("decision_kept", "## Decisions" in text and "beta" in text.lower(), text[:400])
g.finish()
