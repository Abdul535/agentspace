"""Which TCP ports are listening in a session's workspace, and what app each one is (ADR-061).

A port counts as the workspace's when the process listening on it runs in the workspace folder (its current
directory is the root or below). That keeps out everything else on the machine: this API, other chats' apps,
and the sandbox vendor's own daemons (Daytona's listen from `/home/daytona`, beside the workspace).

- On this server (`local`): psutil reads every process's folder and sockets, in a worker thread.
- In a sandbox: one shell script reads `/proc` there (no tools needed), and `parse_sandbox_listing` reads it.
"""

import asyncio
import ipaddress
import posixpath
import re
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import psutil
from asyncer import asyncify

from agentspace.agent.tool import ToolError
from agentspace.workspace.sandbox import Box

# The longest a sandbox may take to list its ports (one command; usually under two seconds).
SCAN_TIMEOUT_SECONDS = 30
# A listing is cut here; a workspace with more listening ports than this is not a preview list anyone reads.
MAX_PORTS = 20


@dataclass(frozen=True)
class ListeningPort:
    """One port an app in the workspace listens on."""

    port: int
    label: str
    """What the app is, from its command line: "Vite app", "Python server", or the program's name."""
    folder: str
    """Where it runs, relative to the workspace root ("" for the root itself)."""
    host: str
    """The address to connect to on the app's machine: a loopback address for a wildcard listener."""


# Command-line words that name an app framework, checked in order: the first match names the app.
_KNOWN_APPS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), label)
    for pattern, label in (
        (r"\bvite\b", "Vite app"),
        (r"\bnext(-server|/dist|\s+(dev|start))\b|\bnext-server\b", "Next.js app"),
        (r"\bastro\b", "Astro app"),
        (r"\breact-scripts\b", "React app"),
        (r"\bwebpack(-dev-server)?\b", "Webpack app"),
        (r"\bnuxt\b", "Nuxt app"),
        (r"\bsvelte-kit\b", "SvelteKit app"),
        (r"\bstreamlit\b", "Streamlit app"),
        (r"\bgradio\b", "Gradio app"),
        (r"\buvicorn\b|\bfastapi\b", "FastAPI app"),
        (r"\bflask\b", "Flask app"),
        (r"manage\.py\s+runserver", "Django app"),
        (r"\bgunicorn\b", "Gunicorn app"),
        (r"\bhttp\.server\b", "Python server"),
        (r"\bhttp-server\b|\bserve\b", "Static server"),
        (r"\brails\b|\bpuma\b", "Rails app"),
    )
)
# A runtime's executable name to the label of an app it runs that matched nothing above.
_RUNTIMES = {"node": "Node app", "bun": "Bun app", "deno": "Deno app", "ruby": "Ruby app", "php": "PHP app"}


def app_label(cmdline: Sequence[str]) -> str:
    """A short name for the app a command line runs: its framework, its runtime, or its program's name."""
    text = " ".join(cmdline)
    for pattern, label in _KNOWN_APPS:
        if pattern.search(text):
            return label
    program = posixpath.basename(cmdline[0]) if cmdline else ""
    if program.startswith("python"):
        return "Python app"
    # A process may rewrite its title ("next-server (v15.1)"): keep its first word.
    program = program.split(" ")[0]
    return _RUNTIMES.get(program, program or "App")


def connect_host(listen_ip: str) -> str:
    """Where to reach a listener from its own machine: a wildcard address becomes loopback of the same family."""
    try:
        address = ipaddress.ip_address(listen_ip)
    except ValueError:
        return "127.0.0.1"
    if address.is_unspecified:
        return "::1" if address.version == 6 else "127.0.0.1"
    # An IPv4 address mapped into IPv6 (`::ffff:127.0.0.1`) is reached as plain IPv4.
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(address)


def _inside(cwd: str, root: str) -> str | None:
    """`cwd` relative to `root` ("" for the root), or None when it is outside."""
    if cwd == root:
        return ""
    prefix = root.rstrip("/") + "/"
    return cwd[len(prefix) :] if cwd.startswith(prefix) else None


def _merge(found: Iterable[ListeningPort]) -> list[ListeningPort]:
    """One entry per port, IPv4 preferred (it always answers on loopback), sorted by port, at most `MAX_PORTS`."""
    by_port: dict[int, ListeningPort] = {}
    for item in found:
        kept = by_port.get(item.port)
        if kept is None or (":" in kept.host and ":" not in item.host):
            by_port[item.port] = item
    return [by_port[port] for port in sorted(by_port)][:MAX_PORTS]


async def local_ports(root: Path) -> list[ListeningPort]:
    """The ports listening in the workspace folder `root` on this server; read in a worker thread."""
    return await asyncify(_scan_local)(root)


