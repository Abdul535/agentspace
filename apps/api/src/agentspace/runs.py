"""Runs the server owns (ADR-007), queued by the API and driven by workers (ADR-029, ADR-037).

The HTTP request that starts a run only queues it and is its first watcher: closing
it stops the listening, not the run. A `runs` row in Postgres is the run's job: the
API inserts it `queued`, and a worker (`worker.py`) takes it, turning it `running`
under its own name. The driving worker checks in every few seconds; a run whose
worker goes silent, in Postgres and in Redis (ADR-079), is marked interrupted by
whichever process notices, never run again. The worker writes the run's events to
the session's Redis Stream (`run_log.py`), so any server can stream them, resume a
dropped stream from its last id (ADR-028), or rebuild the run so far as a
`RunSnapshot`. Stop, steer and follow-up requests reach the driving worker through
its control Stream, or the queued row.

A worker takes people's runs before background ones (scheduled prompts, background results): a background run
counts as queued `BACKGROUND_WAIT` later than it was, so it goes ahead of people who came after that, and each
worker gives background runs only its share of slots (ADR-084).

While a run is going, the user can queue messages (ADR-003 step 14): steering goes
in after the current turn, follow-ups once the run would otherwise stop. Background tasks' results
(ADR-055) go in at the same polls, read from Postgres, so a run on any worker gets them; a run queued
on the session saves the ones waiting before its prompt. A run whose session has no task open, and that starts
none, skips that read (ADR-094).
"""

import asyncio
import contextlib
import json
import logging
import os
import socket
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, Float, and_, func, insert, or_, union_all, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import Select

from agentspace.agent.approval import Answer, ApprovalGate
from agentspace.agent.events import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    EndReason,
    MemberTurnEndEvent,
    MemberTurnStartEvent,
    MemberTurnState,
    MemberTurnUpdateEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    RunQueuedEvent,
    ToolApprovalEndEvent,
    ToolApprovalRequestEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
)
from agentspace.agent.loop import Emit
from agentspace.agent.messages import AgentMessage, MemberTurnMessage, PlaybookStepMessage, TaskResultMessage
from agentspace.agent.tool import ToolResult
from agentspace.ai.messages import AssistantMessage, TextContent, ThinkingContent, UserMessage
from agentspace.ai.provider import TextDeltaEvent, ThinkingDeltaEvent, ToolCallEndEvent
from agentspace.groups.store import close_turn
from agentspace.metrics import MetricSink, swept_record
from agentspace.run_log import Control, Entry, RunLog, RunWriter
from agentspace.session.db import release
from agentspace.session.images import load_image_bytes
from agentspace.session.models import LOCAL_USER_ID, RunKind, RunPriority, RunRow, RunStatus, SessionRow, UserRow
from agentspace.session.store import RunHistory, SessionStore, Tail
from agentspace.stream_hub import FeedCut, StreamHub
from agentspace.tasks.models import TaskRow
from agentspace.tasks.store import has_open_tasks, mark_delivered, pending_results
from agentspace.tracing import RunTrace, Tracer

log = logging.getLogger(__name__)

ABORT_WAIT_SECONDS = 10.0
"""How long a stop request for another server's run waits for it to end before answering "on its way"."""
BACKGROUND_WAIT = timedelta(minutes=5)
"""How much later than it was queued a background run counts as queued (ADR-084): people who come up to this much
after it go first, everyone later waits behind it, so it is never held back for ever. As long as the spread of
schedules set for the same time (`schedules.timing.SPREAD`), so people typing during a burst go ahead of all of it."""

# How each way a run can end is recorded on its row.
STATUS: dict[EndReason, RunStatus] = {
    "done": "done",
    "max_turns": "done",
    "finish_turn": "done",
    "terminated": "done",
    "aborted": "aborted",
    "error": "error",
    "interrupted": "interrupted",
}


class RunSnapshot(BaseModel):
    """First event of `GET /sessions/{id}/events`: where the run is, so a late client can catch up."""

    type: Literal["run_snapshot"] = "run_snapshot"
    running: bool
    start: int = 0
    """The transcript position of `messages[0]`: the client has, or pages in, the messages before it (ADR-077)."""
    messages: list[AgentMessage]
    """The transcript from `start` on, the run's finished messages included: what the client asked for (only what it
    lacks, `GET .../events?after=`), or the newest messages."""
    streaming: AssistantMessage | None = None
    """The assistant reply being written right now, as far as it got."""
    pending_tools: list[str] = []
    """Ids of tool calls still executing."""
    queued: bool = False
    """The run waits for a free worker (ADR-037); its `agent_start` ends the wait."""
    approval: ToolApprovalRequestEvent | None = None
    """The tool call waiting for the user to allow or deny it (ADR-039), if any."""
    retry: AutoRetryStartEvent | None = None
    """The failed reply being tried again (ADR-049), until that call answers or fails for good."""
    tool_progress: dict[str, ToolResult] = {}
    """The latest update of each tool call still executing, by call id: a subagent's progress (ADR-052), bash so far."""
    speaking: MemberTurnState | None = None
    """In a group, the member whose turn it is and what it is doing (ADR-110)."""


# The loop with everything bound except `emit`, which the manager supplies.
# TS: type LoopFn = (emit: Emit) => Promise<void>
type LoopFn = Callable[[Emit], Awaitable[None]]

# Loads the saved messages a snapshot sends, up to a transcript length (None: all saved so far), oldest first.
type LoadMessages = Callable[[int | None], Awaitable[Tail]]


# Reads the session's background results not yet in the transcript (ADR-055).
type ReadResults = Callable[[], Awaitable[list[TaskResultMessage]]]

# Stops a background task this process drives, asked through its control Stream (ADR-055): its id, and who asked.
type StopTask = Callable[[str, str], None]


# How many queued messages one poll hands over: all of them, or the oldest one (pi's default).
type QueueMode = Literal["all", "one_at_a_time"]
type QueueKind = Literal["steer", "follow_up"]


class MessageQueue:
    """Messages waiting for the loop to pick them up, after pi's `PendingMessageQueue`."""

    def __init__(self, mode: QueueMode = "one_at_a_time") -> None:
        self.mode: QueueMode = mode
        self.messages: list[UserMessage] = []

    def drain(self) -> list[AgentMessage]:
        """Take what this poll delivers, oldest first."""
        count = len(self.messages) if self.mode == "all" else min(1, len(self.messages))
        taken: list[AgentMessage] = list(self.messages[:count])
        del self.messages[:count]  # TS: this.messages.splice(0, count)
        return taken


class SessionBusyError(Exception):
    """The session already has a run."""


class RunRefusedError(Exception):
    """The run can't do anything with the transcript as it is (nothing to continue or compact); safe to show."""


# Says why a run of this transcript would be pointless, or None to queue it.
type Refuse = Callable[[list[AgentMessage]], str | None]
# Records what the run with this id needs inside the queueing transaction, or says why it can't be queued.
type Claim = Callable[[AsyncSession, str], Awaitable[str | None]]
# Records a member's turn as begun, given its run's id and where its answer will start; returns its chat's row.
type BeginTurn = Callable[[AsyncSession, str, int], Awaitable[SessionRow]]


