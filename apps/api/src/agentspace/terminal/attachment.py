"""What a socket gets from a terminal, wherever its shell runs (ADR-062, ADR-080).

`api/terminal.py` pumps an `Attachment` between a WebSocket and the shell. The hub hands out one of two kinds: a
`DirectAttachment` when this server runs the shell (`hub.py`), a `RelayedAttachment` when another server does, or none
does for a moment (`relay.py`). Both say the same things: `Ready` once attached, the shell's `Output` from the
socket's cursor on (a relayed socket may get what it missed before its `Ready`), and last how it `Ended`.
"""

import secrets
from dataclasses import dataclass
from typing import Literal, Protocol, cast, get_args

from agentspace.workspace.sandbox import TerminalSize

# How a terminal ended:
# - "exited": its shell exited (`code` says how)
# - "idle": nobody typed for `idle_seconds`
# - "abandoned": no socket came back within `reconnect_seconds`
# - "closed": the user closed it
# - "lost": the connection to the sandbox dropped, as when it stops
# - "shutdown": the server running it stopped, and its shell ran on that server's own machine
# - "orphaned": that server died without saying so; noticed by another server
type EndReason = Literal["exited", "idle", "abandoned", "closed", "lost", "shutdown", "orphaned"]

# How one socket's view ends while the terminal goes on:
# - "superseded": another socket took the terminal (a second tab)
# - "moved": this server no longer runs the terminal's shell; the browser reconnects and finds where it runs now
type Parting = Literal["superseded", "moved"]


# TS: @dataclass(frozen=True) writes the constructor and `==` from the fields; frozen is like Readonly<T>.
@dataclass(frozen=True)
class Ready:
    """The socket is attached: `resumed` when it came back to a terminal it had, rather than opening a new one."""

    resumed: bool


@dataclass(frozen=True)
class Output:
    """Bytes the shell printed. `skipped` is True when older output was dropped before the socket got it."""

    data: bytes
    skipped: bool


@dataclass(frozen=True)
class Ended:
    """The terminal is over, or this socket's view of it is (`Parting`)."""

    reason: EndReason | Parting
    code: int | None = None
    """The shell's exit code, for `exited`."""


# TS: a Protocol is an interface: any class with these members fits, no "implements" needed.
class Attachment(Protocol):
    """One socket's view of a terminal: its output from a cursor on, and a way to type, resize, close and leave."""

    @property
    def terminal_id(self) -> str:
        """The terminal's id, which a reconnect names."""
        ...

    async def next(self) -> Ready | Output | Ended:
        """The next thing to tell the socket, waiting for it: `Ready` once attached, output, and the ending last."""
        ...

    async def send(self, data: bytes) -> None:
        """Type `data` into the shell; dropped once the terminal has ended."""
        ...

    async def resize(self, size: TerminalSize) -> None:
        """Change the terminal's size."""
        ...

    async def close(self) -> None:
        """The user closed the terminal: end it now. `next` then says how it ended."""
        ...

    async def detach(self) -> None:
        """The socket is gone: the shell keeps running for `reconnect_seconds` in case it comes back."""
        ...


END_REASONS: frozenset[str] = frozenset(get_args(EndReason.__value__))


def ending(reason: str, code: int | None) -> Ended:
    """A terminal's ending as Redis has it; a reason this server doesn't know (a newer server's) reads as `lost`."""
    # TS: cast is `reason as EndReason`: it only tells the type checker, after the check beside it.
    return Ended(cast(EndReason, reason) if reason in END_REASONS else "lost", code)


def new_screen() -> str:
    """A new socket's id, which says which socket a terminal's server last saw take it."""
    return secrets.token_hex(8)
