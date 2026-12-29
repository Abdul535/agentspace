"""A group's run (ADR-110 §4, §5): give members their turns, one at a time, until the discussion settles or pauses.

Each turn is a run of the member's own chat, driven here on the group's worker as a subagent's is (ADR-052), so it
never waits in the queue for a slot its group holds. Its events show in the group as what the speaker is doing, its
approval questions as the group's own, and its final reply as one `member_turn` message, saved with the turn's end.
Nothing about the discussion is kept in memory: a run that died is picked up from the transcript by the next one.
"""

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.events import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    EndReason,
    MemberTurnEndEvent,
    MemberTurnStartEvent,
    MemberTurnState,
    MemberTurnUpdateEvent,
    MessageEndEvent,
    MessageStartEvent,
    ToolApprovalEndEvent,
    ToolApprovalRequestEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    TurnStartEvent,
)
from agentspace.agent.loop import Emit
from agentspace.agent.messages import (
    AgentMessage,
    GroupEventMessage,
    MemberTurnMessage,
    NoticeMessage,
    TurnCost,
    TurnOutcome,
)
from agentspace.ai.messages import AssistantMessage, UserMessage
from agentspace.config import Settings
from agentspace.groups.models import OpenTurn
from agentspace.groups.prompt import Teammate, TurnPrompt, turn_prompt
from agentspace.groups.store import Seat, news_for, open_turn, open_turns, seats_of, talk_of
from agentspace.groups.turns import Entry, Paused, Speak, is_pass, is_paused, next_turn
from agentspace.runs import ActiveRun, LoopFn, RunManager
from agentspace.session.models import SessionRow
from agentspace.session.store import SessionStore
from agentspace.subagents import BuildLoop, Subagents, cost_of

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    """What a member's own chat holds of one turn: its reply, or that there is none yet."""

    text: str | None
    """Its final reply; None when it never got to one."""
    error: str | None
    """The model's error, when that is what ended it."""
    tools: list[str]
    cost: TurnCost

    @classmethod
    def of(cls, messages: Sequence[AgentMessage]) -> "Answer":
        """Read the turn's messages, those after its prompt."""
        replies = [m for m in messages if isinstance(m, AssistantMessage)]
        last = replies[-1] if replies else None
        # A reply that calls tools is a step on the way; the turn's answer is the one that calls none.
        done = last is not None and last.stop_reason in ("stop", "length") and not last.tool_calls()
        used = [call.name for reply in replies for call in reply.tool_calls()]
        return cls(
            text=last.text().strip() if last is not None and done else None,
            error=last.error_message if last is not None and last.stop_reason == "error" else None,
            tools=list(dict.fromkeys(used)),  # TS: [...new Set(used)], in order
            cost=TurnCost.model_validate(cost_of(replies)),
        )


