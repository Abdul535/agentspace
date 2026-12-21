"""The files panel (ADR-058), through the HTTP API: list, read and diff a session's workspace, and wake its sandbox.

The model is scripted (`FakeProvider`) where a turn must write files; the sandbox tests use the fake vendor of
`test_sandboxes`, whose boxes are this machine.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from connection_watch import ConnectionWatch
from fakes import use_fakes
from fastapi.testclient import TestClient
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_outputs import png
from test_sandboxes import FakeSandboxes
from test_undo import app_client, bash, new_session, snapshots, turn, write

import agentspace.api.files
from agentspace.ai.providers.fake import FakeProvider
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.workspace.browse import natural_key
from agentspace.workspace.local import LocalWorkspace
from agentspace.workspace.sandbox import Box
from agentspace.workspace.sandboxes import Found, sandbox_name
from agentspace.workspace.snapshots import WorkspaceSnapshots

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    with app_client(tmp_path, fake) as client:
        yield client


def folder_of(tmp_path: Path, session_id: str) -> Path:
    """The session's local workspace folder, made."""
    folder = tmp_path / "workspaces" / session_id
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def listing(client: TestClient, session_id: str, path: str = ".") -> dict:
    """One folder, as the panel gets it."""
    response = client.get(f"/sessions/{session_id}/files", params={"path": path})
    assert response.status_code == 200, response.text
    return response.json()


def names(folder: dict) -> list[tuple[str, str]]:
    """A listing's entries as (name, kind) pairs."""
    return [(e["name"], e["kind"]) for e in folder["entries"]]


def test_a_folder_lists_folders_first_then_files_by_name_and_marks_heavy_folders(
    client: TestClient, tmp_path: Path
) -> None:
    session_id = new_session(client)
    folder = folder_of(tmp_path, session_id)
    (folder / "b.txt").write_text("b")
    (folder / "A.md").write_text("a")
    (folder / "src").mkdir()
    (folder / "src" / "app.py").write_text("print('hi')")
    (folder / "node_modules" / "left-pad").mkdir(parents=True)

    root = listing(client, session_id)

    assert root["status"] == "ready" and root["path"] == "."
    assert names(root) == [("node_modules", "dir"), ("src", "dir"), ("A.md", "file"), ("b.txt", "file")]
    assert [e["heavy"] for e in root["entries"]] == [True, False, False, False]
    assert root["total"] == 4 and root["truncated"] is False
    nested = listing(client, session_id, "src")
    assert [(e["path"], e["kind"]) for e in nested["entries"]] == [("src/app.py", "file")]


def test_names_with_numbers_sort_the_way_a_person_counts() -> None:
    """f2 comes before f10, and case doesn't split the list."""
    names = ["f10", "F1", "f100", "f2", "notes", "10", "9"]
    assert sorted(names, key=natural_key) == ["9", "10", "F1", "f2", "f10", "f100", "notes"]


def test_a_chat_with_no_workspace_yet_is_empty_not_an_error(client: TestClient) -> None:
    session_id = new_session(client)
    assert listing(client, session_id) == {
        "status": "empty",
        "message": "No files yet. Files the agent writes in this chat show up here.",
    }
    refused = client.get(f"/sessions/{session_id}/files/content", params={"path": "a.txt"})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "empty"


def test_a_huge_folder_sends_the_first_500_entries_and_counts_the_rest(client: TestClient, tmp_path: Path) -> None:
    session_id = new_session(client)
    big = folder_of(tmp_path, session_id) / "node_modules"
    big.mkdir()
    for i in range(620):
        (big / f"pkg{i:04d}").write_text("")

    folder = listing(client, session_id, "node_modules")

    assert len(folder["entries"]) == 500 and folder["total"] == 620 and folder["truncated"] is True
    assert folder["entries"][0]["name"] == "pkg0000"


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", "a/../../secret.txt", "..", "a\\..\\x", "a\0b"])
def test_a_path_outside_the_workspace_is_refused(client: TestClient, tmp_path: Path, path: str) -> None:
    session_id = new_session(client)
    folder_of(tmp_path, session_id)
    (tmp_path / "workspaces" / "secret.txt").write_text("another chat's file")

    read = client.get(f"/sessions/{session_id}/files/content", params={"path": path})
    listed = client.get(f"/sessions/{session_id}/files", params={"path": path})

    assert read.status_code == listed.status_code == 400
    assert "outside the workspace" in read.json()["detail"]


