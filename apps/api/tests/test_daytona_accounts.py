"""The Daytona client cache (ADR-083): one client per key, a bounded number kept idle, none closed while in use."""

import asyncio
import gc
import weakref
from collections.abc import Iterable
from types import SimpleNamespace
from typing import Self, cast

import pytest
from daytona import AsyncDaytona, DaytonaConfig, SandboxState

from agentspace.workspace.daytona import (
    CLIENT_IDLE_SECONDS,
    COLLECT_AFTER_CLOSES,
    IDLE_CLIENTS_KEPT,
    DaytonaAccounts,
)
from agentspace.workspace.sandboxes import SandboxSpec

pytestmark = pytest.mark.anyio

SPEC = SandboxSpec(memory_gib=3, auto_stop_minutes=15, auto_archive_minutes=60, network="vendor_default")


class FakeClient:
    """Stands in for `AsyncDaytona`: every sandbox it finds runs and opens terminals, and it knows if it was closed."""

    def __init__(self) -> None:
        """Open until `close`."""
        self.closed = False
        self.cycle: object = None

    async def get(self, name: str) -> SimpleNamespace:
        """A running sandbox called `name`."""
        # TS: SimpleNamespace is a plain object literal, like `{ createPtySession: this.pty }`.
        process = SimpleNamespace(create_pty_session=self.pty)
        return SimpleNamespace(id=name, state=SandboxState.STARTED, process=process)

    async def pty(self, **_options: object) -> object:
        """A terminal's handle, never used."""
        return object()

    async def close(self) -> None:
        """Close once: a second close would be the cache's bug."""
        assert not self.closed, "closed twice"
        self.closed = True


class Clients:
    """The client factory given to the cache: counts the clients it made and how many are still open."""

    def __init__(self) -> None:
        """Nothing made yet."""
        self.made: list[FakeClient] = []

    def __call__(self, api_key: str) -> AsyncDaytona:
        """A new client; the key isn't needed."""
        client = FakeClient()
        self.made.append(client)
        return cast(AsyncDaytona, client)  # TS: like `client as unknown as AsyncDaytona`; nothing is checked

    @property
    def open(self) -> int:
        """Clients made and not closed."""
        return sum(not client.closed for client in self.made)


class Clock:
    """A clock that moves only when a test moves it."""

    def __init__(self) -> None:
        """At zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """The time now."""
        return self.now


async def settle() -> None:
    """Let the cache catch up: a lease that is gone is counted on the loop's next turn, and a close starts after it."""
    for _ in range(3):
        await asyncio.sleep(0)


async def use_and_leave(accounts: DaytonaAccounts, keys: Iterable[str]) -> None:
    """Each key used once, like a request that finds its chat's sandbox and ends."""
    for key in keys:
        await accounts.for_key(key).find("chat")
        await settle()


async def test_five_thousand_keys_keep_the_open_clients_flat() -> None:
    clients = Clients()
    accounts = DaytonaAccounts(SPEC, connect=clients)
    most_open = 0
    for n in range(5000):
        await use_and_leave(accounts, [f"dtn_user_{n}"])
        most_open = max(most_open, clients.open)
    assert len(clients.made) == 5000
    assert most_open == IDLE_CLIENTS_KEPT
    await accounts.close()
    assert clients.open == 0


async def test_a_client_in_use_stays_open_until_its_last_terminal_is_gone() -> None:
    clients = Clients()
    accounts = DaytonaAccounts(SPEC, connect=clients)
    found = await accounts.for_key("dtn_busy").find("chat")
    assert found is not None
    terminal = await found.box.terminal(cwd="/", env={}, on_output=lambda _data: None)
    busy = clients.made[0]
    del found  # the request that opened the terminal ended; the terminal goes on
    await use_and_leave(accounts, (f"dtn_user_{n}" for n in range(2 * IDLE_CLIENTS_KEPT)))
    assert not busy.closed

    del terminal
    await settle()
    assert not busy.closed  # unused now, and the most recently used: kept for its user's next call
    await use_and_leave(accounts, (f"dtn_later_{n}" for n in range(IDLE_CLIENTS_KEPT)))
    assert busy.closed


