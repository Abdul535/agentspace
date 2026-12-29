"""Session export (ADR-043): a session's transcript as a Markdown or HTML file to download.

`Export` writes the file a batch of messages at a time (ADR-086), so the route sends it as it reads the transcript
and neither the chat nor the file is ever whole in memory; `export_session` runs it over a list, for one call. The
HTML runs no script and escapes every string from the transcript; huge tool output, images and the file as a whole
are capped. Files the model showed (ADR-056) are a note in Markdown; in HTML the shown images are embedded from
their saved bytes, as are stored pictures (ADR-077), read only for the images the budget lets in.
"""

import base64
import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape
from typing import Literal, Protocol

from agentspace.agent.messages import (
    AgentMessage,
    CompactionSummaryMessage,
    FileUndoMessage,
    GroupEventMessage,
    MemberTurnMessage,
    MemoryRecallMessage,
    NoticeMessage,
    PlaybookStepMessage,
    PromptChangeMessage,
    TaskResultMessage,
    group_event_summary,
    prompt_change_summary,
    recall_summary,
    step_note,
    turn_summary,
    undo_summary,
)
from agentspace.ai.messages import (
    AssistantMessage,
    FileContent,
    ImageContent,
    MentionContent,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserContent,
    UserMessage,
)
from agentspace.session.models import SessionRow

type ExportFormat = Literal["markdown", "html"]

MAX_TOOL_CHARS = 20_000
"""Tool output and tool-call arguments keep this many characters; the user's and the model's words are never cut."""
MAX_IMAGE_BASE64 = 20 * 1024 * 1024
"""HTML embeds images up to this much base64 in all; later ones become a note."""
MAX_EXPORT_BYTES = 50 * 1024 * 1024
"""The file stops before the message that would take it past this, with a note saying how many were left out."""

EXPORT_BATCH = 100
"""Messages read and written at a time: what an export holds in memory, besides the images it embeds."""
LOST_IMAGE_NOTE = "Image not shown: its saved copy is gone."

# The image types ADR-015 accepts; only these go into a `data:` URL, so a crafted type can't leave the attribute.
EMBEDDABLE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
BASE64 = re.compile(r"[A-Za-z0-9+/]*={0,2}")


# TS: a `@dataclass(frozen=True)` is a plain readonly record type, like `type ExportFile = Readonly<{...}>`.
@dataclass(frozen=True)
class ExportFile:
    """A rendered export: what to name it, its media type and its bytes."""

    filename: str
    media_type: str
    body: bytes


@dataclass(frozen=True)
class Stored:
    """What a batch of messages needs of the bytes kept apart from them: the size of each stored picture (ADR-077),
    and the bytes of the stored pictures and shown images (ADR-056) the file embeds, by id. A stored picture missing
    from `image_sizes` is gone."""

    image_sizes: Mapping[str, int] = field(default_factory=dict)
    images: Mapping[str, bytes] = field(default_factory=dict)
    outputs: Mapping[str, bytes] = field(default_factory=dict)


@dataclass(frozen=True)
class Wanted:
    """The stored pictures and shown images whose bytes a batch embeds, by id: read them before writing it."""

    images: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)


