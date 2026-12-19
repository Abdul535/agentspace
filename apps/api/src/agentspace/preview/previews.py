"""A session's previews (ADR-061): the apps listening in its workspace, and a link to see one. Never wakes a sandbox.

Local backend: the link is a signed `*.localhost` host that this API's proxy serves (`preview/proxy.py`).
Daytona: the link is Daytona's own signed preview URL; its proxy serves it, on Daytona's domain.
Either way the link is minted only for a port that is listening in the session's workspace right now.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from agentspace.agent.tool import ToolError
from agentspace.config import Settings
from agentspace.preview.links import PreviewGrant, PreviewSigner, preview_host
from agentspace.preview.ports import ListeningPort, local_ports, sandbox_ports
from agentspace.session.models import SessionRow
from agentspace.workspace.sandbox import Box
from agentspace.workspace.sandboxes import Sandboxes, SandboxKeyError, sandbox_name, workspace_folder

# How long one workspace's port list is reused: a page load's many proxied requests, and several tabs' polls,
# share one scan. Short, so an app that stopped shows as stopped within a poll or two.
PORTS_TTL_SECONDS = 2.0

# What went wrong with a link request; each maps to its own HTTP status in the route.
type PreviewErrorKind = Literal["not_listening", "failed"]


class PreviewError(Exception):
    """A preview request that can't be met; `kind` says which, the message is safe to show."""

    def __init__(self, kind: PreviewErrorKind, message: str) -> None:
        """`kind` picks the status code."""
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Asleep:
    """The session's sandbox exists but is stopped: nothing listens until it is woken and the app started again."""

    message: str


@dataclass(frozen=True)
class PreviewLink:
    """Where the browser opens one app, and until when the link works."""

    url: str
    expires_at: int
    """Unix seconds."""
    app: ListeningPort


class PortWatch:
    """A short-lived cache of each workspace's listening ports, with one scan in flight per workspace at a time."""

    def __init__(self, ttl: float = PORTS_TTL_SECONDS) -> None:
        """`ttl` is how long a scan's answer is reused; 0 scans on every call (tests)."""
        self.ttl = ttl
        self._kept: dict[str, tuple[float, list[ListeningPort]]] = {}
        self._scanning: dict[str, asyncio.Task[list[ListeningPort]]] = {}

    async def ports(self, key: str, scan: Callable[[], Awaitable[list[ListeningPort]]]) -> list[ListeningPort]:
        """The ports for `key`, from a fresh-enough answer, the scan already running, or a new `scan`.

        The scan runs as its own task, so a caller that goes away (its request closed) doesn't cancel it for
        the others waiting on it. A failed scan isn't kept: the next call tries again.
        """
        kept = self._kept.get(key)
        if kept is not None and time.monotonic() - kept[0] < self.ttl:
            return kept[1]
        task = self._scanning.get(key)
        if task is None:
            task = asyncio.create_task(self._run(key, scan))
            # Every waiter may have left by the time it fails; reading the error here keeps asyncio from warning.
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
            self._scanning[key] = task
        # TS: shield is like awaiting a shared promise: cancelling this await leaves the task running.
        return await asyncio.shield(task)

    async def _run(self, key: str, scan: Callable[[], Awaitable[list[ListeningPort]]]) -> list[ListeningPort]:
        """One scan; its answer is kept for `ttl`, and the in-flight entry goes however it ends."""
        try:
            found = await scan()
        finally:
            self._scanning.pop(key, None)
        now = time.monotonic()
        self._kept[key] = (now, found)
        # Drop answers nobody asked for in a while, so the cache can't grow with every session ever previewed.
        if len(self._kept) > 1000:
            self._kept = {k: v for k, v in self._kept.items() if now - v[0] < self.ttl}
        return found


