"""Workspace snapshots (ADR-050): a shadow git repository that records a session's files, through `Workspace.exec`.

`GIT_DIR` lives outside the workspace and `GIT_WORK_TREE` is the workspace, so the user's own `.git` is never
read or written. Every git command runs as a shell script in the workspace, the same on this server and in a
sandbox, so nothing here reads the files directly. What a snapshot holds and leaves out is in ADR-050.
"""

import base64
import binascii
import contextlib
import os
import posixpath
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from asyncer import asyncify
from pydantic import BaseModel

from agentspace.workspace import Workspace

MIB = 1024 * 1024
# A ref name for a snapshot: it becomes `refs/agentspace/<name>` in the shadow repository.
SNAPSHOT_NAME = re.compile(r"[A-Za-z0-9_-]{1,100}")
# A tree id, as `write-tree` prints it (SHA-1, or SHA-256 on a repository made that way).
TREE_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The scripts' own messages start with this, so they can't be mistaken for git's output.
MARK = "agentspace-snapshot:"
# How much of a failed script's output a `SnapshotError` quotes.
ERROR_TAIL_CHARS = 300
# The folder next to the session folders that holds each local session's shadow repository.
SNAPSHOTS_FOLDER = ".snapshots"
# The most patch text one file's diff returns (ADR-058); a bigger one is "too big to show".
DIFF_MAX_BYTES = 512 * 1024
# A diff whose head pipe closed early: git got SIGPIPE (128 + 13), which is fine.
SIGPIPE_EXIT = 141


def local_git_dir(workspaces_dir: Path, workspace_session_id: str) -> str:
    """Where a local session's shadow repository lives: next to the session folders, never inside one."""
    return str((workspaces_dir / SNAPSHOTS_FOLDER / workspace_session_id).resolve())


def sandbox_git_dir(home: str) -> str:
    """Where a sandbox's shadow repository lives: next to the workspace folder, with the MCP logs."""
    return posixpath.join(home, ".agentspace", "snapshots")


@dataclass(frozen=True)
class SnapshotLimits:
    """How big a snapshot may get and how long one git step may take; over a limit, there is no snapshot."""

    max_file_bytes: int = 10 * MIB
    """Files bigger than this are left out (never captured, never restored)."""
    max_files: int = 20_000
    max_total_bytes: int = 200 * MIB
    timeout_seconds: float = 60


# TS: like a zod object schema plus its inferred type.
class FileChange(BaseModel):
    """One path that differs between two snapshots, seen from the earlier one."""

    path: str
    """Relative to the workspace root, with `/` separators."""
    change: Literal["added", "modified", "deleted"]


class FileDiff(BaseModel):
    """One file's change between two snapshot trees, as a unified diff (ADR-058)."""

    path: str
    patch: str | None
    """The unified diff (`git diff` output); None when the file is binary or the diff is over the cap."""
    binary: bool
    too_big: bool


class SnapshotError(Exception):
    """A snapshot or restore that couldn't be done; the message is safe to show the user."""


# Git status letters from `diff-tree --name-status`; a type change (file to symlink) reads as modified.
STATUS: dict[str, Literal["added", "modified", "deleted"]] = {
    "A": "added",
    "M": "modified",
    "T": "modified",
    "D": "deleted",
}


