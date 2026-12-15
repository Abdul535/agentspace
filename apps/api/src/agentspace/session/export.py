"""Session export (ADR-043): a session's transcript as a Markdown or HTML file to download.

`export_session` is the whole interface: a pure function from a session and its
messages to a file. The HTML runs no script and escapes every string from the
transcript; huge tool output, images and the file as a whole are capped. Files the model showed
(ADR-056) are a note in Markdown; in HTML the shown images are embedded from `outputs`, their saved bytes.
"""

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from typing import Literal, Protocol

from agentspace.agent.messages import (
    AgentMessage,
    CompactionSummaryMessage,
    FileUndoMessage,
    MemoryRecallMessage,
    NoticeMessage,
    PlaybookStepMessage,
    TaskResultMessage,
    recall_summary,
    step_note,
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
    """The session as a file in `fmt`; `running` says a run was going, so the reply in progress isn't in it."""
    writer: Writer = MarkdownWriter() if fmt == "markdown" else HtmlWriter(image_budget, outputs or {})
    head = writer.header(session, messages, running=running, now=now)
    parts = [head]
    size = len(head.encode())
    if not messages:
        parts.append(writer.note("No messages yet."))
    for i, message in enumerate(messages):
        chunk = writer.message(message)
        size += len(chunk.encode())
        if size > max_bytes:
            left = len(messages) - i
            parts.append(writer.note(f"Export cut off here: {left:,} more messages left out (over the size limit)."))
            break
        parts.append(chunk)
    parts.append(writer.footer())
    extension = "md" if fmt == "markdown" else "html"
    return ExportFile(
        filename=filename(session.title, now, extension),
        media_type=writer.media_type,
        body="".join(parts).encode(),
    )


def filename(title: str | None, now: datetime, extension: str) -> str:
    """`<title as a slug>-<date>.<extension>`: ASCII letters, digits and dashes only, so any OS takes it."""
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:60].rstrip("-") or "session"
    return f"{slug}-{now:%Y-%m-%d}.{extension}"


# TS: like an interface — any class with these members fits, no "implements" needed.
class Writer(Protocol):
    """Turns the parts of a transcript into one format's text."""

    media_type: str

    def header(self, session: SessionRow, messages: list[AgentMessage], *, running: bool, now: datetime) -> str: ...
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
    if not replies:
        return None
    estimated = any(not m.usage.cost.from_provider for m in replies)
    count = f"{len(replies)} {'reply' if len(replies) == 1 else 'replies'}"
    return f"{'≈' if estimated else ''}{dollars(sum(m.usage.cost.total for m in replies))} over {count}"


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


def image_label(image: ImageContent) -> str:
    """The image's type and about how big it is."""
    kind = image.mime_type if image.mime_type in EMBEDDABLE_TYPES else "image"
    kb = len(image.data) * 3 // 4 // 1024
    return f"{kind}, {f'{kb:,} KB' if kb else 'under 1 KB'}"


def file_label(block: FileContent) -> str:
    """A shown file's name, type and size."""
    kb = block.size // 1024
    return f"{block.name}, {block.mime_type}, {f'{kb:,} KB' if kb else 'under 1 KB'}"


def mention_label(block: MentionContent) -> str:
    """An `@` mention (ADR-064) as a short note: what was mentioned, never the attached text."""
    return f"Mentioned {block.kind}: {block.name}"


def shown_images(messages: list[AgentMessage]) -> list[str]:
    """The ids of the image outputs the transcript shows, whose bytes the HTML export embeds (ADR-056)."""
    return [
        block.id
        for m in messages
        if isinstance(m, ToolResultMessage)
        for block in m.content
        if isinstance(block, FileContent) and block.preview == "image"
    ]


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

    def header(self, session: SessionRow, messages: list[AgentMessage], *, running: bool, now: datetime) -> str:
        """Title, model, times, cost and system prompt."""
        out = [f"# {session.title or 'Untitled session'}\n\n"]
        out.append(f"- **Model:** {session.model} ({session.provider})\n")
        out.append(f"- **Created:** {when(int(session.created_at.timestamp() * 1000))}\n")
        out.append(f"- **Exported:** {now:%Y-%m-%d %H:%M} UTC\n")
        if cost := total_cost(messages):
            out.append(f"- **Cost:** {cost}\n")
        if running:
            out.append(
                "\n> **Note:** this session was still running when exported; the reply in progress is not in it.\n"
            )
        out.append(f"\n## System prompt\n\n{fenced(session.system_prompt)}\n---\n\n")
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
            case TaskResultMessage():
                text, cut = clip(message.text)
                task = f"{message.task_id} ({message.kind}) {message.status}"
                head = f"### Background task {task} · {when(message.timestamp)}"
                return f"{head}\n\n{fenced(message.label)}\n{fenced(text)}" + (f"\n*{cut}*\n" if cut else "") + "\n"
            case PlaybookStepMessage():
                return f"### User · {when(message.timestamp)}\n\n{step_note(message)}\n\n"

    def content(self, content: str | list[UserContent], *, tool: bool = False) -> str:
        """Text blocks as they are (tool output fenced and cut), each image as a note."""
        out = []
        for block in as_blocks(content):
            if isinstance(block, ImageContent):
                out.append(f"*[Image: {image_label(block)}, not included in Markdown]*\n\n")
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

    def __init__(self, image_budget: int, outputs: Mapping[str, bytes]) -> None:
        """`outputs`: the saved bytes of shown images, by output id; a shown file missing from it is a note."""
        self.image_budget = image_budget
        self.outputs = outputs

    def header(self, session: SessionRow, messages: list[AgentMessage], *, running: bool, now: datetime) -> str:
        """The page's head, then title, model, times, cost and system prompt."""
        title = esc(session.title or "Untitled session")
        out = [
            '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">',
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f'<meta name="referrer" content="no-referrer"><title>{title}</title><style>{STYLE}</style></head>',
            f"<body><main><h1>{title}</h1><dl>",
            f"<dt>Model</dt><dd>{esc(session.model)} ({esc(session.provider)})</dd>",
            f"<dt>Created</dt><dd>{when(int(session.created_at.timestamp() * 1000))}</dd>",
            f"<dt>Exported</dt><dd>{now:%Y-%m-%d %H:%M} UTC</dd>",
        ]
        if cost := total_cost(messages):
            out.append(f"<dt>Cost</dt><dd>{esc(cost)}</dd>")
        out.append("</dl>")
        if running:
            out.append(
                '<p class="banner">This session was still running when exported; '
                "the reply in progress is not in it.</p>"
            )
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

    def file(self, block: FileContent) -> str:
        """A shown image embedded like any image (the type was sniffed when saved); any other file as a note."""
        data = self.outputs.get(block.id)
        if block.preview == "image" and data is not None:
            return self.image(ImageContent(data=base64.b64encode(data).decode("ascii"), mime_type=block.mime_type))
        return f'<p class="note">File shown to the user: {esc(file_label(block))}, not included in the export.</p>'

    def image(self, image: ImageContent) -> str:
        """The image as a `data:` URL, or a note when its type or data is unsafe or the budget is spent."""
        if image.mime_type not in EMBEDDABLE_TYPES or not BASE64.fullmatch(image.data):
            return '<p class="note">Image not embedded: not a supported image.</p>'
        if len(image.data) > self.image_budget:
            return (
                f'<p class="note">Image not embedded ({esc(image_label(image))}): over the export\'s image limit.</p>'
            )
        self.image_budget -= len(image.data)
        return f'<img alt="Image" src="data:{image.mime_type};base64,{image.data}">'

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
