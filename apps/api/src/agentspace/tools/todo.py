"""The `todo` tool (ADR-042): the model's task list for long jobs, after opencode's `todowrite`.

The tool keeps no state. Each call sends the whole list; the list is the `details.todos` of the latest
successful `todo` result in the transcript, which the web app reads (`apps/web/src/lib/todos.ts`).
shortcut: after compaction (ADR-009) the model no longer sees its older `todo` calls; add the current list
to the compaction summary if models are seen redoing finished work.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from agentspace.agent.tool import Tool, ToolContext, ToolResult

MAX_TODOS = 20
"""Most items in one list: a plan, not a backlog."""
MAX_TODO_TEXT = 200
"""Most characters in one item's text, after trimming."""

# TS: type TodoStatus = "pending" | "in_progress" | "completed" | "cancelled"
type TodoStatus = Literal["pending", "in_progress", "completed", "cancelled"]

# Statuses in the order the summary lists them after "completed".
OTHER_STATUSES: tuple[TodoStatus, ...] = ("in_progress", "pending", "cancelled")


# TS: a Pydantic model is a zod schema and its type in one: z.object({ content: z.string().trim()..., status: ... }).
class TodoItem(BaseModel):
    """One task in the list."""

    # TS: Annotated attaches the checks to the type, like z.string().trim().min(1).max(200).
    content: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TODO_TEXT),
        Field(description="What to do, in a few words"),
    ]
    status: Annotated[
        TodoStatus,
        Field(description="pending, in_progress (one at a time), completed, or cancelled (no longer needed)"),
    ]


class TodoParams(BaseModel):
    """Arguments of the `todo` tool: the whole new list."""

    todos: Annotated[
        list[TodoItem],
        Field(max_length=MAX_TODOS, description="The full updated list; it replaces the previous one"),
    ]


# TS: class TodoTool extends Tool<TodoParams>
class TodoTool(Tool[TodoParams]):
    """Replaces the session's task list; the user sees it next to the chat."""

    name = "todo"
    description = (
        "Create and update your task list for this session. The user sees it next to the chat as your plan "
        "and progress. Use it when a job has 3 or more distinct steps, or the user gives several tasks; skip it "
        "for a single simple task or a conversational reply. Send the full list on every call: it replaces the "
        "previous one, and an empty list clears it. Keep exactly one item in_progress while you work, mark it "
        "completed as soon as it is actually done, and call this only when the list changes. "
        f"At most {MAX_TODOS} items of {MAX_TODO_TEXT} characters."
    )
    params = TodoParams
    snippet = "Keep a task list the user sees, for jobs with several steps"
    guidelines = ("For a job with 3 or more steps, plan it with todo first and keep the list current as you go.",)

    async def execute(self, args: TodoParams, ctx: ToolContext) -> ToolResult:
        """Return the list for the UI and a one-line summary for the model; nothing is written anywhere else."""
        todos = [item.model_dump() for item in args.todos]
        return ToolResult.text(summarize(args.todos), {"todos": todos})


def summarize(todos: list[TodoItem]) -> str:
    """The model's view of the change, as opencode's `summarize`: counts per status, then what is in progress."""
    if not todos:
        return "Todo list cleared"

    def count(status: TodoStatus) -> int:
        """How many items have this status."""
        return sum(1 for item in todos if item.status == status)

    # TS: a list comprehension with a filter, like OTHER_STATUSES.filter(count).map((s) => `${count(s)} ...`).
    counts = [f"{count('completed')}/{len(todos)} completed"]
    counts += [f"{count(s)} {s.replace('_', ' ')}" for s in OTHER_STATUSES if count(s)]
    active = [f'"{item.content}"' for item in todos if item.status == "in_progress"]
    tail = f". In progress: {', '.join(active)}" if active else ""
    return f"Todo list updated: {', '.join(counts)}{tail}"
