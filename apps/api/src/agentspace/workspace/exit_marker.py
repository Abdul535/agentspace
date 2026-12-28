"""How a sandboxed command reports its exit code: as a one-time line in its own output (ADR-035).

A vendor may not say that a command ended while a background child still holds its output open. So the command's shell
prints its code as it exits, then kills its process group. Shared by the Daytona and Docker adapters.
"""

import asyncio
import shlex

from agentspace.workspace.sandbox import OnOutput


class ExitMarker:
    """Takes a command's stdout, passes it on, and picks out the `<nonce>:<code>` line its exit trap prints."""

    def __init__(self, nonce: str, on_output: OnOutput) -> None:
        """`nonce` is unique to the command, so its output can't fake the line."""
        self.nonce = nonce
        self._line = f"\n{nonce}:"
        self._on_output = on_output
        self._pending = ""
        self.code: int | None = None
        self.seen = asyncio.Event()

    def feed(self, chunk: str) -> None:
        """One stdout chunk; text that might be the start of the marker is held back until the next one."""
        if self.code is not None:
            return
        text = self._pending + chunk
        start = text.find(self._line)
        if start != -1:
            end = text.find("\n", start + len(self._line))
            if end != -1:
                self._pending = ""
                if start:
                    self._on_output(text[:start])
                self.code = int(text[start + len(self._line) : end])
                self.seen.set()
                return
            self._pending = text[start:]  # the marker's line hasn't ended yet
            if start:
                self._on_output(text[:start])
            return
        # Hold back a tail that could be the marker's beginning, cut across two chunks.
        keep = max((n for n in range(1, len(self._line)) if text.endswith(self._line[:n])), default=0)
        self._pending = text[len(text) - keep :] if keep else ""
        if passed := text[: len(text) - keep]:
            self._on_output(passed)

    def flush(self) -> None:
        """Pass on what was held back once the output has ended."""
        if self._pending and self.code is None:
            self._on_output(self._pending)
        self._pending = ""

    def wrap(self, command: str, *, cwd: str, pidfile: str) -> str:
        """The shell line that runs `command` in `cwd`, its process group's id in `pidfile`, ending with the marker."""
        # setsid gives the command its own process group, whose id the leader writes down (for a cancel).
        # `eval` keeps a bare `exit` from ending the session's shell (spike Q2b). On exit the trap prints
        # the code with a one-time nonce, then kills the group: the code arrives even while a background
        # child holds the output open, and no extra call is needed to clean up. It goes to stdout, after
        # everything the command wrote there, so seeing it means stdout is complete.
        trap = f"c=$?; printf '\\n{self.nonce}:%d\\n' $c; kill -KILL -- -$$"
        inner = f'trap {shlex.quote(trap)} EXIT; echo $$ > "$0"; eval "$1"'
        setsid = shlex.join(["setsid", "-w", "bash", "-c", inner, pidfile, command])
        return f"cd {shlex.quote(cwd)} && {setsid} < /dev/null"
