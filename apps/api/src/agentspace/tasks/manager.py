"""The task manager (ADR-055): runs background work for tools and brings each result back to the model.

A task is a `tasks` row plus an asyncio task in the process that started it; it outlives the run that started
it. The process checks in for its tasks, and sweeps tasks whose server went silent, in Postgres and in Redis
(ADR-079): those end `interrupted` and never run again. When a task ends, its result waits in the row until the
holder of the session's run slot saves it into the transcript (`tasks/store.py`); if no run is going, the task
queues one.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import ColumnElement, func, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.messages import AgentMessage, TaskResultMessage
from agentspace.agent.tool import ToolResult
from agentspace.ai.messages import TextContent
from agentspace.config import Settings
from agentspace.runs import ABORT_WAIT_SECONDS, RunManager, RunRefusedError, SessionBusyError, TooManyRunsError
from agentspace.session.models import RunPriority, SessionRow, UserRow
from agentspace.session.store import SessionStore
from agentspace.tasks.models import TaskKind, TaskRow, TaskStatus
from agentspace.tasks.port import Background, TaskLimitError, Work

log = logging.getLogger(__name__)

LABEL_MAX_CHARS = 200
"""The most of a command or description a task's label keeps."""
TAIL_MAX_CHARS = 4000
"""The most of a task's progress text the row keeps, from its end."""
TAIL_SECONDS = 2.0
"""How often a running task's progress text is written, at most."""
LIST_LIMIT = 20
"""How many of a session's tasks the list shows, newest first."""
DELIVERY_POLL_SECONDS = 1.0
"""How often a finished task looks whether its busy session has freed up."""

# Who stopped a task: the user (stop button, session Stop) or the model (the `task` tool).
type StoppedBy = Literal["user", "model"]

RUNNING = col(TaskRow.status) == "running"

INTERRUPTED_TEXT = (
    "The server running this task stopped before it finished, so it was cut off. It may have partly run: "
    "check its effects before starting it again."
)


def task_status(result: ToolResult) -> TaskStatus:
    """How a task whose work returned `result` ended: what its details say, else done or failed."""
    named = (result.details or {}).get("status")
    if named in ("timed_out", "stopped", "interrupted"):
        return named
    return "failed" if result.is_error else "done"


def cut_tail(text: str) -> str:
    """The end of `text`, at most `TAIL_MAX_CHARS`."""
    return text[-TAIL_MAX_CHARS:]


def plain(text: str, **details: object) -> dict[str, object]:
    """A failed `ToolResult` with one text block, as the row stores it."""
    return ToolResult(content=[TextContent(text=text)], details=dict(details), is_error=True).model_dump(mode="json")


def task_results_only(messages: list[AgentMessage]) -> str | None:
    """A delivery run's refusal: it only runs when the transcript ends with a result for the model to read."""
    if messages and isinstance(messages[-1], TaskResultMessage):
        return None
    return "No background result is waiting."


# TS: @dataclass writes the constructor from the fields; eq=False keeps identity equality.
@dataclass(eq=False)
class LiveTask:
    """A task this process drives: its asyncio task, and the progress text it last reported."""

    id: str
    session_id: str
    tail: str = ""
    written_tail: str = ""
    stopped_by: StoppedBy | None = None
    """Set when the user or the model stops it; a cancel without it is the server stopping (left to the sweep)."""
    task: asyncio.Task[None] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)

    async def report(self, text: str) -> None:
        """`TaskHandle.report`: keep the latest text; the writer saves it every `TAIL_SECONDS`."""
        self.tail = cut_tail(text)


