"""The run recipe: what a run of a given kind does, built from a taken run; driven by the run manager.

Everything that decides what a run does lives here, not in the HTTP routes: the workspace folder,
which tools it gets (built-in plus MCP, ADR-017), the skills rescan (ADR-016), the system prompt and
its trace (ADR-018), the image rule (ADR-015), the steer and follow-up queues, pricing (ADR-019) and
the compaction policy (ADR-009). It takes plain values and callables, not FastAPI dependencies, so a
test or the worker (ADR-037) can build a run without a request. A prompt is not a kind of its own:
the API saves it when it queues the run, so the run continues the transcript that ends with it.

ADR-009 places the threshold and overflow checks in `stream_run` in the sessions routes; they moved here.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from asyncer import asyncify

from agentspace.agent.approval import AllowTool, ApprovalGate
from agentspace.agent.compaction import build_context, can_compact, compact, context_tokens
from agentspace.agent.context_files import ContextFile, load_context_files
from agentspace.agent.events import (
    AgentEndEvent,
    AgentStartEvent,
    CompactionReason,
    ContextFileNote,
    ContextFilesEvent,
    MessageEndEvent,
    MessageStartEvent,
    WorkspaceStatusEvent,
)
from agentspace.agent.frozen_prompt import FrozenPrompt, PromptStore, frozen_prompt, prompt_key
from agentspace.agent.hooks import BeforeToolCallContext, BeforeToolCallResult, LoopConfig
from agentspace.agent.loop import Emit, run_loop
from agentspace.agent.messages import AgentMessage, PromptState, convert_to_llm
from agentspace.agent.prompt import build_system_prompt, skill_reader
from agentspace.agent.prompt_changes import PromptInputs, known_state, prompt_change_note, state_of
from agentspace.agent.retry import RetryPolicy
from agentspace.agent.skills import Skill, load_skills
from agentspace.agent.tool import Tool, ToolContext, ToolError
from agentspace.agent.tool_search import ToolOffer
from agentspace.agents.policy import AgentPolicy
from agentspace.ai.catalog import CatalogError, ModelInfo, OpenRouterCatalog
from agentspace.ai.messages import AssistantMessage, Message, strip_images
from agentspace.ai.overflow import is_context_overflow
from agentspace.ai.provider import Provider
from agentspace.config import Settings
from agentspace.mcp.manager import McpManager, ServerConfig
from agentspace.memory.recall import Recall, RunMemory
from agentspace.memory.tool import MemoryTool
from agentspace.outputs.store import OutputStore
from agentspace.playbooks.follow import Follower
from agentspace.runs import ActiveRun, LoopFn
from agentspace.session.models import RunKind, SessionRow
from agentspace.tasks.port import Background
from agentspace.tools import allows_mcp, build_tools
from agentspace.tools.bash import BASH
from agentspace.tools.show_file import ShowFileTool
from agentspace.tools.subagent import SUBAGENT, Delegate, SubagentTool
from agentspace.tools.task import TaskTool
from agentspace.undo.store import SnapshotStore
from agentspace.undo.turns import TurnRecorder, undo_files
from agentspace.workspace import Workspace
from agentspace.workspace.local import LocalWorkspace
from agentspace.workspace.sandbox import SandboxWorkspace
from agentspace.workspace.sandboxes import (
    Sandboxes,
    WorkspaceStatus,
    sandbox_name,
    sandbox_skill,
    session_box,
    skills_folder,
    workspace_folder,
)
from agentspace.workspace.snapshots import WorkspaceSnapshots, local_git_dir, sandbox_git_dir

log = logging.getLogger(__name__)


# TS: `frozen=True` makes instances read-only, like `Readonly<{...}>` enforced at runtime.
@dataclass(frozen=True)
class Run:
    """A taken run: the session, its provider, its workspace and its run slot."""

    session: SessionRow
    provider: Provider
    workspace: Path
    active: ActiveRun


# Told when a sandbox starts, is ready, or fails to start.
type OnStatus = Callable[[WorkspaceStatus, str | None], Awaitable[None]]


# Looks up the session model in the catalog when the run needs it; None when the catalog doesn't know it.
type ModelLookup = Callable[[], Awaitable[ModelInfo | None]]

# The skills the session's owner has, built-in and their own (ADR-069), read when the run starts.
type SkillLoader = Callable[[], Awaitable[list[Skill]]]


def model_lookup(model: str, catalog: OpenRouterCatalog) -> ModelLookup:
    """How a run finds what its model can do (window, images, prices) in the catalog (ADR-005), fetched if asked."""

    async def lookup() -> ModelInfo | None:
        """The model's catalog entry, or None if the catalog can't be reached or doesn't list it."""
        try:
            models = await catalog.models()
        except CatalogError:
            return None
        # TS: `next(<generator>, None)` is like `models.find((m) => m.id === model) ?? null`, stopping at the first.
        return next((m for m in models if m.id == model), None)

    return lookup


