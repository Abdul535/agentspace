"""Workers: take queued runs and drive them, apart from the API's requests (ADR-037).

A worker takes the next queued run while it has a free slot, people's before background
ones (ADR-084), builds the run's loop from the database (session, the user's key, their
MCP servers) and hands it to the run manager, which drives it exactly as ADR-029
describes. Background runs get only a share of its slots, so the rest are always there
for people. An idle worker waits on the doorbell of the runs it can take, and looks at
the queue anyway every 30 s in case a ring was lost (ADR-088). It runs inside the API
in dev (`AGENTSPACE_EMBEDDED_WORKER`), or alone as `agentspace-worker` (`main` below),
the same image with another command.
"""

import asyncio
import logging
import math
import signal
import time
from collections.abc import Awaitable
from typing import Literal

from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.compaction import build_context
from agentspace.agent.events import AgentEndEvent, AgentStartEvent, MessageEndEvent, MessageStartEvent
from agentspace.agent.loop import Emit, can_continue
from agentspace.agent.run_recipe import Run, model_lookup, run_recipe, undo_recipe
from agentspace.agent.skills import Skill
from agentspace.agents.models import AgentRow
from agentspace.agents.policy import AgentPolicy
from agentspace.ai.catalog import CatalogError
from agentspace.ai.messages import AssistantMessage, UserMessage
from agentspace.ai.providers import PROVIDER_LABELS, MissingApiKeyError, UnknownProviderError
from agentspace.api.mcp_servers import enabled_server_configs
from agentspace.branching.copy import copy_branch_files
from agentspace.config import get_settings
from agentspace.encryption import SecretError
from agentspace.groups.discussion import Discussions
from agentspace.memory.recall import RunMemory
from agentspace.memory.reflector import Reflector
from agentspace.metrics import MetricSink, cloudwatch
from agentspace.outputs.store import OutputStore
from agentspace.runs import ActiveRun, LoopFn, QueueStats, RunManager
from agentspace.scale_in import ScaleInGuard, from_environment
from agentspace.schedules.scheduler import Scheduler
from agentspace.sentry import start_sentry
from agentspace.services import Services, open_services
from agentspace.session.db import release
from agentspace.session.keys import read_key
from agentspace.session.models import RunPriority, SessionRow
from agentspace.session.prompts import SessionPrompts
from agentspace.session.store import SessionStore
from agentspace.skills.shelf import load_shelf
from agentspace.subagents import BuildLoop, KnownModels, Subagents
from agentspace.tools.web_search import TAVILY
from agentspace.undo.store import SnapshotStore

log = logging.getLogger(__name__)

# How often an idle worker lifts its scale-in protection, and a busy one checks it is due for renewal.
GUARD_SECONDS = 15.0


def known_models(services: Services) -> KnownModels:
    """The model ids the catalog lists, for checking a subagent's model; None when it can't be asked."""

    async def known() -> set[str] | None:
        """The ids, or None when the catalog is unreachable or lists nothing."""
        try:
            # Read when asked, not when built: tests swap the catalog after the worker is made.
            models = await services.catalog.models()
        except CatalogError:
            return None
        return {model.id for model in models} or None

    return known


