"""Big transfers (ADR-086): file downloads, shown files and exports go out a piece at a time as they are read, and one
server sends only so many at once.

The test client hands over each piece the app sends (`iter_raw`), so these tests see how a body is cut up, and a
stream they stop reading holds its transfer open, as a slow browser does.
"""

import os
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fakes import use_fakes
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from pg import db_rows
from test_long_chats import new_chat, reply, user
from test_outputs import file_block, show

from agentspace.ai.providers.fake import FakeProvider
from agentspace.api.transfers import ClosingStreamingResponse, Transfers
from agentspace.blobs import CHUNK_BYTES, BlobGoneError
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.session.export import EXPORT_BATCH
from agentspace.workspace import PIECE_BYTES

MIB = 1024 * 1024


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


def workspace_file(client: TestClient, tmp_path: Path, size: int) -> tuple[str, bytes]:
    """A new chat whose workspace holds `big.bin`, `size` random bytes; the URL that downloads it, and the bytes."""
    session_id = client.post("/sessions", json={}).json()["id"]
    folder = tmp_path / "workspaces" / session_id
    folder.mkdir(parents=True)
    data = os.urandom(size)
    (folder / "big.bin").write_bytes(data)
    return f"/sessions/{session_id}/files/content?path=big.bin&download=true", data


def pieces_of(client: TestClient, url: str) -> tuple[Mapping[str, str], list[bytes]]:
    """A 200's headers, and its body as the pieces the app sent it in."""
    with client.stream("GET", url) as response:
        assert response.status_code == 200, response.read()
        return response.headers, list(response.iter_raw())


def test_a_workspace_file_is_sent_a_piece_at_a_time(client: TestClient, tmp_path: Path) -> None:
    url, data = workspace_file(client, tmp_path, 3 * MIB)

    headers, pieces = pieces_of(client, url)

    assert b"".join(pieces) == data
    assert len(pieces) > 1 and max(map(len, pieces)) <= PIECE_BYTES
    # Known before the first byte, so the browser shows progress and can tell a download cut short.
    assert headers["content-length"] == str(len(data))
    assert headers["x-file-size"] == str(len(data)) and headers["x-file-preview"] == "none"


def test_a_shown_file_kept_in_its_row_is_read_a_slice_at_a_time(
    client: TestClient, fake: FakeProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agentspace.blobs.SLICE_BYTES", MIB)
    data = os.urandom(3 * MIB)
    block = file_block(show(client, fake, tmp_path, {"big.bin": data}, "big.bin"))

    headers, pieces = pieces_of(client, f"/outputs/{block['id']}")

    assert b"".join(pieces) == data and headers["content-length"] == str(len(data))
    assert len(pieces) > 1 and max(map(len, pieces)) <= CHUNK_BYTES


def test_a_shown_file_deleted_while_it_is_sent_is_cut_short(
    client: TestClient, fake: FakeProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agentspace.blobs.SLICE_BYTES", MIB)
    data = os.urandom(3 * MIB)
    block = file_block(show(client, fake, tmp_path, {"big.bin": data}, "big.bin"))
    received: list[bytes] = []

    with pytest.raises(BlobGoneError), client.stream("GET", f"/outputs/{block['id']}") as response:
        for piece in response.iter_raw():
            if not received:
                db_rows("DELETE FROM output_files")
            received.append(piece)

    # Shorter than its Content-Length: the browser sees a failed download, never a whole-looking file.
    assert 0 < len(b"".join(received)) < len(data)


def test_an_export_is_sent_while_it_is_written(client: TestClient) -> None:
    turns = 2 * EXPORT_BATCH + 50
    session_id = new_chat(client, [m for n in range(turns) for m in (user(f"question {n}"), reply(f"answer {n}"))])

    headers, pieces = pieces_of(client, f"/sessions/{session_id}/export?format=markdown")

    text = b"".join(pieces).decode()
    assert "question 0" in text and f"answer {turns - 1}" in text
    assert headers["content-disposition"].startswith("attachment;")
    # A batch of messages at a time, never the whole file at once.
    assert len(pieces) > 2 * turns / EXPORT_BATCH


def test_past_the_limit_a_download_waits_briefly_then_is_told_to_try_again(client: TestClient, tmp_path: Path) -> None:
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.transfers = Transfers(1, wait=1.0)
    url, data = workspace_file(client, tmp_path, 2 * MIB)

    with client.stream("GET", url) as first:
        pieces = first.iter_raw()
        received = [next(pieces)]  # under way, and not read on: it holds the one slot, as a slow browser would

        refused = client.get(url)
        assert refused.status_code == 503
        assert refused.headers["retry-after"] == "3"
        assert refused.json()["detail"] == {
            "code": "busy",
            "message": "The server is busy sending other files. Try again in 3 s.",
            "retry_after": 3,
        }
        # One that arrives while the first is ending waits for its slot instead of being refused.
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(client.get, url)
            time.sleep(0.1)
            received.extend(pieces)
            assert waiting.result().status_code == 200
    assert b"".join(received) == data


def test_a_download_the_browser_leaves_frees_its_slot(client: TestClient, tmp_path: Path) -> None:
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.transfers = Transfers(1, wait=0.2)
    url, _ = workspace_file(client, tmp_path, 8 * MIB)

    # Closed after one piece, as a browser does when its tab closes.
    with client.stream("GET", url) as left:
        pieces = left.iter_raw()
        next(pieces)

    assert client.get(url).status_code == 200


def test_a_streamed_body_is_closed_as_soon_as_the_browser_leaves() -> None:
    closed: list[bool] = []
    app = FastAPI()

    async def endless() -> AsyncIterator[bytes]:
        """Pieces until it is closed; notes when that happens."""
        try:
            while True:
                yield b"x" * 1024
        finally:
            closed.append(True)

    @app.get("/")
    async def stream() -> Response:
        return ClosingStreamingResponse(endless())

    with TestClient(app) as client:
        with client.stream("GET", "/") as response:
            pieces = response.iter_raw()  # kept: dropping it would close the stream on the spot
            next(pieces)
            assert closed == []
        # At once, not whenever the garbage collector gets to it: the file or sandbox stream it reads is let go.
        assert closed == [True]