@dataclass(frozen=True)
class QueuedRun:
    """A run the API queued: its id, and the Stream entry its watchers read from."""

    run_id: str
    start_id: str


@dataclass(frozen=True)
class QueueStats:
    """How far behind the workers are (ADR-037 §10)."""

    queued: int
    """Every queued run, people's and background ones."""
    oldest_seconds: float
    """How long the oldest queued run of a person's has waited; 0 with none. What people feel, so it is alarmed on."""
    oldest_background_seconds: float
    """How long the oldest queued background run has waited; 0 with none (ADR-084)."""


CHILD_REFUSAL = "This is a subagent's chat: it only runs for its parent chat's call. Talk to the parent chat instead."
"""Why a run of a subagent's session can't be queued (ADR-052)."""
MEMBER_REFUSAL = (
    "This is an agent's own chat in a group: it only runs when the group gives it a turn. Write in the group."
)
"""Why a run of a group member's session can't be queued (ADR-110)."""
GROUP_REFUSAL = "A group can't do that: it only takes messages, which its agents answer in turn."
"""Why a group can't have any run but its own kind (ADR-110)."""


class TooManyRunsError(Exception):
    """The user already has as many runs going as they may (ADR-026)."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.limit = limit


# TS: @dataclass writes the constructor from the fields; eq=False keeps identity equality.
@dataclass(eq=False)
class ActiveRun:
    """One session's run on the server driving it: its task, its queues and the state a snapshot shows."""

    session_id: str
    messages: list[AgentMessage]
    """The history the run read at its start (`SessionStore.history`), plus every message the run has finished."""
    history_size: int
    start: int = 0
    """The transcript position of `messages[0]`: a run reads from where the model's context starts (ADR-077)."""
    earlier: list[AgentMessage] = field(default_factory=list)
    """Messages before `start` the run still reads (`RunHistory.earlier`), oldest first."""
    user_id: str = LOCAL_USER_ID
    """Who owns the session; their runs at once are capped (ADR-026)."""
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    """The run's `runs` row; every entry it writes to the session's Stream carries it."""
    kind: RunKind = "continue"
    """What the worker runs (ADR-037)."""
    priority: RunPriority = RunPriority.PERSON
    """Whose wait it is (ADR-084): a worker gives background runs only its share of slots."""
    queued: bool = False
    """Waiting for a worker: a snapshot folded from the Stream says so until the run's `agent_start`."""
    # TS: `field(default_factory=...)` gives each instance a fresh value; a plain `= []` would be shared.
    streaming: AssistantMessage | None = None
    pending_tools: list[str] = field(default_factory=list)
    task: asyncio.Task[None] | None = None
    writer: RunWriter | None = None
    """Writes the run's events to its Stream once `RunManager.start` sets it; None on a snapshot's state."""
    reason: EndReason | None = None
    """Why the loop said it ended, from its latest `agent_end`; None while it hasn't."""
    stop_reason: EndReason = "aborted"
    """What a cancelled run ends as: stopped by the user, or interrupted by the server (shutdown, lost row)."""
    done: asyncio.Event = field(default_factory=asyncio.Event)
    """Set once the run's row and Stream say it is over."""
    steering: MessageQueue = field(default_factory=MessageQueue)
    follow_ups: MessageQueue = field(default_factory=MessageQueue)
    accepting: bool = True
    """Whether queued messages can still reach the model; False once the run has made its last poll."""
    trace: RunTrace = field(default_factory=RunTrace)
    """The run's Langfuse trace (ADR-018); a no-op until `RunManager.start` sets it, or when tracing is off."""
    approvals: ApprovalGate | None = None
    """Where the user's answers go (ADR-039); set by the run recipe once it knows the run's tools."""
    approval: ToolApprovalRequestEvent | None = None
    """The question open now, as a snapshot shows it."""
    retry: AutoRetryStartEvent | None = None
    """The retry under way now (ADR-049), as a snapshot shows it."""
    tool_progress: dict[str, ToolResult] = field(default_factory=dict)
    """The latest update of each running tool call, as a snapshot shows it."""
    results: ReadResults | None = None
    """Background tasks' results waiting for the model (ADR-055); set by `RunManager.start`."""
    expects_results: bool = False
    """Whether a background result can reach this run, so its polls read them (ADR-094): the session had a task
    open when the run started, or the run started one. Never turned off: a result is only ever read too often."""
    speaking: MemberTurnState | None = None
    """In a group's run, the member speaking now (ADR-110), as a snapshot shows it."""

    @property
    def ended(self) -> bool:
        """Whether the loop already sent an `agent_end`."""
        return self.reason is not None

    def queue(self, kind: QueueKind, message: UserMessage) -> bool:
        """Queue a message for the loop; False if the run will never pick it up."""
        if not self.accepting:
            return False
        (self.steering if kind == "steer" else self.follow_ups).messages.append(message)
        return True

    async def waiting_results(self) -> list[AgentMessage]:
        """Background results for the model, before the user's queued messages: they ended earlier."""
        # Most chats never start a task: skipping their read saves a transaction per turn (ADR-094).
        if self.results is None or not self.expects_results:
            return []
        return list(await self.results())

    async def take_steering(self) -> list[AgentMessage]:
        """`LoopConfig.get_steering_messages` for this run."""
        return [*await self.waiting_results(), *self.steering.drain()]

    async def take_follow_ups(self) -> list[AgentMessage]:
        """`LoopConfig.get_follow_up_messages` for this run."""
        # Awaited before the drain: a message queued during the read is still in the drain.
        # A task that ends after the read is delivered by its own run once this one ends (ADR-055 §3).
        taken = [*await self.waiting_results(), *self.follow_ups.drain()]
        # The loop polls follow-ups only after an empty steering poll, and ends when this is empty too.
        # Neither poll awaits anything, so no message can slip in between: from here, refuse new ones.
        if not taken:
            self.accepting = False
        return taken

    def take_queued_or_close(self) -> list[AgentMessage]:
        """All the user queued, of both kinds; with nothing there, the run refuses messages from here on.

        For a run that saves them itself (a group's, ADR-110). Not async: nothing can be queued between the look and
        the close, so no message is accepted and then forgotten.
        """
        taken = [*self.steering.drain(), *self.follow_ups.drain()]
        if not taken:
            self.accepting = False
        return taken

    def snapshot(self) -> RunSnapshot:
        """The run's state now; copied, because the run keeps changing it after this returns."""
        return RunSnapshot(
            running=True,
            start=self.start,
            messages=list(self.messages),
            streaming=self.streaming.model_copy(deep=True) if self.streaming else None,
            pending_tools=list(self.pending_tools),
            queued=self.queued,
            approval=self.approval,
            retry=self.retry,
            tool_progress=dict(self.tool_progress),
            speaking=self.speaking,
        )

    def track(self, event: AgentEvent) -> None:
        """Keep the snapshot state current: finished messages, the reply in progress, running tools."""
        # TS: `match` on classes is like a switch over `instanceof` checks; `case X(message=m)` also reads a field.
        match event:
            case MessageStartEvent(message=AssistantMessage() as message):
                self.streaming = message.model_copy(deep=True)
            case MessageUpdateEvent(event=TextDeltaEvent(delta=delta)) if self.streaming:
                content = self.streaming.content
                # Deltas extend the last text block, as the provider streamed them.
                if content and isinstance(content[-1], TextContent):
                    content[-1].text += delta
                else:
                    content.append(TextContent(text=delta))
            case MessageUpdateEvent(event=ThinkingDeltaEvent(delta=delta)) if self.streaming:
                content = self.streaming.content
                # Thinking comes before the answer, so its block is the first one or not there yet.
                if content and isinstance(content[0], ThinkingContent):
                    content[0].thinking += delta
                else:
                    content.insert(0, ThinkingContent(thinking=delta))
            case MessageUpdateEvent(event=ToolCallEndEvent(tool_call=call)) if self.streaming:
                self.streaming.content.append(call)
            case MessageEndEvent(message=message):
                self.messages.append(message)
                if isinstance(message, AssistantMessage):
                    self.streaming = None
            case ToolExecutionStartEvent(tool_call_id=call_id):
                self.pending_tools.append(call_id)
            case ToolExecutionUpdateEvent(tool_call_id=call_id, partial=partial):
                self.tool_progress[call_id] = partial
            case ToolExecutionEndEvent(result=result):
                with contextlib.suppress(ValueError):
                    self.pending_tools.remove(result.tool_call_id)
                self.tool_progress.pop(result.tool_call_id, None)
            case ToolApprovalRequestEvent() as request:
                self.approval = request
            case ToolApprovalEndEvent(tool_call_id=call_id) if self.approval and self.approval.tool_call_id == call_id:
                self.approval = None
            case AutoRetryStartEvent() as start:
                self.retry = start
            case AutoRetryEndEvent():
                self.retry = None
            case MemberTurnStartEvent(turn=turn) | MemberTurnUpdateEvent(turn=turn):
                self.speaking = turn
            case MemberTurnEndEvent():
                self.speaking = None
            case RunQueuedEvent():
                self.queued = True
            case AgentStartEvent():
                self.queued = False
            case AgentEndEvent(reason=reason):
                self.reason = reason
                # Stop during a retry's wait sends no `auto_retry_end`; the run's end closes it.
                self.retry = None
                self.speaking = None


