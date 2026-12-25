"""Reading and delivering background tasks' results (ADR-055), in the caller's transaction.

Only the holder of a session's run slot delivers: a run's polls read `pending_results`, and the message is
marked delivered (`mark_delivered`) in the same transaction that saves it to the transcript. So a result
reaches the transcript exactly once, in order with the user's own messages.
"""

from sqlalchemy import exists, func, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.messages import TaskResultMessage
from agentspace.tasks.models import TaskRow


def result_message(row: TaskRow) -> TaskResultMessage:
    """The transcript message for an ended task's result."""
    result = row.result or {}
    # TS: `"".join(...)` of a generator is `blocks.filter(...).map(...).join("")`.
    text = "".join(block.get("text", "") for block in result.get("content", []) if block.get("type") == "text")
    status = "interrupted" if row.status == "running" else row.status
    return TaskResultMessage(
        task_id=row.id,
        kind=row.kind,
        label=row.label,
        status=status,
        text=text or "(no output)",
        is_error=bool(result.get("is_error")),
        details=result.get("details"),
    )


async def pending_results(db: AsyncSession, session_id: str) -> list[TaskResultMessage]:
    """The session's ended tasks whose results aren't in the transcript yet, oldest end first."""
    rows = await db.exec(
        select(TaskRow)
        .where(
            col(TaskRow.session_id) == session_id,
            col(TaskRow.status) != "running",
            col(TaskRow.delivered_at).is_(None),
        )
        .order_by(col(TaskRow.ended_at), col(TaskRow.id))
    )
    return [result_message(row) for row in rows.all()]


async def has_open_tasks(db: AsyncSession, session_id: str) -> bool:
    """Whether the session has a task still running, or one ended whose result isn't in the transcript yet."""
    # A running task's `delivered_at` is None too, so one condition covers both; `tasks_by_session` finds the rows.
    open_task = exists().where(col(TaskRow.session_id) == session_id, col(TaskRow.delivered_at).is_(None))
    return bool((await db.exec(select(open_task))).one())


async def mark_delivered(db: AsyncSession, task_id: str) -> None:
    """Mark the task's result delivered; not committed, so it lands with the write that delivers it."""
    await db.exec(
        update(TaskRow)
        .where(col(TaskRow.id) == task_id, col(TaskRow.delivered_at).is_(None))
        .values(delivered_at=func.now())
    )