def test_a_symlink_out_of_the_workspace_is_refused(client: TestClient, tmp_path: Path) -> None:
    session_id = new_session(client)
    folder = folder_of(tmp_path, session_id)
    (tmp_path / "secret.txt").write_text("server secret")
    (folder / "link.txt").symlink_to(tmp_path / "secret.txt")
    (folder / "linkdir").symlink_to(tmp_path)

    read = client.get(f"/sessions/{session_id}/files/content", params={"path": "link.txt"})
    listed = client.get(f"/sessions/{session_id}/files", params={"path": "linkdir"})

    assert read.status_code == listed.status_code == 400
    assert "server secret" not in read.text


def test_a_text_file_is_served_like_an_output_typed_from_its_bytes(client: TestClient, tmp_path: Path) -> None:
    session_id = new_session(client)
    folder = folder_of(tmp_path, session_id)
    (folder / "src").mkdir()
    (folder / "src" / "app.py").write_text("print('hi')\n")

    response = client.get(f"/sessions/{session_id}/files/content", params={"path": "src/app.py"})

    assert response.status_code == 200 and response.text == "print('hi')\n"
    assert response.headers["x-file-preview"] == "text" and response.headers["x-file-size"] == "12"
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["content-security-policy"].startswith("sandbox")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"].startswith('attachment; filename="app.py"')


def test_an_image_and_a_binary_file_get_their_preview_kind_from_their_bytes(client: TestClient, tmp_path: Path) -> None:
    session_id = new_session(client)
    folder = folder_of(tmp_path, session_id)
    (folder / "chart.png").write_bytes(png())
    (folder / "data.bin").write_bytes(b"\x00\x01\x02binary")
    # An HTML file is never served as a page: its bytes say HTML, and it still downloads, sandboxed.
    (folder / "page.txt").write_text("<!doctype html><script>alert(1)</script>")

    def head(path: str) -> tuple[str, str]:
        response = client.get(f"/sessions/{session_id}/files/content", params={"path": path})
        assert response.status_code == 200, response.text
        return response.headers["x-file-preview"], response.headers["content-type"]

    assert head("chart.png") == ("image", "image/png")
    assert head("data.bin") == ("none", "application/octet-stream")
    assert head("page.txt")[0] == "html"


def test_a_missing_file_is_404_and_a_folder_is_not_a_file(client: TestClient, tmp_path: Path) -> None:
    session_id = new_session(client)
    (folder_of(tmp_path, session_id) / "src").mkdir()

    missing = client.get(f"/sessions/{session_id}/files/content", params={"path": "gone.txt"})
    folder = client.get(f"/sessions/{session_id}/files/content", params={"path": "src"})
    missing_folder = client.get(f"/sessions/{session_id}/files", params={"path": "nope"})

    assert missing.status_code == missing_folder.status_code == 404
    assert missing.json()["detail"] == "File not found: gone.txt"
    assert folder.status_code == 422


def test_a_file_over_the_preview_cap_is_refused_with_its_size_but_still_downloads(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agentspace.api.files, "MAX_PREVIEW_BYTES", 100)
    monkeypatch.setattr(agentspace.api.files, "MAX_DOWNLOAD_BYTES", 1000)
    session_id = new_session(client)
    folder = folder_of(tmp_path, session_id)
    (folder / "big.log").write_text("x" * 500)
    (folder / "huge.log").write_text("x" * 5000)

    preview = client.get(f"/sessions/{session_id}/files/content", params={"path": "big.log"})
    download = client.get(f"/sessions/{session_id}/files/content", params={"path": "big.log", "download": True})
    too_huge = client.get(f"/sessions/{session_id}/files/content", params={"path": "huge.log", "download": True})

    assert preview.status_code == 413 and preview.json()["detail"]["size"] == 500
    assert download.status_code == 200 and len(download.content) == 500
    assert too_huge.status_code == 413 and too_huge.json()["detail"]["size"] == 5000