class Export:
    """One export, written a batch of messages at a time: `head`, then `batch` for each batch in order (until `cut`),
    then `tail`. The pieces it returns are the file, in order."""

    def __init__(
        self,
        session: SessionRow,
        fmt: ExportFormat,
        *,
        cost: str | None,
        running: bool,
        now: datetime,
        total: int,
        max_bytes: int = MAX_EXPORT_BYTES,
        image_budget: int = MAX_IMAGE_BASE64,
    ) -> None:
        """`cost` is the header's line about the whole chat (`cost_text`), read before its messages are; `total` is
        how many messages will be written, to say how many a cut left out; `running` says a run was going, so the
        reply in progress isn't in it."""
        self.writer: Writer = MarkdownWriter() if fmt == "markdown" else HtmlWriter(image_budget)
        self.session = session
        self.cost = cost
        self.running = running
        self.now = now
        self.total = total
        self.max_bytes = max_bytes
        self.size = 0
        """Bytes written so far, against `max_bytes`."""
        self.seen = 0
        """Messages written so far."""
        self.cut = False
        """The size cap was reached: no later message goes in."""
        extension = "md" if fmt == "markdown" else "html"
        self.filename = filename(session.title, now, extension)
        self.media_type = self.writer.media_type

    def head(self) -> str:
        """The file's start: title, model, times, cost and system prompt."""
        return self._counted(self.writer.header(self.session, self.cost, running=self.running, now=self.now))

    def wanted(self, messages: list[AgentMessage], image_sizes: Mapping[str, int]) -> Wanted:
        """The bytes `batch(messages, ...)` will embed, within the image budget left (HTML only)."""
        return self.writer.wanted(messages, image_sizes)

    def batch(self, messages: list[AgentMessage], stored: Stored) -> list[str]:
        """The next messages as pieces of the file; at the size cap, a note saying how many were left out instead."""
        self.writer.stored = stored
        pieces = []
        for message in messages:
            if self.cut:
                break
            piece = self.writer.message(message)
            if self.size + len(piece.encode()) > self.max_bytes:
                self.cut = True
                left = self.total - self.seen
                note = f"Export cut off here: {left:,} more messages left out (over the size limit)."
                pieces.append(self._counted(self.writer.note(note)))
                break
            pieces.append(self._counted(piece))
            self.seen += 1
        return pieces

    def tail(self) -> str:
        """The file's end; for a chat with no messages, a note saying so first."""
        empty = self.writer.note("No messages yet.") if self.total == 0 else ""
        return self._counted(empty + self.writer.footer())

    def _counted(self, piece: str) -> str:
        """`piece`, its size added to the file's."""
        self.size += len(piece.encode())
        return piece


def export_session(
    session: SessionRow,
    messages: list[AgentMessage],
    fmt: ExportFormat,
    *,
    running: bool,
    now: datetime,
    max_bytes: int = MAX_EXPORT_BYTES,
    image_budget: int = MAX_IMAGE_BASE64,
    outputs: Mapping[str, bytes] | None = None,
) -> ExportFile:
    """The whole session as a file in `fmt`, from messages already in memory and `outputs`, the bytes of shown images
    by id; the route writes it in batches instead (`Export`)."""
    export = Export(
        session,
        fmt,
        cost=total_cost(messages),
        running=running,
        now=now,
        total=len(messages),
        max_bytes=max_bytes,
        image_budget=image_budget,
    )
    pieces = [export.head(), *export.batch(messages, Stored(outputs=outputs or {})), export.tail()]
    return ExportFile(filename=export.filename, media_type=export.media_type, body="".join(pieces).encode())


def filename(title: str | None, now: datetime, extension: str) -> str:
    """`<title as a slug>-<date>.<extension>`: ASCII letters, digits and dashes only, so any OS takes it."""
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:60].rstrip("-") or "session"
    return f"{slug}-{now:%Y-%m-%d}.{extension}"


# TS: like an interface — any class with these members fits, no "implements" needed.
class Writer(Protocol):
    """Turns the parts of a transcript into one format's text; `stored` holds what the current batch's stored
    pictures and shown images need."""

    media_type: str
    stored: Stored

    def header(self, session: SessionRow, cost: str | None, *, running: bool, now: datetime) -> str: ...
    def wanted(self, messages: list[AgentMessage], image_sizes: Mapping[str, int]) -> Wanted: ...
    def message(self, message: AgentMessage) -> str: ...
    def note(self, text: str) -> str: ...
    def footer(self) -> str: ...


# --- What both formats say the same way ---


def clip(text: str, limit: int = MAX_TOOL_CHARS) -> tuple[str, str | None]:
    """`text` cut to `limit` characters, and a line saying how much was cut (None when nothing was)."""
    if len(text) <= limit:
        return text, None
    return text[:limit], f"… {len(text) - limit:,} more characters cut from this export."


def dollars(amount: float) -> str:
    """Dollars with enough digits that a cheap reply doesn't read as $0.00."""
    return f"${amount:.2f}" if amount >= 1 or amount == 0 else f"${amount:.4f}"


def total_cost(messages: list[AgentMessage]) -> str | None:
    """The session's cost over every reply, `≈` when any was estimated (ADR-019); None before the first reply."""
    replies = [m for m in messages if isinstance(m, AssistantMessage)]
    estimated = any(not m.usage.cost.from_provider for m in replies)
    return cost_text(len(replies), sum(m.usage.cost.total for m in replies), estimated=estimated)


