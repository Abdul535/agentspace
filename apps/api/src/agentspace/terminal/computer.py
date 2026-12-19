"""Where a session's terminal runs (ADR-062): its folder on this server, or its sandbox, found without waking it.

Like the files panel (ADR-058), looking never starts or creates a sandbox: that happens only with `start=True`,
which the web app sends when the user clicks "Wake it" or "Start it". A sandbox costs money while it runs.
"""

import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from agentspace.agent.tool import ToolError
from agentspace.config import Settings
from agentspace.terminal.local import open_local_terminal
from agentspace.workspace.sandbox import Box, OnBytes, Terminal, TerminalSize
from agentspace.workspace.sandboxes import Sandboxes, SandboxKeyError, ensure, sandbox_name, workspace_folder

# Opens a shell of the given size whose output goes to the callback.
type OpenShell = Callable[[TerminalSize, OnBytes], Awaitable[Terminal]]
# Why there is no computer to open a shell on now.
type AwayStatus = Literal["asleep", "empty", "off", "no_key"]


@dataclass(frozen=True)
class Computer:
    """A session's computer, ready for a shell."""

    open_shell: OpenShell


@dataclass(frozen=True)
class NoComputer:
    """No shell can open right now, and why, in words the panel shows."""

    status: AwayStatus
    message: str


class ComputerError(Exception):
    """The sandbox vendor failed (unreachable, refused); the message is safe to show."""


def _asleep(settings: Settings) -> NoComputer:
    """The answer for a sandbox that exists but isn't running."""
    return NoComputer(
        "asleep",
        f"It went to sleep after {settings.sandbox_auto_stop_minutes} idle minutes, to save cost. Its files are kept.",
    )


EMPTY = NoComputer(
    "empty",
    "The agent gets one the first time it uses a tool, or you can start one now.",
)
NO_KEY = NoComputer(
    "no_key",
    "This chat's computer runs on your own Daytona account. Add your Daytona API key to open a terminal.",
)
OFF = NoComputer(
    "off",
    "The terminal is off on this server: with the local backend it would run commands here, unsandboxed. "
    "Set AGENTSPACE_ENABLE_BASH=true to allow it, or use the daytona backend.",
)


# The sandbox's shell is zsh; its default prompt is the sandbox id. Show the folder instead, dimmed, like local.
SANDBOX_SHELL_ENV = {"TERM": "xterm-256color", "PROMPT": "%F{8}%~%f %# "}


def _sandbox_shell(box: Box, root: str) -> OpenShell:
    """Opens shells in the sandbox's workspace folder."""

    async def open_shell(size: TerminalSize, on_output: OnBytes) -> Terminal:
        """A new shell in the sandbox."""
        return await box.terminal(cwd=root, env=SANDBOX_SHELL_ENV, on_output=on_output, size=size)

    return open_shell


async def find_computer(
    workspace_id: str, *, settings: Settings, sandboxes: Sandboxes | None, start: bool
) -> Computer | NoComputer:
    """The computer of `workspace_id`'s session, or why there is none; wakes or creates a sandbox only if `start`.

    Raises `ComputerError` when the vendor fails.
    """
    if settings.workspace_backend == "local":
        if not settings.enable_bash:
            return OFF
        folder = settings.workspaces_dir / workspace_id
        # A folder here costs nothing, unlike a sandbox, so it is made without asking.
        folder.mkdir(parents=True, exist_ok=True)
        return Computer(lambda size, on_output: open_local_terminal(folder, size, on_output))
    if sandboxes is None:
        raise RuntimeError("The daytona workspace backend needs `sandboxes`.")
    name = sandbox_name(settings.sandbox_prefix, workspace_id)
    root = workspace_folder(sandboxes.home)
    try:
        found = await sandboxes.find(name)
        if found is not None and found.running:
            return Computer(_sandbox_shell(found.box, root))
        if not start:
            return EMPTY if found is None else _asleep(settings)
        if found is not None:
            return Computer(_sandbox_shell(await sandboxes.start(name), root))
        labels = {"agentspace.session": workspace_id, "agentspace.prefix": settings.sandbox_prefix}
        box = await ensure(sandboxes, name, labels, _nothing)
        # A new sandbox has no workspace folder until a run makes one; the shell starts in it.
        errors: list[str] = []
        mkdir = f"mkdir -p {shlex.quote(root)}"
        code = await box.run(mkdir, cwd="/", on_stdout=lambda _: None, on_stderr=errors.append)
        if code != 0:
            raise ComputerError(f"Couldn't make the workspace folder: {''.join(errors).strip() or f'exit {code}'}")
        return Computer(_sandbox_shell(box, root))
    except SandboxKeyError:
        return NO_KEY
    except ToolError as exc:
        raise ComputerError(f"This chat's computer couldn't be reached: {exc}") from exc


async def _nothing() -> None:
    """`ensure` tells its caller when it has to wait; the panel already shows that it is starting."""
