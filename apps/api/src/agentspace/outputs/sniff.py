"""What an output is, judged by its bytes (ADR-056 §4): its MIME type and how the chat may preview it."""

import codecs
import re
from pathlib import PurePosixPath

from agentspace.ai.images import sniff_image
from agentspace.ai.messages import OutputPreview

# How far into a text file to look for the root element of SVG or HTML.
HEAD_BYTES = 4096
# Text types picked by extension once the bytes are known to be text; the rest is text/plain.
TEXT_TYPES = {".csv": "text/csv", ".md": "text/markdown", ".markdown": "text/markdown", ".json": "application/json"}
# An XML prolog, doctype, comments and whitespace may come before an SVG's root element.
SVG_ROOT = re.compile(rb"^(?:\s|<\?xml[^>]*>|<!--.*?-->|<!DOCTYPE[^>]*>)*<svg[\s>]", re.IGNORECASE | re.DOTALL)
HTML_START = re.compile(rb"^(?:\s|<!--.*?-->)*<(?:!doctype\s+html|html)[\s>]", re.IGNORECASE | re.DOTALL)


def sniff_output(data: bytes, name: str, *, whole: bool = True) -> tuple[str, OutputPreview]:
    """The MIME type and preview of a file; the name only picks among text types, so it can't make bytes renderable.

    `whole=False`: `data` is only the file's start (a file sent a piece at a time), which may end mid-character.
    """
    if mime := sniff_image(data):  # TS: `:=` assigns and tests at once, like `if ((mime = sniff(data)))`
        return mime, "image"
    if data.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    head = data[:HEAD_BYTES].removeprefix(b"\xef\xbb\xbf")
    if b"\0" in head or not is_utf8(data, whole=whole):
        return "application/octet-stream", "none"
    if SVG_ROOT.match(head):
        return "image/svg+xml", "svg"
    if HTML_START.match(head):
        return "text/html", "html"
    return TEXT_TYPES.get(PurePosixPath(name).suffix.lower(), "text/plain"), "text"


def is_utf8(data: bytes, *, whole: bool = True) -> bool:
    """Whether the bytes decode as UTF-8; with `whole=False`, a character cut off at the end still counts."""
    try:
        # An incremental decoder told more may follow keeps a cut-off character for later instead of failing on it.
        codecs.getincrementaldecoder("utf-8")().decode(data, final=whole)
    except UnicodeDecodeError:
        return False
    return True
