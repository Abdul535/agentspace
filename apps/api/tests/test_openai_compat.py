import json

import httpx
import pytest

from agentspace.ai.messages import (
    AssistantMessage,
    Cost,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
    joined_text,
)
from agentspace.ai.provider import (
    INTERRUPTED_TOOL_RESULT,
    Context,
    DoneEvent,
    ErrorEvent,
    Price,
    TextDeltaEvent,
    ToolCallEndEvent,
    ToolSpec,
    prepare_transcript,
)
from agentspace.ai.providers.openai_compat import OpenAICompatProvider

pytestmark = pytest.mark.anyio


def sse(*chunks: dict | str) -> bytes:
    lines = [": OPENROUTER PROCESSING\n\n"]
    for chunk in chunks:
        lines.append(f"data: {chunk if isinstance(chunk, str) else json.dumps(chunk)}\n\n")
    return "".join(lines).encode()


def provider(handler, api_key: str | None = "key") -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name="openrouter", base_url="https://example.test/v1", api_key=api_key, transport=httpx.MockTransport(handler)
    )


async def collect(p: OpenAICompatProvider, context: Context | None = None) -> list:
    return [e async for e in p.stream("some/model", context or Context(messages=[UserMessage(content="hi")]))]


async def test_streams_text_and_tool_calls() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = sse(
            {"choices": [{"delta": {"content": "Let me "}}]},
            {"choices": [{"delta": {"content": "check."}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "call_1", "function": {"name": "read", "arguments": '{"pa'}}
                            ]
                        }
                    }
                ]
            },
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'th": "a.txt"}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
            "[DONE]",
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    context = Context(
        max_tokens=1000,
        system_prompt="sys",
        messages=[UserMessage(content="hi")],
        tools=[ToolSpec(name="read", description="Read a file", parameters={"type": "object"})],
    )
    events = await collect(provider(handler), context)

    assert [e.delta for e in events if isinstance(e, TextDeltaEvent)] == ["Let me ", "check."]
    tool_end = next(e for e in events if isinstance(e, ToolCallEndEvent))
    assert tool_end.tool_call == ToolCall(id="call_1", name="read", arguments={"path": "a.txt"})
    done = events[-1]
    assert isinstance(done, DoneEvent)
    assert done.message.stop_reason == "tool_use"
    assert done.message.text() == "Let me check."
    assert done.message.usage.total == 15

    sent = json.loads(requests[0].content)
    assert requests[0].url == "https://example.test/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer key"
    assert sent["stream"] is True
    assert sent["max_tokens"] == 1000
    assert sent["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    assert sent["tools"][0]["function"]["name"] == "read"


async def test_invalid_tool_arguments_are_reported_not_raised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=sse(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "id": "c", "function": {"name": "write", "arguments": "{oops"}}
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                "[DONE]",
            ),
        )

    events = await collect(provider(handler))
    call = events[-1].message.tool_calls()[0]
    assert call.arguments == {} and call.arguments_error and "{oops" in call.arguments_error


async def test_http_error_becomes_error_event() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "No auth credentials found", "code": 401}})

    events = await collect(provider(handler))
    assert isinstance(events[-1], ErrorEvent)
    assert events[-1].message.stop_reason == "error"
    assert events[-1].message.error_message == "HTTP 401: No auth credentials found"


async def test_error_inside_stream_keeps_partial_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=sse({"choices": [{"delta": {"content": "par"}}]}, {"error": {"message": "upstream died"}})
        )

    events = await collect(provider(handler))
    assert isinstance(events[-1], ErrorEvent)
    assert events[-1].message.error_message == "upstream died"
    assert events[-1].message.text() == "par"


async def test_missing_api_key_is_an_error_event() -> None:
    events = await collect(provider(lambda r: httpx.Response(200), api_key=None))
    assert len(events) == 1 and isinstance(events[0], ErrorEvent)
    assert "No API key" in events[0].message.error_message


def test_prepare_transcript_repairs_interrupted_runs() -> None:
    call = ToolCall(id="c1", name="read", arguments={"path": "a"})
    failed = AssistantMessage(provider="p", model="m", stop_reason="error", content=[TextContent(text="half")])
    transcript = [
        UserMessage(content="one"),
        AssistantMessage(provider="p", model="m", stop_reason="tool_use", content=[call]),
        # The run was cancelled here: no tool result for c1.
        UserMessage(content="two"),
        failed,
        ToolResultMessage(tool_call_id="stray", tool_name="read", content=[TextContent(text="x")]),
    ]
    repaired = prepare_transcript(transcript)

    assert [m.role for m in repaired] == ["user", "assistant", "tool_result", "user"]
    stand_in = repaired[2]
    assert isinstance(stand_in, ToolResultMessage)
    assert stand_in.tool_call_id == "c1" and stand_in.is_error
    assert joined_text(stand_in.content) == INTERRUPTED_TOOL_RESULT


