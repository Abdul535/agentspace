"""Composio as a built-in remote MCP server in every user's runs (ADR-067).

Composio keeps each user's app sign-ins (Gmail, Notion, …) and offers them through one MCP address per *session*.
This module makes a user's session once, saves its id and address, and returns it as an `HttpServer` that joins the
user's runs like one from the settings page. Our project key travels in that server's headers, which never leave this
server (ADR-036 §3). It calls Composio's REST API with httpx: their SDK brings an LLM SDK and a websocket client along
for these two requests.
"""

import hashlib
import logging

import httpx
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.mcp.manager import HttpServer
from agentspace.session.models import ComposioSessionRow

log = logging.getLogger(__name__)

API_BASE = "https://backend.composio.dev"
SESSION_PATH = "/api/v3.1/tool_router/session"
# Its id and its name: tools are `mcp__composio__<tool>`, so a user's own server can't take the name.
SERVER_NAME = "composio"
# A run waits for this on a user's first chat only; later runs read the saved row.
REQUEST_TIMEOUT_S = 15
# Tools that only read Composio's catalog or wait. An allow-list: a tool Composio adds later asks (ADR-039).
# `COMPOSIO_MULTI_EXECUTE_TOOL` runs every real action on the user's apps; `COMPOSIO_MANAGE_CONNECTIONS` with
# `reinitiate_all` replaces a working connection with a new sign-in. Both ask.
UNASKED_TOOLS = frozenset({"COMPOSIO_SEARCH_TOOLS", "COMPOSIO_GET_TOOL_SCHEMAS", "COMPOSIO_WAIT_FOR_CONNECTIONS"})


class ComposioError(Exception):
    """Composio didn't give a usable session. The message names the cause, never the key."""


def key_fingerprint(api_key: str) -> str:
    """A short hash naming the project key, so a saved session from another key (project) is spotted, not used."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def same_origin(a: str, b: str) -> bool:
    """Whether two URLs share scheme, host and port: the key may go only where Composio's API is."""
    first, second = httpx.URL(a), httpx.URL(b)
    return (first.scheme, first.host, first.port) == (second.scheme, second.host, second.port)


class Composio:
    """Each user's Composio MCP server, made on first use and saved (ADR-067)."""

    def __init__(
        self,
        api_key: str,
        db_factory: async_sessionmaker[AsyncSession],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = API_BASE,
    ) -> None:
        self.api_key = api_key
        self.fingerprint = key_fingerprint(api_key)
        self.db_factory = db_factory
        self.transport = transport
        """Composio's network: the real one, or a fake in tests."""
        self.base_url = base_url

    async def server_for(self, user_id: str) -> HttpServer | None:
        """The user's `composio` server, making their session on first use; None, logged, when Composio can't.

        A failure leaves nothing saved, so the next run tries again; the run itself goes on without Composio.
        """
        async with self.db_factory() as db:
            row = await db.get(ComposioSessionRow, user_id)
        if row is None or row.key_fingerprint != self.fingerprint:
            try:
                session_id, mcp_url = await self._create_session(user_id)
            except ComposioError as exc:
                log.warning("Composio: no session for user %s, the run goes on without it: %s", user_id, exc)
                return None
            row = await self._save(user_id, session_id, mcp_url)
        return HttpServer(
            id=SERVER_NAME,
            name=SERVER_NAME,
            url=row.mcp_url,
            headers=(("x-api-key", self.api_key),),
            unasked_tools=UNASKED_TOOLS,
        )

    async def _create_session(self, user_id: str) -> tuple[str, str]:
        """A new session for the user at Composio: its id and MCP address. Raises `ComposioError`."""
        # Composio's own code sandbox is off: the agent already has one (ADR-035).
        body = {"user_id": user_id, "workbench": {"enable": False}}
        try:
            # TS: `async with` closes the client at the end of the block, like `await using`.
            async with httpx.AsyncClient(
                base_url=self.base_url, transport=self.transport, timeout=REQUEST_TIMEOUT_S
            ) as client:
                response = await client.post(SESSION_PATH, json=body, headers={"x-api-key": self.api_key})
        except httpx.HTTPError as exc:
            raise ComposioError(f"couldn't reach Composio ({type(exc).__name__})") from exc
        if response.status_code in (401, 403):
            raise ComposioError(f"Composio refused the project key ({response.status_code}); check COMPOSIO_API_KEY")
        if response.is_error:
            raise ComposioError(f"Composio answered {response.status_code}: {response.text[:200]}")
        try:
            data = response.json()
            session_id, mcp_url = data["session_id"], data["mcp"]["url"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ComposioError("Composio's answer had no session id or MCP address") from exc
        if not isinstance(session_id, str) or not isinstance(mcp_url, str):
            raise ComposioError("Composio's answer had no session id or MCP address")
        # Our key goes with every MCP request: never to an address that isn't Composio's own (as their SDK checks).
        if not same_origin(mcp_url, self.base_url):
            raise ComposioError(f"Composio's MCP address isn't on {self.base_url}")
        return session_id, mcp_url

    async def _save(self, user_id: str, session_id: str, mcp_url: str) -> ComposioSessionRow:
        """Save the session and return the user's row: the first one saved, if another run made one at the same time.

        Every session of a user sees the same sign-ins at Composio (they belong to the user id), so the loser's
        session is simply never used. A session from another key is replaced.
        """
        values = {"session_id": session_id, "mcp_url": mcp_url, "key_fingerprint": self.fingerprint}
        statement = insert(ComposioSessionRow).values(user_id=user_id, **values)
        upsert = statement.on_conflict_do_update(
            index_elements=["user_id"],
            set_=values,
            where=col(ComposioSessionRow.key_fingerprint) != statement.excluded.key_fingerprint,
        )
        async with self.db_factory() as db:
            await db.exec(upsert)
            await db.commit()
            row = (await db.exec(select(ComposioSessionRow).where(ComposioSessionRow.user_id == user_id))).one()
        return row