def session_workspace(
    session: SessionRow,
    folder: Path,
    *,
    settings: Settings,
    sandboxes: Sandboxes | None,
    skills: list[Skill],
    on_status: OnStatus,
) -> tuple[Workspace, list[Skill], WorkspaceSnapshots]:
    """The session's workspace, its skills as tools reach them (copied into a sandbox, or in place), and snapshots.

    `folder` is the session's folder on this server (the local backend). The shadow repository sits next to the
    workspace folder, never inside it (ADR-050).
    """
    if settings.workspace_backend == "local":
        workspace = LocalWorkspace(folder, read_roots=[skill.base_dir for skill in skills])
        git_dir = local_git_dir(folder.parent, session.workspace_session_id)
        return workspace, skills, WorkspaceSnapshots(workspace, git_dir=git_dir)
    if sandboxes is None:
        raise RuntimeError("The daytona workspace backend needs `sandboxes`.")
    open_box = session_box(
        sandboxes,
        # A subagent's session shares its parent's sandbox (ADR-052).
        name=sandbox_name(settings.sandbox_prefix, session.workspace_session_id),
        labels={"agentspace.session": session.workspace_session_id, "agentspace.prefix": settings.sandbox_prefix},
        skills=skills,
        on_status=on_status,
    )
    # Opened on the first tool call, not here: a run that only chats never wakes or pays for a sandbox.
    sandbox = SandboxWorkspace(
        open_box,
        root=workspace_folder(sandboxes.home),
        read_roots=[skills_folder(sandboxes.home)],
        default_timeout=settings.sandbox_exec_timeout_seconds,
    )
    git_dir = sandbox_git_dir(sandboxes.home)
    copied = [sandbox_skill(skill, skills_folder(sandboxes.home)) for skill in skills]
    return sandbox, copied, WorkspaceSnapshots(sandbox, git_dir=git_dir)


def undo_recipe(
    session: SessionRow,
    folder: Path,
    active: ActiveRun,
    *,
    settings: Settings,
    sandboxes: Sandboxes | None,
    store: SnapshotStore,
) -> LoopFn:
    """An undo run (ADR-050): open the workspace (waking a sleeping sandbox) and put the claimed turns' files back."""

    async def undo(emit: Emit) -> None:
        """The run's whole body; it never calls the model."""

        async def on_status(status: WorkspaceStatus, error: str | None) -> None:
            """The same "starting the computer" states a turn shows."""
            await emit(WorkspaceStatusEvent(status=status, error=error))

        _, _, snapshots = session_workspace(
            session, folder, settings=settings, sandboxes=sandboxes, skills=[], on_status=on_status
        )
        # Transcript positions: the run read none of the messages, it only adds its own after the last (ADR-077).
        at_index = active.start + active.history_size
        await undo_files(snapshots, store, run_id=active.run_id, at_index=at_index, emit=emit)

    return undo