async def usage_from(usage: dict, price: Price | None = None) -> Usage:
    """The `Usage` the adapter builds from a final chunk carrying `usage`."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = sse(
            {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}, {"choices": [], "usage": usage}
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    events = await collect(provider(handler), Context(messages=[UserMessage(content="hi")], price=price))
    assert isinstance(events[-1], DoneEvent)
    return events[-1].message.usage


TOKENS = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}


async def test_estimates_cost_from_the_catalog_price() -> None:
    usage = await usage_from(TOKENS, Price(input=3, output=15))
    # 1000 × $3/M + 200 × $15/M
    assert usage.cost == Cost(input=0.003, output=0.003, total=0.006, from_provider=False)


async def test_prefers_openrouters_billed_cost() -> None:
    billed = {
        "cost": 0.00435,
        "is_byok": False,
        "cost_details": {"upstream_inference_prompt_cost": 0.00135, "upstream_inference_completions_cost": 0.003},
    }
    usage = await usage_from(TOKENS | billed, Price(input=3, output=15))
    assert usage.cost == Cost(input=0.00135, output=0.003, total=0.00435, from_provider=True)


async def test_byok_adds_the_upstream_cost_to_openrouters_fee() -> None:
    billed = {"cost": 0.0002, "is_byok": True, "cost_details": {"upstream_inference_cost": 0.004}}
    usage = await usage_from(TOKENS | billed)
    assert usage.cost.total == pytest.approx(0.0042) and usage.cost.from_provider


async def test_a_bad_billed_cost_falls_back_to_the_estimate() -> None:
    for bad in ({"cost": None}, {"cost": -1}, {"cost": True}, {"cost": 0.1, "is_byok": True}):
        usage = await usage_from(TOKENS | bad, Price(input=3, output=15))
        assert usage.cost.total == pytest.approx(0.006) and not usage.cost.from_provider


async def test_no_price_and_no_bill_costs_nothing() -> None:
    assert (await usage_from(TOKENS)).cost == Cost()


async def test_error_hint_tells_the_user_what_to_fix() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": {"message": "Insufficient credits"}})

    hinted = OpenAICompatProvider(
        name="openrouter",
        base_url="https://example.test/v1",
        api_key="key",
        error_hints={402: "Out of credits."},
        transport=httpx.MockTransport(handler),
    )
    events = await collect(hinted)
    assert events[-1].message.error_message == "Out of credits. (HTTP 402: Insufficient credits)"


# Auto-retry (ADR-049): the adapter says whether a failure is passing, from the status, headers and stream.


async def failure_of(handler) -> ErrorEvent:
    """The error event a request answered by `handler` ends with."""
    last = (await collect(provider(handler)))[-1]
    assert isinstance(last, ErrorEvent)
    return last


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 529])
async def test_rate_limits_and_server_errors_are_retryable(status: int) -> None:
    error = await failure_of(lambda request: httpx.Response(status, json={"error": {"message": "busy"}}))
    assert error.retryable
    assert error.retry_after is None


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 413, 422])
async def test_client_errors_are_final(status: int) -> None:
    error = await failure_of(lambda request: httpx.Response(status, json={"error": {"message": "no"}}))
    assert not error.retryable


async def test_a_429_for_an_exhausted_quota_is_final() -> None:
    body = {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}}
    error = await failure_of(lambda request: httpx.Response(429, json=body))
    assert not error.retryable


async def test_retry_after_in_seconds_or_as_a_date_is_read() -> None:
    error = await failure_of(lambda request: httpx.Response(429, headers={"Retry-After": "7"}))
    assert error.retry_after == 7
    error = await failure_of(lambda request: httpx.Response(503, headers={"retry-after-ms": "1500"}))
    assert error.retry_after == 1.5
    error = await failure_of(
        lambda request: httpx.Response(503, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    )
    assert error.retry_after == 0  # a date in the past: no extra wait
    error = await failure_of(lambda request: httpx.Response(503, headers={"Retry-After": "soon"}))
    assert error.retry_after is None


async def test_a_connection_that_fails_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    assert (await failure_of(handler)).retryable


class DropAfter(httpx.AsyncByteStream):
    """A response body that sends some bytes, then the connection drops."""

    def __init__(self, first: bytes) -> None:
        self.first = first

    async def __aiter__(self):
        yield self.first
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


async def test_a_stream_dropped_after_partial_text_is_retryable_and_keeps_the_text() -> None:
    body = DropAfter(sse({"choices": [{"delta": {"content": "Half an ans"}}]}))
    error = await failure_of(lambda request: httpx.Response(200, stream=body))
    assert error.retryable
    assert error.message.text() == "Half an ans"


async def test_a_read_timeout_is_final() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    assert not (await failure_of(handler)).retryable


async def test_an_upstream_error_inside_the_stream_is_retryable_by_its_code() -> None:
    upstream = sse(
        {"choices": [{"delta": {"content": "x"}}]}, {"error": {"code": 502, "message": "Provider returned error"}}
    )
    assert (await failure_of(lambda request: httpx.Response(200, content=upstream))).retryable
    refused = sse({"error": {"code": 400, "message": "bad request"}})
    assert not (await failure_of(lambda request: httpx.Response(200, content=refused))).retryable


async def test_finish_reason_error_is_retryable_but_content_filter_is_not() -> None:
    failed = sse({"choices": [{"delta": {"content": "x"}, "finish_reason": "error"}]}, "[DONE]")
    assert (await failure_of(lambda request: httpx.Response(200, content=failed))).retryable
    filtered = sse({"choices": [{"delta": {}, "finish_reason": "content_filter"}]}, "[DONE]")
    assert not (await failure_of(lambda request: httpx.Response(200, content=filtered))).retryable
