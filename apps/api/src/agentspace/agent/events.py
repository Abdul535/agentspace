"""Events the agent loop emits. Clients render them; the session store persists every `message_end`.

Sequence for one prompt (modeled on pi's `packages/agent` event flow):

    agent_start
    message_start/end (user)
    turn_start
      message_start (assistant, empty) · message_update* · message_end (assistant)
      [auto_retry_start · message_start … message_end (assistant)]* · auto_retry_end  after a passing failure (ADR-049)
      tool_execution_start · tool_execution_update* · tool_execution_end            per tool call
      message_start/end (tool_result)                                              per tool call, in call order
    turn_end
    ...more turns while the assistant calls tools...
    agent_end
    compaction_start · message_start/end (compaction_summary) · compaction_end      when compacting (ADR-009)

A group's run (ADR-110) has no turns of its own; for each member's turn it sends

    member_turn_start · member_turn_update* · [tool_approval_request · tool_approval_end]*
    message_start/end (member_turn) · member_turn_end

Compaction runs inside the run, after `agent_end` (threshold), before a retry that
adds a second `agent_start`…`agent_end` (overflow), or alone (manual).
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from agentspace.agent.messages import AgentMessage, TurnOutcome
from agentspace.agent.tool import ToolResult
from agentspace.ai.messages import AssistantMessage, ToolResultMessage
from agentspace.ai.provider import TextDeltaEvent, ThinkingDeltaEvent, ToolCallEndEvent

# Why a run stopped: the model answered, it hit max_turns, the provider failed, it was cancelled,
# every tool call in the last batch asked to stop (`ToolResult.terminate`), `finish_turn` returned "end",
# or the server driving it stopped or went silent (ADR-029).
type EndReason = Literal["done", "max_turns", "error", "aborted", "terminated", "finish_turn", "interrupted"]

# Why the run compacted: the context neared the window, the provider refused it as too long, or the user asked.
type CompactionReason = Literal["threshold", "overflow", "manual"]


# TS: each event is a Pydantic model (zod schema + type); `type: Literal["x"]` is the tag, like `type: "x"`.
class AgentStartEvent(BaseModel):
    """A run started."""

    type: Literal["agent_start"] = "agent_start"


class TurnStartEvent(BaseModel):
    """A new turn: one model request plus the tool calls it makes."""

    type: Literal["turn_start"] = "turn_start"
    turn: int


class MessageStartEvent(BaseModel):
    """A message began; for an assistant reply the message is still empty."""

    type: Literal["message_start"] = "message_start"
    message: AgentMessage


class MessageUpdateEvent(BaseModel):
    """Assistant messages only: one streamed piece of the message being generated."""

    type: Literal["message_update"] = "message_update"
    event: Annotated[ThinkingDeltaEvent | TextDeltaEvent | ToolCallEndEvent, Field(discriminator="type")]


class MessageEndEvent(BaseModel):
    """A message is complete; this is the point where it gets saved."""

    type: Literal["message_end"] = "message_end"
    message: AgentMessage
    seq: int | None = None
    """Its position in the transcript, once saved (ADR-077): where a client that pages the transcript puts it. None
    from the loop, which doesn't save, and in events from before positions were sent."""


class ToolExecutionStartEvent(BaseModel):
    """A tool call started running."""

    type: Literal["tool_execution_start"] = "tool_execution_start"
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]


class ToolExecutionUpdateEvent(BaseModel):
    """Partial output of a running tool call, e.g. bash output so far. Replaces the previous update; never saved."""

    type: Literal["tool_execution_update"] = "tool_execution_update"
    tool_call_id: str
    tool_name: str
    partial: ToolResult


class ToolExecutionEndEvent(BaseModel):
    """A tool call finished, successfully or with an error result."""

    type: Literal["tool_execution_end"] = "tool_execution_end"
    result: ToolResultMessage


class TurnEndEvent(BaseModel):
    """A turn finished: the reply and the results of its tool calls."""

    type: Literal["turn_end"] = "turn_end"
    turn: int
    message: AssistantMessage
    tool_results: list[ToolResultMessage]


class AgentEndEvent(BaseModel):
    """The run is over; lists every message it added to the transcript."""

    type: Literal["agent_end"] = "agent_end"
    reason: EndReason
    new_messages: list[AgentMessage]


class CompactionStartEvent(BaseModel):
    """The run started summarizing the older part of the transcript."""

    type: Literal["compaction_start"] = "compaction_start"
    reason: CompactionReason


class CompactionEndEvent(BaseModel):
    """Compaction finished; on success its summary already came as a `message_end`."""

    type: Literal["compaction_end"] = "compaction_end"
    reason: CompactionReason
    error: str | None = None
    """Why no summary was saved, if it failed."""