class SessionPreviews:
    """One session's previews: what listens in its workspace, and links to it."""

    def __init__(
        self,
        workspace_id: str,
        scan: Callable[[], Awaitable[list[ListeningPort]]],
        mint: Callable[[ListeningPort, int], Awaitable[str]],
        *,
        watch: PortWatch,
        link_seconds: int,
    ) -> None:
        """`scan` finds the ports, `mint` makes a URL for one that expires at the given Unix time."""
        self._workspace_id = workspace_id
        self._scan = scan
        self._mint = mint
        self._watch = watch
        self._link_seconds = link_seconds

    async def apps(self) -> list[ListeningPort]:
        """The listening apps, by port; a vendor failure is `PreviewError("failed")`."""
        try:
            return await self._watch.ports(self._workspace_id, self._scan)
        except ToolError as exc:
            raise PreviewError("failed", str(exc)) from exc

    async def link(self, port: int) -> PreviewLink:
        """A link to `port`, only if an app in the workspace listens on it; never to anything else."""
        app = next((a for a in await self.apps() if a.port == port), None)
        if app is None:
            raise PreviewError("not_listening", f"Port {port} isn't answering. Start the app, or try again.")
        expires_at = int(time.time()) + self._link_seconds
        try:
            url = await self._mint(app, expires_at)
        except ToolError as exc:
            raise PreviewError("failed", str(exc)) from exc
        return PreviewLink(url=url, expires_at=expires_at, app=app)


def asleep_message(settings: Settings) -> Asleep:
    """Why nothing can be previewed while the sandbox sleeps, and that waking alone doesn't bring the app back."""
    return Asleep(
        f"This chat's computer is asleep (it sleeps after {settings.sandbox_auto_stop_minutes} idle minutes), "
        "so its apps stopped. Wake it, then ask the agent to start the app again."
    )


async def open_previews(
    session: SessionRow,
    *,
    settings: Settings,
    sandboxes: Sandboxes | None,
    watch: PortWatch,
    signer: PreviewSigner,
) -> SessionPreviews | Asleep:
    """The session's previews, or `Asleep`. A subagent's session shares its parent's workspace (ADR-052)."""
    owner = session.workspace_session_id
    if settings.workspace_backend == "local":
        folder = settings.workspaces_dir / owner

        async def mint_local(app: ListeningPort, expires_at: int) -> str:
            """A signed host on this API, served by the local proxy."""
            label = signer.label(PreviewGrant(owner, app.port, expires_at))
            return preview_host(label, settings.local_preview_origin) + "/"

        return SessionPreviews(
            owner, lambda: local_ports(folder), mint_local, watch=watch, link_seconds=settings.preview_link_seconds
        )
    if sandboxes is None:
        raise RuntimeError("The daytona workspace backend needs `sandboxes`.")
    try:
        found = await sandboxes.find(sandbox_name(settings.sandbox_prefix, owner))
    except SandboxKeyError:
        # No computer, so no app can be running; the chat already says a key is missing (ADR-072).
        found = None
    except ToolError as exc:
        raise PreviewError("failed", str(exc)) from exc
    if found is not None and not found.running:
        return asleep_message(settings)
    box: Box | None = found.box if found is not None else None
    root = workspace_folder(sandboxes.home)

    async def scan_box() -> list[ListeningPort]:
        """The sandbox's ports; a chat that never made a sandbox has none."""
        return [] if box is None else await sandbox_ports(box, root)

    async def mint_vendor(app: ListeningPort, expires_at: int) -> str:
        """The vendor's signed URL, valid as long as our own links."""
        assert box is not None  # a port was found, so there is a box
        return await box.preview_url(app.port, expires_in=max(1, expires_at - int(time.time())))

    return SessionPreviews(owner, scan_box, mint_vendor, watch=watch, link_seconds=settings.preview_link_seconds)


async def local_listener(settings: Settings, watch: PortWatch, grant: PreviewGrant) -> ListeningPort | None:
    """For the local proxy: the app a grant names, if it still listens in that workspace; else None."""
    root = settings.workspaces_dir / grant.session_id
    apps = await watch.ports(grant.session_id, lambda: local_ports(root))
    return next((a for a in apps if a.port == grant.port), None)
