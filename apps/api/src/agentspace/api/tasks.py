"""HTTP routes for a session's background tasks (ADR-055): list them for the chat's task panel, and stop one."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from agentspace.api.deps import DBDep, SessionRowDep, TasksDep
from agentspace.session.db import release
from agentspace.tasks.models import TaskKind, TaskRow, TaskStatus
from agentspace.tasks.store import result_message

router = APIRouter(prefix="/sessions", tags=["sessions"])


class TaskPublic(BaseModel):
    """One background task, as the chat's task panel shows it."""

    id: str
    kind: TaskKind
    label: str
    status: TaskStatus
    tool_call_id: str
    started_at: datetime
    ended_at: datetime | None
    output_tail: str
    """The end of a command's output so far, or a subagent's progress line."""
    result: str | None
    """What the model reads once it ended; None while it runs."""
    is_error: bool
    child_session_id: str | None
    """A subagent's chat, to watch it or answer its question."""
    delivered: bool
    """Whether the model has its result (in the transcript, or from the `task` tool)."""
    details: dict[str, Any] | None


def public(row: TaskRow) -> TaskPublic:
    """A row for the chat."""
    ended = row.status != "running"
    message = result_message(row) if ended else None
    return TaskPublic(
        id=row.id,
        kind=row.kind,
        label=row.label,
        status=row.status,
        tool_call_id=row.tool_call_id,
        started_at=row.started_at,
        ended_at=row.ended_at,
        output_tail=row.output_tail,
        result=message.text if message else None,
        is_error=message.is_error if message else False,
        child_session_id=row.child_session_id,
        delivered=row.delivered_at is not None,
        details=message.details if message else None,
    )


@router.get("/{session_id}/tasks")
async def list_tasks(session: SessionRowDep, tasks: TasksDep, db: DBDep) -> list[TaskPublic]:
    """The session's most recent background tasks, newest first; poll it while one runs."""
    # The task manager reads on a connection of its own: one per request, never two (ADR-074).
    await release(db)
    return [public(row) for row in await tasks.list(session.id)]


@router.post(
    "/{session_id}/tasks/{task_id}/stop",
    responses={
        404: {"description": "The session has no such task."},
        409: {"description": "The task had already ended."},
    },
)
async def stop_task(task_id: str, session: SessionRowDep, tasks: TasksDep, db: DBDep) -> TaskPublic:
    """Stop one background task for the user, on whichever server runs it; its result goes in with the next run.

    Answers with the task as it is then: `stopped`, or still `running` if its server hasn't confirmed in time.
    """
    # The stop waits for the task to end, seconds on another server, on short connections of its own.
    await release(db)
    row = await tasks.get(session.id, task_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This chat has no such task.")
    if row.status != "running":
        raise HTTPException(status.HTTP_409_CONFLICT, "This task has already ended.")
    stopped = await tasks.stop(session.id, task_id, "user")
    return public(stopped or row)