class AutoRetryStartEvent(BaseModel):
    """A reply failed for a passing reason and is tried again after a wait (ADR-049); the failed try came as a
    `message_end` with `retried` set."""

    type: Literal["auto_retry_start"] = "auto_retry_start"
    attempt: int
    """The try about to start: 2 for the first retry."""
    max_attempts: int
    delay_seconds: float
    retry_at: datetime
    """When the wait ends, so a client that reconnects counts down to the same moment."""
    error_message: str
    """Why the last try failed."""


class AutoRetryEndEvent(BaseModel):
    """The model call that was retried is over: answered, or failed for good (ADR-049). Not sent on Stop."""

    type: Literal["auto_retry_end"] = "auto_retry_end"
    success: bool
    attempt: int
    """The last try made."""
    final_error: str | None = None
    """The error the run ends with, when it failed."""


class RunQueuedEvent(BaseModel):
    """The run waits for a free worker (ADR-037); its `agent_start` comes when one takes it."""

    type: Literal["run_queued"] = "run_queued"


class WorkspaceStatusEvent(BaseModel):
    """The session's sandbox had to be created or woken (ADR-035): `starting`, then `ready` or `failed`.

    Never sent when the sandbox was already running, or for the local backend.
    """

    type: Literal["workspace_status"] = "workspace_status"
    status: Literal["starting", "ready", "failed"]
    error: str | None = None
    """Why the sandbox couldn't start, when `failed`."""


class ContextFileNote(BaseModel):
    """What became of one context file this run (ADR-041), for the UI to say."""

    path: str
    status: Literal["loaded", "cut", "skipped"]
    reason: str | None = None
    """Why it was skipped, or how much of a `cut` file was used."""


class ContextFilesEvent(BaseModel):
    """The project's context files (AGENTS.md, CLAUDE.md) the run found, sent once after `agent_start` (ADR-041).

    Not sent when the workspace has none.
    """

    type: Literal["context_files"] = "context_files"
    files: list[ContextFileNote]


class ToolApprovalRequestEvent(BaseModel):
    """A tool call waits for the user to allow or deny it (ADR-039); comes after its `tool_execution_start`."""

    type: Literal["tool_approval_request"] = "tool_approval_request"
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]
    expires_at: datetime
    """When the question times out and the call is denied, so the UI can count down."""


# How an approval question ended: the user's decision, or no answer in time.
type ApprovalOutcome = Literal["once", "always", "deny", "timeout"]


class ToolApprovalEndEvent(BaseModel):
    """The approval question for a tool call is closed: answered, or timed out (ADR-039)."""

    type: Literal["tool_approval_end"] = "tool_approval_end"
    tool_call_id: str
    outcome: ApprovalOutcome
    note: str | None = None
    """The user's note with a denial."""


class MemberTurnState(BaseModel):
    """The group member speaking now (ADR-110): who, what it is doing, and who comes after it."""

    member_id: str
    name: str
    handle: str
    session_id: str
    """Its own chat; `GET /sessions/{id}/events` there streams its words as they are written."""
    round: int
    next: list[str] = []
    """The names of the members already waiting for their turn, in order."""
    status: Literal["working", "awaiting_approval"] = "working"
    turns: int = 0
    """Model calls it has made in this turn."""
    tool: str | None = None
    """The tool it is running now."""


class MemberTurnStartEvent(BaseModel):
    """A group gave a member its turn (ADR-110)."""

    type: Literal["member_turn_start"] = "member_turn_start"
    turn: MemberTurnState


class MemberTurnUpdateEvent(BaseModel):
    """What the speaking member is doing changed; replaces the state before it."""

    type: Literal["member_turn_update"] = "member_turn_update"
    turn: MemberTurnState


class MemberTurnEndEvent(BaseModel):
    """The member's turn is over; its `member_turn` message came just before as a `message_end`."""

    type: Literal["member_turn_end"] = "member_turn_end"
    member_id: str
    outcome: TurnOutcome


# Any agent event; `type` tells them apart. This is what the API streams to clients.
# TS: type AgentEvent = AgentStartEvent | TurnStartEvent | ..., a discriminated union on `type`.
type AgentEvent = Annotated[
    AgentStartEvent
    | TurnStartEvent
    | MessageStartEvent
    | MessageUpdateEvent
    | MessageEndEvent
    | ToolExecutionStartEvent
    | ToolExecutionUpdateEvent
    | ToolExecutionEndEvent
    | TurnEndEvent
    | AgentEndEvent
    | CompactionStartEvent
    | CompactionEndEvent
    | WorkspaceStatusEvent
    | ContextFilesEvent
    | RunQueuedEvent
    | ToolApprovalRequestEvent
    | ToolApprovalEndEvent
    | AutoRetryStartEvent
    | AutoRetryEndEvent
    | MemberTurnStartEvent
    | MemberTurnUpdateEvent
    | MemberTurnEndEvent,
    Field(discriminator="type"),
]
