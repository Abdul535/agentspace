"""Multimodal output (ADR-056): `show_file` copies a workspace file into an output, served safely to its owner."""

import asyncio
import base64
import io
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pg
import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from pg import db_rows
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_sandboxes import FakeSandboxes, Statuses, workspace_on

from agentspace.agent.tool import ToolContext, ToolError
from agentspace.ai.messages import FileContent, TextContent, ToolCall, ToolResultMessage
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.ai.providers.openai_compat import to_wire_messages
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.outputs.store import OutputLimitError, OutputStore, owned_output
from agentspace.session.db import create_engine, session_factory
from agentspace.session.models import SessionRow
from agentspace.tools.show_file import ShowFileParams, ShowFileTool
from agentspace.workspace.sandbox import Box

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


def png(width: int = 4, height: int = 3) -> bytes:
    """A small real PNG."""
    out = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(out, "PNG")
    return out.getvalue()


def show(client: TestClient, fake: FakeProvider, tmp_path: Path, files: dict[str, bytes], path: str) -> dict[str, Any]:
    """Put `files` in a new session's workspace, have the model call `show_file(path)`, and return the tool result."""
    session_id = client.post("/sessions", json={}).json()["id"]
    folder = tmp_path / "workspaces" / session_id
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    fake.replies = [tool_reply(ToolCall(id="c1", name="show_file", arguments={"path": path})), text_reply("There.")]
    client.post(f"/sessions/{session_id}/messages", json={"content": "Show me"})
    messages = client.get(f"/sessions/{session_id}").json()["messages"]
    result = next(m for m in messages if m["role"] == "tool_result")
    return result | {"session_id": session_id}


def file_block(result: dict[str, Any]) -> dict[str, Any]:
    """The result's one file block."""
    [block] = [b for b in result["content"] if b["type"] == "file"]
    return block


