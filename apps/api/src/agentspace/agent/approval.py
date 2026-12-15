"""Tool approval (ADR-039): a `before_tool_call` gate that asks the user before a risky tool runs.

A tool whose `needs_approval` is set (bash, web_fetch, MCP tools) asks, unless the session allows it always
or runs with full access (ADR-063).
The gate writes a `tool_approval_request` event, waits for `answer` (from the user, through the run
manager) or the time limit, writes a `tool_approval_end`, then lets the call run or blocks it with a
reason the model reads. Calls are cleared one at a time (`loop.py`), so at most one question is open.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from agentspace.agent.events import ToolApprovalEndEvent, ToolApprovalRequestEvent
from agentspace.agent.hooks import BeforeToolCallContext, BeforeToolCallResult
from agentspace.agent.tool import Tool
from agentspace.ai.messages import AssistantMessage

log = logging.getLogger(__name__)

# How much a session's runs may do without asking (ADR-063): ask before risky tools, or never ask.
type ApprovalMode = Literal["ask", "full"]

# What the user picked: run this call, run it and every later call of the tool in this session, or skip it.
type Decision = Literal["once", "always", "deny"]

NOTE_MAX = 2000
"""Longest note a denial can carry to the model."""


class Answer(BaseModel):
    """The user's answer to one approval question."""

    decision: Decision
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    """With `deny`: why, for the model to read, e.g. "don't touch prod"."""


# Saves "always allow this tool" on the session, so its next runs don't ask either.
type AllowTool = Callable[[str], Awaitable[None]]
# Writes an event to the run's stream; the run's own `emit`.
type EmitApproval = Callable[[ToolApprovalRequestEvent | ToolApprovalEndEvent], Awaitable[None]]


def denial(note: str | None) -> str:
    """What the model reads for a call the user denied."""
    text = "The user denied this tool call. Don't run it again; ask the user or try another way."
    return f"{text}\nTheir note: {note}" if note else text


def blocked(outcome: Literal["deny", "timeout"], note: str | None, reason: str | None = None) -> BeforeToolCallResult:
    """Skip the call; the saved result says why for the UI too (`details.approval`), so a reload still shows it."""
    details = {"approval": {"outcome": outcome, "note": note}}
    return BeforeToolCallResult(block=True, reason=reason or denial(note), details=details)


class ApprovalGate:
    """One run's approvals: which tools ask, the question that is open now, and the answers so far."""

    def __init__(
        self,
        tools: Sequence[Tool],
        allowed: Iterable[str],
        *,
        emit: EmitApproval,
        allow_tool: AllowTool,
        timeout_seconds: float,
        mode: ApprovalMode = "ask",
    ) -> None:
        # Full access (ADR-063): nothing asks, so the run never waits for the user.
        self.asking = {tool.name for tool in tools if tool.needs_approval} if mode == "ask" else set()
        """Names of the tools that ask; the rest always run."""
        self.allowed = set(allowed)
        """Tools the user said "always" for in this session; they no longer ask."""
        self.emit = emit
        self.allow_tool = allow_tool
        self.timeout_seconds = timeout_seconds
        # TS: like a `{ id, resolve }` pair: the open question's call id, and the future its answer settles.
        self.open: tuple[str, asyncio.Future[Answer]] | None = None
        self.denied: tuple[AssistantMessage, str | None] | None = None
        """The reply the user denied a call of, and their note: the rest of its calls that ask are denied too."""

    @property
    def waiting(self) -> str | None:
        """The id of the tool call waiting for an answer, if any."""
        return self.open[0] if self.open else None

    def answer(self, tool_call_id: str, answer: Answer) -> bool:
        """Give the open question its answer; False if that call isn't waiting (answered, timed out, never asked)."""
        if self.open is None or self.open[0] != tool_call_id or self.open[1].done():
            return False
        self.open[1].set_result(answer)
        return True

    async def before_tool_call(self, ctx: BeforeToolCallContext) -> BeforeToolCallResult | None:
        """`LoopConfig.before_tool_call`: let the call run, or ask the user and wait for their answer."""
        call = ctx.tool_call
        if call.name not in self.asking or call.name in self.allowed:
            return None
        # The user already said no to a call of this reply: don't ask again for its siblings (opencode's reject).
        if self.denied is not None and self.denied[0] is ctx.assistant_message:
            return blocked("deny", self.denied[1])
        future: asyncio.Future[Answer] = asyncio.get_running_loop().create_future()
        # Open before the request is written, so an answer that comes back at once finds it.
        self.open = (call.id, future)
        expires_at = datetime.now(UTC) + timedelta(seconds=self.timeout_seconds)
        try:
            await self.emit(
                ToolApprovalRequestEvent(
                    tool_call_id=call.id, tool_name=call.name, arguments=call.arguments, expires_at=expires_at
                )
            )
            try:
                # TS: like `Promise.race` of the answer against a timer that rejects.
                async with asyncio.timeout(self.timeout_seconds):
                    answer = await future
            except TimeoutError:
                answer = None
        finally:
            # Also on cancellation (the user pressed Stop): a late answer then finds nothing open.
            self.open = None
        return await self.settle(ctx, answer)

    async def settle(self, ctx: BeforeToolCallContext, answer: Answer | None) -> BeforeToolCallResult | None:
        """Record the answer (None: none came in time) in the stream and the session, and decide the call."""
        call = ctx.tool_call
        if answer is None:
            await self.emit(ToolApprovalEndEvent(tool_call_id=call.id, outcome="timeout"))
            minutes = round(self.timeout_seconds / 60)
            limit = f"{minutes} minutes" if minutes > 1 else f"{round(self.timeout_seconds)} seconds"
            return blocked("timeout", None, f"The user didn't answer within {limit}, so this tool call was not run.")
        note = (answer.note or "").strip() or None
        await self.emit(ToolApprovalEndEvent(tool_call_id=call.id, outcome=answer.decision, note=note))
        if answer.decision == "deny":
            self.denied = (ctx.assistant_message, note)
            return blocked("deny", note)
        if answer.decision == "always":
            # In memory first: this run stops asking even if saving fails, as the user just said.
            self.allowed.add(call.name)
            try:
                await self.allow_tool(call.name)
            except Exception:
                # Only the next runs lose it (they ask again); the call the user allowed still runs.
                log.exception("Couldn't save 'always allow %s' on the session", call.name)
        return None
