"""The `oracle` agent's scripted model (ADR-066 §6): a step's known-good replies, played through the real loop.

The runner writes each step's replies to `<oracle dir>/<user id>.json` before acting; the eval API's provider pops one
per model call. A trial is one user, so the file is that trial's queue and no two trials share one.
"""

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from asyncer import asyncify
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.ai.messages import AssistantMessage, Message, TextContent, ToolCall, ToolResultMessage
from agentspace.ai.provider import AssistantEvent, Context, Provider
from agentspace.ai.providers import MissingApiKeyError
from agentspace.ai.providers.fake import FakeProvider, Reply
from agentspace.services import ProviderLookup, ProviderSource

ORACLE_MODEL = "eval/oracle"
"""The model id a session uses to be answered from the oracle's script instead of a real model."""

# `{{memory_id:bakery}}`: the id of the newest memory the model was shown whose line has "bakery" in it.
MEMORY_ID = re.compile(r"\{\{memory_id:([^}]+)\}\}")
# How a memory's id appears to the model: in the prompt's memory list and in the `memory` tool's results.
ID_IN_TEXT = re.compile(r"\[id: ([^\]\s]+)\]")
# `{{todo_id:dentist}}`: the id of the newest to-do the model was shown whose title has "dentist" in it (ADR-107).
TODO_ID = re.compile(r"\{\{todo_id:([^}]+)\}\}")
# One to-do in the to-do server's JSON: its id, then its title.
TODO_IN_TEXT = re.compile(r'"id":\s*"(\w+)",\s*"title":\s*"([^"]*)"')


class OracleCall(BaseModel):
    """A tool call in a scripted reply; its id is made up when it is played."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = {}


class OracleReply(BaseModel):
    """One scripted model reply: some text, then tool calls (if any)."""

    model_config = ConfigDict(extra="forbid")
    text: str = ""
    tool_calls: list[OracleCall] = []


# TS: like z.array(OracleReplySchema): parses and checks a list in one go.
SCRIPT = TypeAdapter(list[OracleReply])


class OracleError(Exception):
    """A script that can't be played: unreadable, or a placeholder with nothing to fill it."""


