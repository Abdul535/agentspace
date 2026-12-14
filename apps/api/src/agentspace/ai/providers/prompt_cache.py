"""Prompt-cache breakpoints for a Chat Completions request through OpenRouter (ADR-053).

Claude caches only up to a `cache_control` marker, so a request to it gets three: the last tool, the system prompt
and the newest message with text. OpenAI, DeepSeek, Grok, Gemini 2.5+ and others cache a repeated prefix by
themselves, so their requests are sent unmarked. After pi's `applyAnthropicCacheControl` in `openai-completions.ts`.
"""

from typing import Any

# The 5-minute cache, billed at 1.25x the input price to write and 0.1x to read. "1h" would cost 2x to write.
CACHE_CONTROL: dict[str, str] = {"type": "ephemeral"}

# Model vendors that cache only where the request marks it; `~` starts OpenRouter's "latest" aliases.
EXPLICIT_VENDORS = frozenset({"anthropic"})


def needs_breakpoints(model: str) -> bool:
    """Whether `model` (an OpenRouter id like `anthropic/claude-sonnet-4.5`) caches only at `cache_control` markers."""
    vendor, _, _ = model.partition("/")  # TS: like `const [vendor] = model.split("/")`
    return vendor.removeprefix("~") in EXPLICIT_VENDORS


def add_breakpoints(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> None:
    """Mark the last tool, the system prompt and the newest message with text, in place.

    Anthropic allows four markers, so three leaves room. Its cache runs tools → system → messages, so the tool
    marker keeps the tools cached when only the system prompt changed, and the moving message marker lets the
    next turn read this whole request back. A message with no text (a reply that only calls tools) can't carry
    a marker, so the one before it does.
    """
    if tools:
        tools[-1]["cache_control"] = dict(CACHE_CONTROL)
    for message in messages:
        if message["role"] == "system":
            mark_text(message)
            break
    # TS: `reversed(...)` walks the list from the end, like a `for (let i = len - 1; i >= 0; i--)` loop.
    for message in reversed(messages):
        if message["role"] != "system" and mark_text(message):
            break


def mark_text(message: dict[str, Any]) -> bool:
    """Put the marker on the message's last text part, turning a string into one part; False when it has no text."""
    content = message.get("content")
    if isinstance(content, str) and content:
        message["content"] = [{"type": "text", "text": content, "cache_control": dict(CACHE_CONTROL)}]
        return True
    if isinstance(content, list):
        for part in reversed(content):
            if part.get("type") == "text" and part.get("text"):
                part["cache_control"] = dict(CACHE_CONTROL)  # a copy each, so no two parts share one dict
                return True
    return False
