"""The `bash` tool, after pi's `packages/coding-agent/src/core/tools/bash.ts`.

The workspace runs the command (ADR-004); `LocalWorkspace` runs it on the host as the API's user,
which is not a sandbox. This module shapes the output: live updates, the tail the model sees, the log.
With `background: true` the command runs as a background task (ADR-055): the call returns its id at once, and
the result reaches the model as a message when the command ends.
"""

import asyncio
import contextlib
import os
import tempfile
import time
from pathlib import Path
from typing import Annotated, Any

from asyncer import asyncify
from pydantic import BaseModel, Field

from agentspace.agent.tool import OnUpdate, Tool, ToolContext, ToolError, ToolResult
from agentspace.ai.messages import TextContent
from agentspace.tasks.port import Background, TaskHandle, TaskLimitError
from agentspace.tools.read import MAX_BYTES, MAX_LINES
from agentspace.workspace import MAX_WHOLE_FILE_BYTES, Workspace

BASH = "bash"
"""The tool's name."""

# Bytes read from the end of the output; twice the cap so a partial first line can be dropped.
TAIL_BYTES = 2 * MAX_BYTES
CHUNK_BYTES = 64 * 1024
# Live output for the UI while a command runs: checked this often, at most this much from the end.
UPDATE_INTERVAL_SECONDS = 0.1
UPDATE_TAIL_BYTES = 8 * 1024
# Where a cut-off command's full output is saved, in the workspace, so the model can `read` it (ADR-035).
FULL_OUTPUT_DIR = ".agentspace/bash"
# The most of one command's output kept there: its end, like the shown text; small enough for `read` to open.
MAX_SAVED_BYTES = MAX_WHOLE_FILE_BYTES
# A command's output is copied to this server's disk as it arrives: past this a foreground command is stopped, so
# one command can't fill the disk other runs share. Background commands use `task_output_max_bytes` (ADR-055).
MAX_OUTPUT_BYTES = 50 * 1024 * 1024
# The longest `timeout` a call may ask for, as long as a background command may run by default (ADR-055).
MAX_TIMEOUT_SECONDS = 1800


class BashParams(BaseModel):
    """Arguments of the `bash` tool."""

    command: Annotated[str, Field(description="Shell command to execute")]
    timeout: Annotated[
        float | None,
        Field(gt=0, le=MAX_TIMEOUT_SECONDS, description="Timeout in seconds (optional, no default timeout)"),
    ] = None
    # The last sentence is how the model learns about live previews (ADR-061): static, so the prompt cache holds.
    background: Annotated[
        bool,
        Field(
            description="Run it as a background task and return at once with its task id, for commands that take "
            "minutes (builds, test suites, servers that exit). Its result arrives as a message when it ends. "
            "Also for a web app's dev server: while it runs in the workspace folder, the user sees the app live in "
            "the chat's Preview pane, on whatever port it listens on."
        ),
    ] = False


BACKGROUND_NOTE = (
    "You'll get its result as a message when it ends. Don't poll it or wait: go on with other work, or end your "
    "reply if there is nothing else to do. Use the `task` tool only to check on it early or to stop it."
)
"""What the model reads after starting a background command."""

OUTPUT_CHECK_MIN_SECONDS = 0.01
"""The soonest the output size is checked again: how long a runaway writer has to overshoot its cap."""

OUTPUT_CHECK_MAX_SECONDS = 1.0
"""The longest between output size checks, for a command whose output grows slowly or not at all."""


# TS: class BashTool extends Tool<BashParams>
class BashTool(Tool[BashParams]):
    """Runs a shell command in the workspace and returns the end of its output."""

    name = BASH
    needs_approval = True  # runs any program: the user allows it first (ADR-039)
    description = (
        "Execute a bash command in the workspace folder. Returns stdout and stderr. Output is truncated to the "
        f"last {MAX_LINES} lines or {MAX_BYTES // 1024}KB, whichever is hit first; if truncated, the full output is "
        f"saved to a file in {FULL_OUTPUT_DIR}/ in the workspace. "
        "Background processes the command starts are killed when it exits. "
        "Optionally provide a timeout in seconds. For a slow command, set `background` to keep working while it runs."
    )
    params = BashParams
    snippet = "Execute bash commands (ls, grep, find, etc.)"

    def __init__(self, background: Background | None = None, *, max_output_bytes: int = MAX_OUTPUT_BYTES) -> None:
        self.background = background
        """Where background commands start; None in a subagent's run, which can't have them (ADR-055)."""
        self.max_output_bytes = max_output_bytes
        """A foreground command whose output passes this is stopped."""

    async def execute(self, args: BashParams, ctx: ToolContext) -> ToolResult:
        """Run the command; a non-zero exit or a timeout becomes an error result that still carries the output."""
        if args.background:
            return await self.start_background(args, ctx)
        return await run_command(
            ctx.workspace,
            args.command,
            timeout=args.timeout,
            on_update=ctx.on_update,
            max_output_bytes=self.max_output_bytes,
        )

    async def start_background(self, args: BashParams, ctx: ToolContext) -> ToolResult:
        """Start the command as a background task and say so; an error result if it can't start."""
        if self.background is None:
            raise ToolError("Background commands aren't available here. Run it without `background`.")
        background = self.background
        # The call's own timeout if shorter, never longer than a task may run.
        timeout = min(args.timeout or background.command_timeout, background.command_timeout)

        async def work(task: TaskHandle) -> ToolResult:
            """The command, its live output shown on the task."""

            async def on_update(partial: ToolResult) -> None:
                """Hand each tail of the output to the task list."""
                await task.report("".join(c.text for c in partial.content if isinstance(c, TextContent)))

            return await run_command(
                ctx.workspace,
                args.command,
                timeout=timeout,
                on_update=on_update,
                max_output_bytes=background.output_max_bytes,
                timeout_is_cap=args.timeout is None,
            )

        try:
            row = await background.start("bash", args.command, ctx.tool_call_id or "", work)
        except TaskLimitError as exc:
            raise ToolError(str(exc)) from exc
        return ToolResult.text(
            f"Started in the background as task {row.id} (stopped after {timeout:g} seconds). {BACKGROUND_NOTE}",
            {"task_id": row.id, "background": True, "timeout_seconds": timeout},
        )