def test_a_shown_image_is_a_file_block_the_user_can_download(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    data = png()
    result = show(client, fake, tmp_path, {"charts/sales.png": data}, "charts/sales.png")

    assert result["is_error"] is False
    block = file_block(result)
    assert block["name"] == "sales.png"
    assert block["mime_type"] == "image/png"
    assert block["size"] == len(data)
    assert block["preview"] == "image"
    # The model is told in words what the user now sees; the bytes never go back to it.
    text = "".join(b["text"] for b in result["content"] if b["type"] == "text")
    assert text.startswith("Shown to the user: sales.png (image/png")

    response = client.get(f"/outputs/{block['id']}")
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"].startswith("sandbox")
    assert response.headers["content-disposition"].startswith('attachment; filename="sales.png"')
    assert response.headers["cache-control"] == "no-store"


def error_text(result: dict[str, Any]) -> str:
    """The text of a failed tool result."""
    assert result["is_error"] is True
    return "".join(b["text"] for b in result["content"] if b["type"] == "text")


def test_another_users_output_is_a_404_like_a_missing_one(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL)
    app = create_app(settings)
    fake = FakeProvider([])
    use_fakes(app, provider=fake)
    with TestClient(app) as signed_in:
        app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
        signed_in.headers.update(ALICE)
        block = file_block(show(signed_in, fake, tmp_path, {"a.png": png()}, "a.png"))

        assert signed_in.get(f"/outputs/{block['id']}").status_code == 200
        theirs = signed_in.get(f"/outputs/{block['id']}", headers=BOB)
        missing = signed_in.get(f"/outputs/{'0' * 32}", headers=BOB)
        assert theirs.status_code == missing.status_code == 404
        assert theirs.json() == missing.json()


def test_a_path_outside_the_workspace_is_refused_and_nothing_is_saved(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    (tmp_path / "secret.txt").write_text("server secret")
    result = show(client, fake, tmp_path, {}, "../../secret.txt")

    assert "outside the workspace" in error_text(result)
    assert db_rows("SELECT count(*) FROM output_files") == [(0,)]


def test_a_file_over_the_limit_is_refused_from_its_size(
    client: TestClient, fake: FakeProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sparse file: 2 GB on paper, nothing on disk; reading it whole would take the server down.
    session_id = client.post("/sessions", json={}).json()["id"]
    folder = tmp_path / "workspaces" / session_id
    folder.mkdir(parents=True)
    with open(folder / "huge.bin", "wb") as f:
        f.truncate(2 * 1024**3)
    reads: list[int] = []
    real_read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(1) or real_read(self))
    fake.replies = [tool_reply(ToolCall(id="c1", name="show_file", arguments={"path": "huge.bin"})), text_reply("")]
    client.post(f"/sessions/{session_id}/messages", json={"content": "Show me"})
    result = next(m for m in client.get(f"/sessions/{session_id}").json()["messages"] if m["role"] == "tool_result")

    assert "huge.bin is 2048.0 MB; the limit is 25.0 MB" in error_text(result)
    assert reads == []


def test_an_empty_or_missing_file_is_refused(client: TestClient, fake: FakeProvider, tmp_path: Path) -> None:
    assert "nothing to show" in error_text(show(client, fake, tmp_path, {"empty.txt": b""}, "empty.txt"))
    assert "File not found: gone.png" in error_text(show(client, fake, tmp_path, {}, "gone.png"))


def test_the_output_keeps_the_bytes_it_had_when_the_file_changes_or_goes(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    result = show(client, fake, tmp_path, {"report.md": b"# First"}, "report.md")
    folder = tmp_path / "workspaces" / result["session_id"]
    (folder / "report.md").write_text("# Second")
    first = client.get(f"/outputs/{file_block(result)['id']}")
    (folder / "report.md").unlink()
    again = client.get(f"/outputs/{file_block(result)['id']}")

    assert first.content == again.content == b"# First"
    assert file_block(result)["mime_type"] == "text/markdown"
    assert file_block(result)["preview"] == "text"


def test_an_output_that_no_longer_exists_is_a_404_that_says_so(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    block = file_block(show(client, fake, tmp_path, {"a.png": png()}, "a.png"))
    db_rows("DELETE FROM output_files")

    response = client.get(f"/outputs/{block['id']}")
    assert response.status_code == 404
    assert response.json()["detail"] == "This file no longer exists."


EVIL_SVG = (
    b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(2)</script></svg>'
)
EVIL_HTML = b"<!DOCTYPE html><html><body><script>fetch('/api/sessions')</script></body></html>"


@pytest.mark.parametrize(
    ("name", "data", "mime_type", "preview"),
    [
        ("evil.svg", EVIL_SVG, "image/svg+xml", "svg"),
        ("evil.html", EVIL_HTML, "text/html", "html"),
        # The name says text, the bytes say HTML: the bytes win, so it is still sandboxed.
        ("innocent.txt", EVIL_HTML, "text/html", "html"),
    ],
)
def test_svg_and_html_are_typed_from_their_bytes_and_served_sandboxed_as_downloads(
    client: TestClient, fake: FakeProvider, tmp_path: Path, name: str, data: bytes, mime_type: str, preview: str
) -> None:
    block = file_block(show(client, fake, tmp_path, {name: data}, name))
    assert (block["mime_type"], block["preview"]) == (mime_type, preview)

    response = client.get(f"/outputs/{block['id']}")
    assert response.headers["content-type"].startswith(mime_type)
    assert response.headers["content-disposition"].startswith("attachment;")
    csp = response.headers["content-security-policy"]
    assert csp.split(";")[0] == "sandbox" and "default-src 'none'" in csp and "script" not in csp
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    ("name", "data", "mime_type", "preview"),
    [
        # A zip called .png: no preview, and served as bytes, not as an image the browser would try to decode.
        ("chart.png", b"PK\x03\x04" + bytes(range(256)), "application/octet-stream", "none"),
        # A PNG called .txt is shown as the image it is.
        ("notes.txt", png(), "image/png", "image"),
        ("deck.pdf", b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj", "application/pdf", "pdf"),
        ("data.csv", b"month,sales\njan,3\n", "text/csv", "text"),
        # Latin-1 text isn't UTF-8, so it is download-only rather than shown garbled.
        ("old.txt", "café".encode("latin-1"), "application/octet-stream", "none"),
    ],
)
def test_the_type_comes_from_the_bytes_not_the_extension(
    client: TestClient, fake: FakeProvider, tmp_path: Path, name: str, data: bytes, mime_type: str, preview: str
) -> None:
    block = file_block(show(client, fake, tmp_path, {name: data}, name))
    assert (block["mime_type"], block["preview"]) == (mime_type, preview)
    assert client.get(f"/outputs/{block['id']}").headers["content-type"].startswith(mime_type)


def test_a_name_that_could_break_the_header_is_made_safe(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    name = 'q3 "final"é.png'
    block = file_block(show(client, fake, tmp_path, {name: png()}, name))

    disposition = client.get(f"/outputs/{block['id']}").headers["content-disposition"]
    assert disposition == "attachment; filename=\"q3 _final__.png\"; filename*=UTF-8''q3%20%22final%22%C3%A9.png"


# --- The tool and the store, without the HTTP layer ---


@pytest.fixture
async def db_factory(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions on this test's database, with one session `s1` of the local user saved."""
    engine = create_engine(database_url)
    factory = session_factory(engine)
    async with factory() as db:
        # The migrations already made the local user (ADR-025).
        db.add(SessionRow(id="s1", user_id="local", provider="fake", model="fake", system_prompt="", tools=[]))
        await db.commit()
    yield factory
    await engine.dispose()


@pytest.mark.anyio
async def test_two_parallel_saves_cannot_both_squeeze_under_the_sessions_cap(
    db_factory: async_sessionmaker[AsyncSession], database_url: str
) -> None:
    # Each save waits after reading the total, so without the lock both would read 0 and both would fit.
    store = OutputStore(db_factory, max_session_bytes=1500, after_sum=lambda: asyncio.sleep(0.2))
    saves = [store.save(session_id="s1", user_id="local", path=f"{n}.txt", data=b"x" * 1000) for n in "ab"]

    results = await asyncio.gather(*saves, return_exceptions=True)

    assert sorted(type(r).__name__ for r in results) == ["FileContent", "OutputLimitError"]
    [error] = [r for r in results if isinstance(r, OutputLimitError)]
    assert "would pass 0.0 MB" in str(error)
    assert await pg._run(database_url, "SELECT count(*), sum(size) FROM output_files") == [(1, 1000)]


@pytest.mark.anyio
async def test_a_sleeping_sandbox_is_woken_to_read_the_file_and_never_to_serve_it(
    db_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    vendor, statuses = FakeSandboxes(), Statuses()
    ws = workspace_on(vendor, statuses, tmp_path, [])
    (tmp_path / "chart.png").write_bytes(png())
    vendor._add("n", {}, running=False)  # the session's sandbox exists and is asleep
    tool = ShowFileTool(OutputStore(db_factory), session_id="s1", user_id="local")

    result = await tool.execute(ShowFileParams(path="chart.png"), ToolContext(workspace=ws))

    assert vendor.starts == 1
    assert [s for s, _ in statuses.seen] == ["starting", "ready"]
    block = result.content[1]
    assert isinstance(block, FileContent) and block.preview == "image"
    # Serving reads the copy: the sandbox can sleep (or be gone) and the file still downloads.
    vendor.running["n"] = False
    async with db_factory() as db:
        row = await owned_output(db, "local", block.id)
    assert row is not None and row.data == png()
    assert vendor.starts == 1


@pytest.mark.anyio
async def test_a_sandbox_that_cannot_wake_is_a_tool_error_and_saves_nothing(
    db_factory: async_sessionmaker[AsyncSession], tmp_path: Path, database_url: str
) -> None:
    vendor, statuses = FakeSandboxes(), Statuses()
    ws = workspace_on(vendor, statuses, tmp_path, [])
    vendor._add("n", {}, running=False)

    async def broken_start(name: str) -> Box:
        raise ToolError("The sandbox failed (start): DaytonaError. Try again.")

    vendor.start = broken_start
    tool = ShowFileTool(OutputStore(db_factory), session_id="s1", user_id="local")

    with pytest.raises(ToolError, match="The sandbox failed"):
        await tool.execute(ShowFileParams(path="chart.png"), ToolContext(workspace=ws))
    assert statuses.seen[-1][0] == "failed"
    assert await pg._run(database_url, "SELECT count(*) FROM output_files") == [(0,)]


# --- What else meets a file block: the model, a branch, the export ---


def test_the_model_gets_the_note_but_never_the_file_block() -> None:
    block = FileContent(id="o1", name="chart.png", mime_type="image/png", size=3, preview="image")
    note = TextContent(text="Shown to the user: chart.png (image/png, 3 bytes).")
    result = ToolResultMessage(tool_call_id="c1", tool_name="show_file", content=[note, block])

    wire = to_wire_messages("", [result], provider="openrouter", model="m")

    assert wire == [{"role": "tool", "tool_call_id": "c1", "content": note.text}]


def test_a_branch_still_downloads_the_outputs_of_the_messages_it_copied(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    result = show(client, fake, tmp_path, {"a.png": png()}, "a.png")
    branch = client.post(f"/sessions/{result['session_id']}/branches", json={"keep": 4}).json()

    messages = client.get(f"/sessions/{branch['id']}").json()["messages"]
    copied = next(m for m in messages if m["role"] == "tool_result")
    assert client.get(f"/outputs/{file_block(copied)['id']}").content == png()


def test_the_export_notes_outputs_in_markdown_and_embeds_shown_images_in_html(
    client: TestClient, fake: FakeProvider, tmp_path: Path
) -> None:
    session_id = show(client, fake, tmp_path, {"a.png": png()}, "a.png")["session_id"]

    markdown = client.get(f"/sessions/{session_id}/export", params={"format": "markdown"}).text
    page = client.get(f"/sessions/{session_id}/export", params={"format": "html"}).text

    assert "*[File: a.png, image/png, " in markdown
    assert f'src="data:image/png;base64,{base64.b64encode(png()).decode()}"' in page
