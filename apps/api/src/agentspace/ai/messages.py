"""Provider-neutral conversation messages.

Every provider adapter converts these to and from its own wire format, so the
agent loop, the tools and the session store never see provider details.
Modeled on pi's `packages/ai/src/types.ts`.
"""

import time
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, Field, field_serializer, model_validator

# TS: type StopReason = "stop" | "length" | "tool_use" | "error" | "aborted"
type StopReason = Literal["stop", "length", "tool_use", "error", "aborted"]
"""Why an assistant message ended.

- `stop`: the model finished its answer.
- `length`: the output token limit cut the message off.
- `tool_use`: the model is waiting for tool results.
- `error`: the provider request failed; see `error_message`.
- `aborted`: the run was cancelled mid-stream.
"""

# How hard a reasoning model thinks before it answers (ADR-012); "off" asks for nothing, so the model's default applies.
type ThinkingLevel = Literal["off", "minimal", "low", "medium", "high"]


def now_ms() -> int:
    """Current time as Unix milliseconds, the timestamp unit every message uses."""
    return int(time.time() * 1000)  # TS: Date.now(); time.time() counts seconds, not ms


# TS: `class X(BaseModel)` is a zod schema and its inferred type in one; data is validated when created/parsed.
class TextContent(BaseModel):
    """A block of plain text in a message."""

    type: Literal["text"] = "text"  # TS: type: "text" — a fixed tag that is also the default
    text: str


class ImageContent(BaseModel):
    """An image in a user message or tool result (ADR-015): its bytes inline until its message is saved, then the
    id of the stored copy (ADR-077)."""

    type: Literal["image"] = "image"
    data: str = ""
    """Base64 of the image bytes, without a `data:` prefix. Empty in JSON once `id` is set (saved, streamed or sent
    to the browser); a run reads the bytes back in before it builds a model request."""
    mime_type: str
    """One of `image/png`, `image/jpeg`, `image/gif`, `image/webp`."""
    id: str | None = None
    """The stored image (`GET /images/{id}`, its owner only); None until the message is saved, and in messages
    saved before images were stored apart, which keep their bytes in `data`."""

    # TS: a decorator wraps the method: Pydantic runs it after the fields are checked, like zod's .refine().
    @model_validator(mode="after")
    def _has_bytes(self) -> Self:
        """The bytes or where they are: an image with neither can't be shown or sent."""
        if not self.data and self.id is None:
            raise ValueError("an image needs its base64 `data` or a stored image's `id`")
        return self

    @field_serializer("data", when_used="json")
    def _no_stored_bytes(self, data: str) -> str:
        """Leave a stored image's bytes out of JSON: the rows, the run's Stream and the browser get its id only."""
        return "" if self.id is not None else data


# How the chat previews an output (ADR-056 §4), decided from its bytes when it is saved.
type OutputPreview = Literal["image", "svg", "pdf", "text", "html", "none"]


class FileContent(BaseModel):
    """A file the model showed the user (ADR-056): a reference to its saved copy, never the bytes."""

    type: Literal["file"] = "file"
    id: str
    """The output's id: `GET /outputs/{id}` serves the bytes to its owner."""
    name: str
    """The file name, shown on the card and used for the download."""
    mime_type: str
    """Sniffed from the bytes, not the name."""
    size: int
    """Bytes."""
    preview: OutputPreview
    """What the chat may render inline; `none` is download-only."""


# What a prompt's `@` mention points at (ADR-064): a workspace file, a skill, or one of the user's custom agents.
type MentionKind = Literal["file", "skill", "agent"]


class MentionContent(BaseModel):
    """Something the user `@`-mentioned in a prompt (ADR-064), resolved on the server when the prompt was sent.

    The chat shows it as a chip; the model reads `text` in its place (`as_model_text`), so what it read is
    exactly what was attached then, whatever later happens to the file, skill or agent.
    """

    type: Literal["mention"] = "mention"
    kind: MentionKind
    name: str
    """The file's path from the workspace root, the skill's name, or the agent's name."""
    text: str
    """What the model reads: the file's contents (capped), the skill's instructions, or the hand-off note."""
    agent_id: str | None = None
    """For an agent: its id, which the `subagent` tool's `agent` argument is checked against."""
    size: int | None = None
    """For a file: its size in bytes."""
    attached: Literal["full", "cut", "reference"] = "full"
    """For a file: attached whole, cut at the cap, or only named (binary, or too big to read)."""


# What a user message or a tool result can hold; `type` tells the blocks apart when parsing JSON.
# TS: (TextContent | ImageContent | FileContent | MentionContent), narrowed by `type`.
type UserContent = Annotated[TextContent | ImageContent | FileContent | MentionContent, Field(discriminator="type")]


def mentions_of(content: str | list[UserContent]) -> list[MentionContent]:
    """The mention blocks of `content`, in order; none for a plain string."""
    if isinstance(content, str):
        return []
    return [block for block in content if isinstance(block, MentionContent)]


def as_model_text(content: str | list[UserContent]) -> str | list[UserContent]:
    """`content` with each mention swapped for the text block the model reads (ADR-064); the rest unchanged."""
    if not mentions_of(content):
        return content
    assert isinstance(content, list)  # mentions_of() found blocks, so it's the list form
    return [TextContent(text=b.text) if isinstance(b, MentionContent) else b for b in content]


# Stands in for each image when the model can't see images (ADR-015), after pi's `blockImages`.
IMAGE_NOT_SHOWN = "[Image not shown: this model can't see images.]"


def joined_text(content: str | list[UserContent]) -> str:
    """The text blocks of `content` joined, leaving images out; a plain string is returned as is."""
    if isinstance(content, str):
        return content
    return "".join(block.text for block in content if isinstance(block, TextContent))


