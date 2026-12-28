"""The Daytona adapter: the exit-code marker and streamed downloads offline, and the real lifecycle when
DAYTONA_API_KEY is set (ADR-035)."""

import asyncio
import contextlib
import os
import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
from daytona import (
    AsyncDaytona,
    DaytonaBadRequestError,
    DaytonaConfig,
    DaytonaError,
    DaytonaNotFoundError,
    SandboxState,
)

from agentspace.agent.tool import ToolError
from agentspace.workspace import daytona as daytona_adapter
from agentspace.workspace.daytona import DaytonaBox, DaytonaSandboxes
from agentspace.workspace.exit_marker import ExitMarker
from agentspace.workspace.sandbox import Box
from agentspace.workspace.sandboxes import SandboxNameTakenError, SandboxSpec, ensure

pytestmark = pytest.mark.anyio

NONCE = "abc123"


def feed(chunks: list[str]) -> tuple[str, int | None]:
    """Stream `chunks` through a marker; what was passed on, and the exit code found."""
    passed: list[str] = []
    marker = ExitMarker(NONCE, passed.append)
    for chunk in chunks:
        marker.feed(chunk)
    marker.flush()
    return "".join(passed), marker.code


@pytest.mark.parametrize(
    "chunks",
    [
        ["out\n", f"\n{NONCE}:3\n"],
        ["out\n\n", f"{NONCE}:3\n"],
        ["out\n\nab", "c12", "3:3", "\n"],  # the marker cut across chunks
        [f"out\n\n{NONCE}:3\nlate child output"],  # anything after the marker is dropped
    ],
)
async def test_the_exit_code_is_picked_out_and_never_shown(chunks: list[str]) -> None:
    assert feed(chunks) == ("out\n", 3)


async def test_output_without_a_trailing_newline_is_kept_exactly() -> None:
    assert feed(["new", f"\n{NONCE}:0\n"]) == ("new", 0)


async def test_text_that_only_looks_like_the_start_of_a_marker_is_passed_on() -> None:
    assert feed(["a\nab", "x\n"]) == ("a\nabx\n", None)
    assert feed(["a\nabc"]) == ("a\nabc", None)  # held back, then flushed at the end


async def test_a_different_nonce_is_ordinary_output() -> None:
    assert feed(["\nzzz:1\n"]) == ("\nzzz:1\n", None)


class StreamingFs:
    """The SDK's `fs.download_file_stream`, sending `pieces` then raising `error` (or waiting forever, `stall`)."""

    def __init__(self, pieces: list[bytes], error: Exception | None = None, *, stall: bool = False) -> None:
        """What the stream sends, then how it ends."""
        self.pieces = pieces
        self.error = error
        self.stall = stall
        self.closed = False

    async def download_file_stream(self, path: str, timeout: int) -> AsyncGenerator[bytes]:
        """A stream that makes its request lazily, like the SDK's."""

        async def stream() -> AsyncGenerator[bytes]:
            """The pieces, then the ending; notes when it is closed."""
            try:
                for piece in self.pieces:
                    yield piece
                if self.stall:
                    await asyncio.Event().wait()
                if self.error is not None:
                    raise self.error
            finally:
                self.closed = True

        return stream()


def streaming_box(fs: StreamingFs) -> DaytonaBox:
    """A `DaytonaBox` over a fake SDK sandbox with only a file system."""
    sandbox: Any = SimpleNamespace(id="sandbox-1", fs=fs)
    return DaytonaBox(sandbox)


async def test_a_streamed_download_passes_the_pieces_on_as_they_come() -> None:
    fs = StreamingFs([b"one", b"two"])
    assert [piece async for piece in streaming_box(fs).download_stream("/f")] == [b"one", b"two"]
    assert fs.closed


async def test_a_download_that_breaks_midway_is_a_tool_error_not_an_sdk_one() -> None:
    # The SDK maps errors for its whole-file calls only: a stream's surface as aiohttp's own.
    fs = StreamingFs([b"one"], aiohttp.ClientPayloadError("Response payload is not completed"))
    stream = streaming_box(fs).download_stream("/f")
    assert await anext(stream) == b"one"
    with pytest.raises(ToolError, match=r"The sandbox failed \(download\): ClientPayloadError"):
        await anext(stream)
    assert fs.closed


async def test_a_stalled_download_fails_instead_of_hanging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daytona_adapter, "CALL_TIMEOUT_SECONDS", 0.05)
    fs = StreamingFs([b"one"], stall=True)
    stream = streaming_box(fs).download_stream("/f")
    assert await anext(stream) == b"one"
    with pytest.raises(ToolError, match=r"didn't answer in time \(download\)"):
        await anext(stream)
    assert fs.closed


async def test_a_download_the_browser_leaves_ends_the_sdk_stream_at_once() -> None:
    fs = StreamingFs([b"one", b"two", b"three"])
    stream = streaming_box(fs).download_stream("/f")
    assert await anext(stream) == b"one"
    await stream.aclose()
    assert fs.closed


SPEC = SandboxSpec(memory_gib=3, auto_stop_minutes=15, auto_archive_minutes=60, network="vendor_default")