def cost_text(replies: int, total: float, *, estimated: bool) -> str | None:
    """`replies` replies' cost in all, `≈` when any was estimated (ADR-019); None before the first reply."""
    if not replies:
        return None
    count = f"{replies} {'reply' if replies == 1 else 'replies'}"
    return f"{'≈' if estimated else ''}{dollars(total)} over {count}"


def when(ms: int) -> str:
    """A message timestamp (Unix ms) as a UTC time to the minute."""
    return f"{datetime.fromtimestamp(ms / 1000, UTC):%Y-%m-%d %H:%M} UTC"


def arguments_text(call: ToolCall) -> str:
    """A tool call's arguments as indented JSON, or the reason they weren't valid JSON."""
    if call.arguments_error:
        return f"(invalid arguments: {call.arguments_error})"
    return json.dumps(call.arguments, indent=2, ensure_ascii=False)


def ending(reply: AssistantMessage) -> str | None:
    """What to say when a reply didn't end normally."""
    match reply.stop_reason:
        case "error":
            return f"Error: {reply.error_message or 'the model request failed.'}"
        case "aborted":
            return "Stopped before it finished."
        case "length":
            return "Cut off at the model's output limit."
    return None


def approval(result: ToolResultMessage) -> str | None:
    """How the user's approval settled a skipped call (ADR-039), from the result's details."""
    record = (result.details or {}).get("approval")
    if not isinstance(record, dict):
        return None
    note = record.get("note")
    match record.get("outcome"):
        case "deny":
            return f"Denied by you: {note}" if note else "Denied by you."
        case "timeout":
            return "Not run: nobody answered the approval in time."
    return None


def image_label(mime_type: str, size: int) -> str:
    """An image's type and about how big it is, from its size in bytes."""
    kind = mime_type if mime_type in EMBEDDABLE_TYPES else "image"
    kb = size // 1024
    return f"{kind}, {f'{kb:,} KB' if kb else 'under 1 KB'}"


def base64_length(size: int) -> int:
    """How many base64 characters `size` bytes take."""
    return (size + 2) // 3 * 4


def media_blocks(messages: Iterable[AgentMessage]) -> Iterator[ImageContent | FileContent]:
    """Every image and shown-file block of the messages that can hold one (prompts and tool results), in file order."""
    for message in messages:
        if isinstance(message, UserMessage | ToolResultMessage):
            yield from (block for block in as_blocks(message.content) if isinstance(block, ImageContent | FileContent))


def file_label(block: FileContent) -> str:
    """A shown file's name, type and size."""
    kb = block.size // 1024
    return f"{block.name}, {block.mime_type}, {f'{kb:,} KB' if kb else 'under 1 KB'}"


def mention_label(block: MentionContent) -> str:
    """An `@` mention (ADR-064) as a short note: what was mentioned, never the attached text."""
    return f"Mentioned {block.kind}: {block.name}"


def as_blocks(content: str | list[UserContent]) -> list[UserContent]:
    """User or tool content as a list of blocks."""
    return [TextContent(text=content)] if isinstance(content, str) else content


# --- Markdown ---