def recipe_builder(services: Services) -> BuildLoop:
    """The production `BuildLoop`: the run recipe with what the session's owner has (ADR-037 §4).

    Subagents (ADR-052) are built with this same builder, so a child's run gets its recipe exactly as a queued one.
    """

    snapshots = SnapshotStore(services.db_factory)
    outputs = OutputStore(services.db_factory)

    def build(run: ActiveRun) -> LoopFn:
        """The run's loop; it reads the session and the user's key when it starts, not when it was queued."""

        async def loop(emit: Emit) -> None:
            """Look up what the run needs, then run its recipe; a missing piece ends it with a message saying so."""
            settings = services.settings
            async with services.db_factory() as db:
                # By id alone: the API checked who owns the session when it queued the run.
                session = await db.get(SessionRow, run.session_id)
                if session is None:
                    raise LookupError(f"Session {run.session_id} was deleted before its run started.")
                if run.kind == "group":
                    # It has no model or tools of its own: each member's turn is a run built by this same recipe.
                    why = await no_provider(services, db, session)
                    await release(db)
                    if why is not None:
                        await discussions.refuse(emit, why)
                    else:
                        await discussions.run(run, session, emit)
                    return
                # The owner's own Daytona account (ADR-072); without a key, only a tool call that needs it fails.
                sandboxes = await services.sandboxes(db, session.user_id)
                if run.kind == "undo":
                    # Needs no model or key: it only puts files back (ADR-050).
                    await release(db)
                    folder = settings.workspaces_dir / session.workspace_session_id
                    undo = undo_recipe(session, folder, run, settings=settings, sandboxes=sandboxes, store=snapshots)
                    await undo(emit)
                    return
                if run.kind == "branch":
                    # A new branch's files first (ADR-054); then its first prompt, if it came with one.
                    await release(db)
                    await emit(AgentStartEvent())
                    copied = await copy_branch_files(
                        session,
                        settings=settings,
                        sandboxes=sandboxes,
                        db_factory=services.db_factory,
                        emit=emit,
                    )
                    # Only a resent prompt is answered: a branch from a tool call waits for the user's Continue.
                    # `branched_at` is a transcript position; the run's history starts at `run.start` (ADR-077).
                    after_copy = max(0, (session.branched_at or 0) - run.start)
                    resent = any(isinstance(m, UserMessage) for m in run.messages[after_copy:])
                    if not (resent and can_continue(build_context(run.messages))):
                        reason = "done" if copied else "error"
                        await emit(AgentEndEvent(reason=reason, new_messages=run.messages[run.history_size :]))
                        return
                if session.agent_deleted:
                    # The API refuses these too; this covers an agent deleted after the run was queued (ADR-059 §2).
                    # Given back first, here and below: saving the failure takes the run's own connection (ADR-074).
                    await release(db)
                    await fail_visibly(emit, session, agent_deleted(session))
                    return
                try:
                    provider = (await services.providers(db, session.user_id))(session.provider)
                except (UnknownProviderError, MissingApiKeyError, SecretError) as exc:
                    # The API checked the key when it queued the run; it changed since. Say so in the chat.
                    await release(db)
                    await fail_visibly(emit, session, refusal(session.provider, exc))
                    return
                compact = run.kind == "compact"
                # A compact run reads no model entry and calls no tools, so it needs neither.
                servers = (
                    [] if compact else await enabled_server_configs(db, settings, services.secret_box, session.user_id)
                )
                # Read on every run, so an edit to the agent applies from the chat's next run (ADR-059 §2).
                agent: AgentPolicy | None = None
                if session.agent_id is not None and not compact:
                    row = await db.get(AgentRow, session.agent_id)
                    if row is None or row.user_id != session.user_id:
                        # Deleted between reading the session and here: the same refusal as above.
                        await release(db)
                        await fail_visibly(emit, session, agent_deleted(session))
                        return
                    agent = AgentPolicy.of(row, servers)
                    servers = list(agent.servers)
                    # Its instructions and tools, on a copy: subagents and the recipe read them from the session.
                    session = agent.session(session)
                # Read only when the tools are on; a missing key leaves `web_search` explaining how to add one.
                search_key = (
                    await read_key(db, services.secret_box, session.user_id, TAVILY)
                    if settings.enable_web_tools and not compact
                    else None
                )
                # Not held while the model works.
                await release(db)
            # After the release: a user's first run waits on Composio's network, never while holding a connection.
            # Not for a custom agent, which gets only the servers it was granted (ADR-059 §3, ADR-067 §2).
            if services.composio is not None and settings.mcp_on and agent is None and not compact:
                composio = await services.composio.server_for(session.user_id)
                if composio is not None:
                    servers = [*servers, composio]

            async def allow_tool(tool: str) -> None:
                """Save "always allow `tool`" on the session, with a connection of its own (ADR-039)."""
                async with services.db_factory() as db:
                    await SessionStore(db, session.user_id).allow_tool(session.id, tool)

            # A subagent works in its parent's folder (ADR-052).
            workspace = settings.workspaces_dir / session.workspace_session_id
            # Long-term memory (ADR-065): any chat but a subagent's, of the default agent or one granted `memory`.
            memory = (
                RunMemory(
                    services.db_factory,
                    user_id=session.user_id,
                    agent_id=session.agent_id,
                    session_id=session.id,
                    budget_tokens=settings.memory_prompt_tokens,
                )
                if settings.memory_enabled and not session.is_subagent and (agent is None or agent.allows_memory)
                else None
            )
            owner = session.user_id

            async def skill_loader() -> list[Skill]:
                """The owner's skills, built-in and their own (ADR-069), on a connection of its own."""
                async with services.db_factory() as db:
                    return (await load_shelf(db, settings, owner)).skills

            recipe = Run(session=session, provider=provider, workspace=workspace, active=run)
            if compact:
                await run_recipe(recipe, "compact", settings=settings)(emit)
                return
            await run_recipe(
                recipe,
                "playbook" if run.kind == "playbook" else "continue",
                settings=settings,
                lookup_model=model_lookup(session.model, services.catalog),
                mcp=services.mcp,
                mcp_servers=servers,
                sandboxes=sandboxes,
                allow_tool=allow_tool,
                search_key=search_key,
                delegate=subagents.delegate(run, session),
                snapshot_store=snapshots,
                background=services.tasks.for_session(session),
                output_store=outputs,
                agent_policy=agent,
                memory=memory,
                skill_loader=skill_loader,
                # Built on the chat's first run and reused after, so its prompt cache holds (ADR-099).
                prompt_store=SessionPrompts(services.db_factory, session.id),
            )(emit)

        return loop

    # TS: `build` is a closure declared above, so the children it starts are built by the same recipe.
    async def find_agent(user_id: str, agent_id: str) -> AgentRow | None:
        """One of the user's agents, for a hand-off to an `@`-mentioned one (ADR-064)."""
        async with services.db_factory() as db:
            row = await db.get(AgentRow, agent_id)
        return row if row is not None and row.user_id == user_id else None

    subagents = Subagents(
        services.runs, build, services.settings, known_models(services), services.tasks, find_agent=find_agent
    )
    discussions = Discussions(services.runs, build, services.settings, services.db_factory)
    return build


