"""The `memory` tool (ADR-065 §2): the agent saves, rewrites or forgets a long-term memory.

It asks the user first like other tools that change something outside the chat (ADR-039), unless they allowed it
for the chat or the chat has full access (ADR-063). Its result carries `details.memory`, which the chat shows as
"Saved to memory" or "Forgot".
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from agentspace.agent.tool import Tool, ToolContext, ToolError, ToolResult
from agentspace.memory.recall import RunMemory
from agentspace.memory.store import MAX_CONTENT, MemoryError

MEMORY = "memory"


class MemoryParams(BaseModel):
    """Arguments of the `memory` tool."""

    action: Annotated[Literal["save", "forget"], Field(description="save a fact, or forget one by id")]
    content: Annotated[
        str | None,
        Field(default=None, description=f"For save: the fact, one or two plain sentences, at most {MAX_CONTENT} chars"),
    ] = None
    scope: Annotated[
        Literal["user", "project", "chat"],
        Field(
            description="For save: user (true in every chat: preferences, who they are), project (this agent's "
            "line of work: the repo, its tools and conventions), chat (a decision of this conversation only)"
        ),
    ] = "user"
    id: Annotated[
        str | None,
        Field(default=None, description="For forget: the memory's id. For save: an id to rewrite instead of adding"),
    ] = None


class MemoryTool(Tool[MemoryParams]):
    """Writes to the user's long-term memory through the run's `RunMemory`."""

    name = MEMORY
    description = (
        "Save, rewrite or forget a long-term memory: facts you will want in later chats with this user. Save "
        "stable, useful facts the user states or confirms (preferences, their setup, project conventions, "
        "decisions), one fact per call, in plain words. Never save secrets, passwords or keys, guesses, or what "
        "the user can see in the chat anyway. To correct a memory, save with its id; to drop a wrong or outdated "
        "one, forget it by id. Memories you already have are listed in the system prompt with their ids."
    )
    params = MemoryParams
    snippet = "Save, correct or forget a long-term memory about the user or this work"
    guidelines = (
        "When the user tells you a lasting preference or fact, or asks you to remember something, save it with "
        "memory; when they say a memory is wrong, correct or forget it.",
        # From Hermes Agent: an order saved as a memory is re-read in later chats as a standing instruction (ADR-098).
        'Write a memory as a plain fact ("Prefers short replies"), not an order to yourself ("Always reply briefly").',
    )
    needs_approval = True

    def __init__(self, memory: RunMemory) -> None:
        """Writes as the run's user, into the run's agent and chat."""
        self.memory = memory

    async def execute(self, args: MemoryParams, ctx: ToolContext) -> ToolResult:
        """Do the write and tell the model the outcome; the store's refusals come back as the tool's error."""
        try:
            if args.action == "forget":
                if not args.id:
                    raise ToolError("Give the id of the memory to forget.")
                row = await self.memory.forget(args.id)
                return ToolResult.text(
                    f"Forgot: {row.content}",
                    {"memory": {"action": "forgot", "id": row.id, "scope": row.scope, "content": row.content}},
                )
            if not args.content:
                raise ToolError("Give the fact to save as content.")
            row, changed = await self.memory.save(args.scope, args.content, args.id)
        except MemoryError as exc:
            raise ToolError(str(exc)) from exc
        if args.id:
            action, text = ("updated", "Updated memory") if changed else ("unchanged", "Already says that")
        else:
            action, text = ("saved", "Saved to memory") if changed else ("unchanged", "Already remembered")
        details = {"memory": {"action": action, "id": row.id, "scope": row.scope, "content": row.content}}
        return ToolResult.text(f"{text} [id: {row.id}]: {row.content}", details)
