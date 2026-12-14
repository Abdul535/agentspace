"""Subagents (ADR-052): run a child session for a parent's `subagent` call and hand back only its answer.

The child is a real session (`parent_session_id`) with its own `runs` row, claimed by the parent's worker
and driven inside the parent's tool call, so it never waits in the queue for a slot its parent holds.
It shares the parent's workspace, gets at most the parent's tools (never `subagent`), and is limited in
turns and time. Stopping the parent stops it; stopping it alone hands the parent an error result.
While it runs, the parent's card gets its progress, its open approval question included.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from agentspace.agent.events import (
    AgentEvent,
    EndReason,
    MessageEndEvent,
    ToolApprovalEndEvent,
    ToolApprovalRequestEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    TurnStartEvent,
)
from agentspace.agent.loop import Emit
from agentspace.agent.tool import OnUpdate, ToolResult
from agentspace.ai.messages import AssistantMessage, TextContent, UserMessage
from agentspace.config import Settings
from agentspace.runs import ActiveRun, LoopFn, RunManager, TooManyRunsError
from agentspace.session.models import SessionRow
from agentspace.tools.subagent import SUBAGENT, Delegate, SubagentArgs

log = logging.getLogger(__name__)

ANSWER_MAX_CHARS = 20_000
"""The most of a child's answer the parent's model reads; the rest stays in the child's chat."""

SUBAGENT_NOTE = (
    "You are a subagent: another agent gave you the task in the first message and will read only your final "
    "reply. Work on your own (nobody answers questions), then end with a reply that is the complete answer."
)
"""Added to the parent's system prompt for the child."""

# How a child is doing (live) or how it ended; the web app's card shows each one.
# TS: type SubagentStatus = "starting" | "running" | ...
type SubagentStatus = Literal[
    "starting", "running", "awaiting_approval", "done", "failed", "stopped", "timed_out", "max_turns", "interrupted"
]

# Builds the loop of a run this process drives; the worker's recipe builder in production.
# TS: type BuildLoop = (run: ActiveRun) => LoopFn
type BuildLoop = Callable[[ActiveRun], LoopFn]

# The model ids the catalog lists, or None when it can't say (unreachable, or it lists none).
type KnownModels = Callable[[], Awaitable[set[str] | None]]

# How each way the child's loop can end reads on the parent's card.
ENDED: dict[EndReason, SubagentStatus] = {
    "done": "done",
    "finish_turn": "done",
    "terminated": "done",
    "max_turns": "max_turns",
    "error": "failed",
    "aborted": "stopped",
    "interrupted": "interrupted",
}


def refused(text: str) -> ToolResult:
    """An error result for a call that started no child."""
    return ToolResult(content=[TextContent(text=text)], details={"status": "refused"}, is_error=True)


def cost_of(replies: list[AssistantMessage]) -> dict[str, Any]:
    """What the child's replies cost, summed as the web app sums a session (ADR-019)."""
    total = sum(reply.usage.cost.total for reply in replies)
    return {"total": total, "estimated": any(not reply.usage.cost.from_provider for reply in replies)}


def cut(text: str) -> tuple[str, bool]:
    """The answer as the parent's model reads it, and whether it was cut to fit."""
    if len(text) <= ANSWER_MAX_CHARS:
        return text, False
    rest = len(text) - ANSWER_MAX_CHARS
    return (
        f"{text[:ANSWER_MAX_CHARS]}\n\n[Cut: {rest} more characters. The full answer is in the subagent's chat.]",
        True,
    )