def run_recipe(
    run: Run,
    kind: RunKind,
    *,  # TS: everything after `*` must be passed by name, like a single options object
    settings: Settings,
    lookup_model: ModelLookup | None = None,
    mcp: McpManager | None = None,
    mcp_servers: Sequence[ServerConfig] = (),
    sandboxes: Sandboxes | None = None,
    allow_tool: AllowTool | None = None,
    search_key: str | None = None,
    delegate: Delegate | None = None,
    snapshot_store: SnapshotStore | None = None,
    background: Background | None = None,
    output_store: OutputStore | None = None,
    agent_policy: AgentPolicy | None = None,
    memory: RunMemory | None = None,
    skill_loader: SkillLoader | None = None,
    prompt_store: PromptStore | None = None,
) -> LoopFn:
    """The loop function for this kind of run, for the run manager to drive with its own `emit`.

    `playbook` is a continue run that also sends a playbook's next step whenever the agent would stop (ADR-057).
    `continue` answers the transcript as it is (a new prompt is already its last message); `compact` only
    summarizes its older part. A continue run looks its model up with `lookup_model` (none: treated as
    unknown) and gets the tools of `mcp_servers` from `mcp`; a compact run uses neither.
    With the `daytona` backend its tools work in the session's sandbox from `sandboxes` (ADR-035).
    Risky tools ask the user first (ADR-039); `allow_tool` saves an "always allow" on the session
    (none: it lasts for this run only). `search_key` is the user's Tavily key for `web_search` (ADR-045).
    `delegate` runs a child for the `subagent` tool (ADR-052); none, or a child's run, leaves the tool out.
    A child's run works in its parent's workspace, without MCP tools, with `subagent_max_turns`.
    With `snapshot_store`, a turn that writes files snapshots them first, so it can be undone (ADR-050); a
    child's run takes none, since its writes fall inside its parent's turn, which snapshotted before calling it.
    With `background`, `bash` and `subagent` can start background tasks, and the run gets the `task` tool to check
    on and stop them (ADR-055); never in a child's run, which ends before anyone could read their results.
    With `output_store`, the run gets `show_file`, which saves files the user should see there (ADR-056).
    A group member's run (ADR-110) works in the group's folder and gets neither subagents, background tasks nor
    snapshots; the rest is as in the agent's own chats.
    With `agent_policy`, the run is limited to that custom agent's tools, skills and MCP servers (ADR-059 §3);
    `run.session` must already be `agent_policy.session(...)`, and `mcp_servers` the agent's. A call to any other
    tool gets the agent's refusal. None is the built-in default agent.
    With `memory`, the run puts the user's relevant memories in its system prompt and gets the `memory` tool
    (ADR-065); never in a child's run, and the caller leaves it out for an agent that isn't granted it.
    `skill_loader` gives the session owner's skills, built-in and their own (ADR-069); none: the built-in folder only.
    With `prompt_store`, the chat's system prompt is built once and its later runs send the same bytes, so the
    prompt cache holds (ADR-099); none: every run builds its own.
    """
    session = run.session
    active = run.active

    async def compact_now(emit: Emit, reason: CompactionReason) -> bool:
        """Summarize the older part of the transcript; False if it failed or there was nothing to summarize."""
        # The one compaction call every kind of run makes, so their arguments can't drift apart.
        return await compact(
            active.messages[:],
            provider=run.provider,
            model=session.model,
            keep_recent_tokens=settings.compaction_keep_recent_tokens,
            max_tokens=settings.max_output_tokens,
            reason=reason,
            emit=emit,
            thinking_level=session.thinking_level,
        )

    # TS: an inner function closing over this run's values; the manager calls it with its own `emit`.
    async def compact_only(emit: Emit) -> None:
        """A run that only compacts, framed by `agent_start`/`agent_end` like any other run."""
        await emit(AgentStartEvent())
        saved = await compact_now(emit, "manual")
        new = active.messages[-1:] if saved else []
        await emit(AgentEndEvent(reason="done" if saved else "error", new_messages=new))

    if kind == "compact":
        return compact_only
    if kind == "undo":
        raise ValueError("An undo run is built with `undo_recipe`.")

    async def find_model() -> ModelInfo | None:
        """The model's catalog entry, or None when there's no catalog or it doesn't know the model."""
        return await lookup_model() if lookup_model else None

    # Set when the run's loop is over. An MCP server still connecting in the background (ADR-017) may open the
    # sandbox after that, and a finished run's stream must not get more events.
    finished = False

    # A subagent works in its parent's sandbox, on the same files (ADR-052).
    box_name = sandbox_name(settings.sandbox_prefix, session.workspace_session_id)
    child = session.is_subagent
    # A subagent or a group's member: its run ends inside another, so nothing it left going could come back to it
    # (background tasks), it can't start agents of its own, and its writes aren't undone on their own (ADR-110 §8).
    nested = session.parent_session_id is not None
    # Only a playbook run advances a playbook: a Continue or a task's delivery never sends its next step (ADR-057 §3).
    # With the first step from before the run's history, if it is that old: it holds the plan (ADR-077).
    follower = Follower.resume([*active.earlier, *active.messages], settings.max_turns) if kind == "playbook" else None
    # Takes the turn's snapshots once the workspace is open; None without a store, or in a child's run (ADR-050).
    recorder: TurnRecorder | None = None

    async def context_files_for(workspace: Workspace) -> list[ContextFile]:
        """The workspace's AGENTS.md and CLAUDE.md for this run's prompt (ADR-041)."""
        if settings.workspace_backend != "local" and sandboxes is not None:
            # Never create a sandbox just to look: a new one's workspace is empty. One that sleeps is woken.
            try:
                if await sandboxes.find(box_name) is None:
                    return []
            except ToolError as exc:
                log.warning("Context files not checked: %s", exc)
                return []
        return await load_context_files(workspace)

    def workspace_for(emit: Emit, skills: list[Skill]) -> tuple[Workspace, list[Skill], WorkspaceSnapshots]:
        """This run's workspace, its skills as its tools reach them, and its snapshots (ADR-050)."""

        async def on_status(status: WorkspaceStatus, error: str | None) -> None:
            """Tell the UI the sandbox is starting, ready or failed, so a wait is never blank."""
            if not finished:
                await emit(WorkspaceStatusEvent(status=status, error=error))

        return session_workspace(
            session, run.workspace, settings=settings, sandboxes=sandboxes, skills=skills, on_status=on_status
        )

    async def agent(
        emit: Emit,
        offer: ToolOffer,
        skills: list[Skill],
        workspace: Workspace,
        approvals: ApprovalGate,
    ) -> None:
        """One pass of the agent loop over the transcript so far."""
        info = await find_model()

        # Exactly the skills the prompt lists, so a note never names one the model can't load.
        listed = skills if skill_reader(offer.prompt_tools) else []

        async def build() -> tuple[str, list[ContextFileNote], PromptState]:
            """A new system prompt, from the memories, skills and project files as they are now."""
            context_files = await context_files_for(workspace)
            found = await recall(emit)
            text = build_system_prompt(
                session.system_prompt,
                offer.prompt_tools,
                skills,
                started=session.created_at,
                model=session.model,
                context_files=context_files,
                memory=found.section,
            )
            notes = [ContextFileNote(path=f.path, status=f.status, reason=f.reason or None) for f in context_files]
            inputs = PromptInputs(session.system_prompt, found.memories, listed, context_files)
            return text, notes, state_of(inputs)

        async def tell_changes(frozen: FrozenPrompt) -> None:
            """Save a note of what changed since `frozen` was built, so this run's model reads it (ADR-100).

            Reading what changed never fails the run: it runs on the frozen prompt as it is, and the next run tries
            again, since nothing was noted.
            """
            try:
                # Messages from the prompt's position on came after it; positions count from `active.start`.
                later = active.messages[max(0, frozen.at - active.start) :]
                known = known_state(frozen.state, frozen.id, later)
                memories = await memory.current(list(known.memories)) if memory is not None and not child else []
                now = PromptInputs(session.system_prompt, memories, listed, await context_files_for(workspace))
            except Exception:
                log.exception("Reading what changed for session %s failed; its prompt stays as it was", session.id)
                return
            if note := prompt_change_note(frozen.id, known, now):
                await emit(MessageStartEvent(message=note))
                await emit(MessageEndEvent(message=note))

        # Checked per pass, after MCP joined, so the prompt lists exactly the tools the model gets upfront;
        # tools loaded on demand are left out, so loading one never changes the prompt (ADR-048). The chat's
        # frozen prompt is reused while the key holds, so a memory or skill changed meanwhile never breaks the
        # prompt cache (ADR-099); the compaction a retry follows changes the key, so that pass builds anew.
        key = prompt_key(session.model, [tool.name for tool in offer.prompt_tools], active.messages)
        frozen, built = await frozen_prompt(prompt_store, key, build, at=active.start + len(active.messages))
        if not built:
            # What changed meanwhile rides this run's message instead of a rebuilt prompt.
            await tell_changes(frozen)
        if frozen.context_files:
            # The UI says what was followed, cut or skipped: the files in the prompt, as they were read.
            await emit(ContextFilesEvent(files=frozen.context_files))
        system_prompt = frozen.text
        active.trace.set_system_prompt(system_prompt)
        # Only when the catalog says so: an unknown model gets the images, and a refusal is a normal error.
        blind = info is not None and not info.image_input

        def to_llm(messages: list[AgentMessage]) -> list[Message]:
            """The default conversion, with images swapped for a note when the model can't see them (ADR-015)."""
            converted = convert_to_llm(messages)
            return strip_images(converted) if blind else converted

        async def before_tool_call(ctx: BeforeToolCallContext) -> BeforeToolCallResult | None:
            """A tool not loaded yet is refused first, so the user is never asked about a call that can't run."""
            decision = (
                (await follower.before_tool_call(ctx) if follower else None)
                or await offer.before_tool_call(ctx)
                or await approvals.before_tool_call(ctx)
            )
            # Allowed calls only, so a denied write never costs a snapshot (ADR-050).
            if decision is None and recorder is not None:
                await recorder.before_tool_call(ctx.tool_call.name)
            return decision

        await run_loop(
            provider=run.provider,
            model=session.model,
            system_prompt=system_prompt,
            tools=offer.tools,
            # A copy: the run appends to its own list as messages finish.
            history=build_context(active.messages),
            # None: the API saved any new prompt when it queued the run (ADR-037), so it is in `history`.
            prompt=None,
            ctx=ToolContext(workspace=workspace),
            # A playbook's steps each get `max_turns`; `Follower.finish_turn` holds each one to it.
            max_turns=(
                settings.subagent_max_turns
                if child
                else settings.max_turns * (follower.current.total if follower else 1)
            ),
            max_tokens=settings.max_output_tokens,
            thinking_level=session.thinking_level,
            # Prices each reply when OpenRouter doesn't bill it; an unknown model's replies cost $0.
            price=info.price() if info else None,
            # Messages the user queues during the run (`POST .../steer`, `.../follow-up`).
            config=LoopConfig(
                before_tool_call=before_tool_call,
                get_tools=(lambda: follower.offered(offer.offered())) if follower else offer.offered,
                get_steering_messages=active.take_steering,
                get_follow_up_messages=follow_ups if follower else active.take_follow_ups,
                finish_turn=follower.finish_turn if follower else None,
                convert_to_llm=to_llm,
                # A tool the agent doesn't allow was never built, so its call lands here (ADR-059 §3).
                unknown_tool=agent_policy.refuse if agent_policy else None,
                # A rate limit, 5xx or dropped connection is tried again in the turn, with backoff (ADR-049).
                retry=RetryPolicy(max_attempts=settings.auto_retry_max_attempts),
            ),
            emit=emit,
        )

    async def follow_ups() -> list[AgentMessage]:
        """The user's queued follow-ups, or else the playbook's next step (ADR-057 §2)."""
        assert follower is not None  # only wired in when there is one
        taken = await active.take_follow_ups()
        given = follower.follow_ups(taken)
        if given and not taken:
            # The run goes on with the next step, so messages queued from here on still reach the model.
            # No await since `take_follow_ups` closed the queue, so none was refused in between.
            active.accepting = True
        return given

    def approvals_for(emit: Emit, tools: list[Tool]) -> ApprovalGate:
        """The run's approval gate, reachable from the run so the user's answers find it (ADR-039)."""

        async def save(tool: str) -> None:
            """Keep "always allow" for the session's next runs too, when the caller can save it."""
            if allow_tool is not None:
                await allow_tool(tool)

        gate = ApprovalGate(
            tools,
            session.allowed_tools,
            emit=emit,
            allow_tool=save,
            timeout_seconds=settings.approval_timeout_seconds,
            mode=session.approval_mode,
        )
        active.approvals = gate
        return gate

    async def recall(emit: Emit) -> Recall:
        """The memories of this run's prompt; a new pick is saved as a `memory_recall` message the chat shows.

        A failure to read memory never fails the run: it runs without memories, as a chat with none does.
        """
        if memory is None or child:
            return Recall("", None)
        try:
            found: Recall = await memory.recall(active.messages)
        except Exception:
            log.exception("Recalling memories for session %s failed; running without them", session.id)
            return Recall("", None)
        if found.message is not None:
            await emit(MessageStartEvent(message=found.message))
            await emit(MessageEndEvent(message=found.message))
        return found

    async def over_threshold() -> bool:
        """Whether the context is within the reserve of the model's window, with an older part to summarize."""
        # Checked first, so a short session never needs the catalog.
        if not can_compact(active.messages, settings.compaction_keep_recent_tokens):
            return False
        info = await find_model()
        limit = info.context_length if info else None
        tokens = context_tokens(build_context(active.messages))
        return limit is not None and tokens > limit - settings.compaction_reserve_tokens

    async def prompt_or_continue(emit: Emit) -> None:
        """This run: workspace, tools and skills, the agent loop, then compaction if the context needs it (ADR-009)."""
        nonlocal finished  # TS: assigns the outer `let finished`, which Python would otherwise shadow
        try:
            await run_once(emit)
        finally:
            # Also on a stop or a failure: what the turn wrote so far can be undone too (ADR-050).
            if recorder is not None:
                # A transcript position, like `start_index`: the run's history starts at `active.start` (ADR-077).
                await recorder.finish(active.start + len(active.messages))
            finished = True

    async def run_once(emit: Emit) -> None:
        """The body of `prompt_or_continue`."""
        run.workspace.mkdir(parents=True, exist_ok=True)
        # In a sandbox, bash can't reach our server or its secrets, so it's always allowed there (ADR-035).
        bash = settings.enable_bash or settings.workspace_backend != "local"
        tasks = None if nested else background
        tools: list[Tool] = build_tools(
            session.tools, bash=bash, web=settings.enable_web_tools, search_key=search_key, background=tasks
        )
        # Never in a child's run: one level of subagents only (ADR-052).
        if delegate is not None and SUBAGENT in session.tools and not nested:
            tools.append(SubagentTool(delegate))
        # Offered with the tools that can start tasks; not stored on sessions, so existing ones get it too.
        if tasks is not None and any(tool.name in (BASH, SUBAGENT) for tool in tools):
            tools.append(TaskTool(tasks))
        # Every run gets it, like `task`: it only reads, and sessions made before it existed get it too (ADR-056).
        if output_store is not None:
            tools.append(ShowFileTool(output_store, session_id=session.id, user_id=session.user_id))
        # Not stored on sessions either: every chat with memory gets it, and an agent's allow-list filters it below.
        # Never in a read-only chat: a saved memory outlives the chat, so it is a write like an MCP tool's (ADR-065).
        writes = agent_policy is not None or allows_mcp(session.tools)
        if memory is not None and not child and writes:
            tools.append(MemoryTool(memory))
        # Reloaded every run, so an added or edited skill shows without a restart (ADR-016, ADR-069).
        if skill_loader is not None:
            found_skills = await skill_loader()
        else:
            # TS: asyncify runs the blocking folder scan on a worker thread and gives back a promise of its result.
            found_skills, _ = await asyncify(load_skills)(settings.resolved_skills_dir)
        if agent_policy is not None:
            # Before the workspace is made: a skill left out is neither listed nor readable (ADR-016 §4).
            found_skills = agent_policy.skills_for(found_skills)
        # One workspace for the whole run, so a retry after compaction reuses the sandbox it opened.
        workspace, skills, snapshots = workspace_for(emit, found_skills)
        if snapshot_store is not None and not nested:
            nonlocal recorder
            recorder = TurnRecorder(
                snapshots,
                snapshot_store,
                session_id=session.id,
                user_id=session.user_id,
                run_id=active.run_id,
                start_index=active.start + active.history_size,
            )
        # Inside the run, so the stream is already open while slow servers are waited for.
        # Never for a read-only session: an MCP tool can do anything its server does, writes included.
        # Servers start through the run's workspace: in a sandbox, they run there, next to `bash` (ADR-036).
        # Nor for a subagent: MCP connections are per session, and a child must not take over its parent's (ADR-052).
        # An agent's granted servers join even without write tools: the user chose them for it (ADR-059 §3).
        mcp_allowed = agent_policy.allows_mcp if agent_policy else allows_mcp(session.tools)
        if mcp and mcp_servers and mcp_allowed and not child:
            tools.extend(await mcp.tools_for(session.id, workspace, list(mcp_servers)))
        if agent_policy is not None:
            # Last, over every tool the run gathered, so nothing appended above can slip past the allow-list.
            tools = agent_policy.filter(tools)
        # Big MCP tool sets wait behind `tool_search`; what earlier runs loaded is offered again (ADR-048).
        history = [*active.earlier, *active.messages]  # loads from before a summary count too (ADR-048, ADR-077)
        offer = ToolOffer(tools, history=history, threshold_tokens=settings.tool_search_threshold_tokens)
        # Every tool, deferred ones included, so a loaded MCP tool still asks first (ADR-039).
        approvals = approvals_for(emit, offer.tools)
        await agent(emit, offer, skills, workspace, approvals)
        if follower is not None and follower.ran_out:
            notice = follower.out_of_turns_notice()
            await emit(MessageStartEvent(message=notice))
            await emit(MessageEndEvent(message=notice))
        if not settings.compaction_enabled:
            return
        last = active.messages[-1] if active.messages else None
        if isinstance(last, AssistantMessage) and is_context_overflow(last):
            # Once only: if the retry overflows too, compacting again won't make room, so the error stands.
            if await compact_now(emit, "overflow"):
                await agent(emit, offer, skills, workspace, approvals)
            return
        if await over_threshold():
            await compact_now(emit, "threshold")

    return prompt_or_continue