def fenced(text: str, lang: str = "") -> str:
    """`text` in a code block whose fence is longer than any backtick run inside, so the text can't close it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text}\n{fence}\n"


def quoted(text: str) -> str:
    """`text` as a Markdown blockquote."""
    return "".join(f"> {line}\n" if line else ">\n" for line in text.split("\n"))


class MarkdownWriter:
    """Writes a session as Markdown: text as written, images as notes (ADR-043 §3)."""

    media_type = "text/markdown; charset=utf-8"

    def __init__(self) -> None:
        """No batch yet."""
        self.stored = Stored()

    def header(self, session: SessionRow, cost: str | None, *, running: bool, now: datetime) -> str:
        """Title, model, times, cost and system prompt."""
        out = [f"# {session.title or 'Untitled session'}\n\n"]
        if session.kind != "group":  # a group has no model or prompt of its own (ADR-110)
            out.append(f"- **Model:** {session.model} ({session.provider})\n")
        out.append(f"- **Created:** {when(int(session.created_at.timestamp() * 1000))}\n")
        out.append(f"- **Exported:** {now:%Y-%m-%d %H:%M} UTC\n")
        if cost:
            out.append(f"- **Cost:** {cost}\n")
        if running:
            out.append(
                "\n> **Note:** this session was still running when exported; the reply in progress is not in it.\n"
            )
        if session.kind != "group":
            out.append(f"\n## System prompt\n\n{fenced(session.system_prompt)}\n")
        out.append("---\n\n")
        return "".join(out)

    def message(self, message: AgentMessage) -> str:
        """One transcript message as a section."""
        # TS: `match` on classes is a switch over `instanceof` checks.
        match message:
            case UserMessage():
                return f"### User · {when(message.timestamp)}\n\n{self.content(message.content)}\n"
            case AssistantMessage():
                return self.reply(message)
            case ToolResultMessage():
                return self.result(message)
            case CompactionSummaryMessage():
                return f"### Earlier messages were summarized · {when(message.timestamp)}\n\n{message.summary}\n\n"
            case NoticeMessage():
                return f"*{message.text}*\n\n"
            case FileUndoMessage():
                return f"*{undo_summary(message)}*\n\n"
            case MemoryRecallMessage():
                return f"*{recall_summary(message)}*\n\n"
            case PromptChangeMessage():
                return f"*{prompt_change_summary(message)}*\n\n"
            case MemberTurnMessage(outcome="said"):
                return f"### {message.name} (@{message.handle}) · {when(message.timestamp)}\n\n{message.text}\n\n"
            case MemberTurnMessage():
                return f"*{turn_summary(message)}*\n\n"
            case GroupEventMessage():
                return f"*{group_event_summary(message)}*\n\n"
            case TaskResultMessage():
                text, cut = clip(message.text)
                task = f"{message.task_id} ({message.kind}) {message.status}"
                head = f"### Background task {task} · {when(message.timestamp)}"
                return f"{head}\n\n{fenced(message.label)}\n{fenced(text)}" + (f"\n*{cut}*\n" if cut else "") + "\n"
            case PlaybookStepMessage():
                return f"### User · {when(message.timestamp)}\n\n{step_note(message)}\n\n"

    def wanted(self, messages: list[AgentMessage], image_sizes: Mapping[str, int]) -> Wanted:
        """Nothing: Markdown embeds no image, it only notes each one's size."""
        return Wanted()

    def content(self, content: str | list[UserContent], *, tool: bool = False) -> str:
        """Text blocks as they are (tool output fenced and cut), each image as a note."""
        out = []
        for block in as_blocks(content):
            if isinstance(block, ImageContent) and not block.data and block.id not in self.stored.image_sizes:
                out.append(f"*[{LOST_IMAGE_NOTE}]*\n\n")
            elif isinstance(block, ImageContent):
                size = len(block.data) * 3 // 4 if block.data else self.stored.image_sizes[block.id or ""]
                out.append(f"*[Image: {image_label(block.mime_type, size)}, not included in Markdown]*\n\n")
            elif isinstance(block, FileContent):
                out.append(f"*[File: {file_label(block)}, shown to the user, not included in Markdown]*\n\n")
            elif isinstance(block, MentionContent):
                out.append(f"*[{mention_label(block)}]*\n\n")
            elif tool:
                text, cut = clip(block.text)
                out.append(fenced(text) + (f"\n*{cut}*\n" if cut else "") + "\n")
            else:
                out.append(f"{block.text}\n\n")
        return "".join(out)

    def reply(self, reply: AssistantMessage) -> str:
        """An assistant reply: thinking quoted, text, tool calls fenced, how it ended and its cost."""
        out = [f"### Assistant · {when(reply.timestamp)} · {dollars(reply.usage.cost.total)}\n\n"]
        for block in reply.content:
            match block:
                case ThinkingContent() if block.thinking:
                    out.append(f"**Thinking**\n\n{quoted(block.thinking)}\n")
                case TextContent():
                    out.append(f"{block.text}\n\n")
                case ToolCall():
                    text, cut = clip(arguments_text(block))
                    out.append(f"**Tool call:** `{block.name}`\n\n{fenced(text, 'json')}")
                    out.append(f"\n*{cut}*\n\n" if cut else "\n")
        if end := ending(reply):
            out.append(f"**{end}**\n\n")
        return "".join(out)

    def result(self, result: ToolResultMessage) -> str:
        """A tool result: its tool, whether it failed, how approval settled it, and its output."""
        status = " · error" if result.is_error else ""
        out = [f"### Tool result · {result.tool_name}{status}\n\n"]
        if settled := approval(result):
            out.append(f"**{settled}**\n\n")
        out.append(self.content(result.content, tool=True))
        return "".join(out)

    def note(self, text: str) -> str:
        """A line from the exporter itself."""
        return f"*{text}*\n\n"

    def footer(self) -> str:
        """Nothing: Markdown needs no closing."""
        return ""