async def test_a_client_unused_for_the_idle_time_is_closed_so_a_replaced_key_leaves_nothing_behind() -> None:
    clock = Clock()
    clients = Clients()
    accounts = DaytonaAccounts(SPEC, connect=clients, clock=clock)
    await use_and_leave(accounts, ["dtn_before"])  # the user's key before they replaced it
    clock.now += CLIENT_IDLE_SECONDS - 1
    await use_and_leave(accounts, ["dtn_after"])
    replaced, current = clients.made
    assert not replaced.closed

    clock.now += 1
    await use_and_leave(accounts, ["dtn_after"])
    assert replaced.closed and not current.closed
    assert len(clients.made) == 2  # the new key's client was used again, not made again


async def test_a_lease_dropped_on_another_thread_is_counted_on_the_event_loop() -> None:
    clients = Clients()
    accounts = DaytonaAccounts(SPEC, connect=clients)
    leases = [accounts.for_key("dtn_threaded")]
    # The last reference goes on a worker thread, so the garbage collector frees the lease there.
    await asyncio.to_thread(leases.clear)
    await settle()
    await use_and_leave(accounts, (f"dtn_user_{n}" for n in range(IDLE_CLIENTS_KEPT)))
    assert clients.made[0].closed


async def test_closed_clients_are_freed_without_waiting_for_pythons_own_collections() -> None:
    made: list[weakref.ref[FakeClient]] = []  # TS: like WeakRef; `ref()` is `deref()`, None once freed

    def connect(api_key: str) -> AsyncDaytona:
        """A client caught in a reference cycle, as the SDK's are, so only a collection frees it."""
        client = FakeClient()
        client.cycle = client
        made.append(weakref.ref(client))
        return cast(AsyncDaytona, client)

    accounts = DaytonaAccounts(SPEC, connect=connect)
    gc.disable()  # Python's own collections might come too late, or never
    try:
        await use_and_leave(accounts, (f"dtn_user_{n}" for n in range(IDLE_CLIENTS_KEPT + COLLECT_AFTER_CLOSES)))
        await settle()
        assert sum(ref() is None for ref in made) == COLLECT_AFTER_CLOSES
    finally:
        gc.enable()
    await accounts.close()


async def test_one_client_per_key_shared_and_every_client_closed_at_shutdown() -> None:
    clients = Clients()
    accounts = DaytonaAccounts(SPEC, connect=clients)
    first, again, other = accounts.for_key("dtn_k1"), accounts.for_key("dtn_k1"), accounts.for_key("dtn_k2")
    assert first._client is again._client and first._client is not other._client
    assert len(clients.made) == 2
    assert "dtn_k1" not in repr(vars(accounts))  # indexed by a hash of the key, never the key itself
    await accounts.close()
    assert clients.open == 0  # in use or not


class FakeDaytonaApi:
    """A stand-in for Daytona's API on this machine: no sandbox exists; counts the connections clients keep open."""

    def __init__(self) -> None:
        """Not listening until entered."""
        self.open = 0
        self.url = ""

    # TS: `async with FakeDaytonaApi() as api:` calls these two, like `await using` with an async dispose.
    async def __aenter__(self) -> Self:
        """Listen on a free port."""
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/api"
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Stop listening and drop every connection."""
        self._server.close()
        self._server.close_clients()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer "no such sandbox" on one kept-alive connection until the client closes it; refuse anything else."""
        counted = False
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                if b" /api/sandbox/" not in head.split(b"\r\n", 1)[0]:
                    # The SDK's event socket (Socket.IO), which it opens in the background: not needed here.
                    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                if not counted:
                    counted = True
                    self.open += 1
                body = b'{"statusCode":404,"message":"Sandbox not found"}'
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\n")
                writer.write(b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # the client closed the connection
        finally:
            if counted:
                self.open -= 1
            writer.close()


async def test_a_real_client_pushed_out_of_the_cache_closes_its_connection() -> None:
    clients = Clients()
    async with FakeDaytonaApi() as api:

        def connect(api_key: str) -> AsyncDaytona:
            """The SDK's own client for the key under test; fakes for the keys that push it out."""
            if api_key == "dtn_real":
                return AsyncDaytona(DaytonaConfig(api_key=api_key, api_url=api.url))
            return clients(api_key)

        accounts = DaytonaAccounts(SPEC, connect=connect)
        assert await accounts.for_key("dtn_real").find("chat") is None
        await settle()
        assert api.open == 1  # kept alive for the key's next call

        await use_and_leave(accounts, (f"dtn_user_{n}" for n in range(IDLE_CLIENTS_KEPT)))
        async with asyncio.timeout(5):
            while api.open:
                await asyncio.sleep(0.01)
        await accounts.close()