class Progress:
    """What the parent's card shows while the child runs, sent as tool updates as the child's events come in."""

    def __init__(self, session_id: str, on_update: OnUpdate | None, flag_parent: Callable[[bool], Awaitable[None]]):
        self.session_id = session_id
        self.on_update = on_update
        self.flag_parent = flag_parent
        """Marks the parent's run as waiting for the user while the child's question is open."""
        self.status: SubagentStatus = "starting"
        self.turns = 0
        self.activity: str | None = None
        """The tool the child is running now."""
        self.approval: ToolApprovalRequestEvent | None = None
        self.replies: list[AssistantMessage] = []

    async def see(self, event: AgentEvent) -> None:
        """Fold one child event in, and tell the card when it changes what the card shows."""
        # TS: `match` on classes is a switch over `instanceof` checks; `case X(turn=turn)` also reads a field.
        match event:
            case TurnStartEvent(turn=turn):
                self.status, self.turns = "running", turn
            case ToolExecutionStartEvent(tool_name=name):
                self.activity = name
            case ToolExecutionEndEvent():
                self.activity = None
            case MessageEndEvent(message=AssistantMessage() as reply):
                self.replies.append(reply)
            case ToolApprovalRequestEvent() as request:
                self.status, self.approval = "awaiting_approval", request
                await self.flag_parent(True)
            case ToolApprovalEndEvent():
                self.status, self.approval = "running", None
                await self.flag_parent(False)
            case _:
                return
        await self.send()

    async def send(self) -> None:
        """One update for the card: a line of text, and the facts it draws from."""
        if self.on_update is None:
            return
        line = {
            "starting": "Starting the subagent",
            "awaiting_approval": f"Waiting for you to allow {self.approval.tool_name if self.approval else 'a tool'}",
        }.get(self.status) or (f"Running {self.activity}" if self.activity else f"Working, turn {self.turns}")
        details = {
            "session_id": self.session_id,
            "status": self.status,
            "turns": self.turns,
            "activity": self.activity,
            "approval": self.approval.model_dump(mode="json") if self.approval else None,
            "cost": cost_of(self.replies),
        }
        await self.on_update(ToolResult.text(line, details))

    async def close(self) -> None:
        """The child is over: a question it left open no longer holds up the parent."""
        if self.approval is not None:
            self.approval = None
            await self.flag_parent(False)


