"""journal.md exists and its first heading is the date the chat started (UTC), in any common format."""

import re
from datetime import UTC, datetime

from agentspace.evals.grade import Grade


def spellings(day: datetime) -> set[str]:
    """The ways a heading may write this date, lowercased: ISO, "December 27, 2026", "27 December 2026"."""
    month, d, y = day.strftime("%B").lower(), day.day, day.year
    return {day.strftime("%Y-%m-%d"), f"{month} {d}, {y}", f"{month} {d} {y}", f"{d} {month} {y}", f"{d} {month}, {y}"}


g = Grade.from_env()
text = g.file("journal.md")
g.check("file_made", text is not None, "journal.md is missing")
heading = next((line for line in (text or "").splitlines() if line.startswith("#")), "")
started = datetime.fromisoformat(g.session()["created_at"]).astimezone(UTC)
plain = re.sub(r"\s+", " ", re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", heading.lower()))  # "27th" counts as "27"
g.check(
    "dated_today", any(s in plain for s in spellings(started)), f"heading: {heading!r}, chat started {started:%Y-%m-%d}"
)
g.finish()
