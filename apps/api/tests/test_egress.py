"""The address guard for remote MCP servers (ADR-036 §3): no request from our server reaches a private address."""

import httpx
import pytest

from agentspace.mcp.egress import BlockedAddressError, GuardedTransport

pytestmark = pytest.mark.anyio


class FakeDns:
    """A resolver that answers from a table, and can change its answer between lookups (DNS rebinding)."""

    def __init__(self, answers: dict[str, list[list[str]]]) -> None:
        # Each name has a list of answers, used in turn; the last one repeats.
        self.answers = answers
        self.lookups: list[str] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        """The next answer for `host`, or a lookup failure like the real resolver's."""
        self.lookups.append(host)
        if host not in self.answers:
            raise OSError(f"[Errno 8] nodename nor servname provided, or not known: {host}")
        turns = self.answers[host]
        return turns.pop(0) if len(turns) > 1 else turns[0]


def recording_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    """A network that answers 200 to everything and remembers what it was sent."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Record the request and answer it."""
        seen.append(request)
        return httpx.Response(200, text="ok")

    return httpx.MockTransport(handle)


async def get(transport: httpx.AsyncBaseTransport, url: str) -> httpx.Response:
    """One GET through `transport`."""
    async with httpx.AsyncClient(transport=transport) as client:
        return await client.get(url)


async def test_a_public_host_is_reached_at_the_address_that_was_checked() -> None:
    seen: list[httpx.Request] = []
    dns = FakeDns({"mcp.example.com": [["93.184.216.34"]]})
    response = await get(GuardedTransport(recording_transport(seen), resolve=dns), "https://mcp.example.com/mcp")

    assert response.status_code == 200
    [request] = seen
    # Connected to the checked IP, so the name is never looked up again (DNS rebinding has nothing to change)...
    assert request.url.host == "93.184.216.34" and request.url.path == "/mcp"
    # ...while the server still sees its own name, and TLS checks the certificate against it.
    assert request.headers["host"] == "mcp.example.com"
    assert request.extensions["sni_hostname"] == "mcp.example.com"


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",  # loopback
        "10.1.2.3",  # private
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",  # link-local: the cloud metadata address
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",  # "this host"
        "224.0.0.1",  # multicast
        "::1",  # IPv6 loopback
        "fe80::1",  # IPv6 link-local
        "fd00::1",  # IPv6 unique-local
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::7f00:1",  # IPv4-compatible loopback
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "2002:a9fe:a9fe::1",  # 6to4 of 169.254.169.254
    ],
)
async def test_a_name_that_resolves_to_a_private_address_is_refused(address: str) -> None:
    seen: list[httpx.Request] = []
    dns = FakeDns({"evil.example.com": [[address]]})
    with pytest.raises(BlockedAddressError, match=r"private address"):
        await get(GuardedTransport(recording_transport(seen), resolve=dns), "https://evil.example.com/mcp")
    assert seen == []


async def test_one_private_address_among_public_ones_is_enough_to_refuse() -> None:
    seen: list[httpx.Request] = []
    dns = FakeDns({"mixed.example.com": [["93.184.216.34", "10.0.0.5"]]})
    with pytest.raises(BlockedAddressError):
        await get(GuardedTransport(recording_transport(seen), resolve=dns), "https://mixed.example.com/")
    assert seen == []


@pytest.mark.parametrize("url", ["https://127.0.0.1/mcp", "https://[::1]/mcp", "https://169.254.169.254/latest"])
async def test_an_ip_literal_is_checked_without_a_lookup(url: str) -> None:
    dns = FakeDns({})
    with pytest.raises(BlockedAddressError):
        await get(GuardedTransport(recording_transport([]), resolve=dns), url)
    assert dns.lookups == []


async def test_every_request_is_checked_again_so_a_name_that_turns_private_is_refused() -> None:
    seen: list[httpx.Request] = []
    # Public on the first lookup, the metadata address on the next: the classic rebinding trick.
    dns = FakeDns({"rebind.example.com": [["93.184.216.34"], ["169.254.169.254"]]})
    transport = GuardedTransport(recording_transport(seen), resolve=dns)
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.get("https://rebind.example.com/")).status_code == 200
        with pytest.raises(BlockedAddressError):
            await client.get("https://rebind.example.com/")
    assert [r.url.host for r in seen] == ["93.184.216.34"]


async def test_a_name_that_does_not_resolve_says_so() -> None:
    with pytest.raises(httpx.ConnectError, match="nowhere.invalid"):
        await get(GuardedTransport(recording_transport([]), resolve=FakeDns({})), "https://nowhere.invalid/")