def test_another_users_session_is_a_404_on_every_route(tmp_path: Path, fake: FakeProvider) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
        client.headers.update(ALICE)
        session_id = client.post("/sessions", json={}).json()["id"]
        (folder_of(tmp_path, session_id) / "notes.md").write_text("alice's notes")

        assert client.get(f"/sessions/{session_id}/files").status_code == 200
        routes = [
            client.get(f"/sessions/{session_id}/files", headers=BOB),
            client.get(f"/sessions/{session_id}/files/content", params={"path": "notes.md"}, headers=BOB),
            client.get(f"/sessions/{session_id}/snapshots/x/diff", params={"path": "notes.md"}, headers=BOB),
            client.post(f"/sessions/{session_id}/workspace/wake", headers=BOB),
        ]
        assert [r.status_code for r in routes] == [404, 404, 404, 404]
        assert all("alice" not in r.text for r in routes)


def test_a_turns_diff_shows_what_it_changed_in_a_file(client: TestClient, fake: FakeProvider) -> None:
    session_id = new_session(client)
    turn(client, fake, session_id, write("notes.md", "one\ntwo\n"))
    turn(client, fake, session_id, write("notes.md", "one\nTWO\nthree\n"))
    first, second = snapshots(client, session_id)

    added = client.get(f"/sessions/{session_id}/snapshots/{first['id']}/diff", params={"path": "notes.md"}).json()
    edited = client.get(f"/sessions/{session_id}/snapshots/{second['id']}/diff", params={"path": "notes.md"}).json()

    assert added["status"] == "ready" and added["change"] == "added"
    assert "+one\n+two\n" in added["patch"]
    assert edited["change"] == "modified" and edited["binary"] is False and edited["too_big"] is False
    assert "-two\n+TWO\n+three\n" in edited["patch"]


def test_a_diff_only_reaches_paths_the_turn_changed(client: TestClient, fake: FakeProvider, tmp_path: Path) -> None:
    session_id = new_session(client)
    turn(client, fake, session_id, write("notes.md", "hi"))
    (tmp_path / "workspaces" / session_id / "other.md").write_text("not this turn's")
    [snapshot] = snapshots(client, session_id)

    def diff(path: str) -> int:
        url = f"/sessions/{session_id}/snapshots/{snapshot['id']}/diff"
        return client.get(url, params={"path": path}).status_code

    # A pathspec pattern that would match every file is taken literally, and isn't one of the turn's paths.
    assert [diff("other.md"), diff("*"), diff(":(glob)**"), diff("../x")] == [404, 404, 404, 404]
    assert client.get(f"/sessions/{session_id}/snapshots/nope/diff", params={"path": "notes.md"}).status_code == 404


def test_a_binary_files_diff_says_so_instead_of_a_patch(fake: FakeProvider, tmp_path: Path) -> None:
    with app_client(tmp_path, fake, enable_bash=True) as client:
        session_id = new_session(client)
        turn(client, fake, session_id, bash("printf 'a\\000b' > a.bin"))
        [snapshot] = snapshots(client, session_id)
        diff = client.get(f"/sessions/{session_id}/snapshots/{snapshot['id']}/diff", params={"path": "a.bin"}).json()

    assert diff["change"] == "added" and diff["binary"] is True and diff["patch"] is None


def test_a_sleeping_sandbox_is_shown_asleep_and_woken_only_by_the_wake_route(
    fake: FakeProvider, tmp_path: Path
) -> None:
    vendor = FakeSandboxes(str(tmp_path / "box"))
    with app_client(tmp_path, fake, workspace_backend="daytona") as client:
        use_fakes(client, sandboxes=vendor)
        session_id = new_session(client)
        turn(client, fake, session_id, write("hello.txt", "hi"))
        name = sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)
        assert listing(client, session_id)["entries"][0]["name"] == "hello.txt"
        vendor.running[name] = False  # Daytona stopped it after 15 idle minutes
        [snapshot] = snapshots(client, session_id)

        asleep = listing(client, session_id)
        read = client.get(f"/sessions/{session_id}/files/content", params={"path": "hello.txt"})
        diff = client.get(f"/sessions/{session_id}/snapshots/{snapshot['id']}/diff", params={"path": "hello.txt"})

        assert asleep["status"] == "asleep" and "asleep" in asleep["message"]
        assert read.status_code == 409 and read.json()["detail"]["code"] == "asleep"
        assert diff.json()["status"] == "asleep"
        assert vendor.starts == 0  # looking never wakes it

        woken = client.post(f"/sessions/{session_id}/workspace/wake")
        again = client.post(f"/sessions/{session_id}/workspace/wake")

        assert woken.json() == again.json() == {"status": "ready"}
        assert vendor.starts == 1 and vendor.running[name]
        assert client.get(f"/sessions/{session_id}/files/content", params={"path": "hello.txt"}).text == "hi"
        diff = client.get(f"/sessions/{session_id}/snapshots/{snapshot['id']}/diff", params={"path": "hello.txt"})
        assert "+hi" in diff.json()["patch"]


