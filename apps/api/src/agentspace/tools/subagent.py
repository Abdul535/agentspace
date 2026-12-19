"""The `subagent` tool (ADR-052): hand a self-contained task to a child session and get its answer back.

The tool is only the model-facing part: its arguments and description. Starting, watching, limiting and
stopping the child is `subagents.py`'s job, reached through the `Delegate` port the run recipe passes in.
"""

from collections.abc import Awaitable, Callable
from typing import ClassVar

from pydantic import BaseModel, Field

from agentspace.agent.tool import ExecutionMode, Tool, ToolContext, ToolResult

SUBAGENT = "subagent"
"""The tool's name, as session tool lists store it."""

TASK_MAX_CHARS = 50_000
"""Longest task a call can hand over; the child's whole first message."""


class SubagentArgs(BaseModel):
    """What the model sends: a label, the task, and optionally another model or fewer tools."""

    description: str = Field(min_length=1, max_length=80, description="A short 3-5 word label, shown to the user.")
    task: str = Field(
        min_length=1,
        max_length=TASK_MAX_CHARS,
        description="Everything the subagent needs to do the task: it sees none of this conversation.",
    )
    model: str | None = Field(
        default=None,
        description="A model id for the subagent, e.g. 'anthropic/claude-haiku-5.5'. Leave out to use this chat's "
        "model. Only set it when the user asks for a model, or for a much simpler task.",
    )
    tools: list[str] | None = Field(
        default=None,
        max_length=50,
        description="The tools the subagent may use, a subset of yours. Leave out to give it all of yours.",
    )
    agent: str | None = Field(
        default=None,
        max_length=60,
        description="The name of a custom agent the user @-mentioned in this chat, to run the task as: its "
        "instructions, model and allowed tools. Only an agent the user mentioned; leave out otherwise.",
    )
    background: bool = Field(
        default=False,
        description="Run it as a background task and return at once with its task id, so you can keep working; "
        "its answer arrives as a message when it ends (ADR-055).",
    )


# Runs one child for this call and returns what the parent's model reads; the context's `on_update` reports
# its progress, and its `tool_call_id` names the call a background child's task belongs to.
# TS: type Delegate = (args: SubagentArgs, ctx: ToolContext) => Promise<ToolResult>
type Delegate = Callable[[SubagentArgs, ToolContext], Awaitable[ToolResult]]


class SubagentTool(Tool[SubagentArgs]):
    """Delegates a task to a fresh agent in its own session and waits for its final answer."""

    name = SUBAGENT
    description = (
        "Start a subagent: a fresh agent in its own chat that does one self-contained task in this workspace "
        "and returns only its final answer. Use it for work that would fill this conversation with detail you "
        "don't need afterwards (searching many files, reading long output). It sees none of this conversation, "
        "so put everything it needs in `task`, and ask for the exact answer you want back. You wait for it to finish, "
        "unless you set `background`."
    )
    snippet = "Hand a self-contained task to a subagent and get its answer back"
    guidelines = (
        "Give a subagent a complete, standalone task and say what its answer should contain; "
        "don't use one for a quick read or command you can do yourself.",
    )
    params = SubagentArgs
    # One at a time, never beside other calls: a reply's calls must not edit the workspace while a child does.
    execution_mode: ClassVar[ExecutionMode] = "sequential"

    def __init__(self, delegate: Delegate) -> None:
        self.delegate = delegate

    async def execute(self, args: SubagentArgs, ctx: ToolContext) -> ToolResult:
        """Run the child and return its answer, or an error result saying why there is none."""
        return await self.delegate(args, ctx)
