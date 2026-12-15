"""Signed preview hosts for the local proxy (ADR-061): `<label>.localhost:<api port>`, the label being the credential.

The label carries the workspace's session id, the port and an expiry, sealed with an HMAC of the server
secret. The browser sends it with every request (it is the host), so an iframe, a new tab, a script's `fetch`
and a WebSocket all carry it without cookies, which a cross-site iframe would not send. Daytona's signed
preview URLs work the same way (a token in the host), so both backends share one model.

A label is 52 lowercase base32 characters, inside DNS's 63-character limit:
version (1 byte) + session id (16) + port (2) + expiry (4, Unix seconds) + MAC (9).
"""

import base64
import hashlib
import hmac
import re
import struct
import time
from dataclasses import dataclass

VERSION = 1
MAC_BYTES = 9
# TS: struct format strings pack numbers into bytes, like a DataView: ">" big-endian, B=u8, 16s=16 bytes, H=u16, I=u32.
_PAYLOAD = struct.Struct(">B16sHI")
LABEL = re.compile(r"[a-z2-7]{52}")
"""A preview host's first label, before it is checked."""


@dataclass(frozen=True)
class PreviewGrant:
    """What a valid label lets its holder see: one port of one workspace, until `expires_at`."""

    session_id: str
    """The session whose workspace it is (a subagent's preview names its parent, whose workspace it shares)."""
    port: int
    expires_at: int
    """Unix seconds."""


class PreviewSigner:
    """Makes and checks preview labels with a key derived from the server secret."""

    def __init__(self, server_secret: str) -> None:
        """The key is used for nothing else, so a label can't be replayed as any other signed value."""
        self._key = hmac.new(server_secret.encode(), b"agentspace-preview-host:v1", hashlib.sha256).digest()

    def label(self, grant: PreviewGrant) -> str:
        """The host label for `grant`. Raises `ValueError` for a session id that isn't 32 hex characters."""
        payload = _PAYLOAD.pack(VERSION, bytes.fromhex(grant.session_id), grant.port, grant.expires_at)
        raw = payload + self._mac(payload)
        return base64.b32encode(raw).decode().rstrip("=").lower()

    def check(self, label: str, *, now: float | None = None) -> PreviewGrant | None:
        """The grant a label carries, or None if it is malformed, forged or expired."""
        if not LABEL.fullmatch(label):
            return None
        try:
            raw = base64.b32decode(label.upper() + "====")
        except ValueError:
            return None
        payload, mac = raw[: _PAYLOAD.size], raw[_PAYLOAD.size :]
        # Constant-time, so a forger learns nothing from how long the comparison took.
        if len(mac) != MAC_BYTES or not hmac.compare_digest(mac, self._mac(payload)):
            return None
        version, session, port, expires_at = _PAYLOAD.unpack(payload)
        if version != VERSION or port == 0 or expires_at <= (time.time() if now is None else now):
            return None
        return PreviewGrant(session.hex(), port, expires_at)

    def _mac(self, payload: bytes) -> bytes:
        """The payload's truncated HMAC-SHA256: 72 bits, plenty for a link that lives hours."""
        return hmac.new(self._key, payload, hashlib.sha256).digest()[:MAC_BYTES]


def preview_host(label: str, origin: str) -> str:
    """`http://<label>.localhost:<port>` for the API reached at `origin` (`http://localhost:8000`)."""
    scheme, _, rest = origin.partition("://")
    port = rest.rsplit(":", 1)[1] if ":" in rest else ""
    return f"{scheme}://{label}.localhost{':' + port if port else ''}"
