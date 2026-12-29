"""The Docker backend (ADR-106): its idle timer and preview relay offline, and the real lifecycle, limits, terminals and
previews when Docker has the sandbox image. The file and command contract is in `test_workspace.py`."""

import asyncio
import os
import subprocess
import time
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from docker_sandbox import NO_DOCKER, SPEC, remove
from pydantic import ValidationError

from agentspace.agent.tool import ToolError
from agentspace.config import Settings
from agentspace.terminal.local import LocalTerminal, open_on_pty
from agentspace.workspace import docker_guest
from agentspace.workspace.docker import DockerBox, DockerSandboxes
from agentspace.workspace.exit_marker import ExitMarker
from agentspace.workspace.sandbox import SandboxWorkspace, TerminalSize
from agentspace.workspace.sandboxes import SandboxNameTakenError, ensure

pytestmark = pytest.mark.anyio
needs_docker = pytest.mark.skipif(NO_DOCKER is not None, reason=str(NO_DOCKER))

TOKEN = "0a1b2c3d4e5f"


def test_a_network_policy_docker_cannot_apply_is_refused_at_startup() -> None:
    with pytest.raises(ValidationError, match="needs the daytona backend"):
        Settings(_env_file=None, workspace_backend="docker", sandbox_network="blocked")


async def test_a_sandbox_stops_only_after_nothing_touched_it_for_the_idle_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = tmp_path / "active"
    active.touch()
    os.utime(active, (0, 0))  # left from before it slept: must not stop a sandbox that just woke
    monkeypatch.setattr(docker_guest, "ACTIVE_FILE", str(active))
    timer = asyncio.create_task(docker_guest.stop_when_idle(0.4))
    for _ in range(6):
        await asyncio.sleep(0.1)
        active.touch()
    active.unlink()  # a command may empty /tmp; that is activity, not a crash
    await asyncio.sleep(0.1)
    assert not timer.done()
    await asyncio.wait_for(timer, 5)