async def no_provider(services: Services, db: AsyncSession, session: SessionRow) -> str | None:
    """Why no model can be called for this session's owner, such as a missing API key; None when one can."""
    try:
        (await services.providers(db, session.user_id))(session.provider)
    except (UnknownProviderError, MissingApiKeyError, SecretError) as exc:
        return refusal(session.provider, exc)
    return None


def agent_deleted(session: SessionRow) -> str:
    """What to tell the user when their chat's agent was deleted, so it can't run any more (ADR-059 §2)."""
    return f"This chat's agent ({session.agent_name}) was deleted, so it can't run. Start a new chat to keep going."


def refusal(provider: str, exc: Exception) -> str:
    """What to tell the user when their run can't get a provider."""
    label = PROVIDER_LABELS.get(provider, provider)
    # TS: `match` on classes is a switch over `instanceof` checks.
    match exc:
        case MissingApiKeyError():
            return f"Add your {label} API key in Settings → API keys, then press Continue."
        case SecretError():
            return f"Your saved {label} key can't be read any more. Add it again in Settings → API keys."
        case _:
            return str(exc)


async def fail_visibly(emit: Emit, session: SessionRow, text: str) -> None:
    """End the run with an assistant error message, saved like any reply, so the chat says why it stopped."""
    message = AssistantMessage(provider=session.provider, model=session.model, stop_reason="error", error_message=text)
    await emit(AgentStartEvent())
    await emit(MessageStartEvent(message=message))
    await emit(MessageEndEvent(message=message))
    await emit(AgentEndEvent(reason="error", new_messages=[message]))


def background_slots(concurrency: int, share: float) -> int:
    """How many of a worker's slots background runs may hold at once (ADR-084): their share, and at least one."""
    # At least one, or a one-slot worker would never start a schedule's run.
    return max(1, math.floor(concurrency * share))


def metric_record(stats: QueueStats, in_flight: int, slots: int, namespace: str) -> dict[str, object]:
    """One CloudWatch Embedded Metric Format record: CloudWatch turns its fields into metrics (ADR-037 §10)."""
    return {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [["Service"]],
                    "Metrics": [
                        {"Name": "QueuedRuns", "Unit": "Count"},
                        {"Name": "OldestQueuedSeconds", "Unit": "Seconds"},
                        {"Name": "OldestBackgroundSeconds", "Unit": "Seconds"},
                        {"Name": "RunsInFlight", "Unit": "Count"},
                        {"Name": "WorkerSlots", "Unit": "Count"},
                    ],
                }
            ],
        },
        "Service": "worker",
        "QueuedRuns": stats.queued,
        "OldestQueuedSeconds": round(stats.oldest_seconds, 1),
        "OldestBackgroundSeconds": round(stats.oldest_background_seconds, 1),
        "RunsInFlight": in_flight,
        "WorkerSlots": slots,
    }