# --- HTML ---

# The Workshop palette (DESIGN.md), light by default and dark when the reader's OS is.
STYLE = """
:root{--bg:#f4f4f2;--card:#fff;--fg:#141414;--muted:#efefec;--muted-fg:#6b6b6b;--border:#dcdcd8;--input:#b5b5b0;
--link:#8a6d00;--primary:#f5c518;--danger:#c62828;color-scheme:light dark}
@media (prefers-color-scheme:dark){:root{--bg:#141414;--card:#1c1c1c;--fg:#ececec;--muted:#222;--muted-fg:#9a9a9a;
--border:#2e2e2e;--input:#454545;--link:#f5c518;--danger:#f87171}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);border-top:3px solid var(--primary);
font:13px/1.5 ui-sans-serif,system-ui,sans-serif}
main{max-width:48rem;margin:0 auto;padding:24px 16px}
h1{font-size:18px;font-weight:700;letter-spacing:-.01em;margin:0 0 10px;overflow-wrap:anywhere}
.label,dt{font:10.5px ui-monospace,monospace;text-transform:uppercase;letter-spacing:.06em;color:var(--muted-fg)}
dl{display:grid;grid-template-columns:max-content 1fr;gap:2px 14px;margin:0 0 14px}
dd{margin:0;font-variant-numeric:tabular-nums}
.banner{border:1px solid var(--input);background:var(--muted);padding:8px 10px;margin:0 0 14px}
.msg{border:1px solid var(--border);background:var(--card);margin:0 0 10px}
.msg>header{display:flex;justify-content:space-between;gap:8px;background:var(--muted);
border-bottom:1px solid var(--border);padding:4px 8px;font-variant-numeric:tabular-nums}
.body{padding:8px}
.text{white-space:pre-wrap;overflow-wrap:anywhere;margin:0 0 6px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:11.5px/1.5 ui-monospace,monospace;margin:6px 0 0}
details{border:1px dashed var(--input);padding:5px 8px;margin:6px 0}
summary{cursor:pointer;font:11.5px ui-monospace,monospace}
.thinking{color:var(--muted-fg)}
.error{color:var(--danger)}
.note,.notice{color:var(--muted-fg);font-style:italic;margin:0 0 10px}
.summary{border-left:2px solid var(--primary)}
img{display:block;max-width:100%;height:auto;border:1px solid var(--border);margin:6px 0}
"""

# Blocks every script, remote load and form even if some markup slipped past the escaping (ADR-043 §5).
CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def esc(text: str) -> str:
    """Text safe inside HTML elements and quoted attributes."""
    return escape(text, quote=True)


