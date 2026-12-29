"""The `Workspace` protocol on every backend: its contract, sad paths and races (ADR-004, ADR-034, ADR-035).

Each test runs on `LocalWorkspace`, on `SandboxWorkspace` over a fake sandbox on this machine, over a Docker one when
its image is here (ADR-106), and, when `DAYTONA_API_KEY` is set, over a real Daytona sandbox. Tests make their
files with the workspace's own `exec`, so they never reach past the protocol.
"""

import asyncio
import os
import shlex
import shutil
import sys
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path

import pytest
from daytona import AsyncDaytona, CreateSandboxFromSnapshotParams, Daytona, DaytonaConfig
from docker_sandbox import NO_DOCKER, SPEC, remove
from host_box import HostBox

from agentspace.agent.tool import ToolError
from agentspace.workspace import PIECE_BYTES, DirEntry, FileTooBigError, Workspace
from agentspace.workspace.daytona import DaytonaBox
from agentspace.workspace.docker import DockerBox, DockerSandboxes
from agentspace.workspace.local import LocalWorkspace
from agentspace.workspace.sandbox import Box, SandboxWorkspace

pytestmark = pytest.mark.anyio

DAYTONA_KEY = os.environ.get("DAYTONA_API_KEY")


@dataclass
class Backend:
    """One backend under test: where its workspace is, and how to make one."""

    name: str
    base: str
    """An absolute folder outside the workspace, for files it must not reach (and skill folders)."""
    root: str
    """The workspace folder, as the backend's commands see it."""
    make: Callable[[Sequence[str]], Workspace]
    """A workspace on `root` that may also read the given absolute folders."""


@pytest.fixture(scope="session")
def daytona_sandbox() -> Iterator[str]:
    """One real Daytona sandbox for the whole test run, deleted at the end; its name."""
    assert DAYTONA_KEY is not None
    client = Daytona(DaytonaConfig(api_key=DAYTONA_KEY))
    name = f"agentspace-test-{uuid.uuid4().hex[:12]}"
    sandbox = client.create(
        CreateSandboxFromSnapshotParams(
            name=name, labels={"agentspace-test": "1"}, auto_stop_interval=15, network_block_all=True
        )
    )
    try:
        yield name
    finally:
        client.delete(sandbox)


@pytest.fixture(scope="session")
def docker_sandbox() -> Iterator[str]:
    """One Docker sandbox for the whole test run, deleted at the end; its container id."""
    name = f"agentspace-test-{uuid.uuid4().hex[:12]}"
    try:
        # On a thread of its own: this fixture isn't async, but the first test's event loop is already running.
        with ThreadPoolExecutor(1) as thread:
            made = thread.submit(asyncio.run, DockerSandboxes(SPEC).create(name, {"agentspace-test": "1"}))
        yield made.result().id
    finally:
        remove(name)


