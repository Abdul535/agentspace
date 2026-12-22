"""The load-test model: `FakeProvider`'s replies, paced like a real model's, so a load test never pays for a model.

A chat whose model is `loadtest/fake` gets a text reply of `pieces` pieces, `piece_chars` characters each, one every
`piece_ms` milliseconds, the way a streaming model sends tokens. A directive in the prompt sets those numbers, such as
`[loadtest pieces=40 piece_ms=50 piece_chars=20]`; a prompt without one gets the defaults, which stream like a real
model. `use_fake_model` switches a server process to it, and `load_test_settings` turns off everything that could reach
a paid or remote service.
"""

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.ai.catalog import ModelInfo, OpenRouterCatalog
from agentspace.ai.messages import AssistantMessage, TextContent, UserMessage
from agentspace.ai.provider import AssistantEvent, Context, DoneEvent, TextDeltaEvent
from agentspace.ai.providers.fake import FakeProvider, Reply, failed_reply
from agentspace.config import Settings
from agentspace.evals.signin import ISSUER_BASE
from agentspace.services import ProviderLookup, Services

MODEL = "loadtest/fake"
"""The model id of load-test chats: the load-test servers answer it, and only it, without calling any real model."""

# `[loadtest pieces=40 piece_ms=50]` anywhere in the prompt.
DIRECTIVE = re.compile(r"\[loadtest\b(?P<fields>[^\]]*)\]")
WHOLE_NUMBER = re.compile(r"[0-9]+")

LIMITS: dict[str, tuple[int, int]] = {"pieces": (1, 10_000), "piece_ms": (0, 10_000), "piece_chars": (1, 4_000)}
"""The smallest and largest each directive field may be, so a typo can't make a run stream for hours or fill Redis."""

# Text the pieces are cut from, so a reply reads (and escapes in JSON) like prose.
FILLER = "The load test streams this reply piece by piece, the way a model streams its tokens. "


