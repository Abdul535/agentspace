"""Turns a web page's HTML into Markdown for the model (ADR-045), after opencode's `tool/html-markdown.ts`.

opencode writes its own streaming converter on htmlparser2; we parse with BeautifulSoup and let `markdownify`
write the Markdown. Parts a reader never sees (scripts, styles, frames, forms) are dropped first, and relative
links are made absolute against the page's own URL so the model can fetch them next.
"""

import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from markdownify import MarkdownConverter

# Tags whose content is code, layout or chrome rather than text a reader sees.
DROPPED_TAGS = ("script", "style", "noscript", "iframe", "object", "embed", "template", "svg", "canvas", "form")

# Three or more blank lines collapse to one: removed tags leave many behind.
BLANK_RUNS = re.compile(r"\n{3,}")


def page_title(soup: BeautifulSoup) -> str | None:
    """The page's `<title>`, trimmed; None when it has none."""
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    return title or None


def html_to_markdown(html: str, *, base_url: str) -> str:
    """Markdown for `html`, links resolved against `base_url`. Never raises on broken HTML; CPU-bound, so callers
    with large pages run it on a worker thread."""
    return parse_page(html, base_url=base_url)[0]


def parse_page(html: str, *, base_url: str) -> tuple[str, str | None]:
    """The page as Markdown, and its title."""
    # `html.parser` is Python's own, so there's no C library to install; it copes with unclosed tags.
    soup = BeautifulSoup(html, "html.parser")
    title = page_title(soup)
    for tag in soup.find_all(DROPPED_TAGS):
        tag.decompose()
    if soup.head:
        soup.head.decompose()  # the title is kept above; the rest is metadata
    for link in soup.find_all("a", href=True):
        link["href"] = urljoin(base_url, str(link["href"]))
    for image in soup.find_all("img", src=True):
        image["src"] = urljoin(base_url, str(image["src"]))
    # ATX headings (`# Title`) and `-` bullets, the style models read and write most.
    markdown = MarkdownConverter(heading_style="ATX", bullets="-").convert_soup(soup)
    return BLANK_RUNS.sub("\n\n", markdown).strip() + "\n", title