async def run_command(
    workspace: Workspace,
    command: str,
    *,
    timeout: float | None,
    on_update: OnUpdate | None,
    max_output_bytes: int | None = None,
    timeout_is_cap: bool = False,
) -> ToolResult:
    """Run one command in the workspace and shape its result: the end of its output, why it failed, details.

    With `max_output_bytes`, a command whose output passes it is killed. `timeout_is_cap` says the timeout is
    the app's limit for background commands, not one the model asked for, so the message says so.
    """
    log = new_log_file()
    started = time.monotonic()  # TS: performance.now(), in seconds
    exit_code: int | None = None
    too_big = False
    watcher = asyncio.create_task(watch_output(log, on_update)) if on_update else None
    running = asyncio.create_task(workspace.exec(command, timeout=timeout, output=log))
    guard = asyncio.create_task(guard_size(log, max_output_bytes, running)) if max_output_bytes else None
    try:
        exit_code = await running
    except TimeoutError:
        pass  # `exit_code` stays None; reported below with the output so far
    except asyncio.CancelledError:
        if guard is None or not guard.done() or guard.cancelled():
            log.unlink(missing_ok=True)  # the run is gone; nobody will read this output
            running.cancel()
            raise
        too_big = True  # the guard stopped it; the output so far is the result
    finally:
        # Stop live updates before the final read; the end event carries the full result.
        for helper in (watcher, guard):
            if helper is not None and not helper.done():
                helper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await helper

    saved_as = f"{FULL_OUTPUT_DIR}/{log.name}"
    try:
        # TS: render_output reads a possibly large file (blocking); asyncify runs it on a worker thread.
        text, details = await asyncify(render_output)(log, saved_as)
        if details["truncated"]:
            text = await save_full_output(workspace, log, saved_as, text)
    except BaseException:
        # Cancelled mid-read (a server shutting down): nobody will read this output, and it can be huge.
        log.unlink(missing_ok=True)
        raise
    # TS: `|=` merges into the dict in place, like Object.assign(details, {...}).
    details |= {"exit_code": exit_code, "wall_time_seconds": round(time.monotonic() - started, 1)}
    if too_big:
        return error(text, f"Command stopped: its output passed {size_label(max_output_bytes or 0)}.", details)
    if exit_code is None:
        details["status"] = "timed_out"
        if timeout is None:
            # The workspace's own limit (a sandbox has one, ADR-035); the model can ask for more time.
            return error(text, "Command timed out at the workspace's time limit. Pass a longer `timeout`.", details)
        if timeout_is_cap:
            return error(text, f"Command stopped at the {timeout:g}-second limit for background commands.", details)
        return error(text, f"Command timed out after {timeout:g} seconds", details)
    if exit_code != 0:
        return error(text, f"Command exited with code {exit_code}", details)
    return ToolResult.text(text or "(no output)", details)


def size_label(size: int) -> str:
    """A byte count for people: `50 MB`, `100 KB`."""
    return f"{size // (1024 * 1024)} MB" if size >= 1024 * 1024 else f"{max(1, size // 1024)} KB"


