"""Prompt caching (ADR-053): where breakpoints go, that the prefix stays stable, and how cached tokens are counted."""

import json
from pathlib import Path
from typing import Any

import pytest

from agentspace.ai.catalog import to_model_info
from agentspace.ai.messages import (
    AssistantMessage,
    Cost,
    ImageContent,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from agentspace.ai.provider import Context, Price, ToolSpec
from agentspace.ai.providers import get_provider
from agentspace.ai.providers.openai_compat import OpenAICompatProvider, parse_usage
from agentspace.config import Settings

CLAUDE = "anthropic/claude-sonnet-4.5"
EPHEMERAL = {"type": "ephemeral"}
TOOLS = [
    ToolSpec(name="read", description="Read a file", parameters={"type": "object"}),
    ToolSpec(name="bash", description="Run a command", parameters={"type": "object"}),
]


def provider(*, prompt_caching: bool = True) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name="openrouter", base_url="https://example.test/v1", api_key="key", prompt_caching=prompt_caching
    )


def turn_one() -> list:
    return [UserMessage(content="Fix the bug")]


def turn_two() -> list:
    call = ToolCall(id="c1", name="read", arguments={"path": "a.py"})
    return [
        *turn_one(),
        AssistantMessage(provider="openrouter", model=CLAUDE, content=[call], stop_reason="tool_use"),
        ToolResultMessage(tool_call_id="c1", tool_name="read", content=[TextContent(text="print(1)")]),
    ]


def body(model: str, messages: list, *, p: OpenAICompatProvider | None = None) -> dict[str, Any]:
    context = Context(system_prompt="You are helpful.", messages=messages, tools=TOOLS)
    return (p or provider()).build_request_body(model, context)


def breakpoints(value: Any) -> int:
    """How many `cache_control` markers are anywhere in a JSON value."""
    return json.dumps(value).count('"cache_control"')