class HtmlWriter:
    """Writes a session as one self-contained HTML page with no script; images embedded up to a budget."""

    media_type = "text/html; charset=utf-8"

    def __init__(self, image_budget: int) -> None:
        """`image_budget`: how much base64 the page embeds in all; later images are a note."""
        self.image_budget = image_budget
        self.stored = Stored()

    def header(self, session: SessionRow, cost: str | None, *, running: bool, now: datetime) -> str:
        """The page's head, then title, model, times, cost and system prompt."""
        title = esc(session.title or "Untitled session")
        out = [
            '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">',
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f'<meta name="referrer" content="no-referrer"><title>{title}</title><style>{STYLE}</style></head>',
            f"<body><main><h1>{title}</h1><dl>",
            # A group has no model or prompt of its own (ADR-110).
            f"<dt>Model</dt><dd>{esc(session.model)} ({esc(session.provider)})</dd>" if session.kind != "group" else "",
            f"<dt>Created</dt><dd>{when(int(session.created_at.timestamp() * 1000))}</dd>",
            f"<dt>Exported</dt><dd>{now:%Y-%m-%d %H:%M} UTC</dd>",
        ]
        if cost:
            out.append(f"<dt>Cost</dt><dd>{esc(cost)}</dd>")
        out.append("</dl>")
        if running:
            out.append(
                '<p class="banner">This session was still running when exported; '
                "the reply in progress is not in it.</p>"
            )
        if session.kind != "group":
            out.append(f"<details><summary>System prompt</summary><pre>{esc(session.system_prompt)}</pre></details>\n")
        return "".join(out)

    def box(self, label: str, time: str, body: str, extra: str = "") -> str:
        """A bordered message box with a mono label strip (DESIGN.md "Chat message")."""
        return (
            f'<section class="msg{extra}"><header><span class="label">{label}</span>'
            f'<span class="label">{time}</span></header><div class="body">{body}</div></section>\n'
        )

    def message(self, message: AgentMessage) -> str:
        """One transcript message as a box."""
        match message:
            case UserMessage():
                return self.box("User", when(message.timestamp), self.content(message.content))
            case AssistantMessage():
                return self.reply(message)
            case ToolResultMessage():
                return self.result(message)
            case CompactionSummaryMessage():
                body = f'<p class="text">{esc(message.summary)}</p>'
                return self.box("Earlier messages were summarized", when(message.timestamp), body, " summary")
            case NoticeMessage():
                return f'<p class="notice">{esc(message.text)}</p>\n'
            case FileUndoMessage():
                return f'<p class="notice">{esc(undo_summary(message))}</p>\n'
            case MemoryRecallMessage():
                return f'<p class="notice">{esc(recall_summary(message))}</p>\n'
            case PromptChangeMessage():
                return f'<p class="notice">{esc(prompt_change_summary(message))}</p>\n'
            case MemberTurnMessage(outcome="said"):
                body = f'<p class="text">{esc(message.text)}</p>'
                return self.box(esc(f"{message.name} (@{message.handle})"), when(message.timestamp), body)
            case MemberTurnMessage():
                return f'<p class="notice">{esc(turn_summary(message))}</p>\n'
            case GroupEventMessage():
                return f'<p class="notice">{esc(group_event_summary(message))}</p>\n'
            case TaskResultMessage():
                text, cut = clip(message.text)
                body = f"<pre>{esc(message.label)}</pre><pre>{esc(text)}</pre>"
                body += f'<p class="note">{esc(cut)}</p>' if cut else ""
                label = f"Background task {message.task_id} ({message.kind}) {message.status}"
                return self.box(label, when(message.timestamp), body, " summary")
            case PlaybookStepMessage():
                body = f'<p class="text">{esc(step_note(message))}</p>'
                return self.box("User", when(message.timestamp), body)

    def content(self, content: str | list[UserContent], *, tool: bool = False) -> str:
        """Text blocks escaped (tool output cut), images embedded while the budget lasts."""
        out = []
        for block in as_blocks(content):
            if isinstance(block, ImageContent):
                out.append(self.image(block))
            elif isinstance(block, FileContent):
                out.append(self.file(block))
            elif isinstance(block, MentionContent):
                out.append(f'<p class="note">{esc(mention_label(block))}</p>')
            elif tool:
                text, cut = clip(block.text)
                out.append(f"<pre>{esc(text)}</pre>" + (f'<p class="note">{esc(cut)}</p>' if cut else ""))
            else:
                out.append(f'<p class="text">{esc(block.text)}</p>')
        return "".join(out)

    def wanted(self, messages: list[AgentMessage], image_sizes: Mapping[str, int]) -> Wanted:
        """The stored pictures and shown images among `messages` the page embeds within the budget left, by the same
        rule and in the same order as writing them does, so only those bytes are read."""
        budget = self.image_budget
        wanted = Wanted()
        for block in media_blocks(messages):
            if isinstance(block, FileContent):
                length = base64_length(block.size)
                if block.preview == "image" and block.mime_type in EMBEDDABLE_TYPES and length <= budget:
                    wanted.outputs.append(block.id)
                    budget -= length
            elif block.data:
                # Inline (saved before pictures were stored apart): already here, but it spends the budget too.
                if block.mime_type in EMBEDDABLE_TYPES and BASE64.fullmatch(block.data) and len(block.data) <= budget:
                    budget -= len(block.data)
            elif (size := image_sizes.get(block.id or "")) is not None and block.mime_type in EMBEDDABLE_TYPES:
                if base64_length(size) <= budget:
                    wanted.images.append(block.id or "")
                    budget -= base64_length(size)
        return wanted

    def file(self, block: FileContent) -> str:
        """A shown image embedded like any image (the type was sniffed when saved); any other file as a note."""
        data = self.stored.outputs.get(block.id)
        if block.preview == "image" and data is not None:
            return self.image(ImageContent(data=base64.b64encode(data).decode("ascii"), mime_type=block.mime_type))
        if block.preview == "image" and base64_length(block.size) > self.image_budget:
            label = image_label(block.mime_type, block.size)
            return f'<p class="note">Image not embedded ({esc(label)}): over the export\'s image limit.</p>'
        return f'<p class="note">File shown to the user: {esc(file_label(block))}, not included in the export.</p>'

    def image(self, image: ImageContent) -> str:
        """The image as a `data:` URL, or a note when its type or data is unsafe, its copy is gone or the budget is
        spent. A stored picture is embedded from the batch's `stored` bytes."""
        if not image.data and image.id is not None:
            return self.stored_image(image)
        if image.mime_type not in EMBEDDABLE_TYPES or not BASE64.fullmatch(image.data):
            return '<p class="note">Image not embedded: not a supported image.</p>'
        if len(image.data) > self.image_budget:
            label = image_label(image.mime_type, len(image.data) * 3 // 4)
            return f'<p class="note">Image not embedded ({esc(label)}): over the export\'s image limit.</p>'
        self.image_budget -= len(image.data)
        return f'<img alt="Image" src="data:{image.mime_type};base64,{image.data}">'

    def stored_image(self, image: ImageContent) -> str:
        """A stored picture (ADR-077): embedded from the bytes read for it, else a note saying why not."""
        size = self.stored.image_sizes.get(image.id or "")
        data = self.stored.images.get(image.id or "")
        if size is None or (data is None and base64_length(size) <= self.image_budget):
            return f'<p class="note">{LOST_IMAGE_NOTE}</p>'
        if data is None:
            label = image_label(image.mime_type, size)
            return f'<p class="note">Image not embedded ({esc(label)}): over the export\'s image limit.</p>'
        return self.image(ImageContent(data=base64.b64encode(data).decode("ascii"), mime_type=image.mime_type))

    def reply(self, reply: AssistantMessage) -> str:
        """An assistant reply: folded thinking and tool calls, text, how it ended, and its cost."""
        body = []
        for block in reply.content:
            match block:
                case ThinkingContent() if block.thinking:
                    body.append(
                        f'<details class="thinking"><summary>Thinking</summary>'
                        f'<p class="text">{esc(block.thinking)}</p></details>'
                    )
                case TextContent():
                    body.append(f'<p class="text">{esc(block.text)}</p>')
                case ToolCall():
                    text, cut = clip(arguments_text(block))
                    note = f'<p class="note">{esc(cut)}</p>' if cut else ""
                    summary = f"<summary>Tool call: {esc(block.name)}</summary>"
                    body.append(f"<details>{summary}<pre>{esc(text)}</pre>{note}</details>")
        if end := ending(reply):
            body.append(f'<p class="text error">{esc(end)}</p>')
        time = f"{when(reply.timestamp)} · {dollars(reply.usage.cost.total)}"
        return self.box("Assistant", time, "".join(body))

    def result(self, result: ToolResultMessage) -> str:
        """A tool result, folded: its tool, whether it failed, how approval settled it, and its output."""
        status = " · error" if result.is_error else ""
        settled = approval(result)
        head = f'<p class="text error">{esc(settled)}</p>' if settled else ""
        summary = f"Tool result: {esc(result.tool_name)}{status}"
        body = f"{head}<details><summary>{summary}</summary>{self.content(result.content, tool=True)}</details>"
        return self.box("Tool", when(result.timestamp), body, " error" if result.is_error else "")

    def note(self, text: str) -> str:
        """A line from the exporter itself."""
        return f'<p class="note">{esc(text)}</p>\n'

    def footer(self) -> str:
        """Closes the page."""
        return "</main></body></html>\n"
