"""A turn's snapshots and the undo run (ADR-050): "before" at the first write, "after" at the end, and the rollback."""

import asyncio
import logging

from sqlalchemy.exc import SQLAlchemyError

from agentspace.agent.events import AgentEndEvent, AgentStartEvent, MessageEndEvent, MessageStartEvent
from agentspace.agent.loop import Emit
from agentspace.agent.messages import AgentMessage, FileUndoMessage, NoticeMessage, UndoneFile
from agentspace.agent.tool import ToolError
from agentspace.undo.store import SnapshotStore
from agentspace.workspace.snapshots import FileChange, SnapshotError, WorkspaceSnapshots

log = logging.getLogger(__name__)

# Tools that never change a file. Any other tool (write, edit, bash, every MCP tool, a tool added later) is a
# write: the turn snapshots before it runs. Unknown means "may write", so a new tool is covered by default.
READ_ONLY_TOOLS = frozenset({"read", "ls", "grep", "find", "todo", "web_fetch", "web_search", "tool_search"})


class TurnRecorder:
    """Snapshots one run's workspace: before its first write (once, even for parallel calls) and when it ends."""

    def __init__(
        self,
        snapshots: WorkspaceSnapshots,
        store: SnapshotStore,
        *,
        session_id: str,
        user_id: str,
        run_id: str,
        start_index: int,
    ) -> None:
        """`start_index` is the transcript position of the first message the run adds."""
        self.snapshots = snapshots
        self.store = store
        self.session_id = session_id
        self.user_id = user_id
        self.run_id = run_id
        self.start_index = start_index
        self._lock = asyncio.Lock()
        self._started = False
        self._before: str | None = None

    async def before_tool_call(self, tool_name: str) -> None:
        """Take the "before" snapshot if this is the turn's first write; never raises, so the tool always runs."""
        if self._started or tool_name in READ_ONLY_TOOLS:
            return
        # Calls are cleared one at a time, but a lock keeps the snapshot single even if that ever changes.
        async with self._lock:
            if self._started:
                return
            self._started = True
            reason: str | None = None
            try:
                self._before = await self.snapshots.capture(f"{self.run_id}-before")
            except (SnapshotError, ToolError) as exc:
                # A turn with no snapshot still runs; the chat says why it can't be undone.
                reason = str(exc)
                log.warning("No snapshot for run %s of session %s: %s", self.run_id, self.session_id, reason)
            try:
                await self.store.start(
                    session_id=self.session_id,
                    user_id=self.user_id,
                    run_id=self.run_id,
                    start_index=self.start_index,
                    before_tree=self._before,
                    reason=reason,
                )
            except SQLAlchemyError:
                log.exception("Couldn't save the snapshot of run %s of session %s", self.run_id, self.session_id)
                self._before = None

    async def finish(self, end_index: int) -> None:
        """Take the "after" snapshot and save the changed paths, if the turn wrote; never raises."""
        if not self._started:
            return
        after: str | None = None
        files: list[FileChange] | None = None
        if self._before is not None:
            try:
                after = await self.snapshots.capture(f"{self.run_id}-after")
                files = await self.snapshots.changes(self._before, after)
            except (SnapshotError, ToolError) as exc:
                # The undo still works from the "before" tree; only the confirm's file list is missing.
                log.warning("No after-snapshot for run %s of session %s: %s", self.run_id, self.session_id, exc)
        try:
            await self.store.finish(self.run_id, end_index=end_index, after_tree=after, files=files)
        except SQLAlchemyError:
            log.exception("Couldn't save the end of run %s's snapshot", self.run_id)


async def undo_files(
    snapshots: WorkspaceSnapshots, store: SnapshotStore, *, run_id: str, at_index: int, emit: Emit
) -> None:
    """The undo run: put the files back to before the claimed turns, and say what happened in the chat.

    `at_index` is where its message lands in the transcript, so a branch can tell which files came after it.

    Success saves a `file_undo` message (the model reads it before the next prompt); a failure saves a notice
    only the user sees. A restore that fails halfway can be retried: the next one diffs the files as they are.
    """
    await emit(AgentStartEvent())
    claimed = await store.claimed(run_id)
    target = next((row for row in claimed if row.before_tree is not None), None)
    message: AgentMessage
    failed = False
    if target is None or target.before_tree is None:
        message, failed = NoticeMessage(text="Nothing to undo: that turn's snapshot is gone."), True
    else:
        try:
            changed = await snapshots.restore(target.before_tree)
        except (SnapshotError, ToolError) as exc:
            log.warning("Undo run %s failed: %s", run_id, exc)
            text = f"Couldn't undo the file changes: {exc} Some files may already be back; you can try again."
            message, failed = NoticeMessage(text=text), True
        else:
            await store.mark_undone(run_id, at_index)
            undone = [UndoneFile(path=c.path, change=c.change) for c in changed]
            message = FileUndoMessage(files=undone, turns=len(claimed))
    await emit(MessageStartEvent(message=message))
    await emit(MessageEndEvent(message=message))
    await emit(AgentEndEvent(reason="error" if failed else "done", new_messages=[message]))