class TaskManager:
    """Starts, drives, checks in, sweeps, stops and delivers background tasks; one per process."""

    def __init__(self, runs: RunManager, settings: Settings) -> None:
        self.runs = runs
        self.db_factory = runs.db_factory
        self.settings = settings
        self.live: dict[str, LiveTask] = {}
        """The tasks this process drives, by id."""
        self.background: list[asyncio.Task[None]] = []
        self.deliveries: set[asyncio.Task[None]] = set()

    def open(self) -> None:
        """Start checking in, and take other servers' stop requests for this process's tasks."""
        self.runs.stop_task = self.stop_here
        # Its tasks keep the process's word in Redis renewed, as its runs do (ADR-079).
        self.runs.drives_tasks = self.busy
        self.background = [asyncio.create_task(self.keep_alive(), name="tasks:heartbeat")]

    def busy(self) -> bool:
        """Whether this process drives a task now, which keeps a worker from being scaled in (ADR-038)."""
        return bool(self.live)

    def for_session(self, session: SessionRow) -> Background:
        """The `Background` port of one session, for its run's tools."""
        return SessionTasks(self, session)

    async def start(
        self,
        session: SessionRow,
        *,
        kind: TaskKind,
        label: str,
        tool_call_id: str,
        work: Work,
        child_session_id: str | None = None,
    ) -> TaskRow:
        """Record a running task of `session` and start `work` in this process; returns the row at once.

        Raises `TaskLimitError` when the session or its user is at their cap, with nothing started.
        """
        row = TaskRow(
            session_id=session.id,
            user_id=session.user_id,
            tool_call_id=tool_call_id,
            kind=kind,
            label=label.strip()[:LABEL_MAX_CHARS] or kind,
            owner=self.runs.owner,
            child_session_id=child_session_id,
        )
        # Before the row can exist, so its result can't land unread by the run that started it (ADR-094);
        # a start refused at the cap only costs that run a few empty reads.
        self.runs.expect_results(session.id)
        async with self.db_factory() as db:
            # Dead servers' tasks must not hold slots they will never free.
            await self.sweep(db, col(TaskRow.user_id) == session.user_id)
            # The same lock as a run's queueing, so two calls can't both take the user's last slot.
            await db.exec(select(UserRow).where(col(UserRow.id) == session.user_id).with_for_update())
            await self.check_caps(db, session)
            db.add(row)
            await db.commit()
            await db.refresh(row)
        live = LiveTask(id=row.id, session_id=session.id)
        self.live[row.id] = live
        live.task = asyncio.create_task(self.drive(live, work), name=f"task:{row.id}")
        return row

    async def check_caps(self, db: AsyncSession, session: SessionRow) -> None:
        """Raise `TaskLimitError` if the session or its user has as many tasks running as they may."""
        running = (
            await db.exec(select(TaskRow.session_id).where(col(TaskRow.user_id) == session.user_id, RUNNING))
        ).all()
        if sum(1 for session_id in running if session_id == session.id) >= self.settings.max_tasks_per_session:
            raise TaskLimitError(
                f"This chat already has {self.settings.max_tasks_per_session} background tasks running, the most "
                "at once. Wait for one to finish (its result will arrive as a message) or stop one."
            )
        if len(running) >= self.settings.max_tasks_per_user:
            raise TaskLimitError(
                f"The user already has {self.settings.max_tasks_per_user} background tasks running across their "
                "chats, the most at once. Run this in the foreground, or wait for one to finish."
            )

    async def drive(self, live: LiveTask, work: Work) -> None:
        """Run the work, write its progress as it goes, then record how it ended and deliver the result."""
        writer = asyncio.create_task(self.write_tail(live), name=f"task-tail:{live.id}")
        try:
            try:
                result = await work(live)
                status = task_status(result)
                stored = result.model_dump(mode="json")
            except asyncio.CancelledError:
                if live.stopped_by is None:
                    # The server is stopping, or swept it: the sweep (here or elsewhere) reports it as interrupted.
                    raise
                status = "stopped"
                who = "the user" if live.stopped_by == "user" else "you"
                text = f"Stopped by {who}." + (f" Output so far:\n{live.tail}" if live.tail else "")
                stored = plain(text, status="stopped")
            except Exception as exc:
                log.exception("Background task %s failed", live.id)
                status = "failed"
                stored = plain(f"The task failed: {type(exc).__name__}: {exc}")
            finally:
                writer.cancel()
            notify = live.stopped_by is None
            if await self.record_end(live, status, stored, delivered=live.stopped_by == "model", notify=notify):
                if notify:
                    self.deliver_later(live.session_id, live.id)
        finally:
            self.live.pop(live.id, None)
            live.done.set()

    async def write_tail(self, live: LiveTask) -> None:
        """Until cancelled, save the task's progress text when it changed, at most every `TAIL_SECONDS`."""
        while True:
            await asyncio.sleep(TAIL_SECONDS)
            if live.tail == live.written_tail:
                continue
            tail = live.tail
            try:
                async with self.db_factory() as db:
                    await db.exec(update(TaskRow).where(col(TaskRow.id) == live.id, RUNNING).values(output_tail=tail))
                    await db.commit()
                live.written_tail = tail
            except Exception:
                log.exception("Couldn't save the progress of task %s", live.id)

    async def record_end(
        self, live: LiveTask, status: TaskStatus, result: dict[str, object], *, delivered: bool, notify: bool
    ) -> bool:
        """End the task's row with its result; False if it had already ended (swept while we were silent)."""
        async with self.db_factory() as db:
            ended = await db.exec(
                update(TaskRow)
                .where(col(TaskRow.id) == live.id, RUNNING)
                .values(
                    status=status,
                    result=result,
                    output_tail=live.tail,
                    ended_at=func.now(),
                    notify=notify,
                    delivered_at=func.now() if delivered else None,
                )
                .returning(col(TaskRow.id))
            )
            ours = ended.first() is not None
            await db.commit()
        return ours

    def deliver_later(self, session_id: str, task_id: str) -> None:
        """Deliver an ended task's result in the background, kept until done."""
        delivery = asyncio.create_task(self.deliver(session_id, task_id), name=f"task-deliver:{task_id}")
        # The event loop only holds weak references to tasks.
        self.deliveries.add(delivery)
        delivery.add_done_callback(self.deliveries.discard)

    async def deliver(self, session_id: str, task_id: str) -> None:
        """Get the result to the model: queue a run of the session that saves it, once the session is free.

        A run already going reads it at its next poll instead; then the queueing here is refused as busy until
        that run ends, and finds the result delivered. Gives up after `task_delivery_wait_seconds`, leaving the
        result for the session's next run, which saves it before anything else.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.task_delivery_wait_seconds
        while True:
            try:
                async with self.db_factory() as db:
                    row = await db.get(TaskRow, task_id)
                    session = await db.get(SessionRow, session_id)
                    if row is None or session is None or row.delivered_at is not None:
                        return
                    try:
                        # Nobody is waiting on it: it queues as background work (ADR-084).
                        await self.runs.enqueue(
                            session,
                            SessionStore(db, session.user_id),
                            "continue",
                            priority=RunPriority.BACKGROUND,
                            refuse=task_results_only,
                        )
                        return
                    except RunRefusedError:
                        return  # delivered meanwhile, or a session that can't run (a subagent's)
                    except (SessionBusyError, TooManyRunsError):
                        pass  # a run is going, or the user is at their cap: try again once that changes
            except Exception:
                log.exception("Delivering the result of task %s failed; trying again", task_id)
            if loop.time() > deadline:
                log.warning("Task %s's result waits for session %s's next run", task_id, session_id)
                return
            await asyncio.sleep(DELIVERY_POLL_SECONDS)

    async def list(self, session_id: str) -> list[TaskRow]:
        """The session's most recent tasks, newest first; the caller checked who owns the session."""
        async with self.db_factory() as db:
            rows = await db.exec(
                select(TaskRow)
                .where(col(TaskRow.session_id) == session_id)
                .order_by(col(TaskRow.started_at).desc(), col(TaskRow.id))
                .limit(LIST_LIMIT)
            )
            return list(rows.all())

    async def get(self, session_id: str, task_id: str) -> TaskRow | None:
        """The session's task with this id, or None."""
        async with self.db_factory() as db:
            return await self.find(db, session_id, task_id)

    @staticmethod
    async def find(db: AsyncSession, session_id: str, task_id: str) -> TaskRow | None:
        """The session's task with this id, by both, so one session can't reach another's."""
        rows = await db.exec(select(TaskRow).where(col(TaskRow.id) == task_id, col(TaskRow.session_id) == session_id))
        return rows.first()

    async def read(self, session_id: str, task_id: str) -> TaskRow | None:
        """The task, marking an ended one's result delivered: whoever reads it now gives it to the model."""
        async with self.db_factory() as db:
            row = await self.find(db, session_id, task_id)
            if row is not None and row.status != "running" and row.delivered_at is None:
                await db.exec(
                    update(TaskRow)
                    .where(col(TaskRow.id) == task_id, col(TaskRow.delivered_at).is_(None))
                    .values(delivered_at=func.now())
                )
                await db.commit()
                await db.refresh(row)
            return row

    async def stop(self, session_id: str, task_id: str, by: StoppedBy) -> TaskRow | None:
        """Stop the task wherever it runs and wait (a few seconds at most) for its row to say so; None if unknown.

        Its result never starts a run of its own: the model stopped it (and hears so from the `task` tool), or
        the user did (it goes in with the next run).
        """
        async with self.db_factory() as db:
            row = await self.find(db, session_id, task_id)
            if row is None or row.status != "running":
                return row
            owner = row.owner
            # Its server is gone: nobody would read the request, so end it here, as asked.
            await self.sweep(db, col(TaskRow.id) == task_id, status="stopped", by=by)
        if task_id in self.live:
            self.stop_here(task_id, by)
            await self.live_done(task_id)
        else:
            await self.runs.log.send(owner, task_id, "stop_task", by)
            await self.until_ended(task_id)
        return await self.get(session_id, task_id)

    async def live_done(self, task_id: str) -> None:
        """Wait until a task this process drives has recorded its end."""
        if (live := self.live.get(task_id)) is not None:
            await live.done.wait()

    async def until_ended(self, task_id: str) -> None:
        """Wait up to `ABORT_WAIT_SECONDS` for another server to end the task's row."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ABORT_WAIT_SECONDS
        while loop.time() < deadline:
            async with self.db_factory() as db:
                row = await db.get(TaskRow, task_id)
                if row is None or row.status != "running":
                    return
            await asyncio.sleep(0.2)

    def stop_here(self, task_id: str, by: str) -> None:
        """Cancel a task this process drives, saying who stopped it; unknown ids are ignored (already ended)."""
        live = self.live.get(task_id)
        if live is None or live.task is None:
            return
        live.stopped_by = "model" if by == "model" else "user"
        live.task.cancel()

    async def stop_session(self, session_id: str) -> int:
        """Stop every running task of the session for the user (the session's Stop); how many there were."""
        async with self.db_factory() as db:
            ids = (await db.exec(select(TaskRow.id).where(col(TaskRow.session_id) == session_id, RUNNING))).all()
        await asyncio.gather(*(self.stop(session_id, task_id, "user") for task_id in ids))
        return len(ids)

    async def running(self, db: AsyncSession, session_id: str) -> bool:
        """Whether the session has a task running, in the caller's transaction."""
        rows = await db.exec(select(TaskRow.id).where(col(TaskRow.session_id) == session_id, RUNNING).limit(1))
        return rows.first() is not None

    async def keep_alive(self) -> None:
        """Every heartbeat: check in for this process's tasks, and end tasks whose server went silent."""
        while True:
            try:
                await self.beat()
            except Exception:
                log.exception("Task heartbeat failed")
            await asyncio.sleep(self.runs.heartbeat_seconds)

    async def beat(self) -> None:
        """One check-in and sweep, on the heartbeat's own connection (ADR-079), or the pool in a server that drives
        no runs (ADR-082)."""
        before = dict(self.live)
        async with self.runs.beat_db() as db:
            alive: set[str] = set()
            if before:
                # Only the tasks it drives: one whose end it couldn't save must go stale, so a sweep reports it.
                result = await db.exec(
                    update(TaskRow)
                    .where(col(TaskRow.owner) == self.runs.owner, RUNNING, col(TaskRow.id).in_(list(before)))
                    .values(heartbeat_at=func.now())
                    .returning(col(TaskRow.id))
                )
                alive = set(result.scalars().all())
                await db.commit()
            await self.sweep(db)
        for task_id, live in before.items():
            # Swept while we were silent: another server already reported it, so stop driving it.
            if task_id not in alive and live.task is not None and not live.task.done():
                log.warning("Task %s was ended elsewhere; stopping it", task_id)
                live.task.cancel()

    async def sweep(
        self,
        db: AsyncSession,
        *where: ColumnElement[bool],
        status: TaskStatus = "interrupted",
        by: StoppedBy | None = None,
    ) -> int:
        """End the running tasks whose server went silent (among `where`), and deliver what they leave; how many.

        Silent as for runs: no check-in in Postgres and no word in Redis (`RunManager.silent`). Commits `db` either way.
        """
        silent = await self.runs.silent(db, TaskRow, list(self.live), *where)
        if silent is None:
            return 0
        stopped = status == "stopped"
        text = f"Stopped by {'you' if by == 'model' else 'the user'}." if stopped else INTERRUPTED_TEXT
        # One statement: row locks hand each stale task to one sweeper, so it is reported once.
        result = await db.exec(
            update(TaskRow)
            .where(silent)
            .values(
                status=status,
                ended_at=func.now(),
                result=plain(text, status=status),
                notify=not stopped,
                delivered_at=func.now() if by == "model" else None,
            )
            .returning(
                col(TaskRow.id),
                col(TaskRow.session_id),
                col(TaskRow.owner),
                func.extract("epoch", func.now() - col(TaskRow.heartbeat_at)),
            )
        )
        swept = result.all()
        await db.commit()
        # shortcut: logged, not counted like swept runs (`RunsSwept`); add a metric if tasks get swept on their own.
        for task_id, session_id, owner, silent_seconds in swept:
            log.warning(
                "Task %s of session %s ended as %s: its server %s was silent for %.0f s",
                task_id,
                session_id,
                status,
                owner,
                silent_seconds,
            )
            if not stopped:
                self.deliver_later(session_id, task_id)
        return len(swept)

    async def shutdown(self, grace_seconds: float = 0) -> None:
        """Let tasks finish for up to `grace_seconds`, then cut off the rest; the sweep reports them interrupted."""
        running = list(self.live.values())
        if running and grace_seconds > 0:
            waits = [asyncio.create_task(live.done.wait()) for live in running]
            _, late = await asyncio.wait(waits, timeout=grace_seconds)
            for wait in late:
                wait.cancel()
        for task in self.background:
            task.cancel()
        cut_off = [live for live in self.live.values() if live.task is not None and not live.task.done()]
        for live in cut_off:
            assert live.task is not None  # narrowed above, but not across the loop for the type checker
            live.task.cancel()
        await asyncio.gather(*(live.done.wait() for live in cut_off))
        for delivery in self.deliveries:
            delivery.cancel()
        await asyncio.gather(*self.background, *self.deliveries, return_exceptions=True)


class SessionTasks:
    """The `Background` port for one session's runs, bound to the task manager of this process."""

    def __init__(self, manager: TaskManager, session: SessionRow) -> None:
        self.manager = manager
        self.session = session

    @property
    def command_timeout(self) -> float:
        """`Background.command_timeout`."""
        return self.manager.settings.task_timeout_seconds

    @property
    def output_max_bytes(self) -> int:
        """`Background.output_max_bytes`."""
        return self.manager.settings.task_output_max_bytes

    async def start(
        self, kind: TaskKind, label: str, tool_call_id: str, work: Work, *, child_session_id: str | None = None
    ) -> TaskRow:
        """`Background.start`."""
        return await self.manager.start(
            self.session,
            kind=kind,
            label=label,
            tool_call_id=tool_call_id,
            work=work,
            child_session_id=child_session_id,
        )

    async def list(self) -> list[TaskRow]:
        """`Background.list`."""
        return await self.manager.list(self.session.id)

    async def read(self, task_id: str) -> TaskRow | None:
        """`Background.read`."""
        return await self.manager.read(self.session.id, task_id)

    async def stop(self, task_id: str) -> TaskRow | None:
        """`Background.stop`."""
        return await self.manager.stop(self.session.id, task_id, "model")