class Worker:
    """Takes queued runs while it has a free slot and starts them; the run manager drives and drains them."""

    def __init__(
        self,
        runs: RunManager,
        build: BuildLoop,
        *,
        concurrency: int = 8,
        background_share: float = 0.5,
        poll_seconds: float = 30.0,
        metrics_seconds: float = 60.0,
        metrics: MetricSink | None = None,
        metrics_namespace: str = "agentspace",
        guard: ScaleInGuard | None = None,
        scheduler: Scheduler | None = None,
        reflector: Reflector | None = None,
    ) -> None:
        self.runs = runs
        self.build = build
        self.concurrency = concurrency
        self.background_slots = background_slots(concurrency, background_share)
        """The most background runs (and their subagents) it drives at once; the other slots wait for people."""
        self.poll_seconds = poll_seconds
        self.metrics_seconds = metrics_seconds
        self.metrics = metrics
        self.metrics_namespace = metrics_namespace
        self.guard = guard
        self.scheduler = scheduler
        """Fires due schedules (ADR-046); every worker runs one, and their claims never overlap."""
        self.scheduling: asyncio.Task[None] | None = None
        self.reflector = reflector
        """Curates memories from users' quiet chats (ADR-065 §3); every worker runs one, leases keep them apart."""
        self.reflecting: asyncio.Task[None] | None = None
        self.stopping = asyncio.Event()
        self.tasks: list[asyncio.Task[None]] = []

    @classmethod
    def from_services(cls, services: Services) -> "Worker":
        """A worker with the production recipe and the settings' slots, timings and metrics."""
        settings = services.settings
        runs = services.runs
        return cls(
            runs,
            recipe_builder(services),
            concurrency=settings.worker_concurrency,
            background_share=settings.worker_background_share,
            poll_seconds=settings.worker_poll_seconds,
            metrics_seconds=settings.worker_metrics_seconds,
            metrics=cloudwatch if settings.worker_metrics == "cloudwatch" else None,
            metrics_namespace=settings.worker_metrics_namespace,
            # A background task keeps the worker busy too (ADR-055).
            guard=from_environment(
                settings.worker_scale_in_protection, lambda: bool(runs.runs) or services.tasks.busy()
            ),
            scheduler=Scheduler.from_services(services),
            reflector=(
                Reflector(services.db_factory, lambda db, user_id: services.providers(db, user_id), settings)
                if settings.memory_enabled and settings.memory_reflector_enabled
                else None
            ),
        )

    def open(self) -> None:
        """Start taking runs, and reporting the queue if it has somewhere to report to."""
        self.tasks = [asyncio.create_task(self.serve(), name="worker:take")]
        if self.metrics is not None:
            self.tasks.append(asyncio.create_task(self.report(self.metrics), name="worker:metrics"))
        if self.guard is not None:
            self.tasks.append(asyncio.create_task(self.keep_guard(self.guard), name="worker:scale-in"))
        if self.scheduler is not None:
            self.scheduling = asyncio.create_task(self.scheduler.serve(self.stopping), name="worker:schedules")
        if self.reflector is not None:
            self.reflecting = asyncio.create_task(self.reflector.serve(self.stopping), name="worker:memory")

    async def close(self) -> None:
        """Stop taking runs; the ones it drives go on, for the run manager's shutdown to drain (ADR-030 §3)."""
        self.stopping.set()
        serve, *background = self.tasks
        for task in background:
            task.cancel()
        # Not cancelled: a take in progress finishes and starts its run, so no taken run is left undriven.
        # Not cancelled either: a tick that claimed a fire finishes queueing it (ADR-046 §1).
        # A memory pass is cut short instead: its writes are each safe alone, and a lost pass is redone (ADR-065 §3).
        if self.reflecting is not None:
            self.reflecting.cancel()
        await asyncio.gather(*self.tasks, *filter(None, [self.scheduling, self.reflecting]), return_exceptions=True)
        if not serve.cancelled() and (failed := serve.exception()):
            log.error("The worker's take loop failed", exc_info=failed)
        if self.guard is not None:
            await self.guard.aclose()

    async def serve(self) -> None:
        """Take and start runs until closed: at most `concurrency` at once, people's first (ADR-084)."""
        while not self.stopping.is_set():
            try:
                room = self.room()
                if room == "none":
                    await self.until(self.slot_freed())
                    continue
                run = await self.runs.take(people_only=room == "people")
                if run is None:
                    await self.until(self.idle(room))
                    continue
                log.info("Took run %s of session %s", run.run_id, run.session_id)
                self.runs.start(run, self.build(run))
                # Right after the start, not before: the run shouldn't wait on ECS, and its slot already counts.
                if self.guard is not None:
                    await self.guard.sync()
            except Exception:
                # The database or Redis blinked: try again shortly rather than stop taking runs for good.
                log.exception("Taking a queued run failed")
                await self.until(asyncio.sleep(1))

    # TS: Literal["any", "people", "none"] is the union type "any" | "people" | "none".
    def room(self) -> Literal["any", "people", "none"]:
        """What a free slot of this worker can take now (ADR-084): any run, only a person's, or nothing."""
        # A group's run and its speaker's hold one slot between them: the group's only waits meanwhile (ADR-110).
        driven = [run for run in self.runs.runs.values() if run.kind != "member"]
        background = sum(1 for run in driven if run.priority == RunPriority.BACKGROUND)
        people = len(driven) - background
        # Subagents never wait for a slot (ADR-052), so background runs' ones can push them past their share; what is
        # past it doesn't count against people's slots, or a few scheduled runs with subagents would fill them all.
        if people + min(background, self.background_slots) >= self.concurrency:
            return "none"
        if background >= self.background_slots or people + background >= self.concurrency:
            return "people"
        return "any"

    async def until(self, waiting: Awaitable[object]) -> None:
        """Wait for `waiting`, or until the worker is closed, whichever comes first."""
        wait = asyncio.ensure_future(waiting)
        stop = asyncio.ensure_future(self.stopping.wait())
        try:
            await asyncio.wait({wait, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (wait, stop):
                task.cancel()
            # Errors of the wait (a Redis blip) are logged by the caller's next round, not raised here.
            await asyncio.gather(wait, stop, return_exceptions=True)

    async def idle(self, room: Literal["any", "people"]) -> None:
        """Wait for a ring this worker can take, or for room for background runs; at most `poll_seconds` (ADR-088)."""
        # A run that ended during the take (so missing from the runs below) changed the room: look again first. No
        # await until the waits are built, so nothing can end in between unseen.
        if self.room() != room:
            return
        ring = self.runs.log.wait_for_ring(self.poll_seconds, people_only=room == "people")
        if room == "any":
            await ring
            return
        # Its background share is full, so it doesn't hear background rings: the end of one of its background runs
        # (or their subagents) is what makes room for the next one, which may already be queued.
        ended = [
            asyncio.ensure_future(run.done.wait())
            for run in self.runs.runs.values()
            if run.priority == RunPriority.BACKGROUND
        ]
        waits = [asyncio.ensure_future(ring), *ended]
        # TS: like `Promise.race(waits)`, except the losers are cancelled below rather than left running.
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # A cut-short `BLPOP` closes its connection (the next opens another); a ring it popped is not lost work,
            # as the take that follows finds that run anyway.
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def slot_freed(self) -> None:
        """Wait until one of this worker's runs ends, or `poll_seconds`, whichever comes first."""
        running = [asyncio.ensure_future(run.done.wait()) for run in self.runs.runs.values()]
        try:
            await asyncio.wait(running, timeout=self.poll_seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in running:
                wait.cancel()

    async def report(self, sink: MetricSink) -> None:
        """Every `metrics_seconds`, report the queue and this worker's load for autoscaling."""
        while True:
            try:
                stats = await self.runs.queue_stats()
                sink(metric_record(stats, len(self.runs.runs), self.concurrency, self.metrics_namespace))
            except Exception:
                log.exception("Reporting the queue depth failed")
            await asyncio.sleep(self.metrics_seconds)

    async def keep_guard(self, guard: ScaleInGuard) -> None:
        """Every `GUARD_SECONDS`: lift the protection once idle, renew it while busy (ADR-038)."""
        while True:
            await guard.sync()
            await asyncio.sleep(GUARD_SECONDS)


async def run_worker() -> None:
    """The worker process: take runs until `SIGTERM`/`SIGINT`, then drain like the API (ADR-030 §3)."""
    settings = get_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    # TS: `async with` here is like `await using`: leaving it lets runs finish for the grace period, then closes all.
    async with open_services(settings) as services:
        worker = Worker.from_services(services)
        worker.open()
        log.info(
            "Worker %s taking runs, %d at a time, %d of them background",
            services.runs.owner,
            worker.concurrency,
            worker.background_slots,
        )
        await stop.wait()
        log.info("Stopping: no new runs; letting %d run(s) finish", len(services.runs.runs))
        await worker.close()


def main() -> None:
    """`agentspace-worker`: the worker service's command."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    start_sentry(get_settings(), "worker")
    asyncio.run(run_worker())


# TS: like `if (import.meta.main)`: runs only when started as `python -m agentspace.worker`.
if __name__ == "__main__":
    main()