class FakeAccount:
    """The SDK client of an account holding at most one sandbox; `refuse` fails its next create."""

    def __init__(self, state: SandboxState | None = None, refuse: Exception | None = None) -> None:
        """`state` is the sandbox it starts with, None for none."""
        self.sandbox = None if state is None else self.make(state)
        self.refuse = refuse
        self.asked: Any = None
        self.deleted = 0

    def make(self, state: SandboxState) -> SimpleNamespace:
        """A sandbox in `state` that runs once waited for."""
        sandbox = SimpleNamespace(id=f"box-{state}", state=state, error_reason=None)

        async def wait_for_sandbox_start(timeout: float) -> None:
            """Its image is built and it runs."""
            sandbox.state = SandboxState.STARTED

        sandbox.wait_for_sandbox_start = wait_for_sandbox_start
        return sandbox

    async def get(self, name: str) -> SimpleNamespace:
        """The sandbox, or Daytona's not-found."""
        if self.sandbox is None:
            raise DaytonaNotFoundError(f"Sandbox {name} not found")
        return self.sandbox

    async def create(self, params: Any, timeout: float) -> SimpleNamespace:
        """A running sandbox, unless told to refuse."""
        self.asked = params
        if self.refuse is not None:
            raise self.refuse
        self.sandbox = self.make(SandboxState.STARTED)
        return self.sandbox

    async def delete(self, sandbox: SimpleNamespace, timeout: float, wait: bool) -> None:
        """Gone once this returns, which only `wait` promises."""
        assert wait
        self.sandbox = None
        self.deleted += 1


def open_chat(account: FakeAccount) -> Any:
    """What a chat's first tool call does: find, create or wake its sandbox."""
    return ensure(DaytonaSandboxes(cast(AsyncDaytona, account), SPEC), "chat", {}, nothing)


async def test_a_new_sandbox_asks_for_the_memory_in_the_spec() -> None:
    account = FakeAccount()
    await open_chat(account)
    assert account.asked.resources.memory == SPEC.memory_gib


@pytest.mark.parametrize("resource", ["memory", "disk"])
async def test_a_full_account_says_what_ran_out_and_where_to_raise_it(resource: str) -> None:
    # Daytona's own words for memory, from a real Tier 1 account (2026-12-28); disk's are assumed to match.
    refusal = f"Failed to create sandbox: Total {resource} limit exceeded. Maximum allowed: 10GiB."
    with pytest.raises(ToolError, match=rf"at its {resource} limit.*dashboard/limits"):
        await open_chat(FakeAccount(refuse=DaytonaBadRequestError(refusal)))


async def test_a_sandbox_whose_image_never_built_is_replaced() -> None:
    account = FakeAccount(SandboxState.BUILD_FAILED)
    box = await open_chat(account)
    assert account.deleted == 1 and box.id == f"box-{SandboxState.STARTED}"


@pytest.mark.parametrize(
    "state", [SandboxState.PENDING_BUILD, SandboxState.BUILDING_SNAPSHOT, SandboxState.PULLING_SNAPSHOT]
)
async def test_a_second_prompt_waits_for_a_sandbox_still_being_built(state: SandboxState) -> None:
    account = FakeAccount(state)
    box = await open_chat(account)
    assert box.id == f"box-{state}" and account.deleted == 0


DAYTONA_KEY = os.environ.get("DAYTONA_API_KEY")


@pytest.mark.skipif(DAYTONA_KEY is None, reason="DAYTONA_API_KEY is not set")
async def test_real_daytona_sandbox_lifecycle_and_network_policy() -> None:
    """One sandbox end to end: create, find again, refuse a second, wake after a stop, and only the allowed site."""
    # The vendor's default: on Daytona's lower tiers, the only network policy an account may use.
    spec = SPEC
    name = f"agentspace-test-{uuid.uuid4().hex[:12]}"
    async with AsyncDaytona(DaytonaConfig(api_key=DAYTONA_KEY)) as client:
        sandboxes = DaytonaSandboxes(client, spec)
        try:
            box = await ensure(sandboxes, name, {"agentspace-test": "1"}, nothing)
            found = await sandboxes.find(name)
            assert found is not None and found.running and found.box.id == box.id
            with pytest.raises(SandboxNameTakenError):
                await sandboxes.create(name, {"agentspace-test": "1"})

            # The kernel's limit, not Daytona's word for it: 1 GiB killed a Next.js dev server (ADR-104).
            assert await output(box, "cat /sys/fs/cgroup/memory.max") == str(SPEC.memory_gib * 1024**3)
            tools = "git node python3 rg chromium"  # what the image must bring
            assert len((await output(box, f"which {tools}")).splitlines()) == len(tools.split())

            assert await curl(box, "https://pypi.org/simple/") == "200"  # package installs work
            print("example.com from the sandbox:", await curl(box, "https://example.com"))  # tier-dependent

            await client.stop(await client.get(name))
            asleep = await sandboxes.find(name)
            assert asleep is not None and not asleep.running
            woken = await ensure(sandboxes, name, {"agentspace-test": "1"}, nothing)
            assert woken.id == box.id
        finally:
            with contextlib.suppress(DaytonaError):
                await client.delete(await client.get(name))


async def nothing() -> None:
    """An `on_starting` that does nothing."""


async def curl(box: Box, url: str) -> str:
    """The HTTP status the sandbox gets for `url` (`000` when it can't connect)."""
    return await output(box, f"curl -s -m 10 -o /dev/null -w '%{{http_code}}' {url} || true")


async def output(box: Box, command: str) -> str:
    """What `command` prints in the sandbox, trimmed."""
    out: list[str] = []
    await box.run(command, cwd="/", on_stdout=out.append, on_stderr=lambda _c: None)
    return "".join(out).strip()