@pytest.fixture
async def relay_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[int]:
    """The preview relay on a free port here, for the container id `TOKEN`."""
    monkeypatch.setattr(docker_guest, "ACTIVE_FILE", str(tmp_path / "active"))
    server = await asyncio.start_server(lambda r, w: docker_guest.relay(r, w, TOKEN), "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


async def ask(port: int, host: str) -> bytes:
    """The whole answer to one request with this Host header."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET /page HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
    answer = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return answer


async def test_the_relay_reaches_the_named_port_and_only_with_the_containers_id(relay_port: int) -> None:
    async def app(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """An app that answers with the request it got."""
        head = await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\n\r\ngot " + head)
        writer.close()

    server = await asyncio.start_server(app, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert b"got GET /page" in await ask(relay_port, f"{port}-{TOKEN}.localhost:{relay_port}")
        for wrong in (f"{port}-ffffffffffff.localhost:{relay_port}", f"localhost:{relay_port}", f"{port}.localhost"):
            assert b"404 Not Found" in await ask(relay_port, wrong)
    finally:
        server.close()
    assert b"isn't answering" in await ask(relay_port, f"{port}-{TOKEN}.localhost:{relay_port}")
    assert b"isn't answering" in await ask(relay_port, f"99999-{TOKEN}.localhost:{relay_port}")


async def nothing() -> None:
    """An `on_starting` that does nothing."""


async def output(box: DockerBox, command: str, cwd: str = "/") -> str:
    """What `command` prints in the sandbox, trimmed."""
    out: list[str] = []
    await box.run(command, cwd=cwd, on_stdout=out.append, on_stderr=out.append)
    return "".join(out).strip()


async def until(check: str, box: DockerBox) -> None:
    """Wait until the shell command `check` succeeds in the sandbox."""
    async with asyncio.timeout(15):
        while await box.run(check, cwd="/", on_stdout=lambda _: None, on_stderr=lambda _: None) != 0:
            await asyncio.sleep(0.1)


@pytest.fixture
async def name() -> AsyncGenerator[str]:
    """A name for the test's container, which is deleted afterwards."""
    name = f"agentspace-test-{uuid.uuid4().hex[:12]}"
    yield name
    await asyncio.to_thread(remove, name)


@needs_docker
async def test_a_sandbox_is_made_once_with_daytonas_limits_and_wakes_with_its_files(name: str) -> None:
    sandboxes = DockerSandboxes(SPEC)
    assert await sandboxes.find(name) is None
    first, second = await asyncio.gather(*(ensure(sandboxes, name, {"agentspace-test": "1"}, nothing) for _ in "ab"))
    assert first.id == second.id  # two prompts at once share one
    box = DockerBox(first.id)
    with pytest.raises(SandboxNameTakenError):
        await sandboxes.create(name, {})

    # What a real sandbox reports (measured 2026-12-28): memory, no swap, one CPU, processes, open files, the user.
    limits = "cd /sys/fs/cgroup; cat memory.max memory.swap.max cpu.max pids.max; ulimit -n; id -un; echo ~"
    assert (await output(box, limits)).split("\n") == [
        *(str(SPEC.memory_gib * 1024**3), "0", "100000 100000", "16384", "1048576", "daytona", "/home/daytona")
    ]
    assert "import" not in await output(box, "ps axo args")  # an agent listing processes doesn't get our source
    tools = "git node python3 rg chromium"
    assert len((await output(box, f"which {tools}")).splitlines()) == len(tools.split())

    await box.upload("/home/daytona/workspace/kept.txt", b"kept")
    subprocess.run(["docker", "stop", "--time", "2", name], check=True, capture_output=True)
    asleep = await sandboxes.find(name)
    assert asleep is not None and not asleep.running
    with pytest.raises(ToolError, match="stopped. Its files are kept"):
        await box.kind("/")
    woken = await ensure(sandboxes, name, {}, nothing)
    assert woken.id == box.id and await woken.download("/home/daytona/workspace/kept.txt") == b"kept"


@needs_docker
async def test_an_idle_sandbox_stops_by_itself_but_not_under_a_running_command(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agentspace.workspace.docker.KEEPALIVE_SECONDS", 0.5)
    # TS: `replace` is `{ ...SPEC, auto_stop_minutes: 0.05 }`; three seconds, where the setting takes whole minutes.
    sandboxes = DockerSandboxes(replace(SPEC, auto_stop_minutes=0.05))
    box = await sandboxes.create(name, {})
    assert await output(box, "sleep 5; echo done") == "done"
    started = time.monotonic()
    while (found := await sandboxes.find(name)) is not None and found.running:
        assert time.monotonic() - started < 15, "the idle sandbox never stopped"
        await asyncio.sleep(0.2)
    assert found is not None  # stopped, not deleted


@needs_docker
async def test_a_sandbox_whose_api_died_while_making_it_works_after_the_next_try(name: str) -> None:
    sandboxes = DockerSandboxes(SPEC)
    box = await sandboxes.create(name, {})
    # As if the API had died before sending the main program: it isn't there when the container starts.
    await output(box, "rm /tmp/.agentspace-guest.py")
    subprocess.run(["docker", "stop", "--time", "1", name], check=True, capture_output=True)
    await ensure(sandboxes, name, {}, nothing)
    await until("pgrep -f agentspace-gues[t].py", box)


@needs_docker
async def test_a_command_the_sandbox_stops_under_fails_instead_of_reporting_an_exit_code(name: str) -> None:
    box = await DockerSandboxes(SPEC).create(name, {})
    command = asyncio.create_task(output(box, "touch /tmp/running; sleep 60"))
    await until("test -e /tmp/running", box)
    subprocess.run(["docker", "stop", "--time", "1", name], check=True, capture_output=True)
    with pytest.raises(ToolError, match="stopped while the command ran"):
        await asyncio.wait_for(command, 10)


@needs_docker
async def test_a_command_cancelled_as_it_starts_does_not_run_on(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    box = await DockerSandboxes(SPEC).create(name, {})
    # A busy machine: the command begins a moment after the cancel, so its process group isn't there to kill yet.
    wrap = ExitMarker.wrap
    with monkeypatch.context() as slow:
        slow.setattr(ExitMarker, "wrap", lambda *args, **kwargs: f"sleep 1 && {wrap(*args, **kwargs)}")
        command = asyncio.create_task(output(box, "sleep 4321"))
        await asyncio.sleep(0.5)
        command.cancel()
        await asyncio.gather(command, return_exceptions=True)
    assert await output(box, "sleep 1; pgrep -f 'sleep 432[1]' || echo none") == "none"


@needs_docker
async def test_a_terminal_is_a_real_one_and_closing_it_ends_what_runs_in_it(name: str) -> None:
    box = await DockerSandboxes(SPEC).create(name, {})
    screen = bytearray()  # TS: a growable byte buffer
    env = {"TERM": "xterm-256color", "SECRET": "two\nlines", "PATH": "/usr/bin:/bin"}
    terminal = await box.terminal(cwd="/tmp", env=env, on_output=screen.extend, size=TerminalSize(97, 31))
    command = b'stty size > size; print -rn -- "$SECRET" > secret; pwd > where; echo $0 > shell; sleep 9876 &\n'
    await terminal.send(command)
    await until("pgrep -f 'sleep 987[6]'", box)  # the brackets keep pgrep from finding its own command line
    assert await output(box, "cat size where shell secret", "/tmp") == "31 97\n/tmp\n/usr/bin/zsh\ntwo\nlines"

    await terminal.resize(TerminalSize(120, 40))
    # `docker exec` passes the new size on a moment later, so the shell looks until it has arrived.
    await terminal.send(b'until [ "$(stty size)" = "40 120" ]; do sleep 0.1; done; touch resized\n')
    await until("test -e /tmp/resized", box)

    await terminal.kill()
    assert await output(box, "pgrep -x zsh || echo none") == "none"
    assert await output(box, "pgrep -f 'sleep 987[6]' || echo none") == "none"

    other = await box.terminal(cwd="/tmp", env={}, on_output=screen.extend)
    await other.send(b"exit 7\n")
    assert await asyncio.wait_for(other.wait(), 10) == 7


@needs_docker
async def test_a_sandboxs_variables_never_reach_a_program_on_this_machine(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They are the user's (an MCP server's), and one like LD_PRELOAD would run code in the `docker` command here."""
    box = await DockerSandboxes(SPEC).create(name, {})
    started: list[str] = []

    async def spy(args: Sequence[str], *, env: Mapping[str, str], **rest: Any) -> LocalTerminal:
        """The real terminal, noting everything the program on this machine is given."""
        started.extend([*args, *env, *env.values()])
        return await open_on_pty(args, env=env, **rest)

    monkeypatch.setattr("agentspace.workspace.docker.open_on_pty", spy)
    env = {
        "LD_AUDIT": "/tmp/s3cret.so",
        "PATH": "/s3cret/bin:/usr/bin:/bin",
        "QUOTED": "it's $(touch /tmp/ran) \n s3cret",
    }
    terminal = await box.terminal(cwd="/tmp", env=env, on_output=lambda _: None)
    await terminal.send(b'print -rn -- "$LD_AUDIT|$PATH|$QUOTED" > got.new; mv got.new got\n')
    await until("test -e /tmp/got", box)
    seen = await output(box, "cat got", "/tmp")
    assert seen.startswith("/tmp/s3cret.so|") and "/s3cret/bin" in seen and seen.endswith(env["QUOTED"])
    assert await output(box, "ls /tmp/ran /tmp/*.env 2>/dev/null || echo none") == "none"
    assert not [part for part in started if "s3cret" in part or "LD_AUDIT" in part]
    await terminal.kill()

    with pytest.raises(ToolError, match="isn't a valid variable name"):
        await box.terminal(cwd="/tmp", env={"A; touch /tmp/ran #": "x"}, on_output=lambda _: None)


@needs_docker
async def test_a_spawned_program_gets_long_lines_intact_and_a_clean_stdout(name: str) -> None:
    """What a stdio MCP server needs (ADR-036)."""
    box = await DockerSandboxes(SPEC).create(name, {})
    await output(box, "mkdir -p /home/daytona/workspace")

    async def open_box() -> DockerBox:
        """The box, already running."""
        return box

    workspace = SandboxWorkspace(open_box, root="/home/daytona/workspace", default_timeout=30)
    process = await workspace.spawn("cat", [], env={}, name="echo")
    line = ("é\x10\x11" * 50_000).encode()  # over a cooked terminal's 4,095 bytes, with Docker's detach keys in it
    await process.write(line + b"\n")
    async with asyncio.timeout(20):
        assert await anext(aiter(process.lines())) == line
    await process.kill()


@needs_docker
async def test_a_preview_link_opens_an_app_that_listens_on_loopback_only(name: str) -> None:
    box = await DockerSandboxes(SPEC).create(name, {})
    script = "cd /tmp && echo hello > index.html && setsid python3 -m http.server --bind 127.0.0.1 3000 >/dev/null 2>&1"
    await output(box, f"({script} &) ; sleep 0.5")  # once it has a session of its own, it outlives the command
    await until("curl -s localhost:3000", box)
    url = httpx.URL(await box.preview_url(3000, expires_in=60))
    assert url.host == f"3000-{box.id[:12]}.localhost"
    # Browsers send every `*.localhost` name to this machine; httpx leaves that to the system, so it is done here.
    async with httpx.AsyncClient(trust_env=False) as browser:
        page = await browser.get(url.copy_with(host="127.0.0.1"), headers={"host": url.netloc.decode()})
    assert (page.status_code, page.text) == (200, "hello\n")