# The filter for runs a worker drives.
RUNNING = col(RunRow.status) == "running"
# The filter for runs that hold their session's slot: queued or running.
ACTIVE = col(RunRow.status).in_(("queued", "running"))


def head(priority: RunPriority) -> Select[str, datetime, int]:
    """The oldest queued run of `priority` that no other take holds: its id, when it was queued, and the priority."""
    return (
        select(col(RunRow.id), col(RunRow.queued_at), col(RunRow.priority))
        .where(col(RunRow.status) == "queued", col(RunRow.priority) == priority)
        .order_by(col(RunRow.queued_at), col(RunRow.id))
        .limit(1)
        .with_for_update(skip_locked=True)
    )


class RunManager:
    """Queues, takes, drives and watches runs; at most one per session and `max_per_user` per user, on every server."""

    def __init__(
        self,
        db_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        *,
        hub: StreamHub,
        reader: Redis,
        beat_db: async_sessionmaker[AsyncSession] | None = None,
        prefix: str = "agentspace:",
        tracer: Tracer | None = None,
        max_per_user: int | None = None,
        heartbeat_seconds: float = 5.0,
        stale_seconds: float = 90.0,
        metrics: MetricSink | None = None,
        metrics_namespace: str = "agentspace",
    ) -> None:
        """`redis` runs commands, `hub` follows Streams and `reader` waits for the doorbell (ADR-075).

        `beat_db` opens the heartbeat's own connection (`create_heartbeat_engine`, ADR-079), so the app's traffic
        can't hold up a check-in; without it, heartbeats share `db_factory`'s pool. `metrics` gets how many runs
        each sweep ends, for the alarm on swept runs.
        """
        self.db_factory = db_factory
        self.beat_db = beat_db or db_factory
        """For check-ins and the sweeps that read them, this process's and its task manager's (ADR-079)."""
        self.log = RunLog(redis, prefix, hub=hub, reader=reader)
        self.tracer = tracer or Tracer(None)
        self.max_per_user = max_per_user
        """`None` = no cap."""
        self.heartbeat_seconds = heartbeat_seconds
        self.stale_seconds = stale_seconds
        self.metrics = metrics
        self.metrics_namespace = metrics_namespace
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        """This process, as the rows of runs it drives name it; new on every start, so a restart inherits no runs."""
        self.runs: dict[str, ActiveRun] = {}
        """The runs this server drives, by session."""
        self.background: list[asyncio.Task[None]] = []
        self.finishing: set[asyncio.Task[None]] = set()
        self.stop_task: StopTask | None = None
        """Set by the task manager of this process, so other servers' stop requests reach its tasks (ADR-055)."""
        self.drives_tasks: Callable[[], bool] = lambda: False
        """Set by the task manager of this process: whether it drives a task, which other servers mustn't sweep."""
        self.over_at_last_beat: set[str] = set()
        """Followed runs the last beat found over: a stream of one still open at the next beat has lost its end."""

    def open(self) -> None:
        """Start checking in for this server's runs, saying in Redis that it lives, and reading its requests."""
        self.background = [
            asyncio.create_task(self.keep_alive(), name="runs:heartbeat"),
            asyncio.create_task(self.listen(), name="runs:control"),
            asyncio.create_task(self.keep_saying_alive(), name="runs:alive"),
        ]

    def owns(self, session_id: str) -> bool:
        """Whether this server drives the session's run (claimed or started)."""
        return session_id in self.runs

    def busy(self) -> bool:
        """Whether this process drives a run or a task: work that other servers mustn't sweep while it lives."""
        return bool(self.runs) or self.drives_tasks()

    async def active(self, db: AsyncSession, session_id: str) -> RunRow | None:
        """The session's queued or running run, on whichever worker drives it."""
        return (await db.exec(select(RunRow).where(col(RunRow.session_id) == session_id, ACTIVE))).first()

    async def mark_awaiting(self, run_id: str, awaiting: bool) -> None:
        """Say on the run's row whether it waits for the user's approval, for the sidebar (ADR-039)."""
        async with self.db_factory() as db:
            await db.exec(update(RunRow).where(col(RunRow.id) == run_id).values(awaiting_approval=awaiting))
            await db.commit()

    async def silent(
        self,
        db: AsyncSession,
        table: type[RunRow] | type[TaskRow],
        driven: Collection[str],
        *where: ColumnElement[bool],
    ) -> ColumnElement[bool] | None:
        """A filter for `table`'s running rows (among `where`) whose server has gone silent; None if none has.

        Silent takes two witnesses (ADR-079): no check-in in Postgres for `stale_seconds`, and no word in Redis that
        the server lives, so a database too slow to take check-ins can't end a live server's work on its own. This
        process's own rows count once stale and not in `driven`: it no longer drives them, so it never will check
        in for them (their end couldn't be saved). Commits `db` either way.
        """
        # The database's clock decides, so servers whose clocks disagree still agree on what is stale.
        stale = and_(
            col(table.status) == "running",
            col(table.heartbeat_at) < func.now() - timedelta(seconds=self.stale_seconds),
            *where,
        )
        owners = set((await db.exec(select(col(table.owner)).where(stale).distinct())).all())
        # Committed before asking Redis, so no connection waits on it (ADR-074).
        await release(db)
        # TS: `{x for x in xs if ...}` is `new Set(xs.filter(...))`, and `-` on sets is the difference.
        others = {owner for owner in owners if owner is not None and owner != self.owner}
        gone = others - await self.log.still_alive(others)
        ways: list[ColumnElement[bool]] = [col(table.owner).in_(gone)] if gone else []
        if self.owner in owners:
            mine = col(table.owner) == self.owner
            ways.append(and_(mine, col(table.id).not_in(driven)) if driven else mine)
        # Checked again where the rows are updated: one that checks in meanwhile is no longer stale.
        return and_(stale, or_(*ways)) if ways else None

    async def sweep(self, db: AsyncSession, *where: ColumnElement[bool], status: RunStatus = "interrupted") -> bool:
        """End the running runs whose server has gone silent (among `where`); True if there were any.

        Every open stream of each gets an `agent_end` and the end marker, so its client knows what happened.
        Commits `db` either way.
        """
        silent = await self.silent(db, RunRow, [run.run_id for run in self.runs.values()], *where)
        if silent is None:
            return False
        result = await db.exec(
            update(RunRow)
            .where(silent)
            .values(status=status, ended_at=func.now())
            .returning(
                col(RunRow.id),
                col(RunRow.session_id),
                col(RunRow.owner),
                func.extract("epoch", func.now() - col(RunRow.heartbeat_at)),
            )
        )
        # Row locks hand each stale row to one sweeper only, so each run gets one closing event.
        swept = result.all()
        await db.commit()
        if swept and self.metrics is not None:
            self.metrics(swept_record(len(swept), self.metrics_namespace))
        for run_id, session_id, owner, silent_seconds in swept:
            log.warning(
                "Run %s of session %s ended as %s: its server %s was silent for %.0f s",
                run_id,
                session_id,
                status,
                owner,
                silent_seconds,
            )
            reason: EndReason = "aborted" if status == "aborted" else "interrupted"
            await self.log.end(session_id, run_id, AgentEndEvent(reason=reason, new_messages=[]))
        return bool(swept)

    async def enqueue(
        self,
        session: SessionRow,
        store: SessionStore,
        kind: RunKind,
        *,
        priority: RunPriority,
        prompt: UserMessage | PlaybookStepMessage | None = None,
        refuse: Refuse | None = None,
        claim: Claim | None = None,
    ) -> QueuedRun:
        """Queue a run of the session for a worker, saving `prompt` with it: one transaction (ADR-037 §3, ADR-074).

        `priority` says whether a person waits for it to start or it is background work (ADR-084).

        Runs on `store.db`, the caller's own DB session, so a request that queues a run holds one connection,
        never two. It commits what the caller left open there, then queues in a transaction of its own.

        Raises `SessionBusyError` if the session has a run, `TooManyRunsError` if the user is at their cap,
        and `RunRefusedError` if `refuse` finds nothing for the run to do, the session is a subagent's, or
        `claim` refuses. Nothing is queued or saved then: the transaction is rolled back, which also leaves the
        rows loaded on `store.db` unreadable until they are loaded again. `claim` writes what the run will need
        (an undo's target, ADR-050) in the same transaction, while the session's slot is held.
        """
        # A subagent's session exists to answer its parent's call; it only runs inside that call (ADR-052).
        if session.is_subagent:
            raise RunRefusedError(CHILD_REFUSAL)
        # The same for a group's member; and a group runs only as one, whoever asks: a schedule, a playbook, an undo.
        if session.kind == "member":
            raise RunRefusedError(MEMBER_REFUSAL)
        if (session.kind == "group") != (kind == "group"):
            raise RunRefusedError(GROUP_REFUSAL)
        run_id = uuid.uuid4().hex
        session_id = session.id
        user_id = session.user_id
        db = store.db
        # A dead worker's run must not block this prompt, or count against the cap, any longer than it has to.
        # Its own commit also ends whatever the caller's reads left open, so the transaction below starts clean.
        await self.sweep(db, or_(col(RunRow.session_id) == session_id, col(RunRow.user_id) == user_id))
        # TS: like try { ...; await commit() } catch (e) { await rollback(); throw e }: all of it, or none of it.
        async with db.begin():
            # Lines up this user's claims on every server, so two prompts can't both take the last slot.
            await db.exec(select(UserRow).where(col(UserRow.id) == user_id).with_for_update())
            if await self.active(db, session_id) is not None:
                raise SessionBusyError(session_id)
            await self.check_cap(db, user_id)
            try:
                # Not committed yet, so no worker can take it, but its index entry already holds the session's slot.
                await db.exec(
                    insert(RunRow).values(
                        id=run_id,
                        session_id=session_id,
                        user_id=user_id,
                        status="queued",
                        kind=kind,
                        priority=priority,
                        heartbeat_at=func.now(),
                        queued_at=func.now(),
                    )
                )
            except IntegrityError as exc:
                # The unique index on active rows: a claim we couldn't see yet got there first.
                raise SessionBusyError(session_id) from exc
            # No other run can append now, so the transcript stays this long until we commit. Its messages aren't
            # read: whatever the chat's length, a prompt costs the same (ADR-077).
            length = await store.length(session_id)
            # A model run reads the background results that ended before it, ahead of any new prompt (ADR-055).
            results = await pending_results(db, session_id) if kind in ("continue", "playbook") else []
            if refuse is not None:
                # Judged on what the run would read, never the whole transcript of a compacted chat.
                history = await store.history(session_id, playbook=kind == "playbook")
                if reason := refuse([*history.earlier, *history.messages, *results]):
                    raise RunRefusedError(reason)
            if claim is not None and (reason := await claim(db, run_id)):
                raise RunRefusedError(reason)
            # Written before the commit: once committed, a worker may append, and `begin` clears the Stream.
            start_id = await self.log.begin(session_id, run_id, length)
            for message in [*results, *([prompt] if prompt is not None else [])]:
                if isinstance(message, TaskResultMessage):
                    await mark_delivered(db, message.task_id)
                # Committed with the run's row below, never before it: a refused or failed queueing saves nothing.
                row = await store.append(session, message, commit=False)
                await self.log.append(session_id, run_id, MessageStartEvent(message=message))
                ended = MessageEndEvent(message=message, seq=row.seq)
                await self.log.append(session_id, run_id, ended, saved=row.seq + 1)
            await self.log.append(session_id, run_id, RunQueuedEvent())
        # After the commit, so the worker it wakes finds the row; on its priority's doorbell (ADR-088).
        await self.log.ring(priority)
        return QueuedRun(run_id=run_id, start_id=start_id)

    async def check_cap(self, db: AsyncSession, user_id: str) -> None:
        """Raise `TooManyRunsError` if the user has as many runs going as they may; call it under their row lock."""
        if self.max_per_user is None:
            return
        # A group counts as one run: only one of its members works at a time, inside the group's own run (ADR-110).
        counted = (col(RunRow.user_id) == user_id, ACTIVE, col(RunRow.kind) != "member")
        mine = (await db.exec(select(func.count()).select_from(RunRow).where(*counted))).one()
        if mine >= self.max_per_user:
            raise TooManyRunsError(self.max_per_user)

    async def start_child(self, child: SessionRow, task: UserMessage, *, priority: RunPriority) -> ActiveRun:
        """Save a subagent's session and its task, and claim its run for this process: one transaction (ADR-052).

        Never queued: the parent's worker drives it inside the parent's tool call, so it can't wait for a slot
        that the parent holds. It counts against the user's cap like any run, and raises `TooManyRunsError`
        there, with nothing saved. The caller starts it with `start` and owns it until it is done. `priority` is
        the parent's, so a scheduled run's children count toward the worker's background share (ADR-084).
        """
        run_id = uuid.uuid4().hex
        user_id = child.user_id
        async with self.db_factory() as db:
            await self.sweep(db, col(RunRow.user_id) == user_id)
            # The same line as `enqueue`'s, so a prompt and a child can't both take the user's last slot.
            await db.exec(select(UserRow).where(col(UserRow.id) == user_id).with_for_update())
            await self.check_cap(db, user_id)
            db.add(child)
            await db.flush()  # the session row first: the run row and the message point at it
            await db.exec(
                insert(RunRow).values(
                    id=run_id,
                    session_id=child.id,
                    user_id=user_id,
                    status="running",
                    owner=self.owner,
                    priority=priority,
                    heartbeat_at=func.now(),
                    queued_at=func.now(),
                    started_at=func.now(),
                )
            )
            # Before the commit, as in `enqueue`, so the Stream is ready before anything else can write to it.
            await self.log.begin(child.id, run_id, 0)
            await SessionStore(db, user_id).append(child, task)  # commits the session, the run and the task
        await self.log.append(child.id, run_id, MessageStartEvent(message=task))
        await self.log.append(child.id, run_id, MessageEndEvent(message=task, seq=0), saved=1)
        run = ActiveRun(
            session_id=child.id, messages=[task], history_size=1, user_id=user_id, run_id=run_id, priority=priority
        )
        self.runs[child.id] = run
        return run

    async def start_member(self, group: ActiveRun, session_id: str, prompt: UserMessage, begin: BeginTurn) -> ActiveRun:
        """Save the prompt of a member's turn and claim its run for this process: one transaction (ADR-110 §4, §5).

        Like a subagent's run (`start_child`) it is never queued: the group's worker drives it inside the group's run,
        which already counts for both against the user's cap. `begin` gets the transaction, the run's id and where the
        turn's answer will start in the member's chat; it records the turn and returns the chat's row. The caller
        starts the run with `start`, or ends it with `fail`, and owns it until it is done.
        """
        run = ActiveRun(
            session_id=session_id,
            messages=[],
            history_size=0,
            user_id=group.user_id,
            kind="member",
            priority=group.priority,
        )
        # Registered before anything can fail, as in `take`, so whatever is saved below never outlives a failure here.
        self.runs[session_id] = run
        try:
            async with self.db_factory() as db:
                # The member's last run, if its server died: its row would refuse the new one.
                await self.sweep(db, col(RunRow.session_id) == session_id)
                store = SessionStore(db, group.user_id)
                async with db.begin():
                    length = await store.length(session_id)
                    chat = await begin(db, run.run_id, length + 1)
                    await db.exec(
                        insert(RunRow).values(
                            id=run.run_id,
                            session_id=session_id,
                            user_id=group.user_id,
                            status="running",
                            kind=run.kind,
                            owner=self.owner,
                            priority=run.priority,
                            heartbeat_at=func.now(),
                            queued_at=func.now(),
                            started_at=func.now(),
                        )
                    )
                    await self.log.begin(session_id, run.run_id, length)
                    row = await store.append(chat, prompt, commit=False)
                await self.log.append(session_id, run.run_id, MessageStartEvent(message=prompt))
                ended = MessageEndEvent(message=prompt, seq=row.seq)
                await self.log.append(session_id, run.run_id, ended, saved=row.seq + 1)
                await self.load(db, run)
        except BaseException:
            await self.fail(run)
            raise
        return run

    async def load(self, db: AsyncSession, run: ActiveRun) -> None:
        """Read what a claimed run starts from: the part of its chat's transcript it needs (ADR-077)."""
        store = SessionStore(db, run.user_id)
        if run.kind in ("undo", "group"):
            # An undo only puts files back (ADR-050), and a group reads what each turn needs itself (ADR-110): neither
            # reads the transcript here, they only add their own messages after the last.
            history = RunHistory(start=await store.length(run.session_id), messages=[], earlier=[])
        else:
            history = await store.history(run.session_id, playbook=run.kind == "playbook")
            # Stored images are only ids in a saved message (ADR-077): the model request needs their bytes.
            await load_image_bytes(db, run.user_id, history.messages)
            # In the history's transaction, so it costs one statement, not a transaction (ADR-094). A task
            # still running counts: one an earlier run started can end during this one.
            run.expects_results = await has_open_tasks(db, run.session_id)
        run.messages = history.messages
        run.history_size = len(history.messages)
        run.start = history.start
        run.earlier = history.earlier

    async def take(self, *, people_only: bool = False) -> ActiveRun | None:
        """Take the next queued run for this process to drive, with its transcript; None if the queue is empty.

        The next is the oldest of a person's runs or of the background ones, a background run counting as queued
        `BACKGROUND_WAIT` later than it was; a tie goes to the person (ADR-084). `people_only` (a worker whose
        background share is full) takes only people's runs. `SKIP LOCKED` hands each queued row to one taker only,
        so two workers never drive the same run.
        """
        # Each queue's head is one step down `runs_queued_by_priority`, however long the queues are.
        person = head(RunPriority.PERSON).cte("person")
        heads = [select(person.c.id, person.c.queued_at.label("turn"), person.c.priority)]
        if not people_only:
            background = head(RunPriority.BACKGROUND).cte("background")
            turn = (background.c.queued_at + BACKGROUND_WAIT).label("turn")
            heads.append(select(background.c.id, turn, background.c.priority))
        candidates = union_all(*heads).subquery("candidates")
        chosen = select(candidates.c.id).order_by(candidates.c.turn, candidates.c.priority).limit(1).scalar_subquery()
        async with self.db_factory() as db:
            result = await db.exec(
                update(RunRow)
                # The status again, so even a row the subquery saw a moment too early can't be taken twice.
                .where(col(RunRow.id) == chosen, col(RunRow.status) == "queued")
                .values(status="running", owner=self.owner, heartbeat_at=func.now(), started_at=func.now())
                .returning(
                    col(RunRow.id), col(RunRow.session_id), col(RunRow.user_id), col(RunRow.kind), col(RunRow.priority)
                )
            )
            taken = result.first()
            await db.commit()
            if taken is None:
                return None
            run_id, session_id, user_id, kind, priority = taken
            run = ActiveRun(
                session_id=session_id,
                messages=[],
                history_size=0,
                user_id=user_id,
                run_id=run_id,
                kind=kind,
                priority=RunPriority(priority),
            )
            # Registered before anything can fail, so a failure below ends it like any run of ours.
            self.runs[session_id] = run
            try:
                await self.load(db, run)
            except BaseException:
                await self.fail(run)
                raise
        return run

    async def fail(self, run: ActiveRun) -> None:
        """End a taken run that never started (its transcript or its loop couldn't be built) as an error."""
        task: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        task.set_exception(RuntimeError(f"Run {run.run_id} couldn't start."))
        # TS: like handing `finish` a promise that already rejected; it records the run as failed.
        await self.finish(run, task)

    def start(self, run: ActiveRun, loop: LoopFn) -> None:
        """Start the claimed run in the background; its events go to the session's Stream from `run.start_id` on."""
        run.results = lambda: self.read_results(run.session_id)
        run.trace = self.tracer.start_run(run.session_id, run.messages)
        # One writer for the whole run, so pieces that come close together go out as one entry (ADR-078).
        run.writer = self.log.writer(run.session_id, run.run_id)
        # TS: like starting a promise without awaiting it; the task runs on its own until done or cancelled.
        run.task = asyncio.create_task(self.drive(run, loop, run.writer), name=f"run:{run.session_id}")
        # A done-callback, not a `finally` in `drive`: it runs even if the task is cancelled before it starts.
        run.task.add_done_callback(lambda task: self.finished(run, task))

    async def drive(self, run: ActiveRun, loop: LoopFn, writer: RunWriter) -> None:
        """Run the loop with an `emit` that saves finished messages, tracks state and writes each event to Redis."""
        # The run outlives the request, so it can't use the request's DB session: it opens its own.
        async with self.db_factory() as db:
            # By id alone: the route that claimed the run already checked who owns the session.
            session = await db.get(SessionRow, run.session_id)
            if session is None:
                raise LookupError(f"Session {run.session_id} disappeared before its run started.")
            store = SessionStore(db, session.user_id)
            # Not held while the model works: each saved message takes a connection only for its write.
            await release(db)

            async def emit(event: AgentEvent) -> None:
                """Save, track and trace, then write: a client never sees a message that isn't saved."""
                saved: int | None = None
                if isinstance(event, MessageEndEvent):
                    if isinstance(event.message, TaskResultMessage):
                        # In the same transaction as the message, so a result is delivered exactly once (ADR-055).
                        await mark_delivered(store.db, event.message.task_id)
                    if isinstance(event.message, MemberTurnMessage):
                        # The same for a member's turn: ended and posted together, so exactly once (ADR-110 §5).
                        await close_turn(store.db, event.message)
                    row = await store.append(session, event.message)
                    # Its place in the transcript, so a client paging it (ADR-077) puts it in the right spot.
                    event = event.model_copy(update={"seq": row.seq})
                    saved = row.seq + 1
                # TS: isinstance with a tuple is `a instanceof X || a instanceof Y`.
                if isinstance(event, (ToolApprovalRequestEvent, ToolApprovalEndEvent)):
                    await self.mark_awaiting(run.run_id, isinstance(event, ToolApprovalRequestEvent))
                run.track(event)
                run.trace.observe(event)
                # A finished message is a checkpoint: a snapshot starts from Postgres up to it, then replays the rest.
                # A text or thinking piece may be held back a moment, to go out with the ones after it.
                await writer.write(event, saved=saved, pending=run.pending_tools)

            await loop(emit)

    def expect_results(self, session_id: str) -> None:
        """The session's run here starts a background task: from now on its polls read results (ADR-094)."""
        # TS: `dict.get` returns None for a missing key, like `map.get`; a session with no run here has nothing to set.
        run = self.runs.get(session_id)
        if run is not None:
            run.expects_results = True

    async def read_results(self, session_id: str) -> list[TaskResultMessage]:
        """The session's background results not yet in the transcript, on a connection of its own."""
        async with self.db_factory() as db:
            return await pending_results(db, session_id)

    def finished(self, run: ActiveRun, task: asyncio.Future[None]) -> None:
        """The run's task is done: record that in the background (a done-callback can't await)."""
        closing = asyncio.create_task(self.finish(run, task), name=f"run-end:{run.session_id}")
        # Kept until done: the event loop only holds weak references to tasks.
        self.finishing.add(closing)
        closing.add_done_callback(self.finishing.discard)

    async def finish(self, run: ActiveRun, task: asyncio.Future[None]) -> None:
        """End the run's row, then its Stream (with a closing `agent_end` if the loop didn't send one)."""
        # A run that ended early (max_turns, error, abort) leaves queued messages unsent; the client still has them.
        run.accepting = False
        closing: AgentEndEvent | None = None
        failed = None if task.cancelled() else task.exception()
        if not run.ended:
            # A cancelled or crashed loop never reached its own `agent_end`.
            reason: EndReason = run.stop_reason if task.cancelled() else "error"
            closing = AgentEndEvent(reason=reason, new_messages=run.messages[run.history_size :])
            run.trace.observe(closing)
        if failed:
            log.error("Run for session %s failed", run.session_id, exc_info=failed)
        if task.cancelled():
            status = STATUS[run.stop_reason]
        else:
            status = "error" if failed else STATUS[run.reason or "error"]
        run.trace.end()
        try:
            async with self.db_factory() as db:
                result = await db.exec(
                    update(RunRow)
                    .where(col(RunRow.id) == run.run_id, RUNNING)
                    .values(status=status, ended_at=func.now())
                    .returning(col(RunRow.id))
                )
                ours = result.first() is not None
                await db.commit()
            # The row first, so a client that sees the stream end and reloads finds the session idle.
            if ours and run.writer is not None:
                # With the pieces it still held back (a Stop, a crash, a shutdown mid-reply), ahead of the end.
                await run.writer.end(closing)
            elif ours:
                # Never started (`fail`): it wrote nothing of its own.
                await self.log.end(run.session_id, run.run_id, closing)
            elif run.writer is not None:
                # Not ours any more means a sweeper already ended it, closing event and all: nothing may follow that.
                await run.writer.abandon()
        except Exception:
            log.exception("Couldn't record the end of run %s of session %s", run.run_id, run.session_id)
        finally:
            if self.runs.get(run.session_id) is run:
                del self.runs[run.session_id]
            run.done.set()

    async def snapshot(self, session_id: str, run_id: str, load: LoadMessages) -> tuple[RunSnapshot, str] | None:
        """The run so far and the id of the last Stream entry it covers; None if the run is over.

        Built by any server, from the run's newest checkpoint: the transcript Postgres held then (as much of it as
        `load` gives), plus the entries after it replayed, which gives the reply being written and the tools running.
        """
        entries = await self.log.since_checkpoint(session_id, run_id)
        if not entries or any(entry.end for entry in entries):
            return None
        checkpoint, *rest = entries  # TS: const [checkpoint, ...rest] = entries
        # Messages are append-only, so the first `saved` ones are the transcript at the checkpoint, its own message
        # included. Without one, trimming took every checkpoint (one reply of over `REPLAY_SIZE` events): all saved
        # so far, and every entry left replayed.
        tail = await load(checkpoint.saved)
        state = ActiveRun(session_id=session_id, messages=tail.messages, history_size=0, start=tail.start)
        if checkpoint.saved is not None:
            state.pending_tools = list(checkpoint.pending)
        else:
            rest = entries
        for entry in rest:
            if entry.event is not None:
                state.track(entry.event)
        return state.snapshot(), entries[-1].id

    def follow(self, session_id: str, run_id: str, after: str) -> AsyncGenerator[Entry]:
        """The run's events after entry `after`, as they come, until it ends.

        Also ends, a beat or two after its run did, when the run's end marker never reached Redis (`beat`). Raises
        `FeedCut` if the reader fell too far behind or this server is shutting down: follow again from the last id.
        """
        return self.log.follow(session_id, run_id, after)

    async def send(self, session: SessionRow, store: SessionStore, kind: QueueKind, content: str) -> bool:
        """Queue a message on the session's run, on whichever worker drives it; False if nothing is running.

        Runs on `store.db`, the caller's own DB session (one connection per request, ADR-074).
        A run that has already made its last poll drops it; the client gets it back when the run ends.
        A run still waiting for a worker gets it in its transcript: its first turn reads it either way.
        """
        # TS: `:=` assigns inside the condition, like `if ((run = this.runs.get(id)) != null)`.
        if (run := self.runs.get(session.id)) is not None:
            run.queue(kind, UserMessage(content=content))
            return True
        db = store.db
        row = await self.active(db, session.id)
        if row is None:
            return False
        if row.status == "queued" and await self.add_to_queued(row.id, session, store, content):
            return True
        # Taken since we looked (or long running): the owner reads its control Stream.
        row = await self.active(db, session.id)
        # The sweep commits, so the Redis write below holds no connection either way.
        if row is None or row.owner is None or await self.sweep(db, col(RunRow.id) == row.id):
            return False
        await self.log.send(row.owner, row.id, kind, content)
        return True

    async def add_to_queued(self, run_id: str, session: SessionRow, store: SessionStore, content: str) -> bool:
        """Save a user message for a queued run to read in its first turn; False if a worker has taken it."""
        db = store.db
        # The row lock keeps workers off it (their take skips locked rows) until the message is saved and streamed.
        locked = await db.exec(
            select(RunRow.id).where(col(RunRow.id) == run_id, col(RunRow.status) == "queued").with_for_update()
        )
        if locked.first() is None:
            # Nothing was locked or written. A commit, not a rollback: a rollback would unload the caller's rows.
            await release(db)
            return False
        message = UserMessage(content=content)
        try:
            saved = await store.append(session, message, commit=False)
            # Streamed before the commit, as `enqueue` does (ADR-037 §3): the commit ends the row lock, and a worker
            # that took the run then would already be streaming its reply.
            await self.log.append(session.id, run_id, MessageStartEvent(message=message))
            ended = MessageEndEvent(message=message, seq=saved.seq)
            await self.log.append(session.id, run_id, ended, saved=saved.seq + 1)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        return True

    async def abort(self, session_id: str) -> Literal["stopped", "stopping"] | None:
        """Stop the session's run: "stopped" once it has, "stopping" if its server hasn't confirmed in time.

        None if nothing is running. Finished messages are kept. Call it holding no DB connection (a route
        `release()`s its own first): it can wait up to `ABORT_WAIT_SECONDS` for the run to end, and needs a
        connection of its own only for its short checks, never while it waits (ADR-074).
        """
        run = self.runs.get(session_id)
        if run is not None:
            if run.task is None:
                return None  # claimed but not started: there is nothing to stop yet
            run.stop_reason = "aborted"
            run.task.cancel()
            # Waits for the row and the Stream too, so the slot is free when this returns.
            await run.done.wait()
            return "stopped"
        async with self.db_factory() as db:
            row = await self.active(db, session_id)
            if row is None:
                return None
            if row.status == "queued" and await self.abort_queued(db, row):
                return "stopped"
            # Taken since we looked: stop it where it runs.
            row = await self.active(db, session_id)
            if row is None or row.owner is None:
                return None
            # Its server is gone: nobody would read the request, so end the run here, as the user asked.
            if await self.sweep(db, col(RunRow.id) == row.id, status="aborted"):
                return "stopped"
        after = await self.log.last_id(session_id)
        await self.log.send(row.owner, row.id, "abort")
        try:
            async with asyncio.timeout(ABORT_WAIT_SECONDS):
                async for _ in self.follow(session_id, row.id, after):
                    pass
        # Cut means this server is shutting down: the stop was sent, but its end can't be watched from here.
        except (TimeoutError, FeedCut):
            return "stopping"
        return "stopped"

    async def answer(self, db: AsyncSession, session_id: str, tool_call_id: str, answer: Answer) -> bool:
        """Answer the run's open approval question, on whichever worker drives it; False if that call isn't waiting.

        Runs on `db`, the caller's own DB session (one connection per request, ADR-074).
        On another worker the answer goes through its control Stream, after checking the question is open there.
        Two answers racing from two tabs both pass that check; the worker takes the first, and its
        `tool_approval_end` tells every tab which one counted.
        """
        if (run := self.runs.get(session_id)) is not None:
            return run.approvals is not None and run.approvals.answer(tool_call_id, answer)
        row = await self.active(db, session_id)
        if row is None or row.owner is None or not row.awaiting_approval:
            return False
        # Its server is gone: nobody would read the answer, and the sweep ends the run. It commits either way, so
        # the Redis reads and write below hold no connection.
        if await self.sweep(db, col(RunRow.id) == row.id):
            return False
        if await self.open_approval(session_id, row.id) != tool_call_id:
            return False
        payload = json.dumps({"tool_call_id": tool_call_id, **answer.model_dump()})
        await self.log.send(row.owner, row.id, "approve", payload)
        return True

    async def open_approval(self, session_id: str, run_id: str) -> str | None:
        """The id of the tool call waiting for an answer, read from the run's Stream; None if none is."""
        # A question opens after its reply's `message_end`, the latest checkpoint, and nothing saves until it closes.
        state = ActiveRun(session_id=session_id, messages=[], history_size=0)
        for entry in await self.log.since_checkpoint(session_id, run_id):
            if entry.event is not None:
                state.track(entry.event)
        return state.approval.tool_call_id if state.approval else None

    async def abort_queued(self, db: AsyncSession, row: RunRow) -> bool:
        """End a run no worker has taken yet, as the user asked; False if one took it meanwhile."""
        # A worker taking it at this moment holds its row lock: this waits, then matches nothing.
        result = await db.exec(
            update(RunRow)
            .where(col(RunRow.id) == row.id, col(RunRow.status) == "queued")
            .values(status="aborted", ended_at=func.now())
            .returning(col(RunRow.id))
        )
        stopped = result.first() is not None
        await db.commit()
        if stopped:
            await self.log.end(row.session_id, row.id, AgentEndEvent(reason="aborted", new_messages=[]))
        return stopped

    async def queue_stats(self) -> QueueStats:
        """How many runs wait for a worker, and how long the oldest of each priority has waited (ADR-037 §10)."""

        def waited(priority: RunPriority) -> ColumnElement[float]:
            """Seconds the oldest queued run of `priority` has waited, or 0."""
            oldest = func.min(col(RunRow.queued_at)).filter(col(RunRow.priority) == priority)
            return func.coalesce(func.extract("epoch", func.now() - oldest), 0).cast(Float)

        async with self.db_factory() as db:
            count, people, background = (
                await db.exec(
                    select(func.count(), waited(RunPriority.PERSON), waited(RunPriority.BACKGROUND)).where(
                        col(RunRow.status) == "queued"
                    )
                )
            ).one()
        return QueueStats(queued=count, oldest_seconds=float(people), oldest_background_seconds=float(background))

    async def keep_alive(self) -> None:
        """Every `heartbeat_seconds`: check in for this server's runs, and end runs whose server went silent."""
        while True:
            try:
                await self.beat()
            except Exception:
                log.exception("Run heartbeat failed")
            await asyncio.sleep(self.heartbeat_seconds)

    async def keep_saying_alive(self) -> None:
        """While this process drives runs or tasks, keep its word in Redis that it lives: the sweep's second witness.

        It says so within a heartbeat of taking work, so before that work can go stale, then every third of
        `stale_seconds`, each word lasting `stale_seconds`: two lost renewals in a row still leave it standing, and a
        dead server's word is gone by about when its check-ins go stale. An idle process says nothing, since it has
        nothing to sweep: an idle server's Redis commands stay as few as ADR-030 §6 counts.
        """
        loop = asyncio.get_running_loop()
        # When it last said so, on the loop's clock. Not forgotten while idle: a word said under a third of
        # `stale_seconds` ago still stands for work taken now.
        said_at: float | None = None
        while True:
            try:
                if self.busy() and (said_at is None or loop.time() - said_at >= self.stale_seconds / 3):
                    await self.log.mark_alive(self.owner, self.stale_seconds)
                    said_at = loop.time()
            except Exception:
                log.exception("Saying in Redis that this server lives failed")
            await asyncio.sleep(self.heartbeat_seconds)

    async def beat(self) -> None:
        """One check-in and sweep, then the end of open streams whose run is over though Redis never said so."""
        # Only runs registered before the update: a claim that lands meanwhile may not be in its result yet.
        before = {run.run_id: run for run in self.runs.values()}
        async with self.beat_db() as db:
            alive: set[str] = set()
            if before:
                # Not every row this process owns: one whose end it couldn't save is over here, and must go stale so
                # a sweep ends it and frees its chat. A reliable heartbeat would keep it `running` for good.
                result = await db.exec(
                    update(RunRow)
                    .where(col(RunRow.owner) == self.owner, RUNNING, col(RunRow.id).in_(list(before)))
                    .values(heartbeat_at=func.now())
                    .returning(col(RunRow.id))
                )
                alive = set(result.scalars().all())
                await db.commit()
            await self.sweep(db)
        for run_id, run in before.items():
            # Swept while we were silent (paused, cut off): another server already ended it, so stop driving it.
            if run_id not in alive and run.task is not None and not run.task.done():
                log.warning("Run %s of session %s was ended elsewhere; stopping it", run_id, run.session_id)
                run.stop_reason = "interrupted"
                run.task.cancel()
        await self.end_lost_streams()

    async def end_lost_streams(self) -> None:
        """End this server's open streams of runs that are over, though no end marker came: one query for them all.

        A stream ends at its run's end marker; this is for the marker Redis lost (a failover, say). A run counts as
        lost only when two beats in a row find it over, so one that just ended has a beat to write its marker first.
        """
        followed = self.log.followed()
        over: set[str] = set()
        if followed:
            # On the heartbeat's connection: it runs in the beat, which must not wait for the app's pool.
            async with self.beat_db() as db:
                # shortcut: one bind parameter per run, so past about 30,000 followed runs per server (asyncpg's
                # limit) this needs `= ANY(:ids)`; servers hold a few thousand streams at most today.
                going = await db.exec(select(RunRow.id).where(col(RunRow.id).in_(followed), ACTIVE))
                # TS: `-` on sets is the difference, `&` the intersection: like `filter` with `has`.
                over = set(followed) - set(going.all())
        lost = over & self.over_at_last_beat
        if lost:
            log.warning("Ending the streams of %d run(s) whose end never reached Redis: %s", len(lost), sorted(lost))
            self.log.stop_following(lost)
        self.over_at_last_beat = over

    async def listen(self) -> None:
        """Carry out the requests other servers leave in this server's control Stream."""
        # From the start: the Stream is new with this server's id, so nothing in it is old.
        after = "0-0"
        while True:
            try:
                async for request in self.log.requests(self.owner, after):
                    after = request.id
                    self.handle(request)
            except FeedCut:
                if self.log.hub.closed:
                    return  # this server is shutting down
                # It fell behind: the loop follows again after the last request it handled.
            except Exception:
                log.exception("Reading this server's control Stream failed")
                await asyncio.sleep(1)

    def handle(self, request: Control) -> None:
        """Stop the run, or queue a message on it; a request for a run that has ended is dropped."""
        # TS: next(...) with a default is `find(...) ?? null`.
        if request.kind == "stop_task":
            # `run` names the task here; one this process doesn't drive has ended or was never ours.
            if self.stop_task is not None:
                self.stop_task(request.run, request.content)
            return
        run = next((run for run in self.runs.values() if run.run_id == request.run), None)
        if run is None:
            return
        if request.kind == "abort":
            if run.task is not None:
                run.stop_reason = "aborted"
                run.task.cancel()
        elif request.kind == "approve":
            fields = json.loads(request.content)
            if run.approvals is not None:
                run.approvals.answer(fields.pop("tool_call_id"), Answer.model_validate(fields))
        else:
            run.queue(request.kind, UserMessage(content=request.content))

    async def shutdown(self, grace_seconds: float = 0) -> None:
        """Let runs finish for up to `grace_seconds`, then stop the rest as interrupted (the user stopped nothing)."""
        running = [run for run in self.runs.values() if run.task is not None]
        # Check-ins and stop/steer requests keep working during the grace period, so a finishing run behaves as usual.
        if running and grace_seconds > 0:
            log.info("Shutting down: waiting up to %ss for %d run(s) to finish", grace_seconds, len(running))
            # TS: like Promise.race of all runs settling against a timeout; returns instead of raising on the timeout.
            waits = [asyncio.create_task(run.done.wait()) for run in running]
            _, late = await asyncio.wait(waits, timeout=grace_seconds)
            for wait in late:
                wait.cancel()
        for task in self.background:
            task.cancel()
        running = [run for run in self.runs.values() if run.task is not None and not run.done.is_set()]
        for run in running:
            run.stop_reason = "interrupted"
            assert run.task is not None  # narrowed above, but not across the loop for the type checker
            run.task.cancel()
        await asyncio.gather(*(run.done.wait() for run in running))
        await asyncio.gather(*self.background, return_exceptions=True)
        # Its runs are over here: what they leave (an end it couldn't save) is swept once stale, not once its word
        # expires. Its tasks' check-ins keep them safe for as long as their grace lasts.
        with contextlib.suppress(RedisError):
            await self.log.mark_gone(self.owner)
