"""Subagents (ADR-052): run a child session for a parent's `subagent` call and hand back only its answer.

The child is a real session (`parent_session_id`) with its own `runs` row, claimed by the parent's worker
and driven inside the parent's tool call, so it never waits in the queue for a slot its parent holds.
It shares the parent's workspace, gets at most the parent's tools (never `subagent`), and is limited in
turns and time. Stopping the parent stops it; stopping it alone hands the parent an error result.
While it runs, the parent's card gets its progress, its open approval question included. With `background`, the
child is owned by a background task instead of the call (ADR-055): the call returns at once, the parent's run can
end, and the answer comes back as the task's result.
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
from agentspace.agent.tool import OnUpdate, ToolContext, ToolResult
from agentspace.agents.models import AgentRow
from agentspace.ai.messages import AssistantMessage, TextContent, UserMessage, mentions_of
from agentspace.config import Settings
from agentspace.runs import ActiveRun, LoopFn, RunManager, TooManyRunsError
from agentspace.session.models import SessionRow
from agentspace.tasks.manager import TaskManager
from agentspace.tasks.port import TaskHandle, TaskLimitError
from agentspace.tools.bash import BACKGROUND_NOTE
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

# One of a user's custom agents by (user id, agent id), or None when it is missing or someone else's (ADR-064).
type FindAgent = Callable[[str, str], Awaitable[AgentRow | None]]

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

    def __init__(
        self,
        runs: RunManager,
        build: BuildLoop,
        settings: Settings,
        known_models: KnownModels,
        tasks: TaskManager | None = None,
        find_agent: FindAgent | None = None,
    ) -> None:
        self.runs = runs
        self.build = build
        self.settings = settings
        self.known_models = known_models
        self.tasks = tasks
        """Where background children run (ADR-055); None leaves `background` refused."""
        self.find_agent = find_agent
        """Looks up an `@`-mentioned agent for `agent` (ADR-064); None leaves `agent` refused."""

    def delegate(self, parent: ActiveRun, session: SessionRow) -> Delegate:
        """The `subagent` tool's port for one parent run of `session`."""

        async def run_child(args: SubagentArgs, ctx: ToolContext) -> ToolResult:
            """One call: a child for `args`, its answer back (or, in the background, its task's id)."""
            return await self.run(parent, session, args, ctx)

        return run_child

    async def run(self, parent: ActiveRun, session: SessionRow, args: SubagentArgs, ctx: ToolContext) -> ToolResult:
        """Start a child for the call, wait for it within the time limit, and return what it said."""
        # Never offered to a child; checked here too, so a grandchild can't start even if it were.
        if session.parent_session_id is not None:
            who = "An agent in a group" if session.kind == "member" else "A subagent"
            return refused(f"{who} can't start subagents of its own.")
        if args.background and self.tasks is None:
            return refused("Background subagents aren't available here. Leave out `background`.")
        agent = await self.mentioned_agent(parent, session, args.agent) if args.agent else None
        if isinstance(agent, ToolResult):
            return agent
        child = await self.child_session(session, args, agent)
        if isinstance(child, ToolResult):
            return child
        try:
            run = await self.runs.start_child(child, UserMessage(content=args.task), priority=parent.priority)
        except TooManyRunsError as exc:
            runs = "1 run" if exc.limit == 1 else f"{exc.limit} runs"
            return refused(
                f"The subagent couldn't start: the user is at their limit of {runs} at once, and this chat is one. "
                "Do the task yourself, or tell the user."
            )

        if args.background:
            return await self.start_background(session, run, args, ctx)

        async def flag_parent(waiting: bool) -> None:
            """Show the parent's chat as waiting for the user too: the child isn't in the sidebar."""
            await self.runs.mark_awaiting(parent.run_id, waiting)

        progress = Progress(child.id, ctx.on_update, flag_parent)
        return await self.wait_for(run, progress, lambda: parent.stop_reason)

    async def start_background(
        self, session: SessionRow, run: ActiveRun, args: SubagentArgs, ctx: ToolContext
    ) -> ToolResult:
        """Hand the claimed child to a background task, and tell the model its id; an error result at a cap."""
        assert self.tasks is not None  # checked by `run` before the child was claimed

        async def work(task: TaskHandle) -> ToolResult:
            """The child, its progress on the task list; stopping the task stops it."""

            async def report(partial: ToolResult) -> None:
                """The card's progress line, as the task's progress text."""
                await task.report("".join(c.text for c in partial.content if isinstance(c, TextContent)))

            async def no_flag(_waiting: bool) -> None:
                """The parent's run may be over: the task card shows the child's question instead."""

            return await self.wait_for(run, Progress(run.session_id, report, no_flag), lambda: "aborted")

        try:
            row = await self.tasks.start(
                session,
                kind="subagent",
                label=args.description,
                tool_call_id=ctx.tool_call_id or "",
                work=work,
                child_session_id=run.session_id,
            )
        except TaskLimitError as exc:
            await self.runs.fail(run)  # claimed but never started: its row ends, so it holds no slot
            return refused(str(exc))
        details = {"session_id": run.session_id, "status": "background", "task_id": row.id, "turns": 0}
        return ToolResult.text(f"Started the subagent in the background as task {row.id}. {BACKGROUND_NOTE}", details)

    async def wait_for(self, run: ActiveRun, progress: Progress, stop_reason: Callable[[], EndReason]) -> ToolResult:
        """Start the claimed child, wait for it within the time limit, and return what it said.

        Cancelled (its parent or its task stopped), it stops the child first, as `stop_reason` says.
        """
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
            await self.stop(run, stop_reason())
            raise
        finally:
            await progress.close()
        return self.outcome(run, timed_out)

    async def mentioned_agent(self, parent: ActiveRun, session: SessionRow, name: str) -> AgentRow | ToolResult:
        """The custom agent `name` the user `@`-mentioned in this chat (ADR-064); an error result for any other.

        Only a mentioned agent: the model never picks one of the user's agents on its own.
        """
        mentioned = {
            block.name.casefold(): block.agent_id
            for message in [*parent.earlier, *parent.messages]  # a mention from before a summary still counts
            if isinstance(message, UserMessage)
            for block in mentions_of(message.content)
            if block.kind == "agent" and block.agent_id
        }
        agent_id = mentioned.get(name.strip().casefold())
        if agent_id is None:
            names = ", ".join(sorted(mentioned)) or "none"
            return refused(
                f"You can only hand a task to an agent the user @-mentioned in this chat (mentioned: {names}). "
                "Leave out `agent` to start a plain subagent."
            )
        row = await self.find_agent(session.user_id, agent_id) if self.find_agent else None
        if row is None:
            return refused(f"The agent {name} was deleted, so it can't take the task. Tell the user.")
        return row

    async def child_session(
        self, session: SessionRow, args: SubagentArgs, agent: AgentRow | None = None
    ) -> SessionRow | ToolResult:
        """The child's session row, not saved yet; or an error result if the call asks for what it can't have.

        With a mentioned `agent` (ADR-064) the child runs as it: its instructions and default model, and only the
        tools both this chat and that agent allow, since the worker applies the child's agent policy to what the
        child stores (ADR-059 §3).
        """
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
        default_model = agent.model if agent else session.model
        model = args.model.strip() if args.model and args.model.strip() else default_model
        if model != default_model:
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
            system_prompt=f"{agent.instructions if agent else session.system_prompt}\n\n{SUBAGENT_NOTE}",
            tools=tools,
            thinking_level=session.thinking_level,
            # "Always allow" carries over: the user already trusts these tools in this chat (ADR-039).
            allowed_tools=[name for name in session.allowed_tools if name in tools],
            # A helper never asks more, or less, than the chat that started it (ADR-063).
            approval_mode=session.approval_mode,
            # The child runs as its parent's agent, so it is held to the same allow-lists (ADR-059 §2); or as the
            # mentioned agent, held to its own lists on top of the tools stored here (ADR-064).
            agent_id=agent.id if agent else session.agent_id,
            agent_name=agent.name if agent else session.agent_name,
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