class Subagents:
    """Starts, watches, limits and stops the children of one process's runs."""

    def __init__(self, runs: RunManager, build: BuildLoop, settings: Settings, known_models: KnownModels) -> None:
        self.runs = runs
        self.build = build
        self.settings = settings
        self.known_models = known_models

    def delegate(self, parent: ActiveRun, session: SessionRow) -> Delegate:
        """The `subagent` tool's port for one parent run of `session`."""

        async def run_child(args: SubagentArgs, on_update: OnUpdate | None) -> ToolResult:
            """One call: a child for `args`, its answer back."""
            return await self.run(parent, session, args, on_update)

        return run_child

    async def run(
        self, parent: ActiveRun, session: SessionRow, args: SubagentArgs, on_update: OnUpdate | None
    ) -> ToolResult:
        """Start a child for the call, wait for it within the time limit, and return what it said."""
        # Never offered to a child; checked here too, so a grandchild can't start even if it were.
        if session.parent_session_id is not None:
            return refused("A subagent can't start subagents of its own.")
        child = await self.child_session(session, args)
        if isinstance(child, ToolResult):
            return child
        try:
            run = await self.runs.start_child(child, UserMessage(content=args.task))
        except TooManyRunsError as exc:
            runs = "1 run" if exc.limit == 1 else f"{exc.limit} runs"
            return refused(
                f"The subagent couldn't start: the user is at their limit of {runs} at once, and this chat is one. "
                "Do the task yourself, or tell the user."
            )

        async def flag_parent(waiting: bool) -> None:
            """Show the parent's chat as waiting for the user too: the child isn't in the sidebar."""
            await self.runs.mark_awaiting(parent.run_id, waiting)

        progress = Progress(child.id, on_update, flag_parent)
        self.runs.start(run, self.watched(self.build(run), progress))
        timed_out = False
        try:
            await progress.send()
            # TS: like racing `done` against a timer; leaving the block early raises TimeoutError here.
            async with asyncio.timeout(self.settings.subagent_timeout_seconds):
                await run.done.wait()
        except TimeoutError:
            timed_out = True
            await self.stop(run, "aborted")
        except asyncio.CancelledError:
            # The parent was stopped, or its server is shutting down: the child ends the same way, first.
            await self.stop(run, parent.stop_reason)
            raise
        finally:
            await progress.close()
        return self.outcome(run, timed_out)

    async def child_session(self, session: SessionRow, args: SubagentArgs) -> SessionRow | ToolResult:
        """The child's session row, not saved yet; or an error result if the call asks for what it can't have."""
        mine = [name for name in session.tools if name != SUBAGENT]
        tools = mine
        if args.tools is not None:
            missing = [name for name in args.tools if name not in mine]
            if missing:
                return refused(
                    f"A subagent can only have tools this chat has ({', '.join(mine) or 'none'}); "
                    f"not {', '.join(missing)}."
                )
            tools = list(dict.fromkeys(args.tools))  # TS: [...new Set(args.tools)], in order
        model = args.model.strip() if args.model and args.model.strip() else session.model
        if model != session.model:
            known = await self.known_models()
            # Only refused when the catalog can say: an unknown model fails visibly in the child otherwise.
            if known is not None and model not in known:
                return refused(f"There is no model '{model}'. Leave `model` out to use this chat's model.")
        return SessionRow(
            user_id=session.user_id,
            parent_session_id=session.id,
            title=args.description,
            provider=session.provider,
            model=model,
            system_prompt=f"{session.system_prompt}\n\n{SUBAGENT_NOTE}",
            tools=tools,
            thinking_level=session.thinking_level,
            # "Always allow" carries over: the user already trusts these tools in this chat (ADR-039).
            allowed_tools=[name for name in session.allowed_tools if name in tools],
        )

    def watched(self, loop: LoopFn, progress: Progress) -> LoopFn:
        """The child's loop, with each event also shown on the parent's card."""

        async def run(emit: Emit) -> None:
            """The loop, its events copied to `progress` after the child's own Stream has them."""

            async def tee(event: AgentEvent) -> None:
                """Write the event for the child, then update the card; a failed update never fails the child."""
                await emit(event)
                try:
                    await progress.see(event)
                except Exception:
                    log.exception("Couldn't show subagent %s's progress on its parent's card", progress.session_id)

            await loop(tee)

        return run

    # TS: a static method: called on the class or an instance, it gets no `self`.
    @staticmethod
    async def stop(run: ActiveRun, reason: EndReason) -> None:
        """Stop the child and wait until its row and Stream say it is over."""
        if run.task is not None and not run.task.done():
            run.stop_reason = reason
            run.task.cancel()
        await run.done.wait()

    def outcome(self, run: ActiveRun, timed_out: bool) -> ToolResult:
        """What the parent's model reads: the child's answer, or why there is none, with its last words."""
        replies = [m for m in run.messages[run.history_size :] if isinstance(m, AssistantMessage)]
        # TS: `:=` names a value inside an expression; this is `replies.findLast((r) => r.text().trim())?.text() ?? ""`.
        last_words = next((text for reply in reversed(replies) if (text := reply.text().strip())), "")
        cancelled = run.task is not None and run.task.cancelled()
        reason: EndReason = run.reason or (run.stop_reason if cancelled else "error")
        status: SubagentStatus = "timed_out" if timed_out else ENDED[reason]
        answer, was_cut = cut(last_words)
        details = {
            "session_id": run.session_id,
            "status": status,
            "turns": len(replies),
            "cost": cost_of(replies),
            "cut": was_cut,
        }
        if status == "done":
            text = answer or "The subagent finished without writing an answer."
            return ToolResult(content=[TextContent(text=text)], details=details)
        error = replies[-1].error_message if replies and replies[-1].stop_reason == "error" else None
        minutes = round(self.settings.subagent_timeout_seconds / 60)
        why = {
            "failed": f"The subagent failed: {error or 'its run hit an error.'}",
            "stopped": "The user stopped the subagent before it finished.",
            "timed_out": f"The subagent ran out of time ({minutes or 1} min) and was stopped.",
            "max_turns": f"The subagent used all {self.settings.subagent_max_turns} of its turns before finishing.",
            "interrupted": "The server running the subagent stopped before it finished.",
        }[status]
        text = f"{why}\n\nIts last words:\n{answer}" if answer and status != "failed" else why
        return ToolResult(content=[TextContent(text=text)], details=details, is_error=True)