def images_of(content: str | list[UserContent]) -> list[ImageContent]:
    """The image blocks of `content`, in order; none for a plain string."""
    if isinstance(content, str):
        return []
    return [block for block in content if isinstance(block, ImageContent)]


class ThinkingContent(BaseModel):
    """The model's reasoning before its answer; shown in the UI and sent back to the same model (ADR-012)."""

    type: Literal["thinking"] = "thinking"
    thinking: str
    """The reasoning text; empty when the provider sent only encrypted reasoning."""
    signature: str | None = None
    """What sending it back needs: the wire field the text came in, or the provider's reasoning details as JSON."""


class ToolCall(BaseModel):
    """The model asking to run one tool with JSON arguments."""

    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    arguments: dict[str, Any] = {}  # TS: Record<string, unknown>; Pydantic copies the default per instance
    arguments_error: str | None = None
    """Set when the model's arguments were not a valid JSON object; `arguments` is then `{}`."""


class Cost(BaseModel):
    """What one model reply cost, in US dollars (pi's `Usage.cost`)."""

    input: float = 0
    output: float = 0
    total: float = 0
    """The best figure we have: the provider's billed cost when `from_provider`, else the catalog estimate."""
    from_provider: bool = False
    """True when `total` is what the provider billed; False for an estimate, or 0 when the price is unknown."""
    cache_saved: float = 0
    """What the prompt cache saved against paying the full input price for every token (ADR-053), from the catalog's
    cache prices; negative when writing the cache cost more than reading it saved. 0 when there are no cache prices."""


class Usage(BaseModel):
    """Token counts the provider reported for one model reply, and what it cost."""

    input: int = 0
    output: int = 0
    total: int = 0
    reasoning: int = 0
    """Thinking tokens; already counted in `output`, not on top of it."""
    cache_read: int = 0
    """Prompt tokens read from the provider's prompt cache (ADR-053); already counted in `input`."""
    cache_write: int = 0
    """Prompt tokens written to the prompt cache, which some providers bill above the input price; part of `input`."""
    # Rows saved before costs existed have no `cost`, so they load as $0 rather than failing.
    cost: Cost = Cost()


class UserMessage(BaseModel):
    """A prompt from the person using the session."""

    role: Literal["user"] = "user"
    content: str | list[UserContent]
    """Plain text, or text and image blocks (ADR-015); old rows and text-only prompts stay a string."""
    timestamp: int = Field(default_factory=now_ms)  # TS: computed per instance, like `timestamp = Date.now()`

    def text(self) -> str:
        """The prompt's text without its images, for titles and summaries."""
        return joined_text(self.content)


class AssistantMessage(BaseModel):
    """One model reply: thinking, text and tool calls, plus how and why it ended."""

    role: Literal["assistant"] = "assistant"
    # TS: (ThinkingContent | TextContent | ToolCall)[], a discriminated union narrowed by `type`.
    content: list[Annotated[ThinkingContent | TextContent | ToolCall, Field(discriminator="type")]] = []
    provider: str
    model: str
    usage: Usage = Usage()
    stop_reason: StopReason = "stop"
    error_message: str | None = None  # TS: errorMessage: string | null = null
    retried: bool = False
    """This failed try was tried again (ADR-049): its partial reply was discarded and the next message replaces it."""
    timestamp: int = Field(default_factory=now_ms)

    # TS: `self` is `this`, written out as the first parameter of every method.
    def text(self) -> str:
        """All text blocks joined, without thinking or tool calls."""
        # TS: this.content.filter((b) => b instanceof TextContent).map((b) => b.text).join("")
        return "".join(block.text for block in self.content if isinstance(block, TextContent))

    def thinking(self) -> str:
        """All thinking blocks joined; kept out of `text()` so summaries and titles see only the answer."""
        return "".join(block.thinking for block in self.content if isinstance(block, ThinkingContent))

    def tool_calls(self) -> list[ToolCall]:
        """The tool calls in this reply, in the order the model made them."""
        # TS: a list comprehension, like this.content.filter((b) => b instanceof ToolCall)
        return [block for block in self.content if isinstance(block, ToolCall)]


class ToolResultMessage(BaseModel):
    """What one tool call returned, sent back to the model as the next message."""

    role: Literal["tool_result"] = "tool_result"
    tool_call_id: str
    tool_name: str
    content: list[UserContent]
    details: dict[str, Any] | None = None
    """The tool's structured facts for the UI; providers never send this to the model."""
    is_error: bool = False
    timestamp: int = Field(default_factory=now_ms)


# Any message in a transcript; `role` tells them apart when parsing JSON.
# TS: type Message = UserMessage | AssistantMessage | ToolResultMessage, narrowed by `role`.
type Message = Annotated[UserMessage | AssistantMessage | ToolResultMessage, Field(discriminator="role")]


def strip_images(messages: list[Message]) -> list[Message]:
    """The messages with every image swapped for a short note; the stored transcript keeps the images (ADR-015)."""
    out: list[Message] = []
    for m in messages:
        if isinstance(m, UserMessage | ToolResultMessage) and images_of(m.content):
            # TS: like `{ ...m, content: ... }`: a copy with one field changed; the stored message is untouched.
            out.append(m.model_copy(update={"content": swap_images(m.content)}))
        else:
            out.append(m)
    return out


def swap_images(content: str | list[UserContent]) -> list[UserContent]:
    """`content` as blocks, each image replaced by `IMAGE_NOT_SHOWN`."""
    blocks: list[UserContent] = [TextContent(text=content)] if isinstance(content, str) else content
    return [TextContent(text=IMAGE_NOT_SHOWN) if isinstance(b, ImageContent) else b for b in blocks]
