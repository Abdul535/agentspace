"""Workspace snapshots (ADR-050): capture, diff and restore a session's files through the `Workspace` protocol.

Each test runs on `LocalWorkspace` and on `SandboxWorkspace` over a fake sandbox on this machine, so the
git commands are the ones a Daytona sandbox would run. Files are made with the workspace's own `exec`.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from host_box import HostBox

from agentspace.workspace import Workspace
from agentspace.workspace.local import LocalWorkspace
from agentspace.workspace.sandbox import SandboxWorkspace
from agentspace.workspace.snapshots import FileChange, SnapshotError, SnapshotLimits, WorkspaceSnapshots

pytestmark = pytest.mark.anyio


@dataclass
class Setup:
    """A workspace under test, its snapshots, and a way to run shell commands in it."""

    workspace: Workspace
    root: Path
    git_dir: Path
    snapshots: WorkspaceSnapshots
    out: Path

    async def sh(self, command: str) -> str:
        """Run `command` in the workspace and return its output; a failure fails the test."""
        code = await self.workspace.exec(command, timeout=30, output=self.out)
        text = self.out.read_text()
        assert code == 0, text
        return text

    def with_limits(self, limits: SnapshotLimits) -> WorkspaceSnapshots:
        """The same snapshots with other limits."""
        return WorkspaceSnapshots(self.workspace, git_dir=str(self.git_dir), limits=limits)


def local(root: Path) -> Workspace:
    """The workspace as a folder on this server."""
    return LocalWorkspace(root)


def sandbox(root: Path) -> Workspace:
    """The workspace inside a (fake) sandbox."""
    box = HostBox()

    async def open_box() -> HostBox:
        return box

    return SandboxWorkspace(open_box, root=str(root), default_timeout=30)


@pytest.fixture(params=[local, sandbox], ids=["local", "sandbox"])
def setup(request: pytest.FixtureRequest, tmp_path: Path) -> Setup:
    make: Callable[[Path], Workspace] = request.param
    root = tmp_path / "workspace"
    root.mkdir()
    git_dir = tmp_path / "snapshots"
    workspace = make(root)
    return Setup(workspace, root, git_dir, WorkspaceSnapshots(workspace, git_dir=str(git_dir)), tmp_path / "out.log")


async def test_restoring_removes_a_file_made_after_the_snapshot(setup: Setup) -> None:
    await setup.sh("echo keep > kept.txt")
    before = await setup.snapshots.capture("t1-before")
    await setup.sh("mkdir -p src/deep && echo new > src/deep/new.txt")

    reverted = await setup.snapshots.restore(before)

    assert reverted == [FileChange(path="src/deep/new.txt", change="added")]
    assert not (setup.root / "src").exists()  # the folders the file needed go too
    assert (setup.root / "kept.txt").read_text() == "keep\n"


async def test_restoring_brings_back_a_deleted_file_and_an_edited_one(setup: Setup) -> None:
    await setup.sh("echo one > a.txt && echo two > b.txt && chmod +x b.txt")
    before = await setup.snapshots.capture("t1-before")
    await setup.sh("rm a.txt && echo changed > b.txt && chmod -x b.txt")

    reverted = await setup.snapshots.restore(before)

    assert reverted == [FileChange(path="a.txt", change="deleted"), FileChange(path="b.txt", change="modified")]
    assert (setup.root / "a.txt").read_text() == "one\n"
    assert (setup.root / "b.txt").read_text() == "two\n"
    assert (setup.root / "b.txt").stat().st_mode & 0o111  # the executable bit comes back too


async def test_a_binary_file_comes_back_byte_for_byte(setup: Setup) -> None:
    data = bytes(range(256)) * 64
    (setup.root / "image.bin").write_bytes(data)
    before = await setup.snapshots.capture("t1-before")
    (setup.root / "image.bin").write_bytes(b"\x00broken")

    await setup.snapshots.restore(before)

    assert (setup.root / "image.bin").read_bytes() == data


async def test_changes_between_two_snapshots_list_each_path_once(setup: Setup) -> None:
    await setup.sh("echo a > a.txt && echo b > b.txt")
    before = await setup.snapshots.capture("t1-before")
    await setup.sh("rm a.txt && echo b2 > b.txt && echo 'c' > 'name with spaces [1].txt'")
    after = await setup.snapshots.capture("t1-after")

    assert await setup.snapshots.changes(before, after) == [
        FileChange(path="a.txt", change="deleted"),
        FileChange(path="b.txt", change="modified"),
        FileChange(path="name with spaces [1].txt", change="added"),
    ]


async def test_the_users_own_git_repository_is_never_touched(setup: Setup) -> None:
    git = "git -c user.name=u -c user.email=u@example.com"
    await setup.sh(f"git init -q && echo v1 > app.py && git add app.py && {git} commit -qm first")
    head = await setup.sh("git rev-parse HEAD")
    await setup.sh(f"mkdir vendor && cd vendor && git init -q && echo lib > lib.py && git add . && {git} commit -qm l")
    status = await setup.sh("git status --porcelain")
    before = await setup.snapshots.capture("t1-before")
    await setup.sh("echo v2 > app.py && echo lib2 > vendor/lib.py")

    reverted = await setup.snapshots.restore(before)

    # Files in a repository cloned inside the workspace are covered like any other.
    assert {c.path for c in reverted} == {"app.py", "vendor/lib.py"}
    assert (setup.root / "vendor" / "lib.py").read_text() == "lib\n"
    assert await setup.sh("git rev-parse HEAD") == head
    assert await setup.sh("git status --porcelain") == status  # nothing staged or left behind in their repository
    assert not (setup.root / ".git" / "refs" / "agentspace").exists()


async def test_git_variables_inherited_from_the_caller_are_ignored(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A git hook (or a user's shell) exports these; obeying them wrote our index into the caller's repository.
    decoy = tmp_path / "decoy"
    monkeypatch.setenv("GIT_INDEX_FILE", str(decoy / "index"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(decoy / "objects"))
    await setup.sh("echo keep > kept.txt")
    before = await setup.snapshots.capture("t1-before")
    await setup.sh("echo new > new.txt")

    assert await setup.snapshots.restore(before) == [FileChange(path="new.txt", change="added")]
    assert not decoy.exists()


async def test_ignored_files_node_modules_and_big_files_are_left_alone(setup: Setup) -> None:
    snapshots = setup.with_limits(SnapshotLimits(max_file_bytes=1000))
    await setup.sh("echo '*.log' > .gitignore && mkdir -p node_modules/x && echo a > node_modules/x/i.js")
    await setup.sh("echo old > app.log && head -c 2000 /dev/zero > big.dat && echo s > small.txt")
    before = await snapshots.capture("t1-before")
    await setup.sh("echo new > app.log && echo b > node_modules/x/i.js && head -c 3000 /dev/zero > big.dat")
    await setup.sh("echo s2 > small.txt")

    reverted = await snapshots.restore(before)

    assert reverted == [FileChange(path="small.txt", change="modified")]
    assert (setup.root / "app.log").read_text() == "new\n"
    assert (setup.root / "node_modules" / "x" / "i.js").read_text() == "b\n"
    assert (setup.root / "big.dat").stat().st_size == 3000


async def test_a_workspace_over_the_limits_gets_no_snapshot_and_says_why(setup: Setup) -> None:
    await setup.sh("for i in $(seq 1 30); do echo $i > f$i.txt; done")

    with pytest.raises(SnapshotError, match="30 files, more than the 20"):
        await setup.with_limits(SnapshotLimits(max_files=20)).capture("t1-before")
    with pytest.raises(SnapshotError, match="more than the 0.0 MiB"):
        await setup.with_limits(SnapshotLimits(max_total_bytes=10)).capture("t1-before")


async def test_a_file_type_change_is_undone_both_ways(setup: Setup) -> None:
    await setup.sh("echo f > thing && mkdir dir && echo inner > dir/x")
    before = await setup.snapshots.capture("t1-before")
    await setup.sh("rm thing && mkdir thing && echo now > thing/y && rm -r dir && echo file > dir")

    await setup.snapshots.restore(before)

    assert (setup.root / "thing").read_text() == "f\n"
    assert (setup.root / "dir" / "x").read_text() == "inner\n"


async def test_git_missing_is_a_snapshot_error_naming_it(setup: Setup) -> None:
    snapshots = WorkspaceSnapshots(setup.workspace, git_dir=str(setup.git_dir), git="git-that-is-not-there")
    with pytest.raises(SnapshotError, match="git isn't installed"):
        await snapshots.capture("t1-before")


async def test_a_bad_snapshot_name_is_refused() -> None:
    with pytest.raises(ValueError):
        await WorkspaceSnapshots(LocalWorkspace(Path("/nonexistent")), git_dir="/nonexistent").capture("../x")