def read_script(path: Path) -> list[OracleReply]:
    """A step's `solution/oracle.json`, checked; raises `OracleError` naming the file."""
    try:
        return SCRIPT.validate_json(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise OracleError(f"{path}: {exc}") from exc


def play(reply: OracleReply, context: Context, call_number: int) -> AssistantMessage:
    """The reply as the model's message, with its placeholders filled from what the model was shown."""
    calls = [
        ToolCall(id=f"oracle_{call_number}_{i}", name=call.name, arguments=fill(call.arguments, context))
        for i, call in enumerate(reply.tool_calls)
    ]
    content: list[TextContent | ToolCall] = [TextContent(text=reply.text)] if reply.text else []
    return AssistantMessage(
        provider="oracle",
        model=ORACLE_MODEL,
        content=[*content, *calls],
        stop_reason="tool_use" if calls else "stop",
    )


def fill(value: Any, context: Context) -> Any:
    """`value` with every `{{memory_id:<word>}}` and `{{todo_id:<word>}}` replaced; `OracleError` when none matches."""
    if isinstance(value, str):
        value = MEMORY_ID.sub(lambda m: memory_id(m.group(1), context), value)
        return TODO_ID.sub(lambda m: todo_id(m.group(1), context), value)
    if isinstance(value, dict):
        return {key: fill(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [fill(item, context) for item in value]
    return value


def memory_id(word: str, context: Context) -> str:
    """The id of the newest memory, in the prompt or a tool result, whose line contains `word` (case ignored)."""
    found = None
    for text in [context.system_prompt, *(_text(m) for m in context.messages)]:
        for line in text.splitlines():
            if word.lower() in line.lower() and (match := ID_IN_TEXT.search(line)):
                found = match.group(1)
    if found is None:
        raise OracleError(f"No memory shown to the model mentions '{word}'.")
    return found


def todo_id(word: str, context: Context) -> str:
    """The id of the newest to-do in a tool result whose title contains `word` (case ignored)."""
    found = None
    for text in map(_text, context.messages):
        for match in TODO_IN_TEXT.finditer(text):
            if word.lower() in match.group(2).lower():
                found = match.group(1)
    if found is None:
        raise OracleError(f"No to-do shown to the model mentions '{word}'.")
    return found


def _text(message: Message) -> str:
    """The plain text of a tool result; other messages carry no ids."""
    if not isinstance(message, ToolResultMessage):
        return ""
    return "\n".join(block.text for block in message.content if isinstance(block, TextContent))


class OracleScripts:
    """Each trial user's queue of scripted replies, in files the runner writes and the provider reads."""

    def __init__(self, folder: Path) -> None:
        """Queues live in `folder`, one `<user id>.json` each."""
        self.folder = folder
        # One reply popped at a time in this process; a trial's runs never overlap, this guards a retry's overlap.
        self._lock = asyncio.Lock()

    def path(self, user_id: str) -> Path:
        """Where `user_id`'s queue lives."""
        return self.folder / f"{user_id}.json"

    def write(self, user_id: str, replies: list[OracleReply]) -> None:
        """Replace the user's queue with a step's replies (called by the runner before the step acts)."""
        self.folder.mkdir(parents=True, exist_ok=True)
        data = SCRIPT.dump_json(replies)
        # Written whole, then renamed over the old one, so the server never reads half a file.
        tmp = self.path(user_id).with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(self.path(user_id))

    async def pop(self, user_id: str) -> tuple[OracleReply | None, int]:
        """The user's next reply (None when the script ran out) and how many were played before it."""
        async with self._lock:
            return await asyncify(self._pop)(user_id)

    def _pop(self, user_id: str) -> tuple[OracleReply | None, int]:
        """`pop` on a worker thread: file reads and writes block."""
        path = self.path(user_id)
        played_path = path.with_suffix(".played")
        played = int(played_path.read_text()) if played_path.is_file() else 0
        try:
            replies = SCRIPT.validate_json(path.read_bytes())
        except FileNotFoundError:
            return None, played
        if not replies:
            return None, played
        path.write_bytes(SCRIPT.dump_json(replies[1:]))
        played_path.write_text(str(played + 1))
        return replies[0], played


class OracleProvider:
    """Answers `eval/oracle` from the user's script and any other model with the user's real provider."""

    def __init__(self, name: str, scripts: OracleScripts, user_id: str, real: Provider | None) -> None:
        """`real` is None when the user saved no key: then only the oracle model can be answered."""
        self.name = name
        self._scripts = scripts
        self._user_id = user_id
        self._real = real

    async def stream(self, model: str, context: Context) -> AsyncIterator[AssistantEvent]:
        """Play the next scripted reply through `FakeProvider`, which streams it as a real adapter would."""
        if model != ORACLE_MODEL and self._real is not None:
            # TS: `async for` re-yields every event, like `yield* realProvider.stream(...)`.
            async for event in self._real.stream(model, context):
                yield event
            return
        replies: list[Reply] = []
        if model != ORACLE_MODEL:
            # A provider never raises for a failure: the run ends with this error in the chat.
            replies = [_failure(model, f"No {self.name} key is saved for this user.")]
        else:
            reply, played = await self._scripts.pop(self._user_id)
            if reply is not None:
                try:
                    replies = [play(reply, context, played)]
                except OracleError as exc:
                    replies = [_failure(model, str(exc))]
        # No reply left: FakeProvider ends the call with "No scripted reply left.", which shows in the chat.
        async for event in FakeProvider(replies, name="oracle").stream(model, context):
            yield event


def _failure(model: str, error: str) -> AssistantMessage:
    """A model call that failed with `error`."""
    return AssistantMessage(provider="oracle", model=model, stop_reason="error", error_message=error)


def with_oracle(real: ProviderSource, scripts: OracleScripts) -> ProviderSource:
    """A provider source that adds the oracle model to every provider the user can use."""

    async def source(db: AsyncSession, user_id: str) -> ProviderLookup:
        """The user's lookup, wrapped; a missing key only fails when a real model is called."""
        lookup = await real(db, user_id)

        def wrapped(name: str) -> Provider:
            """The named provider with the oracle model added."""
            try:
                provider: Provider | None = lookup(name)
            except MissingApiKeyError:
                provider = None
            return OracleProvider(name, scripts, user_id, provider)

        return wrapped

    return source