def test_waking_a_chat_that_never_had_a_sandbox_creates_none(fake: FakeProvider, tmp_path: Path) -> None:
    vendor = FakeSandboxes(str(tmp_path / "box"))
    with app_client(tmp_path, fake, workspace_backend="daytona") as client:
        use_fakes(client, sandboxes=vendor)
        session_id = new_session(client)

        assert listing(client, session_id)["status"] == "empty"
        assert client.post(f"/sessions/{session_id}/workspace/wake").json() == {"status": "empty"}
        assert vendor.creates == 0 and vendor.starts == 0


class WatchedSandboxes(FakeSandboxes):
    """The fake vendor, noting how many DB connections the calling task holds each time it is asked something."""

    def __init__(self, home: str, watch: ConnectionWatch) -> None:
        """No sandboxes yet, and nothing noted."""
        super().__init__(home)
        self.watch = watch
        self.held: list[int] = []

    async def find(self, name: str) -> Found | None:
        """The box called `name`, after noting the caller's connections."""
        self.held.append(self.watch.holding())
        return await super().find(name)

    async def start(self, name: str) -> Box:
        """Wake the box, after noting the caller's connections."""
        self.held.append(self.watch.holding())
        return await super().start(name)


def test_every_files_route_waits_on_the_vendor_holding_no_database_connection(
    fake: FakeProvider, tmp_path: Path, one_connection_per_task: ConnectionWatch
) -> None:
    # A vendor call takes up to 30 s, a wake minutes: a request holding its connection that long, times a few
    # users, would leave none for anyone else (ADR-074).
    vendor = WatchedSandboxes(str(tmp_path / "box"), one_connection_per_task)
    with app_client(tmp_path, fake, workspace_backend="daytona") as client:
        use_fakes(client, sandboxes=vendor)
        session_id = new_session(client)
        turn(client, fake, session_id, write("hello.txt", "hi"))
        [snapshot] = snapshots(client, session_id)
        vendor.held.clear()  # what the run asked; the routes' calls follow

        client.get(f"/sessions/{session_id}/files")
        client.get(f"/sessions/{session_id}/files/search", params={"q": "hello"})
        client.get(f"/sessions/{session_id}/files/content", params={"path": "hello.txt"})
        client.get(f"/sessions/{session_id}/snapshots/{snapshot['id']}/diff", params={"path": "hello.txt"})
        vendor.running[sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id)] = False
        client.post(f"/sessions/{session_id}/workspace/wake")

    assert vendor.starts == 1 and len(vendor.held) >= 6  # each route asked, and the wake woke it
    assert vendor.held == [0] * len(vendor.held)


def test_a_sandbox_that_fails_to_wake_says_why(fake: FakeProvider, tmp_path: Path) -> None:
    vendor = FakeSandboxes(str(tmp_path / "box"))

    async def broken_start(name: str) -> object:
        from agentspace.agent.tool import ToolError

        raise ToolError("The sandbox failed (start sandbox): DaytonaError. Try again.")

    with app_client(tmp_path, fake, workspace_backend="daytona") as client:
        use_fakes(client, sandboxes=vendor)
        session_id = new_session(client)
        vendor._add(sandbox_name(Settings(_env_file=None).sandbox_prefix, session_id), {}, running=False)
        vendor.start = broken_start  # ty: ignore[invalid-assignment]

        response = client.post(f"/sessions/{session_id}/workspace/wake")

        assert response.status_code == 502
        assert response.json()["detail"].startswith("This chat's computer couldn't start: The sandbox failed")


@pytest.mark.anyio
async def test_a_diff_over_the_cap_is_too_big_to_show(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    folder.mkdir()
    snaps = WorkspaceSnapshots(LocalWorkspace(folder), git_dir=str(tmp_path / "git"))
    before = await snaps.capture(None)
    (folder / "big.txt").write_text("line\n" * 1000)
    after = await snaps.capture(None)

    small = await snaps.diff(before, after, "big.txt", max_bytes=100)
    full = await snaps.diff(before, after, "big.txt")

    assert small.too_big is True and small.patch is None
    assert full.too_big is False and full.patch is not None and full.patch.count("+line") == 1000