class WorkspaceSnapshots:
    """Capture, compare and restore one workspace's files with a shadow git repository at `git_dir`."""

    def __init__(
        self, workspace: Workspace, *, git_dir: str, limits: SnapshotLimits = SnapshotLimits(), git: str = "git"
    ) -> None:
        """`git_dir` is an absolute path as the workspace's commands see it, outside the workspace folder.

        `git` is the program to run (tests pass a missing one).
        """
        self.workspace = workspace
        self.git_dir = git_dir
        self.limits = limits
        self.git = git

    async def capture(self, name: str | None) -> str:
        """Record the workspace's files now and return the tree id; `name` keeps it as a ref for later.

        Raises `SnapshotError` when git is missing, the workspace is over a limit, or a step fails or times out.
        """
        if name is not None and not SNAPSHOT_NAME.fullmatch(name):
            raise ValueError(f"Not a valid snapshot name: {name!r}")
        limits = self.limits
        keep = f'g update-ref "refs/agentspace/{name}" "$tree" || fail "update-ref"' if name else ":"
        # A NUL-separated list throughout, so any file name (spaces, quotes, newlines) survives.
        # `check-ignore -v -n` prints four fields per path; a path is kept unless a pattern ignores it
        # (a `!pattern` match means "not ignored"). bash 3.2 (macOS) has `read -d ''`, so this runs everywhere.
        script = f"""
mkdir -p "$GIT_DIR" || fail "mkdir"
[ -f "$GIT_DIR/HEAD" ] || g init -q || fail "init"
all="$GIT_DIR/agentspace-found" list="$GIT_DIR/agentspace-files"
find . \\( -name .git -o -name node_modules \\) -prune -o \\( -type f -o -type l \\) \\
  -size -{limits.max_file_bytes + 1}c -print0 > "$all" \\
  || fail "find"
# Exit 1 only means "nothing ignored"; 128 is a failure, which must not become an empty snapshot.
g check-ignore --no-index --stdin -z -v -n < "$all" > "$all.checked"
[ $? -lt 128 ] || fail "check-ignore"
while IFS= read -r -d '' src && IFS= read -r -d '' ln && IFS= read -r -d '' pat && IFS= read -r -d '' p; do
  case "$src:$pat" in ":"*|*":!"*) printf '%s\\0' "${{p#./}}" ;; esac
done < "$all.checked" > "$list"
count=$(tr -cd '\\000' < "$list" | wc -c | tr -d ' ')
[ "$count" -le {limits.max_files} ] || {{ echo "{MARK} too-many $count"; exit 3; }}
bytes=0
if [ "$count" -gt 0 ]; then
  bytes=$(xargs -0 wc -c < "$list" 2>/dev/null | awk '$2 != "total" {{ s += $1 }} END {{ printf "%d", s }}')
fi
[ "$bytes" -le {limits.max_total_bytes} ] || {{ echo "{MARK} too-big $bytes"; exit 3; }}
rm -f "$GIT_DIR/index"
g update-index --add -z --stdin < "$list" || fail "update-index"
tree=$(g write-tree) || fail "write-tree"
{keep}
echo "{MARK} tree $tree"
"""
        output = await self._run(script)
        tree = _marked(output, "tree")
        if tree is not None and TREE_ID.fullmatch(tree):
            return tree
        if (count := _marked(output, "too-many")) is not None:
            raise SnapshotError(
                f"The workspace has {count} files, more than the {limits.max_files:,} a snapshot can hold."
            )
        if (size := _marked(output, "too-big")) is not None:
            raise SnapshotError(
                f"The workspace's files add up to {int(size) / MIB:.1f} MiB, "
                f"more than the {limits.max_total_bytes / MIB:.1f} MiB a snapshot can hold."
            )
        raise SnapshotError(f"Taking a snapshot failed: {_tail(output)}")

    async def changes(self, before: str, after: str) -> list[FileChange]:
        """The paths that differ from tree `before` to tree `after`, sorted by path."""
        output = await self._run(f"g diff-tree -r -z --no-renames --name-status {_tree(before)} {_tree(after)}")
        fields = output.split("\0")
        changes: list[FileChange] = []
        # TS: zip(it, it) pairs consecutive items, like chunking the array by 2.
        it = iter(fields)
        for status, path in zip(it, it, strict=False):
            if status[:1] in STATUS:
                changes.append(FileChange(path=path, change=STATUS[status[:1]]))
        return sorted(changes, key=lambda c: c.path)

    async def diff(self, before: str, after: str, path: str, *, max_bytes: int = DIFF_MAX_BYTES) -> FileDiff:
        """How `path` changed from tree `before` to tree `after`: a unified diff, or a note that it is binary or big.

        `path` is taken literally (no pathspec magic), so it can only name that one file.
        """
        start, end = f"{MARK} diff\n", f"\n{MARK} end"
        # head stops reading past the cap; PIPESTATUS keeps git's own exit code, so a failed diff isn't "no change".
        output = await self._run(
            f"""
export GIT_LITERAL_PATHSPECS=1
echo "{MARK} diff"
g diff --no-color --no-ext-diff --no-textconv --no-renames -U3 {_tree(before)} {_tree(after)} -- {shlex.quote(path)} \\
  | head -c {max_bytes + 1}
code=${{PIPESTATUS[0]}}
echo
echo "{MARK} end $code"
"""
        )
        if start not in output or end not in output:
            raise SnapshotError(f"Comparing the file failed: {_tail(output)}")
        # The rest of the end marker's line is git's exit code.
        code = output.rsplit(end, 1)[1].split("\n", 1)[0].strip()
        if code not in ("0", str(SIGPIPE_EXIT)):
            raise SnapshotError(f"Comparing the file failed: {_tail(output)}")
        patch = output.split(start, 1)[1].rsplit(end, 1)[0]
        if len(patch.encode()) > max_bytes:
            return FileDiff(path=path, patch=None, binary=False, too_big=True)
        if any(line.startswith("Binary files ") for line in patch.splitlines()):
            return FileDiff(path=path, patch=None, binary=True, too_big=False)
        return FileDiff(path=path, patch=patch, binary=False, too_big=False)

    async def restore(self, tree: str) -> list[FileChange]:
        """Put the workspace's files back as they were in `tree`, and return what changed since (now undone).

        Only paths that differ are touched: files the snapshot never held (ignored, big, `node_modules`) stay.
        Files made since are removed, with the folders that leaves empty; the others are written from the tree.
        """
        before = _tree(tree)
        now = await self.capture(None)
        changed = await self.changes(before, now)
        if not changed:
            return []
        # Removals first: a path that was a file before may be a folder now, or the other way round.
        script = f"""
g diff-tree -r -z --no-renames --name-only --diff-filter=A {before} {now} | while IFS= read -r -d '' p; do
  rm -f -- "$p" || fail "rm"
  d=$(dirname -- "$p")
  while [ "$d" != "." ] && rmdir -- "$d" 2>/dev/null; do d=$(dirname -- "$d"); done
done
export GIT_INDEX_FILE="$GIT_DIR/agentspace-restore-index"
rm -f "$GIT_INDEX_FILE"
g read-tree {before} || fail "read-tree"
g diff-tree -r -z --no-renames --name-only --diff-filter=DMT {before} {now} | g checkout-index -f -z --stdin \\
  || fail "checkout-index"
echo "{MARK} restored"
"""
        output = await self._run(script)
        if _marked(output, "restored") is None:
            raise SnapshotError(f"Restoring the files failed: {_tail(output)}")
        return changed

    async def archive(self, tree: str) -> bytes:
        """Tree `tree` as a tar of its files (modes and symlinks kept), to copy into another workspace (ADR-054).

        Sent through the command's output as base64, the one channel a sandbox's `exec` has. Raises
        `SnapshotError` when the tree is gone (its repository was lost) or the step fails.
        """
        output = await self._run(
            f"""
g archive --format=tar {_tree(tree)} > "$GIT_DIR/agentspace-archive.tar" || fail "archive"
echo "{MARK} archive"
base64 < "$GIT_DIR/agentspace-archive.tar"
echo
echo "{MARK} end"
rm -f "$GIT_DIR/agentspace-archive.tar"
"""
        )
        start, end = f"{MARK} archive\n", f"\n{MARK} end"
        if start not in output or end not in output:
            raise SnapshotError(f"Reading the files failed: {_tail(output)}")
        encoded = output.split(start, 1)[1].rsplit(end, 1)[0]
        try:
            return base64.b64decode("".join(encoded.split()), validate=True)
        except binascii.Error as exc:
            raise SnapshotError("Reading the files failed: the archive came back damaged.") from exc

    async def _run(self, body: str) -> str:
        """Run `body` with git pointed at the shadow repository, and return its output (stdout and stderr).

        Raises `SnapshotError` when git is missing or the step takes longer than the time limit.
        """
        git = shlex.quote(self.git)
        # Our config only: no system or global file, hooks, line-ending rewrites, fsmonitor or user ignore file.
        # Drop every inherited GIT_* first: a GIT_INDEX_FILE or GIT_OBJECT_DIRECTORY from the caller (a git hook
        # sets them) would send our index and objects into someone else's repository.
        script = f"""
unset $(env | sed -n 's/^\\(GIT_[A-Za-z0-9_]*\\)=.*/\\1/p')
export GIT_DIR={shlex.quote(self.git_dir)} GIT_WORK_TREE="$PWD" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_TERMINAL_PROMPT=0 GIT_OPTIONAL_LOCKS=0 LC_ALL=C
command -v {git} >/dev/null 2>&1 || {{ echo "{MARK} no-git"; exit 2; }}
g() {{ {git} -c core.autocrlf=false -c core.hooksPath=/dev/null -c core.fsmonitor=false -c gc.auto=0 \\
  -c core.excludesFile=/dev/null -c core.symlinks=true -c user.name=agentspace -c user.email=agentspace@localhost \\
  "$@"; }}
fail() {{ echo "{MARK} failed $1"; exit 1; }}
{body}"""
        fd, name = tempfile.mkstemp(prefix="agentspace-snapshot-", suffix=".log")
        os.close(fd)
        out = Path(name)
        try:
            try:
                await self.workspace.exec(script, timeout=self.limits.timeout_seconds, output=out)
            except TimeoutError as exc:
                raise SnapshotError(f"A snapshot step took longer than {self.limits.timeout_seconds:g} s.") from exc
            output = await asyncify(out.read_text)(errors="replace")
        finally:
            with contextlib.suppress(OSError):
                out.unlink()
        if _marked(output, "no-git") is not None:
            raise SnapshotError("git isn't installed in the workspace, so its files can't be snapshotted.")
        return output


def _marked(output: str, key: str) -> str | None:
    """The value after `<MARK> <key>` on a line of `output` ("" when there is none), or None without that line."""
    for line in output.splitlines():
        if line.startswith(f"{MARK} {key}"):
            return line.removeprefix(f"{MARK} {key}").strip()
    return None


def _tail(output: str) -> str:
    """The end of a failed step's output, for its error message."""
    return output.strip()[-ERROR_TAIL_CHARS:] or "no output"


def _tree(tree: str) -> str:
    """`tree`, checked to be a tree id before it reaches a command line."""
    if not TREE_ID.fullmatch(tree):
        raise ValueError(f"Not a tree id: {tree!r}")
    return tree