def _scan_local(root: Path) -> list[ListeningPort]:
    """Every process of this user whose folder is in `root`, and its listening TCP sockets."""
    if not root.is_dir():
        return []
    # psutil reports real paths (`/private/tmp`, not `/tmp`), so compare with the root's.
    real_root = str(root.resolve())
    found: list[ListeningPort] = []
    for process in psutil.process_iter(["cwd", "cmdline"]):
        # Another user's process, or one that exited since the list was taken: psutil leaves its fields None.
        cwd = process.info.get("cwd")
        folder = _inside(cwd, real_root) if cwd else None
        if folder is None:
            continue
        try:
            sockets = process.net_connections(kind="tcp")
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        label = app_label(process.info.get("cmdline") or [])
        for sock in sockets:
            if sock.status == psutil.CONN_LISTEN and sock.laddr:
                found.append(ListeningPort(sock.laddr.port, label, folder, connect_host(sock.laddr.ip)))
    return _merge(found)


# Runs in the sandbox with the workspace root as $1. Prints, for each process in the workspace:
# `c <pid> <cwd>`, `a <pid> <command line>` and one `s <pid> <socket inode>` per open socket; then every
# listening TCP socket of the machine from /proc/net/tcp{,6} as `l <hex address:port> <inode>`.
_SANDBOX_SCRIPT = r"""
root=$1
for p in /proc/[0-9]*; do
  cwd=$(readlink "$p/cwd" 2>/dev/null) || continue
  case "$cwd" in "$root"|"$root"/*) ;; *) continue ;; esac
  pid=${p#/proc/}
  printf 'c %s %s\n' "$pid" "$cwd"
  printf 'a %s %s\n' "$pid" "$(tr '\000' ' ' < "$p/cmdline" 2>/dev/null)"
  ls -l "$p/fd" 2>/dev/null | sed -n "s/.*socket:\[\([0-9]*\)\].*/s $pid \1/p"
done
cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk '$4 == "0A" { print "l", $2, $10 }'
"""


def sandbox_command(root: str) -> str:
    """The shell command that prints a sandbox's listing for the workspace `root`."""
    return f"bash -c {shlex.quote(_SANDBOX_SCRIPT)} ports {shlex.quote(root)}"


async def sandbox_ports(box: Box, root: str) -> list[ListeningPort]:
    """The ports listening in the workspace `root` of a running sandbox; one command, so one round trip."""
    out: list[str] = []
    errors: list[str] = []
    try:
        async with asyncio.timeout(SCAN_TIMEOUT_SECONDS):
            code = await box.run(sandbox_command(root), cwd="/", on_stdout=out.append, on_stderr=errors.append)
    except TimeoutError as exc:
        raise ToolError("The sandbox took too long to list its ports. Try again.") from exc
    if code != 0:
        raise ToolError(f"Couldn't list the sandbox's ports: {''.join(errors).strip() or f'exit {code}'}")
    return parse_sandbox_listing("".join(out), root)


def parse_sandbox_listing(text: str, root: str) -> list[ListeningPort]:
    """The workspace's listening ports from the sandbox script's output; lines it doesn't know are skipped."""
    folders: dict[str, str] = {}
    commands: dict[str, list[str]] = {}
    owner_of_socket: dict[str, str] = {}
    listening: list[tuple[str, str]] = []
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        if kind == "c":
            pid, _, cwd = rest.partition(" ")
            if (folder := _inside(cwd, root)) is not None:
                folders[pid] = folder
        elif kind == "a":
            pid, _, cmdline = rest.partition(" ")
            commands[pid] = cmdline.split()
        elif kind == "s":
            pid, _, inode = rest.partition(" ")
            owner_of_socket[inode] = pid
        elif kind == "l":
            address, _, inode = rest.partition(" ")
            listening.append((address, inode))
    found: list[ListeningPort] = []
    for address, inode in listening:
        pid = owner_of_socket.get(inode)
        if pid is None or pid not in folders:
            continue
        parsed = _proc_address(address)
        if parsed is None:
            continue
        ip, port = parsed
        found.append(ListeningPort(port, app_label(commands.get(pid, [])), folders[pid], connect_host(ip)))
    return _merge(found)


def _proc_address(address: str) -> tuple[str, int] | None:
    """`/proc/net/tcp`'s `0100007F:0BB8` as ("127.0.0.1", 3000); IPv6 is four little-endian 32-bit words."""
    hex_ip, _, hex_port = address.partition(":")
    try:
        port = int(hex_port, 16)
        raw = bytes.fromhex(hex_ip)
    except ValueError:
        return None
    if len(raw) not in (4, 16) or not 0 < port < 65536:
        return None
    # The kernel prints each 32-bit word in host (little-endian) order.
    words = b"".join(raw[i : i + 4][::-1] for i in range(0, len(raw), 4))
    return str(ipaddress.ip_address(words)), port
