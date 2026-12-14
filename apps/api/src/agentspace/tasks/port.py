"""What a tool, or a playbook step, needs to run work in the background (ADR-055): the `Background` port.

A caller hands `start` a `Work` function; the task manager runs it apart from the turn, records how it ended,
and brings its result back to the model as a message. The work reports progress through its `TaskHandle`.
"""

from collections.abc import Awaitable, Callable
from typing import Protocol

from agentspace.agent.tool import ToolResult
from agentspace.tasks.models import TaskKind, TaskRow


class TaskLimitError(Exception):
    """The session or the user already has as many tasks running as they may; the message is safe to show."""


class TaskHandle(Protocol):
    """What running work gets: its task's id, and a way to show how it is doing."""

    @property
    def id(self) -> str:
        """The task's id, as the model and the UI know it."""
        ...

    async def report(self, text: str) -> None:
        """Replace the task's progress text (a command's output tail); the task list shows the latest."""
        ...


# The work itself: it returns what the model reads, `details["status"]` naming a status other than done/failed.
# Stopping the task cancels it, so cleanup goes in a `finally`.
# TS: type Work = (task: TaskHandle) => Promise<ToolResult>
type Work = Callable[[TaskHandle], Awaitable[ToolResult]]


# TS: like an interface — any class with these members fits, no "implements" needed.
class Background(Protocol):
    """One session's background tasks, as one of its runs reaches them."""

    @property
    def command_timeout(self) -> float:
        """The longest a background command may run, in seconds."""
        ...

    @property
    def output_max_bytes(self) -> int:
        """The most output a background command may write before it is stopped."""
        ...

    async def start(
        self, kind: TaskKind, label: str, tool_call_id: str, work: Work, *, child_session_id: str | None = None
    ) -> TaskRow:
        """Record a running task and start `work`; returns at once. Raises `TaskLimitError` at a cap."""
        ...

    async def list(self) -> list[TaskRow]:
        """The session's recent tasks, newest first."""
        ...

    async def read(self, task_id: str) -> TaskRow | None:
        """One task of the session; an ended one's result counts as delivered, since the caller now has it."""
        ...

    async def stop(self, task_id: str) -> TaskRow | None:
        """Stop a task of the session for the model, which then has its result; None if there is no such task."""
        ...
