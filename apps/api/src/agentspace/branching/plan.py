"""Where a branch starts and which files it gets (ADR-054): pure decisions over a transcript and its snapshots."""

from collections.abc import Sequence
from dataclasses import dataclass

from agentspace.agent.messages import AgentMessage
from agentspace.ai.messages import AssistantMessage, ToolResultMessage
from agentspace.undo.models import TurnSnapshotRow


def branch_point(messages: Sequence[AgentMessage], keep: int) -> int:
    """`keep`, grown over the tool results that follow, so a branch never ends on a call without its answer."""
    if keep == 0 or keep > len(messages):
        return keep
    last = messages[keep - 1]
    if not isinstance(last, (AssistantMessage, ToolResultMessage)):
        return keep
    if isinstance(last, AssistantMessage) and not last.tool_calls():
        return keep
    while keep < len(messages) and isinstance(messages[keep], ToolResultMessage):
        keep += 1
    return keep


@dataclass(frozen=True)
class BranchFiles:
    """The files a branch starts with: a tree of the source's shadow repository, or none (and why, if unknown)."""

    tree: str | None
    """The tree to copy; None means the branch starts with an empty workspace."""
    reason: str | None = None
    """Why the files at that point aren't known, safe to show; None when `tree` is set or nothing had written."""


# A point where the files are known: (transcript length, order among points at that length, tree or None).
# At one length, a turn's end comes before an undo, which comes before the next turn's start: the later event wins.
type Point = tuple[int, int, str | None, str]

END, UNDO, START = 0, 1, 2
# Git's empty tree (SHA-1 and SHA-256): a workspace with no files, so there is nothing to copy.
EMPTY_TREES = frozenset(
    {"4b825dc642cb6eb9a060e54bf8d69288fbee4904", "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321"}
)
NOT_SAVED = "A turn before this point changed files without a snapshot, so they can't be copied."


def files_at(rows: Sequence[TurnSnapshotRow], keep: int) -> BranchFiles:
    """The source's files when its transcript had `keep` messages, from its turn snapshots (ADR-050).

    Each turn gives its files at its start ("before" tree) and end ("after" tree); each undo gives the tree it
    restored, just after its `file_undo` message. The latest point at or before `keep` wins. A point inside a
    turn that wrote (a branch from one of its tool calls) gets the end of that turn.
    """
    for row in rows:
        if row.end_index is not None and row.start_index < keep < row.end_index:
            if row.after_tree is None:
                return BranchFiles(None, NOT_SAVED)
            return found(row.after_tree)
    points: list[Point] = []
    undos: dict[str, list[TurnSnapshotRow]] = {}
    for row in rows:
        if row.before_tree is not None:
            points.append((row.start_index, START, row.before_tree, NOT_SAVED))
        if row.end_index is None:
            # Its worker died before the "after" tree: what it changed after its prompt is unknown.
            points.append((row.start_index + 1, END, None, NOT_SAVED))
        else:
            points.append((row.end_index, END, row.after_tree, NOT_SAVED))
        if row.status == "undone" and row.undo_run_id is not None:
            undos.setdefault(row.undo_run_id, []).append(row)
    for group in undos.values():
        target = min(group, key=lambda r: r.start_index)
        at = next((r.undo_index for r in group if r.undo_index is not None), None)
        if at is None:
            # Undone before `undo_index` existed: we can't tell where in the transcript it happened.
            latest_end = max((r.end_index or r.start_index + 1) for r in group)
            points.append(
                (latest_end, UNDO, None, "An earlier undo can't be placed in the chat, so files are unknown.")
            )
        else:
            points.append((at + 1, UNDO, target.before_tree, NOT_SAVED))
    known = [p for p in points if p[0] <= keep]
    if not known:
        # No turn had written yet: the workspace was empty.
        return BranchFiles(None)
    _, _, tree, reason = max(known, key=lambda p: (p[0], p[1]))
    return found(tree) if tree is not None else BranchFiles(None, reason)


def found(tree: str) -> BranchFiles:
    """The files of a known tree; an empty one has nothing to copy."""
    return BranchFiles(None if tree in EMPTY_TREES else tree)
