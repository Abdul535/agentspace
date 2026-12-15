"""'Describe it' (ADR-059 §4): one model call drafts an agent from a description, for the user to review.

The model fills one `draft_agent` tool call, picking only from the tools, skills and MCP servers that exist. Its
answer is model output, so it is validated here: unknown picks are dropped and lengths are cut. Nothing is saved.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, Field, ValidationError

from agentspace.ai.messages import AssistantMessage, UserMessage
from agentspace.ai.provider import Context, DoneEvent, ErrorEvent, Provider, ToolSpec

DRAFT_TOOL = "draft_agent"
DRAFT_TIMEOUT_SECONDS = 60
DRAFT_MAX_TOKENS = 4_000

NAME_MAX = 60
DESCRIPTION_MAX = 200
INSTRUCTIONS_MAX = 20_000

SYSTEM_PROMPT = (
    "You design focused AI agents for a user. From their description, write the agent's name, a one-line "
    "description, and its instructions (the system prompt it will run with: its role, how it works step by step, "
    "what good output looks like, and what it must not do). Then grant it access with least privilege: pick only "
    "the tools, skills and MCP servers the described work clearly needs, and nothing 'just in case'. A tool that "
    "changes files or runs commands needs a clear reason in the description. Answer by calling draft_agent once."
)


@dataclass(frozen=True)
class Option:
    """Something the agent could be given: its id (a tool or skill name, or a server id), a label and what it does."""

    id: str
    label: str
    description: str


@dataclass(frozen=True)
class DraftOptions:
    """What exists to pick from."""

    tools: Sequence[Option]
    skills: Sequence[Option]
    mcp_servers: Sequence[Option]


class AgentDraft(BaseModel):
    """A drafted agent, cleaned up: every pick is one that exists. Shown in the form, never saved by itself."""

    name: str
    description: str
    instructions: str
    tools: list[str]
    skills: list[str]
    mcp_servers: list[str]


class _DraftArgs(BaseModel):
    """The `draft_agent` call's arguments as the model sent them; loose, then cleaned by `_clean`."""

    name: str = Field(min_length=1)
    description: str = ""
    instructions: str = Field(min_length=1)
    tools: list[str] = []
    skills: list[str] = []
    mcp_servers: list[str] = []


class DraftError(Exception):
    """The model gave no usable draft; the message says what happened, for the user."""


def _list(options: Sequence[Option]) -> str:
    """Options as lines the model can pick ids from."""
    return "\n".join(f"- {o.id}: {o.description or o.label}" for o in options) or "(none)"


def _tool_spec() -> ToolSpec:
    """The one tool the model answers with."""
    picks = {"type": "array", "items": {"type": "string"}}
    return ToolSpec(
        name=DRAFT_TOOL,
        description="Submit the drafted agent.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": f"Short title case name, at most {NAME_MAX} characters."},
                "description": {"type": "string", "description": "One line: what the agent does."},
                "instructions": {"type": "string", "description": "The agent's system prompt, in second person."},
                "tools": picks | {"description": "Tool ids from the list, only those the work needs."},
                "skills": picks | {"description": "Skill ids from the list, only those the work needs."},
                "mcp_servers": picks | {"description": "MCP server ids from the list, only those the work needs."},
            },
            "required": ["name", "description", "instructions", "tools", "skills", "mcp_servers"],
        },
    )


def _prompt(description: str, options: DraftOptions) -> str:
    """The user message: the description, then everything it may pick from."""
    return (
        f"<description>\n{description.strip()}\n</description>\n\n"
        f"<tools>\n{_list(options.tools)}\n</tools>\n\n"
        f"<skills>\n{_list(options.skills)}\n</skills>\n\n"
        f"<mcp_servers>\n{_list(options.mcp_servers)}\n</mcp_servers>"
    )


def _one_line(text: str, limit: int) -> str:
    """`text` on one line, cut to `limit`."""
    return " ".join(text.split())[:limit]


def _known(picked: list[str], options: Sequence[Option]) -> list[str]:
    """The picks that exist, deduped, in the options' order."""
    chosen = set(picked)
    return [o.id for o in options if o.id in chosen]


def _clean(args: _DraftArgs, options: DraftOptions) -> AgentDraft:
    """The model's answer made safe to show: known picks only, lengths within the form's limits."""
    return AgentDraft(
        name=_one_line(args.name, NAME_MAX) or "New agent",
        description=_one_line(args.description, DESCRIPTION_MAX),
        instructions=args.instructions.strip()[:INSTRUCTIONS_MAX],
        tools=_known(args.tools, options.tools),
        skills=_known(args.skills, options.skills),
        mcp_servers=_known(args.mcp_servers, options.mcp_servers),
    )


def _parse(reply: AssistantMessage, options: DraftOptions) -> AgentDraft:
    """The draft in the reply's `draft_agent` call, or a `DraftError` saying why there is none."""
    if reply.stop_reason == "error":
        raise DraftError(f"The model failed: {reply.error_message or 'unknown error'}.")
    calls = [call for call in reply.tool_calls() if call.name == DRAFT_TOOL]
    if not calls:
        if reply.stop_reason == "length":
            raise DraftError("The model ran out of room before it finished the draft.")
        raise DraftError("The model answered without a draft.")
    call = calls[0]
    if call.arguments_error:
        raise DraftError("The model's draft was cut off or malformed.")
    try:
        return _clean(_DraftArgs.model_validate(call.arguments), options)
    except ValidationError as exc:
        raise DraftError("The model's draft was missing a name or instructions.") from exc


async def draft_agent(provider: Provider, model: str, description: str, options: DraftOptions) -> AgentDraft:
    """Ask `model` once for an agent that does what `description` says; raises `DraftError` when it gives none."""
    context = Context(
        system_prompt=SYSTEM_PROMPT,
        messages=[UserMessage(content=_prompt(description, options))],
        tools=[_tool_spec()],
        max_tokens=DRAFT_MAX_TOKENS,
    )
    reply: AssistantMessage | None = None
    try:
        # TS: `async with asyncio.timeout(...)` is like racing the loop against a timer and aborting it when it fires.
        async with asyncio.timeout(DRAFT_TIMEOUT_SECONDS):
            async for event in provider.stream(model, context):
                if isinstance(event, DoneEvent | ErrorEvent):
                    reply = event.message
    except TimeoutError as exc:
        raise DraftError(f"The model took more than {DRAFT_TIMEOUT_SECONDS} seconds.") from exc
    if reply is None:
        raise DraftError("The model sent no answer.")
    return _parse(reply, options)