# TS: @dataclass writes the constructor from the fields; frozen=True makes instances read-only, like Readonly<T>.
@dataclass(frozen=True)
class ReplyShape:
    """How long a load-test reply is and how fast it streams.

    By default like a real model's reply (scaling to-do #6): a token of about 4 characters every 15 ms (some 65 tokens
    a second, a Claude Sonnet's pace), 1,600 characters in 6 s. Bigger, slower pieces would hide what each piece costs.
    """

    pieces: int = 400
    piece_ms: int = 15
    piece_chars: int = 4

    def reply(self) -> AssistantMessage:
        """The reply as `FakeProvider` streams it: one text block per piece, so each block is one delta."""
        text = FILLER * (self.pieces * self.piece_chars // len(FILLER) + 1)
        size = self.piece_chars
        blocks = [TextContent(text=text[i * size : (i + 1) * size]) for i in range(self.pieces)]
        return AssistantMessage(provider="fake", model=MODEL, content=list(blocks))


def prompt(shape: ReplyShape, text: str = "Write a short status note.") -> str:
    """A prompt that asks the load-test model for a reply of `shape`."""
    return f"[loadtest pieces={shape.pieces} piece_ms={shape.piece_ms} piece_chars={shape.piece_chars}] {text}"


def parse_shape(text: str) -> ReplyShape:
    """The reply shape `text`'s directive asks for (the default without one); `ValueError` names a wrong field."""
    found = DIRECTIVE.search(text)
    if found is None:
        return ReplyShape()
    values: dict[str, int] = {}
    for item in found.group("fields").split():
        # TS: str.partition is split("=", 2) that always gives three parts: before, the "=", after.
        name, _, value = item.partition("=")
        if name not in LIMITS:
            raise ValueError(f"Unknown load-test field `{name}`; the fields are {', '.join(LIMITS)}.")
        low, high = LIMITS[name]
        if not WHOLE_NUMBER.fullmatch(value) or not low <= int(value) <= high:
            raise ValueError(f"Load-test field `{name}` must be a whole number from {low} to {high}, not `{value}`.")
        values[name] = int(value)
    return ReplyShape(**values)  # TS: `**values` spreads the dict into named arguments, like `{ ...values }`


class PacedModel:
    """Streams a prompt's reply through `FakeProvider`, waiting `piece_ms` before each piece, as a real model would."""

    def __init__(self, name: str) -> None:
        """`name` is the provider the chat names (`openrouter`), so its replies are saved as that provider's."""
        self.name = name

    # TS: an `async def` that yields is an async generator, like `async function*`.
    async def stream(self, model: str, context: Context) -> AsyncIterator[AssistantEvent]:
        """One reply: its pieces as text deltas, then the whole text in one block, as a real adapter ends a reply."""
        shape = ReplyShape()
        reply: Reply
        if model != MODEL:
            reply = failed_reply(f"This load-test server answers only `{MODEL}`, not `{model}`.", retryable=False)
        else:
            try:
                shape = parse_shape(newest_prompt(context))
                reply = shape.reply()
            except ValueError as exc:
                # Ends the run with the reason in the chat, like any failed model call.
                reply = failed_reply(str(exc), retryable=False)
        async for event in FakeProvider([reply], name=self.name).stream(model, context):
            if isinstance(event, TextDeltaEvent):
                await asyncio.sleep(shape.piece_ms / 1000)
            elif isinstance(event, DoneEvent):
                event = DoneEvent(message=joined(event.message))
            yield event


def newest_prompt(context: Context) -> str:
    """The text of the newest user message the model is shown; empty when there is none."""
    # TS: next(<generator>, "") is like `messages.findLast(isUser)?.text() ?? ""`.
    return next((message.text() for message in reversed(context.messages) if isinstance(message, UserMessage)), "")


def joined(message: AssistantMessage) -> AssistantMessage:
    """The message with its text pieces in one block, the size a real reply is saved at."""
    text = "".join(block.text for block in message.content if isinstance(block, TextContent))
    return message.model_copy(update={"content": [TextContent(text=text)]})


async def fake_providers(db: AsyncSession, user_id: str) -> ProviderLookup:
    """Every user's provider lookup: any provider name gets the paced model, and no saved key is ever read."""
    # TS: a class is callable in Python (`PacedModel(name)` is `new PacedModel(name)`), so it is the lookup itself.
    return PacedModel


class LoadTestCatalog(OpenRouterCatalog):
    """A model catalog with only the load-test model in it, so no run (or `GET /models`) asks OpenRouter."""

    async def _fetch(self) -> list[ModelInfo]:
        """The one model, free, with a window wide enough that a load-test chat never compacts."""
        return [
            ModelInfo(
                provider="openrouter",
                id=MODEL,
                name="Load test (fake)",
                context_length=200_000,
                input_price=0.0,
                output_price=0.0,
            )
        ]


def use_fake_model(services: Services) -> None:
    """Make this process's routes and worker answer every run with the paced model, from a catalog of only it."""
    services.providers = fake_providers
    services.catalog = LoadTestCatalog(services.settings.openrouter_base_url)


def load_test_settings(*, signed: bool) -> Settings:
    """The app's settings from the environment and `.env`, with every paid or remote service turned off.

    `signed`: the API takes the load tester's own tokens, under the eval API's issuer (ADR-066 §2); otherwise there is
    no login and one local user. Never the hosted Supabase project, whatever `.env` names.
    """
    # The keys go by their env names (`validation_alias`): a field name would be dropped for them.
    return Settings(
        supabase_url=ISSUER_BASE if signed else None,
        # A folder per chat on this machine, never a Daytona sandbox.
        workspace_backend="local",
        # Not copied into the local user's saved keys: the fake model needs none.
        OPENROUTER_API_KEY=None,
        DAYTONA_API_KEY=None,
        # No Composio MCP server per user, and no traces sent to Langfuse.
        COMPOSIO_API_KEY=None,
        LANGFUSE_PUBLIC_KEY=None,
        LANGFUSE_SECRET_KEY=None,
    )
