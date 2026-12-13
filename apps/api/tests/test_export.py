"""Session export (ADR-043): the route, and what the Markdown and HTML files hold, cut and escape."""

import base64
import html
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pg
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient

from agentspace.agent.messages import AgentMessage, CompactionSummaryMessage, NoticeMessage
from agentspace.ai.messages import (
    AssistantMessage,
    Cost,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from agentspace.ai.providers.fake import FakeProvider, text_reply
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.session.export import MAX_TOOL_CHARS, ExportFormat, export_session
from agentspace.session.models import SessionRow


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


def test_a_session_downloads_as_a_markdown_file_named_after_its_title(client: TestClient, fake: FakeProvider) -> None:
    fake.replies = [text_reply("Paris.")]
    session_id = client.post("/sessions", json={}).json()["id"]
    client.post(f"/sessions/{session_id}/messages", json={"content": "Capital of France?"})

    response = client.get(f"/sessions/{session_id}/export", params={"format": "markdown"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="capital-of-france-') and disposition.endswith('.md"')
    assert "Capital of France?" in response.text and "Paris." in response.text


def test_mid_run_the_file_has_what_is_saved_and_says_the_reply_in_progress_is_not_in_it(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.replies = [text_reply("First answer.")]
    session_id = client.post("/sessions", json={}).json()["id"]
    client.post(f"/sessions/{session_id}/messages", json={"content": "First question"})
    pg.mark_running(session_id)

    text = client.get(f"/sessions/{session_id}/export").text

    assert "First answer." in text
    assert "still running" in text


def test_an_empty_session_exports_a_file_that_says_so(client: TestClient) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    response = client.get(f"/sessions/{session_id}/export", params={"format": "html"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'filename="session-' in response.headers["content-disposition"]
    assert "No messages yet" in response.text


def test_an_unknown_format_is_refused(client: TestClient) -> None:
    session_id = client.post("/sessions", json={}).json()["id"]
    assert client.get(f"/sessions/{session_id}/export", params={"format": "pdf"}).status_code == 422


# The renderer itself: a pure function, so these build transcripts in memory.

NOW = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


def session(title: str | None = "Test") -> SessionRow:
    """A session row that is never saved."""
    return SessionRow(
        user_id="u", title=title, provider="openrouter", model="some/model", system_prompt="Be brief.", tools=[]
    )


def reply(*blocks: TextContent | ThinkingContent | ToolCall, cost: float = 0.0, **fields: Any) -> AssistantMessage:
    """An assistant reply made of these blocks, costing `cost` dollars as billed."""
    usage = Usage(cost=Cost(total=cost, from_provider=True))
    return AssistantMessage(content=list(blocks), provider="openrouter", model="some/model", usage=usage, **fields)


def result(call_id: str, text: str, **fields: Any) -> ToolResultMessage:
    """A tool result holding `text`."""
    return ToolResultMessage(tool_call_id=call_id, tool_name="bash", content=[TextContent(text=text)], **fields)


def render(messages: list[AgentMessage], fmt: ExportFormat, **kwargs: Any) -> str:
    """The exported file's text."""
    return export_session(session(), messages, fmt, running=False, now=NOW, **kwargs).body.decode()


def readable(messages: list[AgentMessage], fmt: ExportFormat) -> str:
    """The exported file's text as a reader sees it: HTML entities turned back into characters."""
    return html.unescape(render(messages, fmt))


BOTH = pytest.mark.parametrize("fmt", ["markdown", "html"])


@BOTH
def test_every_kind_of_message_is_in_the_file(fmt: ExportFormat) -> None:
    text = readable(
        [
            UserMessage(content="List files"),
            reply(
                ThinkingContent(thinking="I should run ls"), ToolCall(id="c1", name="bash", arguments={"command": "ls"})
            ),
            result("c1", "notes.md"),
            CompactionSummaryMessage(summary="They listed files.", kept=0, tokens_before=900),
            NoticeMessage(text="Switched model from a to b"),
            reply(TextContent(text="Done."), cost=0.0125),
        ],
        fmt,
    )
    for expected in [
        "Be brief.",
        "List files",
        "I should run ls",
        '"command": "ls"',
        "notes.md",
        "They listed files.",
        "Switched model from a to b",
        "Done.",
        "$0.0125",
    ]:
        assert expected in text, expected


@BOTH
def test_denied_and_failed_tool_calls_say_so(fmt: ExportFormat) -> None:
    approval = {"approval": {"outcome": "deny", "note": "not on prod"}}
    text = render(
        [
            reply(ToolCall(id="c1", name="bash", arguments={"command": "rm -rf /"})),
            result("c1", "The user denied this call", is_error=True, details=approval),
            reply(stop_reason="error", error_message="Provider timed out"),
        ],
        fmt,
    )
    assert "Denied by you" in text and "not on prod" in text
    assert "Provider timed out" in text


@BOTH
def test_huge_tool_output_is_cut_and_says_how_much(fmt: ExportFormat) -> None:
    text = render([result("c1", "x" * (MAX_TOOL_CHARS + 5000))], fmt)
    assert "x" * MAX_TOOL_CHARS in text and "x" * (MAX_TOOL_CHARS + 1) not in text
    assert "5,000 more characters cut" in text


def test_markdown_replaces_images_with_a_note_and_html_embeds_them() -> None:
    message = UserMessage(content=[TextContent(text="See"), ImageContent(data=PNG, mime_type="image/png")])
    markdown = render([message], "markdown")
    assert PNG not in markdown and "[Image: image/png, under 1 KB" in markdown
    assert f'src="data:image/png;base64,{PNG}"' in render([message], "html")


def test_html_stops_embedding_images_past_the_budget() -> None:
    image = ImageContent(data=PNG, mime_type="image/png")
    text = render([UserMessage(content=[image, image])], "html", image_budget=len(PNG) + 1)
    assert text.count("data:image/png") == 1 and "over the export's image limit" in text


def test_an_image_with_a_crafted_type_or_data_is_not_embedded() -> None:
    bad_type = ImageContent(data=PNG, mime_type='image/png" onerror="alert(1)')
    bad_data = ImageContent(data='AAAA" onerror="alert(1)', mime_type="image/png")
    text = render([UserMessage(content=[bad_type, bad_data])], "html")
    assert 'onerror="' not in text and "<img" not in text
    assert text.count("Image not embedded") == 2


def test_html_escapes_every_piece_of_content_and_runs_no_script() -> None:
    evil = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    text = export_session(
        session(title=evil),
        [
            UserMessage(content=evil),
            reply(
                TextContent(text=evil),
                ThinkingContent(thinking=evil),
                ToolCall(id="c1", name=evil, arguments={"a": evil}),
            ),
            ToolResultMessage(tool_call_id="c1", tool_name=evil, content=[TextContent(text=evil)]),
            CompactionSummaryMessage(summary=evil, kept=0, tokens_before=1),
            NoticeMessage(text=evil),
        ],
        "html",
        running=False,
        now=NOW,
    ).body.decode()
    assert "<script" not in text.lower() and "<img" not in text
    assert "&lt;script&gt;" in text
    assert "default-src 'none'" in text


def test_markdown_fences_hold_output_that_contains_backticks() -> None:
    text = render([result("c1", "before\n```\n# not a heading\n````")], "markdown")
    assert "`````\nbefore" in text


def test_the_file_stops_at_the_size_limit_and_says_how_many_messages_were_left_out() -> None:
    messages: list[AgentMessage] = [UserMessage(content="y" * 1000) for _ in range(10)]
    text = render(messages, "markdown", max_bytes=3500)
    assert text.count("y" * 1000) == 3
    assert "7 more messages left out" in text


def test_the_filename_is_a_safe_slug_of_the_title() -> None:
    def name(title: str | None) -> str:
        return export_session(session(title), [], "html", running=False, now=NOW).filename

    assert name("Fix the `build`: ça marche?") == "fix-the-build-a-marche-2026-12-14.html"
    assert name("../../etc/passwd") == "etc-passwd-2026-12-14.html"
    assert name("日本語") == "session-2026-12-14.html"
    assert name(None) == "session-2026-12-14.html"
    assert len(name("a" * 500)) <= 60 + len("-2026-12-14.html")
