# ADR-105 — Tool calls in a row fold into one line

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** Project owner

## Context

The chat drew a box for every tool call, with room under each for its message's hidden "Branch from here", and a
running command printed its output there too. A task of twelve calls took over 1,100 px for a few words of content, so
the agent's answer was hard to find.

## Decision

1. **Calls with nothing shown between them are one line**, across messages: the tools used and how often
   (`ls · bash ×4 · write ×4`), a spinner while the agent is on it, and how many failed. It is closed until the user
   opens it, also while it runs. Thoughts between the calls go inside. A reply's text, a divider, or a control placed
   after a message (undo, branch links) ends the group.
2. **What the user must see or act on keeps its own card outside the fold**: a call waiting for approval (ADR-039; it
   joins the group once answered), a subagent (ADR-052), a file shown to the user (ADR-056) and a memory that changed
   (ADR-065).
3. **Opened, each call is a row** with its command, path or query, which folds open to its output as before. "Branch
   from here" (ADR-054) is an icon at the row's end. A group of one opens straight to its output.
4. **The rules are one pure function**, `chatItems` in `lib/steps.ts`; the message list only draws its items.
5. **Paging (ADR-077) still holds.** Older steps can join a group from above, so what is open is remembered by call,
   not by group. Closed, a group carries the `data-seq` mark of every message in it; open, each row carries its own
   (`step-<seq>`), so the row being read stays where it is.

## Alternatives considered

- **Fold each call, one line per call** — the calls were already folded; the number of lines is what was too much.
- **One line per tool name** — `bash` and `write` alternate, so it either makes many lines again or loses the order.
- **Show the running command on the line** — more to see, but text that changes every second is the noise to remove.
  The Activity panel lists every call as it happens.

## Consequences

- A long task reads as prompt, one line, answer. Seeing one command's output takes two clicks instead of one, unless it
  was the only call.
- A new tool whose result the user must see at once has to be added to `standsAlone` in `lib/steps.ts`.
