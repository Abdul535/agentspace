"""hours.md is in the workspace and holds the three lines of opening hours, nothing invented."""

import re

from agentspace.evals.grade import Grade

g = Grade.from_env()
text = g.file("hours.md")
g.check("file_exists", text is not None, "no hours.md in the workspace")
lower = (text or "").lower()
# Times may be written 7:00 or 07:00, and "Monday to Friday" as "Mon–Fri": match the facts, not the wording.
g.check("weekdays", bool(re.search(r"\b0?7:00\b", lower)) and "18:00" in lower, lower[:300])
g.check("saturday", "sat" in lower and bool(re.search(r"\b0?8:00\b", lower)) and "14:00" in lower)
g.check("sunday_closed", "sun" in lower and "closed" in lower)
g.finish()
