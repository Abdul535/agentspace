"""The load-test model streams the reply a prompt's directive asks for. Run with `uv run pytest loadtest`."""

import asyncio

import pytest

from agentspace.ai.messages import TextContent, UserMessage
from agentspace.ai.provider import AssistantEvent, Context, DoneEvent, ErrorEvent, StartEvent, TextDeltaEvent
from loadtest.fake_model import MODEL, PacedModel, ReplyShape, prompt


def events(model: str, text: str) -> list[AssistantEvent]:
    """Everything the paced model streams for one prompt."""

    async def collect() -> list[AssistantEvent]:
        """Read the stream to its end."""
        context = Context(messages=[UserMessage(content=text)])
        return [event async for event in PacedModel("openrouter").stream(model, context)]

    return asyncio.run(collect())


def test_a_prompt_gets_the_pieces_it_asks_for_and_one_saved_text_block() -> None:
    """Three 5-character pieces stream one by one; the saved reply is their text in one block, as a real model's."""
    streamed = events(MODEL, prompt(ReplyShape(pieces=3, piece_ms=0, piece_chars=5)))

    assert isinstance(streamed[0], StartEvent)
    deltas = [event.delta for event in streamed if isinstance(event, TextDeltaEvent)]
    assert [len(delta) for delta in deltas] == [5, 5, 5]
    done = streamed[-1]
    assert isinstance(done, DoneEvent)
    assert done.message.content == [TextContent(text="".join(deltas))]


async def no_wait(delay: float) -> None:
    """`asyncio.sleep` without the wait."""


def test_a_prompt_without_a_directive_gets_the_default_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plain text, as when someone types into a load-test chat by hand."""
    # The default is paced like a real model, 6 s in all: this counts its pieces, it doesn't wait for them.
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    streamed = events(MODEL, "hello")

    assert sum(isinstance(event, TextDeltaEvent) for event in streamed) == ReplyShape().pieces


# TS: like test.each: the test runs once per row.
@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("[loadtest pieces=0]", "pieces"),
        ("[loadtest pieces=20000]", "pieces"),
        ("[loadtest colour=3]", "colour"),
        ("[loadtest piece_ms=fast]", "piece_ms"),
    ],
)
def test_a_bad_directive_ends_the_reply_with_an_error_naming_the_field(text: str, complaint: str) -> None:
    """A typo in a scenario shows up in the chat and the report, instead of a silently different load."""
    streamed = events(MODEL, text)

    failure = streamed[-1]
    assert isinstance(failure, ErrorEvent)
    assert not failure.retryable
    assert complaint in (failure.message.error_message or "")


def test_any_other_model_is_refused_so_a_load_test_never_pays_for_one() -> None:
    """A real model id gets an error reply, never a call to a real provider."""
    failure = events("anthropic/claude-sonnet-5.5", "hello")[-1]

    assert isinstance(failure, ErrorEvent)
    assert MODEL in (failure.message.error_message or "")