class Discussions:
    """Runs the groups of one process's worker."""

    def __init__(
        self, runs: RunManager, build: BuildLoop, settings: Settings, db_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        self.runs = runs
        self.build = build
        """Builds a member's run: the worker's own recipe, so it runs as it would in the agent's own chat."""
        self.settings = settings
        self.db_factory = db_factory

    async def refuse(self, emit: Emit, why: str) -> None:
        """End the group's run at once with a line saying why nobody can answer, such as a missing API key."""
        await emit(AgentStartEvent())
        await self.save(emit, NoticeMessage(text=why))
        await emit(AgentEndEvent(reason="error", new_messages=[]))

    async def run(self, run: ActiveRun, group: SessionRow, emit: Emit) -> None:
        """The group's whole run, from the messages it finds to its `agent_end`."""
        await emit(AgentStartEvent())
        await self.close_left_open(group, emit)
        async with self.db_factory() as db:
            talk = await talk_of(db, group.id)
        # A paused group runs again without a new message only when the user pressed Continue.
        if is_paused(talk):
            await self.save(emit, GroupEventMessage(event="continued"))
        while True:
            await self.take_queued(run, emit)
            async with self.db_factory() as db:
                seats = await seats_of(db, group.id)
                talk = await talk_of(db, group.id)
            step = self.next(seats, talk)
            if isinstance(step, Speak):
                await self.speak(run, group, seats, step, emit)
                continue
            # The last look at the queue: from here on the run refuses messages, so none is taken and then forgotten.
            if late := run.take_queued_or_close():
                for message in late:
                    await self.save(emit, message)
                continue
            if isinstance(step, Paused):
                names = {seat.row.id: seat.row.name for seat in seats}
                await self.save(
                    emit,
                    GroupEventMessage(event="paused", reason=step.reason, waiting=[names[id] for id in step.waiting]),
                )
            break
        await emit(AgentEndEvent(reason="done", new_messages=run.messages[run.history_size :]))

    def next(self, seats: Sequence[Seat], talk: Sequence[Entry]):
        """`next_turn` with this server's limits."""
        return next_turn(
            [seat.member for seat in seats],
            talk,
            max_rounds=self.settings.group_max_rounds,
            max_replies=self.settings.group_max_replies,
        )

    @staticmethod
    async def save(emit: Emit, message: AgentMessage) -> None:
        """Add a message to the group's transcript and stream."""
        await emit(MessageStartEvent(message=message))
        await emit(MessageEndEvent(message=message))

    async def take_queued(self, run: ActiveRun, emit: Emit) -> None:
        """Save what the user sent while a member spoke; the discussion then starts afresh on it."""
        while taken := [*run.steering.drain(), *run.follow_ups.drain()]:
            for message in taken:
                await self.save(emit, message)

    async def close_left_open(self, group: SessionRow, emit: Emit) -> None:
        """Post the outcome of a turn whose group run died before it could: the reply if there was one, else that the
        member was cut off (it then speaks again if it is still its turn)."""
        async with self.db_factory() as db:
            left = await open_turns(db, group.id)
        for row, turn in left:
            async with self.db_factory() as db:
                answer = Answer.of(await SessionStore(db, group.user_id).messages(row.session_id, start=turn.start))
            message = self.outcome(row.id, row.name, row.handle, row.session_id, turn, answer, cut_off="interrupted")
            await self.save(emit, message)

    async def speak(self, run: ActiveRun, group: SessionRow, seats: Sequence[Seat], step: Speak, emit: Emit) -> None:
        """One member's turn: its prompt, its run, and its outcome in the group."""
        seat = next(seat for seat in seats if seat.row.id == step.member.id)
        row = seat.row
        async with self.db_factory() as db:
            news = await news_for(db, row)
        prompt = turn_prompt(
            TurnPrompt(
                speaker=teammate(seat),
                teammates=[teammate(other) for other in seats if other is not seat],
                messages=news.messages,
                skipped=news.skipped,
                first=row.seen_through < 0,
                named=step.named,
                resumed=step.resumed,
            )
        )
        opened: list[OpenTurn] = []

        async def begin(db: AsyncSession, run_id: str, start: int) -> SessionRow:
            """Record the turn in the transaction that saves its prompt and its run (ADR-110 §5)."""
            opened[:] = [OpenTurn(run_id=run_id, round=step.round, seen=news.seen, start=start)]
            return await open_turn(db, group, seat, opened[0])

        turn = await self.runs.start_member(run, row.session_id, UserMessage(content=prompt), begin)
        names = {other.row.id: other.row.name for other in seats}
        speaker = Speaker(
            MemberTurnState(
                member_id=row.id,
                name=row.name,
                handle=row.handle,
                session_id=row.session_id,
                round=step.round,
                next=[names[id] for id in step.waiting],
            ),
            group_run=run,
            member_run=turn,
            emit=emit,
        )
        try:
            await emit(MemberTurnStartEvent(turn=speaker.state))
        except BaseException:
            await self.runs.fail(turn)  # claimed but never started; the next run of the group closes the turn
            raise

        def message(cut_off: TurnOutcome, why: str | None = None) -> MemberTurnMessage:
            """The turn's outcome in the group, from what its chat holds now."""
            answer = Answer.of(turn.messages[turn.history_size :])
            return self.outcome(row.id, row.name, row.handle, row.session_id, opened[0], answer, cut_off, why)

        self.runs.start(turn, speaker.watched(self.build(turn)))
        why: str | None = None
        try:
            # TS: like racing `done` against a timer; leaving the block early raises TimeoutError here.
            async with asyncio.timeout(self.settings.group_turn_timeout_seconds):
                await turn.done.wait()
        except TimeoutError:
            await Subagents.stop(turn, "aborted")
            why = f"It ran out of time ({max(1, round(self.settings.group_turn_timeout_seconds / 60))} min)."
        except asyncio.CancelledError:
            # Stop, or the server is shutting down: the speaker ends first, then its turn says so in the group.
            reason: EndReason = run.stop_reason

            async def cut_off() -> None:
                """End the speaker's run, then post that it was cut off."""
                await Subagents.stop(turn, reason)
                await self.save(emit, message("stopped" if reason == "aborted" else "interrupted"))

            # In a task of its own: a second Stop would otherwise cancel this too, and the turn would never say so.
            ending = asyncio.create_task(cut_off(), name=f"cut-off:{turn.session_id}")
            while not ending.done():
                # TS: `wait` is like `Promise.allSettled`: cancelling it leaves the task it waits for running.
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait([ending])
            ending.result()  # raises what went wrong, if anything did
            raise
        if why is None and turn.reason == "max_turns":
            why = f"It used all {self.settings.max_turns} of its steps before it replied."
        await speaker.close()
        said = message("failed", why)
        await self.save(emit, said)
        await emit(MemberTurnEndEvent(member_id=row.id, outcome=said.outcome))

    @staticmethod
    def outcome(
        member_id: str,
        name: str,
        handle: str,
        session_id: str,
        turn: OpenTurn,
        answer: Answer,
        cut_off: TurnOutcome,
        why: str | None = None,
    ) -> MemberTurnMessage:
        """The group's message for a turn; `cut_off` is what it is when the member never got to a reply."""
        outcome: TurnOutcome = cut_off
        reason: str | None = None
        text = ""
        if answer.text:
            # A finished reply counts, even when the turn was stopped or timed out right after it.
            outcome = "passed" if is_pass(answer.text) else "said"
            text = answer.text if outcome == "said" else ""
        elif answer.text is not None:
            outcome, reason = "failed", "It finished without writing a reply."
        elif outcome == "failed":
            reason = why or answer.error or "Its run stopped before it replied."
        return MemberTurnMessage(
            member_id=member_id,
            name=name,
            handle=handle,
            session_id=session_id,
            run_id=turn.run_id,
            round=turn.round,
            seen=turn.seen,
            outcome=outcome,
            text=text,
            reason=reason,
            tools=answer.tools,
            cost=answer.cost,
        )


def teammate(seat: Seat) -> Teammate:
    """The member as the others are told about it."""
    return Teammate(name=seat.row.name, handle=seat.row.handle, description=seat.agent.description)


class Speaker:
    """Shows in the group what the speaking member does, as its events come in."""

    def __init__(self, state: MemberTurnState, *, group_run: ActiveRun, member_run: ActiveRun, emit: Emit) -> None:
        self.state = state
        self.group_run = group_run
        self.member_run = member_run
        self.emit = emit
        self.question: ToolApprovalRequestEvent | None = None
        """The member's open approval question, shown as the group's."""

    def watched(self, loop: LoopFn) -> LoopFn:
        """The member's loop, with each event also seen here."""

        async def run(emit: Emit) -> None:
            """The loop, its events shown in the group after the member's own Stream has them."""

            async def tee(event: AgentEvent) -> None:
                """Write the event for the member, then for the group; a failed update never fails the member."""
                await emit(event)
                try:
                    await self.see(event)
                except Exception:
                    log.exception("Couldn't show member %s's progress in its group", self.state.member_id)

            await loop(tee)

        return run

    async def see(self, event: AgentEvent) -> None:
        """Fold one event of the member's in, and tell the group when it changes what is shown."""
        # TS: `match` on classes is a switch over `instanceof` checks; `case X(turn=turn)` also reads a field.
        match event:
            case TurnStartEvent(turn=turn):
                change: dict[str, object] = {"status": "working", "turns": turn}
            case ToolExecutionStartEvent(tool_name=name):
                change = {"tool": name}
            case ToolExecutionEndEvent():
                change = {"tool": None}
            case ToolApprovalRequestEvent() as request:
                # The question is asked in the group too, and an answer given there reaches the member's own gate.
                self.question = request
                self.group_run.approvals = self.member_run.approvals
                await self.emit(request)
                change = {"status": "awaiting_approval"}
            case ToolApprovalEndEvent() as answered:
                self.question = None
                await self.emit(answered)
                change = {"status": "working"}
            case _:
                return
        self.state = self.state.model_copy(update=change)
        await self.emit(MemberTurnUpdateEvent(turn=self.state))

    async def close(self) -> None:
        """The turn is over: a question it left open no longer waits for the user."""
        self.group_run.approvals = None
        if self.question is not None:
            await self.emit(ToolApprovalEndEvent(tool_call_id=self.question.tool_call_id, outcome="timeout"))
            self.question = None