def without_breakpoints(value: Any) -> Any:
    """The value with every `cache_control` removed, and a lone marked text part folded back into a string."""
    if isinstance(value, list):
        return [without_breakpoints(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: without_breakpoints(v) for k, v in value.items() if k != "cache_control"}
    content = out.get("content")
    if isinstance(content, list) and len(content) == 1 and content[0].get("type") == "text" and "role" in out:
        out["content"] = content[0]["text"]
    return out


def test_a_claude_request_marks_system_prompt_last_tool_and_last_message() -> None:
    sent = body(CLAUDE, turn_two())
    system, user, _assistant, tool = sent["messages"]
    assert system["content"] == [{"type": "text", "text": "You are helpful.", "cache_control": EPHEMERAL}]
    assert "cache_control" not in sent["tools"][0] and sent["tools"][-1]["cache_control"] == EPHEMERAL
    # The newest message carries the moving breakpoint, so the next turn reads everything before it.
    assert tool["content"] == [{"type": "text", "text": "print(1)", "cache_control": EPHEMERAL}]
    assert user["content"] == "Fix the bug"
    # Anthropic refuses more than four.
    assert breakpoints(sent) == 3


def test_the_breakpoint_skips_back_past_a_message_without_text() -> None:
    call = ToolCall(id="c1", name="read", arguments={})
    messages = [
        UserMessage(content="look"),
        AssistantMessage(provider="openrouter", model=CLAUDE, content=[call], stop_reason="tool_use"),
        ToolResultMessage(tool_call_id="c1", tool_name="read", content=[]),
    ]
    # The empty tool result and the reply that only calls a tool (content null) can't hold one: the user's can.
    sent = body(CLAUDE, messages)
    assert sent["messages"][1]["content"] == [{"type": "text", "text": "look", "cache_control": EPHEMERAL}]
    assert breakpoints(sent) == 3


def test_an_image_message_marks_its_last_text_part() -> None:
    image = ImageContent(data="AAAA", mime_type="image/png")
    sent = body(CLAUDE, [UserMessage(content=[TextContent(text="what is this?"), image])])
    parts = sent["messages"][-1]["content"]
    assert parts[0] == {"type": "text", "text": "what is this?", "cache_control": EPHEMERAL}
    assert "cache_control" not in parts[1]


@pytest.mark.parametrize("model", ["openai/gpt-5-mini", "deepseek/deepseek-chat-v3.1", "x-ai/grok-4"])
def test_a_model_that_caches_by_itself_gets_no_breakpoints(model: str) -> None:
    sent = body(model, turn_two())
    assert breakpoints(sent) == 0
    assert sent["messages"][0]["content"] == "You are helpful."


def test_turning_caching_off_sends_no_breakpoints() -> None:
    assert breakpoints(body(CLAUDE, turn_two(), p=provider(prompt_caching=False))) == 0


def test_the_prefix_is_the_same_bytes_on_the_next_turn() -> None:
    first, second = body(CLAUDE, turn_one()), body(CLAUDE, turn_two())
    # Tools and system prompt are identical, markers included: they are the cached head of every request.
    assert json.dumps(first["tools"]) == json.dumps(second["tools"])
    assert json.dumps(first["messages"][0]) == json.dumps(second["messages"][0])
    # The older turn differs only by the breakpoint that moved on to the newest message.
    old = without_breakpoints(first["messages"])
    assert without_breakpoints(second["messages"])[: len(old)] == old


def test_a_tool_call_reloaded_with_its_keys_reordered_sends_the_same_bytes() -> None:
    # A run holds the arguments in the model's key order; the next run reloads them from JSONB, which reorders
    # an object's keys (shortest first). Both must send the same bytes, or every new message misses the cache.
    def asked(arguments: dict[str, Any]) -> list:
        call = ToolCall(id="c1", name="edit", arguments=arguments)
        return [
            UserMessage(content="Fix the bug"),
            AssistantMessage(provider="openrouter", model=CLAUDE, content=[call], stop_reason="tool_use"),
        ]

    in_run = {"path": "a.py", "edits": [{"old_text": "1", "new_text": "2"}]}
    reloaded = {"path": "a.py", "edits": [{"new_text": "2", "old_text": "1"}]}
    assert json.dumps(body(CLAUDE, asked(in_run))) == json.dumps(body(CLAUDE, asked(reloaded)))


def test_after_compaction_the_head_still_hits_and_the_breakpoint_moves_to_the_summary() -> None:
    before = body(CLAUDE, turn_two())
    # Compaction (ADR-009) swaps old turns for a summary: everything after the system prompt changes.
    summary = UserMessage(content="<summary>We read a.py.</summary>")
    after = body(CLAUDE, [summary])
    assert json.dumps(before["tools"]) == json.dumps(after["tools"])
    assert json.dumps(before["messages"][0]) == json.dumps(after["messages"][0])
    assert after["messages"][-1]["content"][0]["cache_control"] == EPHEMERAL
    assert breakpoints(after) == 3


PRICE = Price(input=3, output=15, cache_read=0.3, cache_write=3.75)


def test_usage_counts_cache_reads_and_writes_inside_input() -> None:
    raw = {
        "prompt_tokens": 10_000,
        "completion_tokens": 100,
        "total_tokens": 10_100,
        "prompt_tokens_details": {"cached_tokens": 8_000, "cache_write_tokens": 1_500},
    }
    usage = parse_usage(raw, PRICE)
    assert (usage.input, usage.cache_read, usage.cache_write) == (10_000, 8_000, 1_500)
    # 500 fresh × $3/M + 8000 read × $0.30/M + 1500 written × $3.75/M, and 100 out × $15/M.
    assert usage.cost.input == pytest.approx(0.0015 + 0.0024 + 0.005625)
    assert usage.cost.output == pytest.approx(0.0015)
    # Without the cache all 9500 of those tokens cost $3/M: $0.0285, against $0.008025 paid.
    assert usage.cost.cache_saved == pytest.approx(0.0285 - 0.008025)


@pytest.mark.parametrize("details", [None, {}, {"cached_tokens": 0, "cache_write_tokens": 0}, {"cached_tokens": None}])
def test_usage_without_cached_tokens_counts_none(details: dict | None) -> None:
    raw: dict[str, Any] = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}
    if details is not None:
        raw["prompt_tokens_details"] = details
    usage = parse_usage(raw, PRICE)
    assert (usage.cache_read, usage.cache_write) == (0, 0)
    assert usage.cost == Cost(input=0.003, output=0.003, total=0.006)


def test_a_model_without_cache_prices_bills_cached_tokens_at_the_input_price() -> None:
    raw = {"prompt_tokens": 1000, "completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 600}}
    usage = parse_usage(raw, Price(input=3, output=15))
    assert usage.cost.input == pytest.approx(0.003) and usage.cost.cache_saved == 0


def test_billed_cost_keeps_the_saving_from_the_catalog_price() -> None:
    raw = {
        "prompt_tokens": 10_000,
        "completion_tokens": 0,
        "prompt_tokens_details": {"cached_tokens": 10_000},
        "cost": 0.003,
        "is_byok": False,
    }
    usage = parse_usage(raw, PRICE)
    assert usage.cost.from_provider and usage.cost.total == 0.003
    assert usage.cost.cache_saved == pytest.approx(0.03 - 0.003)


def test_the_catalog_reads_cache_prices() -> None:
    raw = {
        "id": CLAUDE,
        "pricing": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003"},
    }
    price = to_model_info(raw).price()
    assert price == Price(input=3, output=15, cache_read=0.3, cache_write=None)


@pytest.mark.parametrize("on", [True, False])
def test_the_setting_turns_openrouters_breakpoints_on_and_off(tmp_path: Path, on: bool) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path, prompt_caching=on)
    openrouter = get_provider("openrouter", settings, "key")
    assert isinstance(openrouter, OpenAICompatProvider)
    assert (breakpoints(body(CLAUDE, turn_two(), p=openrouter)) == 3) is on
