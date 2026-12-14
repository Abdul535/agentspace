"""The `task` tool (ADR-055): check on or stop the background tasks `bash` and `subagent` started.

Results arrive on their own as messages; this tool is for looking early or stopping. Reading an ended task's
result here counts as delivering it, so the model never gets the same result twice.
"""

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from agentspace.agent.tool import Tool, ToolContext, ToolError, ToolResult
from agentspace.tasks.models import TaskRow
from agentspace.tasks.port import Background
from agentspace.tasks.store import result_message

TASK = "task"
"""The tool's name; offered with `bash` or `subagent`, not stored in a session's tool list."""


class TaskArgs(BaseModel):
    """What the model sends: what to do, and to which task."""

    action: Literal["status", "stop"] = Field(
        description="`status`: how a task is doing (or all of this chat's tasks, without `task_id`). `stop`: end it."
    )
    task_id: str | None = Field(default=None, max_length=64, description="The id `bash` or `subagent` returned.")


def elapsed(row: TaskRow) -> str:
    """How long the task ran, or has been running, as `1m 5s`."""
    end = row.ended_at or datetime.now(UTC)
    seconds = max(0, int((end - row.started_at).total_seconds()))
    return f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"


def line(row: TaskRow) -> str:
    """One task as a line: id, kind, label, status and time."""
    return f"{row.id} ({row.kind}: {row.label[:80]}): {row.status.replace('_', ' ')}, {elapsed(row)}"


def describe(row: TaskRow) -> str:
    """A task in full: its line, then its output so far (running) or its result (ended)."""
    if row.status == "running":
        tail = row.output_tail.strip()
        return f"{line(row)}\n\nOutput so far:\n{tail}" if tail else f"{line(row)}\n\n(no output yet)"
    return f"{line(row)}\n\nResult:\n{result_message(row).text}"


class TaskTool(Tool[TaskArgs]):
    """Reports on or stops the chat's background tasks."""

    name = TASK
    description = (
        "Check on or stop a background task started with `background: true` on `bash` or `subagent`. "
        "You don't need it to get a result: each task's result arrives as a message when it ends."
    )
    snippet = "Check on or stop a background task"
    guidelines = ("Don't poll background tasks with `task`: their results arrive as messages on their own.",)
    params = TaskArgs

    def __init__(self, background: Background) -> None:
        self.background = background

    async def execute(self, args: TaskArgs, ctx: ToolContext) -> ToolResult:
        """List, describe or stop; an unknown id is an error the model reads."""
        if args.task_id is None:
            if args.action == "stop":
                raise ToolError("Say which task to stop with `task_id`.")
            rows = await self.background.list()
            if not rows:
                return ToolResult.text("This chat has no background tasks.", {"tasks": 0})
            return ToolResult.text("\n".join(line(row) for row in rows), {"tasks": len(rows)})
        task_id = args.task_id.strip()
        if args.action == "stop" and await self.background.stop(task_id) is None:
            raise ToolError(f"There is no task '{task_id}' in this chat. Leave out `task_id` to list them.")
        # Read after a stop too: the model gets the result here, so it's delivered and won't come again.
        row = await self.background.read(task_id)
        if row is None:
            raise ToolError(f"There is no task '{task_id}' in this chat. Leave out `task_id` to list them.")
        return ToolResult.text(describe(row), {"task_id": row.id, "status": row.status})