async def guard_size(log: Path, max_bytes: int, running: "asyncio.Task[int]") -> None:
    """Cancel `running` once the output file passes `max_bytes`, then return.

    The file can't be watched for growth portably, so it's polled: soon after the start, then again before
    the cap could be reached at the rate the output is growing. A command like `yes` writes over a GB a
    second, so a fixed one-second poll let it run gigabytes past a cap; this one stops it within
    `OUTPUT_CHECK_MIN_SECONDS` of writing, while a quiet command costs one check a second.
    """
    delay, size, checked = OUTPUT_CHECK_MIN_SECONDS, 0, time.monotonic()
    while not running.done():
        await asyncio.sleep(delay)
        now, new_size = time.monotonic(), log.stat().st_size
        if new_size > max_bytes:
            running.cancel()
            return
        rate = (new_size - size) / max(now - checked, 1e-6)  # bytes a second since the last check
        # Half the time the cap is away at this rate, so a steady writer is caught near it, never far past.
        until_cap = (max_bytes - new_size) / rate / 2 if rate > 0 else OUTPUT_CHECK_MAX_SECONDS
        delay = min(max(until_cap, OUTPUT_CHECK_MIN_SECONDS), OUTPUT_CHECK_MAX_SECONDS)
        size, checked = new_size, now


async def watch_output(log: Path, on_update: OnUpdate) -> None:
    """Until cancelled, send the end of the output every `UPDATE_INTERVAL_SECONDS` if it grew."""
    sent_size = 0
    while True:
        await asyncio.sleep(UPDATE_INTERVAL_SECONDS)
        size = log.stat().st_size
        if size != sent_size:
            sent_size = size
            await on_update(ToolResult.text(await asyncify(read_tail)(log, UPDATE_TAIL_BYTES)))


def read_tail(log: Path, max_bytes: int) -> str:
    """The last `max_bytes` of the output, starting at a line break when it had to cut."""
    with log.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - max_bytes))
        text = f.read().decode("utf-8", errors="replace")
    if size > max_bytes and "\n" in text:
        text = text.split("\n", 1)[1]  # the cut landed mid-line; drop that partial line
    return text


def error(text: str, status: str, details: dict[str, Any]) -> ToolResult:
    """A failed result: the output so far, then why it failed."""
    message = f"{text}\n\n{status}" if text else status
    return ToolResult(content=[TextContent(text=message)], details=details, is_error=True)


def new_log_file() -> Path:
    """An empty temp file for one command's full output; kept only if the shown output gets truncated."""
    fd, name = tempfile.mkstemp(prefix="agentspace-bash-", suffix=".log")
    os.close(fd)
    return Path(name)


async def save_full_output(workspace: Workspace, log: Path, saved_as: str, text: str) -> str:
    """Copy the local log into the workspace at `saved_as` and delete it; `text` gets a note if that failed."""
    try:
        data = await asyncify(read_end)(log, MAX_SAVED_BYTES)
        await workspace.write_file(saved_as, data)
    except ToolError as exc:
        return f"{text}\n[The full output could not be saved: {exc}]"
    finally:
        log.unlink(missing_ok=True)
    return text


def read_end(log: Path, max_bytes: int) -> bytes:
    """The last `max_bytes` of the file (all of it when smaller)."""
    with log.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - max_bytes))
        return f.read()


def render_output(log: Path, saved_as: str) -> tuple[str, dict[str, Any]]:
    """The text the model sees (the end of the output, cut at the caps) and the details for the UI.

    When something was cut, the note points at `saved_as`, where the caller saves the full output;
    otherwise `log` is deleted, since the text already has everything.
    """
    size = log.stat().st_size
    newlines = 0
    with log.open("rb") as f:
        last_byte = b""
        while chunk := f.read(CHUNK_BYTES):  # TS: `:=` assigns and tests, like while ((chunk = read()).length)
            newlines += chunk.count(b"\n")
            last_byte = chunk[-1:]
        f.seek(max(0, size - TAIL_BYTES))
        tail = f.read()
    total_lines = newlines + (1 if last_byte not in (b"", b"\n") else 0)

    text = tail.decode("utf-8", errors="replace").removesuffix("\n")
    if size > len(tail) and "\n" in text:
        text = text.split("\n", 1)[1]  # the tail starts mid-line; drop that partial line

    # Take lines from the end until either cap would be crossed.
    lines = text.split("\n") if text else []
    shown: list[str] = []
    used = 0
    for line in reversed(lines):
        line_bytes = len(line.encode()) + 1
        if len(shown) >= MAX_LINES or used + line_bytes > MAX_BYTES:
            break
        shown.append(line)
        used += line_bytes
    shown.reverse()

    partial_line = not shown and bool(lines)
    if partial_line:
        # The last line alone is over the cap: show its end.
        shown = [lines[-1].encode()[-MAX_BYTES:].decode(errors="ignore")]
    elif len(shown) == total_lines:
        log.unlink()
        return "\n".join(shown), {"truncated": False}

    if partial_line:
        note = f"[Showing the last {MAX_BYTES // 1024}KB of line {total_lines}. Full output: {saved_as}]"
    else:
        note = f"[Showing lines {total_lines - len(shown) + 1}-{total_lines} of {total_lines}. Full output: {saved_as}]"
    return "\n".join(shown) + f"\n\n{note}", {"truncated": True, "full_output_path": saved_as}
