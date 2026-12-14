"""Auto-retry (ADR-049): a reply that failed for a passing reason is tried again in the same turn."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentspace.agent.events import (
    AgentEndEvent,
    AgentEvent,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    MessageEndEvent,
)
from agentspace.agent.hooks import LoopConfig
from agentspace.agent.loop import can_continue, run_agent
from agentspace.agent.retry import RetryPolicy
from agentspace.agent.tool import ToolContext
from agentspace.ai.messages import AssistantMessage, UserMessage
from agentspace.ai.providers.fake import FakeProvider, Reply, failed_reply, text_reply
from agentspace.runs import ActiveRun
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio


class Waits:
    """A stand-in for `asyncio.sleep` that returns at once and remembers each wait."""

    def __init__(self) -> None:
        self.seconds: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)


def policy(waits: Waits, max_total_wait: float = 90) -> RetryPolicy:
    """The default policy with no jitter (the full backoff each time) and instant waits."""
    return RetryPolicy(jitter=lambda: 1.0, sleep=waits, max_total_wait=max_total_wait)


async def run(replies: list[Reply], tmp_path: Path, retry: RetryPolicy | None) -> tuple[FakeProvider, list[AgentEvent]]:
    provider = FakeProvider(replies)
    events = [
        event
        async for event in run_agent(
            provider=provider,
            model="m",
            system_prompt="sys",
            tools=[],
            history=[],
            prompt=UserMessage(content="hi"),
            ctx=ToolContext(workspace=LocalWorkspace(tmp_path)),
            max_turns=5,
            config=LoopConfig(retry=retry),
        )
    ]
    return provider, events


def replies_of(events: list[AgentEvent]) -> list[AssistantMessage]:
    """Every assistant message the run saved, failed tries included."""
    return [e.message for e in events if isinstance(e, MessageEndEvent) and isinstance(e.message, AssistantMessage)]


def of_type[T](events: list[AgentEvent], kind: type[T]) -> list[T]:
    return [e for e in events if isinstance(e, kind)]


async def test_a_reply_that_fails_twice_with_a_passing_error_is_tried_again_and_answers(tmp_path: Path) -> None:
    waits = Waits()
    provider, events = await run(
        [failed_reply("HTTP 503: busy"), failed_reply("HTTP 429: slow down"), text_reply("hello")],
        tmp_path,
        policy(waits),
    )

    assert [r.text() for r in replies_of(events)] == ["", "", "hello"]
    assert [r.retried for r in replies_of(events)] == [True, True, False]
    starts = of_type(events, AutoRetryStartEvent)
    assert [(s.attempt, s.max_attempts, s.error_message) for s in starts] == [
        (2, 4, "HTTP 503: busy"),
        (3, 4, "HTTP 429: slow down"),
    ]
    # Exponential: 2 s, then 4 s, and the run waited exactly what the events said.
    assert [s.delay_seconds for s in starts] == [2, 4] == waits.seconds
    assert of_type(events, AutoRetryEndEvent) == [AutoRetryEndEvent(success=True, attempt=3)]
    assert of_type(events, AgentEndEvent)[0].reason == "done"
    # Every try sent the same request: the failed tries never reach the model.
    assert len(provider.contexts) == 3
    assert provider.contexts[0].messages == provider.contexts[2].messages


async def test_a_dropped_stream_keeps_its_partial_text_on_the_discarded_try_but_never_sends_it(tmp_path: Path) -> None:
    provider, events = await run(
        [failed_reply("peer closed connection", partial="Half an ans"), text_reply("A whole answer.")],
        tmp_path,
        policy(Waits()),
    )

    failed, answer = replies_of(events)
    assert (failed.text(), failed.retried, failed.stop_reason) == ("Half an ans", True, "error")
    assert answer.text() == "A whole answer."
    assert all("Half an ans" not in str(m) for m in provider.contexts[1].messages)


async def test_retry_after_is_a_minimum_wait(tmp_path: Path) -> None:
    waits = Waits()
    _, events = await run([failed_reply("HTTP 429", retry_after=7), text_reply("ok")], tmp_path, policy(waits))

    assert waits.seconds == [7]
    assert of_type(events, AutoRetryStartEvent)[0].delay_seconds == 7


async def test_a_retry_after_longer_than_a_minute_is_not_waited_for(tmp_path: Path) -> None:
    waits = Waits()
    provider, events = await run([failed_reply("HTTP 429", retry_after=300), text_reply("ok")], tmp_path, policy(waits))

    assert waits.seconds == []
    assert len(provider.contexts) == 1
    (failed,) = replies_of(events)
    assert failed.error_message == "HTTP 429 (the provider asked to wait 300 s; try again then)"
    assert of_type(events, AutoRetryStartEvent) == []


@pytest.mark.parametrize(
    "error",
    [
        "HTTP 400: bad request",
        "OpenRouter refused your API key. Replace it in Settings → API keys. (HTTP 401: User not found.)",
    ],
)
async def test_a_final_error_is_not_retried(tmp_path: Path, error: str) -> None:
    waits = Waits()
    provider, events = await run([failed_reply(error, retryable=False), text_reply("never")], tmp_path, policy(waits))

    assert len(provider.contexts) == 1
    (failed,) = replies_of(events)
    # The adapter's words reach the user unchanged, so a refused key still says where to fix it (ADR-026).
    assert (failed.error_message, failed.retried) == (error, False)
    assert of_type(events, AutoRetryStartEvent) == of_type(events, AutoRetryEndEvent) == []
    assert of_type(events, AgentEndEvent)[0].reason == "error"


async def test_it_gives_up_after_four_tries_and_says_so(tmp_path: Path) -> None:
    waits = Waits()
    provider, events = await run([failed_reply("HTTP 503") for _ in range(5)], tmp_path, policy(waits))

    assert len(provider.contexts) == 4
    assert waits.seconds == [2, 4, 8]
    *discarded, last = replies_of(events)
    assert [r.retried for r in discarded] == [True, True, True]
    assert (last.retried, last.error_message) == (False, "HTTP 503 (gave up after 4 tries)")
    assert of_type(events, AutoRetryEndEvent) == [
        AutoRetryEndEvent(success=False, attempt=4, final_error="HTTP 503 (gave up after 4 tries)")
    ]
    assert of_type(events, AgentEndEvent)[0].reason == "error"
    # The transcript can still be continued by hand: the failed tries are dropped when sent.
    assert can_continue([UserMessage(content="hi"), *replies_of(events)])


async def test_a_final_error_after_a_retry_ends_the_retry_unsuccessfully(tmp_path: Path) -> None:
    _, events = await run(
        [failed_reply("HTTP 503"), failed_reply("HTTP 402: no credits", retryable=False)], tmp_path, policy(Waits())
    )

    assert of_type(events, AutoRetryEndEvent) == [
        AutoRetryEndEvent(success=False, attempt=2, final_error="HTTP 402: no credits (gave up after 2 tries)")
    ]


async def test_context_overflow_is_left_to_compaction_even_if_marked_passing(tmp_path: Path) -> None:
    provider, _ = await run(
        [failed_reply("HTTP 503: This model's maximum context length is 8192 tokens"), text_reply("x")],
        tmp_path,
        policy(Waits()),
    )

    assert len(provider.contexts) == 1


async def test_waits_stop_when_the_total_would_pass_its_cap(tmp_path: Path) -> None:
    waits = Waits()
    # 2 s, then 4 s; an 8 s third wait would make 14 s, past the 10 s cap.
    provider, _ = await run([failed_reply("HTTP 503") for _ in range(4)], tmp_path, policy(waits, max_total_wait=10))

    assert waits.seconds == [2, 4]
    assert len(provider.contexts) == 3


async def test_jitter_waits_between_half_and_all_of_the_backoff() -> None:
    error = failed_reply("HTTP 503")
    assert RetryPolicy(jitter=lambda: 0.0).delay(error, attempt=1, waited=0) == 1
    assert RetryPolicy(jitter=lambda: 1.0).delay(error, attempt=1, waited=0) == 2
    assert RetryPolicy(jitter=lambda: 0.5).delay(error, attempt=3, waited=0) == 6
    # Each wait is capped, however many tries came before.
    assert RetryPolicy(jitter=lambda: 1.0, max_attempts=10).delay(error, attempt=8, waited=0) == 30


async def test_without_a_policy_a_passing_error_still_ends_the_run(tmp_path: Path) -> None:
    provider, events = await run([failed_reply("HTTP 503"), text_reply("x")], tmp_path, None)

    assert len(provider.contexts) == 1
    assert of_type(events, AgentEndEvent)[0].reason == "error"


async def test_stop_during_the_wait_ends_the_run_at_once(tmp_path: Path) -> None:
    provider = FakeProvider([failed_reply("HTTP 503"), text_reply("never")])
    waiting = asyncio.Event()
    seen: list[AgentEvent] = []

    async def read() -> None:
        async for event in run_agent(
            provider=provider,
            model="m",
            system_prompt="sys",
            tools=[],
            history=[],
            prompt=UserMessage(content="hi"),
            ctx=ToolContext(workspace=LocalWorkspace(tmp_path)),
            max_turns=5,
            # A real, long wait: only a cancel can end it in time.
            config=LoopConfig(retry=RetryPolicy(base_delay=60)),
        ):
            seen.append(event)
            if isinstance(event, AutoRetryStartEvent):
                waiting.set()

    task = asyncio.create_task(read())
    await asyncio.wait_for(waiting.wait(), timeout=2)
    task.cancel()  # what Stop does to a run's task (ADR-029)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)

    assert len(provider.contexts) == 1
    assert isinstance(seen[-1], AutoRetryStartEvent)


def test_a_snapshot_during_the_wait_shows_the_retry_until_it_ends() -> None:
    # A reload mid-wait gets its state from a snapshot folded from the run's events (ADR-028).
    run = ActiveRun(session_id="s", messages=[], history_size=0)
    start = AutoRetryStartEvent(
        attempt=2, max_attempts=4, delay_seconds=4, retry_at=datetime.now(UTC), error_message="HTTP 503"
    )
    run.track(start)
    assert run.snapshot().retry == start

    run.track(AutoRetryEndEvent(success=True, attempt=2))
    assert run.snapshot().retry is None

    # Stop mid-wait sends no `auto_retry_end`; the run's end clears it.
    run.track(start)
    run.track(AgentEndEvent(reason="aborted", new_messages=[]))
    assert run.snapshot().retry is None