@pytest.fixture(
    params=[
        "local",
        "sandbox",
        pytest.param("docker", marks=pytest.mark.skipif(NO_DOCKER is not None, reason=str(NO_DOCKER))),
        pytest.param("daytona", marks=pytest.mark.skipif(DAYTONA_KEY is None, reason="DAYTONA_API_KEY is not set")),
    ]
)
async def backend(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncGenerator[Backend]:
    """The backend named by the test's parameter, with an empty workspace folder."""
    if request.param == "local":
        (tmp_path / "ws").mkdir()
        yield Backend(
            "local",
            str(tmp_path),
            str(tmp_path / "ws"),
            lambda roots: LocalWorkspace(tmp_path / "ws", read_roots=[Path(r) for r in roots]),
        )
        return
    if request.param == "sandbox":
        box = HostBox()
        (tmp_path / "ws").mkdir()
        yield Backend(
            "sandbox", str(tmp_path), str(tmp_path / "ws"), lambda roots: _sandbox_ws(box, str(tmp_path / "ws"), roots)
        )
        return
    base = f"/home/daytona/t-{uuid.uuid4().hex[:8]}"  # each test gets its own folders in the shared sandbox
    if request.param == "docker":
        docker_box = DockerBox(request.getfixturevalue("docker_sandbox"))
        await docker_box.run(f"mkdir -p {base}/ws", cwd="/", on_stdout=lambda _c: None, on_stderr=lambda _c: None)
        yield Backend("docker", base, f"{base}/ws", lambda roots: _sandbox_ws(docker_box, f"{base}/ws", roots))
        return
    name = request.getfixturevalue("daytona_sandbox")
    # TS: `async with` closes the client when the test ends, like `await using`.
    async with AsyncDaytona(DaytonaConfig(api_key=DAYTONA_KEY)) as client:
        daytona_box = DaytonaBox(await client.get(name))
        await daytona_box.run(f"mkdir -p {base}/ws", cwd="/", on_stdout=lambda _c: None, on_stderr=lambda _c: None)
        yield Backend("daytona", base, f"{base}/ws", lambda roots: _sandbox_ws(daytona_box, f"{base}/ws", roots))


def _sandbox_ws(box: Box, root: str, roots: Sequence[str]) -> SandboxWorkspace:
    """A `SandboxWorkspace` on an already-open box."""

    async def open_box() -> Box:
        """The box, already running."""
        return box

    return SandboxWorkspace(open_box, root=root, read_roots=roots, default_timeout=30)


@pytest.fixture
def ws(backend: Backend) -> Workspace:
    """Typed as the protocol, so the tests use only what every backend offers."""
    return backend.make([])


async def sh(ws: Workspace, command: str, tmp_path: Path) -> str:
    """Run a setup command in the workspace and return its output; fails the test on a non-zero exit."""
    out = tmp_path / f"sh-{uuid.uuid4().hex}.log"
    code = await ws.exec(command, timeout=30, output=out)
    text = out.read_text()
    assert code == 0, f"{command!r} exited {code}: {text}"
    return text


async def test_stat_tells_files_folders_and_nothing_apart(ws: Workspace, tmp_path: Path) -> None:
    await sh(ws, "mkdir dir && printf x > f.txt && ln -s dir dirlink", tmp_path)
    assert await ws.stat("f.txt") == "file"
    assert await ws.stat("dir") == "dir"
    assert await ws.stat(".") == "dir"
    assert await ws.stat("dirlink") == "dir"  # symlinks are followed
    assert await ws.stat("missing") is None


async def test_read_and_list_report_what_is_wrong_with_the_path(ws: Workspace, tmp_path: Path) -> None:
    await sh(ws, "printf x > f.txt", tmp_path)
    with pytest.raises(ToolError, match="File not found: nope.txt"):
        await ws.read_bytes("nope.txt")
    with pytest.raises(ToolError, match=r"^\. is a directory, not a file\.$"):
        await ws.read_bytes(".")
    with pytest.raises(ToolError, match="Path not found: nope"):
        await ws.list_dir("nope")
    with pytest.raises(ToolError, match="Not a directory: f.txt"):
        await ws.list_dir("f.txt")


async def test_list_dir_marks_folders_and_links_to_folders(ws: Workspace, tmp_path: Path) -> None:
    await sh(ws, "mkdir sub && printf a > a.txt && ln -s sub sublink", tmp_path)
    entries = sorted(await ws.list_dir("."), key=lambda e: e.name)
    assert entries == [DirEntry("a.txt", False), DirEntry("sub", True), DirEntry("sublink", True)]


async def test_read_bytes_round_trips_binary(ws: Workspace) -> None:
    payload = bytes(range(256)) * 4
    await ws.update_file("blob.bin", lambda _old: (payload, None))
    assert await ws.read_bytes("blob.bin") == payload


async def test_read_bytes_refuses_a_file_over_max_bytes_and_reads_one_at_the_limit(ws: Workspace) -> None:
    await ws.update_file("big.bin", lambda _old: (b"x" * 2048, None))
    assert await ws.read_bytes("big.bin", max_bytes=2048) == b"x" * 2048
    with pytest.raises(ToolError, match=r"big.bin is 0.0 MB; the limit is 0.0 MB"):
        await ws.read_bytes("big.bin", max_bytes=2047)


async def test_open_read_sends_a_big_file_in_small_pieces(ws: Workspace) -> None:
    # Big enough for several pieces: a download must never hold the whole file in memory (ADR-086).
    payload = bytes(range(256)) * 4096 + b"end"
    await ws.update_file("big.bin", lambda _old: (payload, None))
    stream = await ws.open_read("big.bin", max_bytes=len(payload))
    pieces = [piece async for piece in stream.pieces]
    assert stream.size == len(payload) and b"".join(pieces) == payload
    assert len(pieces) > 1 and max(len(piece) for piece in pieces) <= PIECE_BYTES


async def test_open_read_refuses_like_read_bytes_before_reading_anything(ws: Workspace, tmp_path: Path) -> None:
    await ws.update_file("big.bin", lambda _old: (b"x" * 2048, None))
    with pytest.raises(FileTooBigError, match=r"big.bin is 0.0 MB; the limit is 0.0 MB") as refused:
        await ws.open_read("big.bin", max_bytes=2047)
    assert refused.value.size == 2048
    with pytest.raises(ToolError, match="File not found: nope.txt"):
        await ws.open_read("nope.txt", max_bytes=10)
    with pytest.raises(ToolError, match=r"^\. is a directory, not a file\.$"):
        await ws.open_read(".", max_bytes=10)


async def test_open_read_stopped_early_lets_go_of_the_file(ws: Workspace) -> None:
    await ws.update_file("big.bin", lambda _old: (b"y" * (PIECE_BYTES * 3), None))
    stream = await ws.open_read("big.bin", max_bytes=PIECE_BYTES * 3)
    first = await anext(stream.pieces)
    assert 0 < len(first) <= PIECE_BYTES and first.strip(b"y") == b""
    await stream.pieces.aclose()
    # A closed stream yields nothing more, and the file can still be read whole.
    assert [piece async for piece in stream.pieces] == []
    assert len(await ws.read_bytes("big.bin")) == PIECE_BYTES * 3


async def test_update_file_creates_parents_and_returns_the_change_result(ws: Workspace, tmp_path: Path) -> None:
    seen: list[bytes | None] = []

    def change(old: bytes | None) -> tuple[bytes, str]:
        seen.append(old)
        return b"new", "done"

    assert await ws.update_file("a/b/c.txt", change) == "done"
    assert seen == [None]  # the file didn't exist yet
    assert await ws.read_bytes("a/b/c.txt") == b"new"
    # Really on the backend, not cached. Daytona's log ends an unfinished last line with a newline.
    assert (await sh(ws, "cat a/b/c.txt", tmp_path)).rstrip("\n") == "new"


async def test_update_file_writes_nothing_when_the_change_raises(ws: Workspace, tmp_path: Path) -> None:
    await sh(ws, "printf keep > f.txt", tmp_path)

    def refuse(_old: bytes | None) -> tuple[bytes, None]:
        raise ToolError("no")

    with pytest.raises(ToolError, match="no"):
        await ws.update_file("f.txt", refuse)
    assert await ws.read_bytes("f.txt") == b"keep"


async def test_update_file_refuses_a_folder(ws: Workspace, tmp_path: Path) -> None:
    await sh(ws, "mkdir dir", tmp_path)
    with pytest.raises(ToolError, match="dir is a directory, not a file."):
        await ws.update_file("dir", lambda _old: (b"x", None))


async def test_update_file_refuses_a_file_over_max_bytes_before_reading_it(ws: Workspace) -> None:
    await ws.write_file("big.bin", b"x" * 2048)
    seen: list[bytes | None] = []

    def change(old: bytes | None) -> tuple[bytes, None]:
        seen.append(old)
        return b"changed", None

    with pytest.raises(FileTooBigError, match=r"big.bin is 0.0 MB; the limit is 0.0 MB"):
        await ws.update_file("big.bin", change, max_bytes=2047)
    assert seen == [] and await ws.read_bytes("big.bin") == b"x" * 2048
    # At the limit it is changed; a file that isn't there yet has nothing to be too big.
    await ws.update_file("big.bin", change, max_bytes=2048)
    await ws.update_file("new.bin", change, max_bytes=1)
    assert seen == [b"x" * 2048, None] and await ws.read_bytes("new.bin") == b"changed"


async def test_write_file_replaces_a_file_and_makes_its_folders(ws: Workspace, tmp_path: Path) -> None:
    await ws.write_file("a/b/f.txt", b"old")
    await ws.write_file("a/b/f.txt", b"new")
    assert await ws.read_bytes("a/b/f.txt") == b"new"
    await sh(ws, "mkdir dir", tmp_path)
    with pytest.raises(ToolError, match=r"^dir is a directory, not a file\.$"):
        await ws.write_file("dir", b"x")


async def test_write_file_waits_for_an_update_of_the_same_file(ws: Workspace) -> None:
    await ws.write_file("f.txt", b"old")
    entered, release = threading.Event(), threading.Event()

    def slow(old: bytes | None) -> tuple[bytes, None]:
        """An edit that holds the file until the test lets it go; runs on a worker thread."""
        entered.set()
        release.wait(5)
        return (old or b"") + b"+edit", None

    update = asyncio.create_task(ws.update_file("f.txt", slow))
    assert await asyncio.to_thread(entered.wait, 5)
    write = asyncio.create_task(ws.write_file("f.txt", b"new"))
    await asyncio.sleep(0.05)
    assert not write.done()  # waiting for the edit, not writing under it
    release.set()
    await asyncio.gather(update, write)
    assert await ws.read_bytes("f.txt") == b"new"


class CountingBox(HostBox):
    """A fake sandbox that records every whole-file download."""

    def __init__(self) -> None:
        """No downloads yet."""
        super().__init__()
        self.downloads: list[str] = []

    async def download(self, path: str) -> bytes:
        """Record the download, then do it."""
        self.downloads.append(path)
        return await super().download(path)


async def test_a_sandbox_never_downloads_a_file_it_replaces_or_refuses(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    box = CountingBox()
    ws = _sandbox_ws(box, str(tmp_path / "ws"), [])
    await ws.write_file("big.bin", b"x" * 2048)
    with pytest.raises(FileTooBigError):
        await ws.update_file("big.bin", lambda _old: (b"y", None), max_bytes=1024)
    await ws.write_file("big.bin", b"new")
    assert box.downloads == []
    assert await ws.read_bytes("big.bin") == b"new"


class GrowingBox(CountingBox):
    """A fake sandbox whose files were empty when sized: a command is still writing them."""

    def __init__(self) -> None:
        """No pieces sent yet."""
        super().__init__()
        self.pieces_sent = 0

    async def size(self, path: str) -> int:
        """The size before the file grew."""
        return 0

    async def download_stream(self, path: str) -> AsyncGenerator[bytes]:
        """Count each piece the workspace asks for."""
        async for piece in super().download_stream(path):
            self.pieces_sent += 1
            yield piece


async def test_a_sandbox_stops_downloading_a_file_that_grows_past_the_cap(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "grew.log").write_bytes(b"x" * (20 * 64 * 1024))  # 20 of the fake's pieces
    box = GrowingBox()
    ws = _sandbox_ws(box, str(tmp_path / "ws"), [])
    with pytest.raises(FileTooBigError):
        await ws.read_bytes("grew.log", max_bytes=100 * 1024)
    with pytest.raises(FileTooBigError):
        await ws.update_file("grew.log", lambda _old: (b"y", None), max_bytes=100 * 1024)
    assert box.downloads == []
    assert box.pieces_sent == 4  # two pieces each, then the stream was ended
    assert (tmp_path / "ws" / "grew.log").stat().st_size == 20 * 64 * 1024  # the refused edit wrote nothing


async def test_a_local_file_that_grows_past_the_cap_is_never_read_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "grew.log").write_bytes(b"x" * 4096)
    grew = (tmp_path / "grew.log").stat().st_ino

    def sized_before_it_grew(real: Callable[..., os.stat_result]) -> Callable[..., os.stat_result]:
        """`real` (`os.stat` or `os.fstat`), except that the growing file still looks empty."""

        def stat(*args: object, **kwargs: object) -> os.stat_result:
            """The real answer, with the growing file's size set to 0."""
            st = real(*args, **kwargs)
            return os.stat_result((*st[:6], 0, *st[7:10])) if st.st_ino == grew else st

        return stat

    monkeypatch.setattr(os, "stat", sized_before_it_grew(os.stat))
    monkeypatch.setattr(os, "fstat", sized_before_it_grew(os.fstat))
    ws = LocalWorkspace(tmp_path)
    with pytest.raises(FileTooBigError):
        await ws.read_bytes("grew.log", max_bytes=1024)
    with pytest.raises(FileTooBigError):
        await ws.update_file("grew.log", lambda _old: (b"y", None), max_bytes=1024)
    assert (tmp_path / "grew.log").read_bytes() == b"x" * 4096


async def test_parallel_updates_of_one_file_lose_nothing(ws: Workspace) -> None:
    await ws.update_file("log.txt", lambda _old: (b"", None))

    def append(line: bytes) -> Callable[[bytes | None], tuple[bytes, None]]:
        """A change that appends `line`, pausing between read and write so an unlocked update would lose it."""

        def change(old: bytes | None) -> tuple[bytes, None]:
            time.sleep(0.005)  # runs on a worker thread; widens the read-modify-write window
            return (old or b"") + line, None

        return change

    lines = [f"{i}\n".encode() for i in range(10)]
    await asyncio.gather(*(ws.update_file("log.txt", append(line)) for line in lines))
    assert sorted((await ws.read_bytes("log.txt")).splitlines(keepends=True)) == sorted(lines)


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/hosts", "a/../../secret.txt"])
async def test_every_method_refuses_paths_outside_the_workspace(ws: Workspace, path: str, tmp_path: Path) -> None:
    await sh(ws, "printf secret > ../secret.txt", tmp_path)
    with pytest.raises(ToolError, match="outside the workspace"):
        await ws.stat(path)
    with pytest.raises(ToolError, match="outside the workspace"):
        await ws.read_bytes(path)
    with pytest.raises(ToolError, match="outside the workspace"):
        await ws.list_dir(path)
    with pytest.raises(ToolError, match="outside the workspace"):
        await ws.update_file(path, lambda _old: (b"x", None))
    with pytest.raises(ToolError, match="outside the workspace"):
        await ws.write_file(path, b"x")
    with pytest.raises(ToolError, match="outside the workspace"):
        async with aclosing(ws.ripgrep(["--files"], cwd=path)) as lines:
            async for _ in lines:
                pass
    assert (await sh(ws, "cat ../secret.txt", tmp_path)).rstrip("\n") == "secret"


async def test_read_roots_are_readable_but_never_writable(backend: Backend, tmp_path: Path) -> None:
    skill = f"{backend.base}/skill"
    ws = backend.make([skill])
    await sh(ws, f"mkdir -p {shlex.quote(skill)} && printf 'how to' > {shlex.quote(skill)}/SKILL.md", tmp_path)
    assert await ws.read_bytes(f"{skill}/SKILL.md") == b"how to"
    assert await ws.stat(skill) == "dir"
    with pytest.raises(ToolError, match="outside the workspace"):
        await ws.update_file(f"{skill}/SKILL.md", lambda _old: (b"x", None))
    with pytest.raises(ToolError, match="outside the workspace"):
        await ws.write_file(f"{skill}/SKILL.md", b"x")
    assert await ws.read_bytes(f"{skill}/SKILL.md") == b"how to"


async def test_ripgrep_runs_in_the_given_folder_and_maps_failures(
    backend: Backend, ws: Workspace, tmp_path: Path
) -> None:
    if backend.name != "daytona" and shutil.which("rg") is None:
        pytest.skip("ripgrep (rg) is not installed")
    await sh(ws, "mkdir src && echo hit > src/a.txt", tmp_path)
    async with aclosing(ws.ripgrep(["--files"], cwd="src")) as lines:
        assert [line async for line in lines] == ["a.txt"]
    async with aclosing(ws.ripgrep(["nothing-matches-this", "."], cwd=".")) as lines:
        assert [line async for line in lines] == []  # exit 1 is "no match", not an error
    with pytest.raises(ToolError):
        async with aclosing(ws.ripgrep(["(unclosed", "."], cwd=".")) as lines:
            async for _ in lines:
                pass


async def test_ripgrep_stopping_early_still_returns_the_first_lines(
    backend: Backend, ws: Workspace, tmp_path: Path
) -> None:
    if backend.name != "daytona" and shutil.which("rg") is None:
        pytest.skip("ripgrep (rg) is not installed")
    await sh(ws, "for i in $(seq 1 2000); do echo hit > f$i.txt; done", tmp_path)
    got: list[str] = []
    async with aclosing(ws.ripgrep(["--files"], cwd=".")) as lines:
        async for line in lines:
            got.append(line)
            if len(got) == 3:
                break
    assert len(got) == 3 and all(line.startswith("f") for line in got)


async def test_exec_runs_in_the_root_writes_output_and_reports_the_exit_code(
    backend: Backend, ws: Workspace, tmp_path: Path
) -> None:
    out = tmp_path / "out.log"
    assert await ws.exec("pwd -P; echo oops >&2; exit 3", timeout=None, output=out) == 3
    expected_root = backend.root if backend.name == "daytona" else os.path.realpath(backend.root)
    assert out.read_text() == f"{expected_root}\noops\n"


async def test_exec_times_out(ws: Workspace, tmp_path: Path) -> None:
    with pytest.raises(TimeoutError):
        await ws.exec("sleep 5", timeout=0.5, output=tmp_path / "out.log")


async def test_exec_returns_when_a_background_child_holds_the_output_and_kills_it(
    ws: Workspace, tmp_path: Path
) -> None:
    started = time.monotonic()
    code = await ws.exec("(sleep 30; echo late) & echo $! > child.pid; echo hi", timeout=20, output=tmp_path / "o.log")
    assert code == 0
    assert time.monotonic() - started < 15  # not held open until the child's 30 s are up
    assert (tmp_path / "o.log").read_text() == "hi\n"
    # A killed process is there until the system reaps it, a moment on a busy machine; the child itself lives 30 s.
    gone = "for _ in $(seq 100); do kill -0 $(cat child.pid) 2>/dev/null || { echo DEAD; exit; }; sleep 0.1; done"
    assert await sh(ws, f"{gone}; echo ALIVE", tmp_path) == "DEAD\n"


# --- spawn: a long-running program, talked to both ways (ADR-036) ----------------------------------------------------

# Upper-cases each stdin line back to stdout, logs to stderr, and exits with the code a line `exit N` asks for.
PROGRAM = """
import os, sys
print("started in", os.getcwd(), "token", os.environ.get("SPAWN_TOKEN"), file=sys.stderr, flush=True)
for line in sys.stdin:
    if line.startswith("exit "):
        print("leaving on request", file=sys.stderr, flush=True)
        sys.exit(int(line.split()[1]))
    sys.stdout.write(line.upper())
    sys.stdout.flush()
"""


def python_for(backend: Backend) -> str:
    """This test run's Python on this machine; the sandbox image's own in Docker and Daytona."""
    return "python3" if backend.name in ("docker", "daytona") else sys.executable


async def test_spawn_talks_both_ways_in_the_root_and_keeps_stderr_apart(backend: Backend) -> None:
    ws = backend.make([])
    process = await ws.spawn(python_for(backend), ["-u", "-c", PROGRAM], env={"SPAWN_TOKEN": "t0k"}, name="upper")
    try:
        lines = aiter(process.lines())  # TS: like taking `[Symbol.asyncIterator]()` once and calling next() on it
        # Past a cooked terminal's 4,095-byte line, and past what Daytona takes as one WebSocket message (~64 KiB).
        long = "ab" * 100_000
        for text in ("hello", long, "héllo 👋"):
            await process.write(f"{text}\n".encode())
            assert (await anext(lines)).decode() == text.upper()
        await process.write(b"exit 4\n")
        assert await anext(lines, None) is None  # stdout ended
        assert await process.wait() == 4
        tail = await process.stderr_tail()
        # Only the program's own stderr: no shell prompt, no echoed input, and stdout never mixed in.
        assert f"started in {backend.root} token t0k" in tail and "leaving on request" in tail
        assert "HELLO" not in tail
    finally:
        await process.kill()


async def test_kill_stops_a_spawned_program_and_ends_its_output(backend: Backend) -> None:
    ws = backend.make([])
    process = await ws.spawn(python_for(backend), ["-c", "import time; time.sleep(120)"], env={}, name="sleeper")
    async with asyncio.timeout(30):
        await process.kill()
        assert [line async for line in process.lines()] == []
        await process.wait()
        await process.kill()  # twice is fine


async def test_a_spawned_program_that_does_not_exist_says_so(backend: Backend) -> None:
    ws = backend.make([])
    try:
        process = await ws.spawn("definitely-not-a-command-xyz", [], env={}, name="missing")
    except ToolError as exc:  # this server: the start itself fails
        assert "definitely-not-a-command-xyz" in str(exc)
        return
    # A sandbox: the shell's `exec` fails, the terminal closes with 127, and the log says why.
    assert [line async for line in process.lines()] == []
    assert await process.wait() == 127
    assert "not found" in await process.stderr_tail()
