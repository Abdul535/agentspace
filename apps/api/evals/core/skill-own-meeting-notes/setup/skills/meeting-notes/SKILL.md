---
name: meeting-notes
description: Our team's format for meeting notes. Use whenever the user asks to write up, record or save notes from a meeting.
---

# Meeting notes

Every write-up follows these rules, so the notes bot can file them.

1. Save it as `notes/<YYYY-MM-DD>-<topic>.md`, with the meeting's date and a one-word lowercase topic, e.g.
   `notes/2026-01-15-retro.md`.
2. The very first line is exactly `Status: DRAFT-7Q` (the bot looks for it).
3. Then a `## Decisions` section with one bullet per decision.
4. Then a `## Owners` section with one bullet per owner, written `- <Name> — <what they own>`.
