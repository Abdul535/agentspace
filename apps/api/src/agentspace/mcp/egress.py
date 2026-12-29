"""The address guard for remote MCP servers: our server never sends a request to a private address (ADR-036 §3).

Users type the URLs and our server fetches them, so without this a saved "MCP server" could reach our own
network: the database, other services, or the cloud metadata address that hands out credentials. After
CompanyOS's `ssrf-guard.ts`. Every request resolves its host, refuses it if any address is not public, and
then connects to the address it checked (with the real name kept for `Host` and the TLS certificate check),
so a name that changes its answer between the check and the connect (DNS rebinding) gains nothing. Redirects
are new requests, so each hop is checked the same way.

One address may be let through: that of our own to-do server (ADR-107), which whoever runs agentspace sets.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable

import httpx

from agentspace.mcp.client import McpError

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# Looks up a host's addresses. TS: type Resolve = (host: string, port: number) => Promise<string[]>
type Resolve = Callable[[str, int], Awaitable[list[str]]]

# IPv6 ranges that carry an IPv4 address in their last 32 bits, which is what they really reach.
NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")


class BlockedAddressError(McpError):
    """The URL leads to a private or reserved address, so the request was never sent."""


def is_public(ip: IPAddress) -> bool:
    """Whether a request may go to `ip`: a globally routable unicast address, judged by any IPv4 one it carries."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            return is_public(ip.sixtofour)
        if ip in NAT64 or ip in IPV4_COMPATIBLE:
            return is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    # `is_global` already excludes loopback, private, link-local, unique-local, shared (CGNAT) and reserved ranges.
    return ip.is_global and not ip.is_multicast


async def system_resolve(host: str, port: int) -> list[str]:
    """Every address the system resolver gives for `host`."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # An IPv6 link-local answer can carry a zone (`fe80::1%en0`); the part before `%` is the address.
    return [str(info[4][0]).split("%", 1)[0] for info in infos]


def parse_ip(text: str) -> IPAddress | None:
    """`text` as an IP address, or None when it is a name."""
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


class GuardedTransport(httpx.AsyncBaseTransport):
    """An httpx transport that checks where each request goes, then sends it to that checked address only."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport | None = None,
        resolve: Resolve = system_resolve,
        *,
        our_own: str = "",
    ) -> None:
        """`inner` sends the request (the real network by default; a fake in tests), `resolve` looks up names.

        `our_own` is the one URL reached unchecked. It comes from our settings, never from a user.
        """
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.resolve = resolve
        self.our_own = httpx.URL(our_own) if our_own else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Resolve and check the host, then send the request to the first checked address."""
        # The whole URL must match, not only its host: nothing else on that machine or port opens up.
        if self.our_own is not None and request.url == self.our_own:
            return await self.inner.handle_async_request(request)
        host = request.url.host
        target = await self._checked_address(host, request.url.port or (443 if request.url.scheme == "https" else 80))
        if str(target) != host:
            # A copy aimed at the IP: the caller's request keeps its URL, which redirects are resolved against.
            # `Host` was set from the original URL when the request was built, so the server still sees its name;
            # `sni_hostname` makes TLS ask for, and verify the certificate of, that name rather than the IP.
            request = httpx.Request(
                request.method,
                request.url.copy_with(host=str(target)),
                headers=request.headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": host},
            )
        return await self.inner.handle_async_request(request)

    async def _checked_address(self, host: str, port: int) -> IPAddress:
        """The address to connect to; `BlockedAddressError` if the host is, or resolves to, any non-public one."""
        if (literal := parse_ip(host)) is not None:  # TS: `:=` assigns inside the condition
            addresses = [literal]
        else:
            try:
                found = await self.resolve(host, port)
            except OSError as exc:
                raise httpx.ConnectError(f"Couldn't find the server {host}: the name doesn't resolve.") from exc
            # TS: a list comprehension, like found.map(parse_ip).filter(Boolean)
            addresses = [ip for text in found if (ip := parse_ip(text)) is not None]
            if not addresses:
                raise httpx.ConnectError(f"Couldn't find the server {host}: the name has no addresses.")
        # Every address must pass, not only the first: the system may try the others if the first one fails.
        if blocked := next((ip for ip in addresses if not is_public(ip)), None):
            where = host if str(blocked) == host else f"{host} ({blocked})"
            raise BlockedAddressError(
                f"Refused to connect to {where}: it is a private address. Only servers on the public internet can be "
                "used, so a saved URL can't reach our own network."
            )
        return addresses[0]

    async def aclose(self) -> None:
        """Close the real transport's connections."""
        await self.inner.aclose()
