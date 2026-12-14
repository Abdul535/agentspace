"""Signing users in to remote MCP servers, and keeping their tokens fresh (ADR-047).

`McpSignIn` is the one module that holds sign-in state: pending sign-ins (keyed by the hash of their `state`,
taken once by the callback), and per server the discovered authorization server, our client there and the
tokens, all encrypted for the user (ADR-025). `auth_for` gives the MCP HTTP client a token source that
refreshes under a row lock (`SELECT ... FOR UPDATE`), so two workers never spend the same refresh token.
Every request goes through the address guard, like the MCP requests themselves (ADR-036 §3).
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import httpx
from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.encryption import SecretBox, SecretError
from agentspace.mcp import oauth
from agentspace.mcp.client import McpError
from agentspace.mcp.http import SignInRequiredError
from agentspace.mcp.oauth import AuthServer, OAuthClient, OAuthError, Tokens
from agentspace.session.models import McpOAuthPendingRow, McpOAuthRow, McpServerRow, SignInStatus, utcnow

log = logging.getLogger(__name__)

CALLBACK_PATH = "/api/mcp-oauth/callback"
"""The redirect URI's path on the web app; its `/api/*` rewrite carries it to our `/mcp-oauth/callback`."""
PENDING_TTL = timedelta(minutes=10)
# A token this close to expiry is refreshed before it's sent, with room for the request itself.
REFRESH_AHEAD = timedelta(seconds=60)
# Each OAuth request's time limit; a refresh holds the row lock for at most this long.
REQUEST_TIMEOUT_S = 15.0
REVOKE_TIMEOUT_S = 5.0

SIGN_IN_AGAIN = "Sign in again on the MCP page."
MESSAGES: dict[SignInStatus, str] = {
    "needs_sign_in": "This MCP server needs you to sign in: open the MCP page and press Sign in.",
    "expired": f"Your sign-in to this MCP server expired or was revoked. {SIGN_IN_AGAIN}",
    "error": f"Signing in to this MCP server failed. {SIGN_IN_AGAIN}",
    "connected": "",
}

# Which word the callback's redirect carries back to the MCP page; never free text from the URL.
type SignInResult = Literal["signed_in", "cancelled", "expired_link", "wrong_browser", "failed"]


class SignInError(McpError):
    """A sign-in couldn't start: the message says why, for the MCP page."""


@dataclass(frozen=True)
class Finished:
    """How a callback ended, for the MCP page: the result, and the server when the `state` matched one."""

    result: SignInResult
    server_id: str | None


@dataclass(frozen=True)
class SignInState:
    """A server's sign-in as the MCP page shows it."""

    status: SignInStatus
    error: str | None


def hash_state(state: str) -> str:
    """The key a pending sign-in is stored under, so the table never holds a usable `state`."""
    return hashlib.sha256(state.encode()).hexdigest()


def expires_at(tokens: Tokens, now: datetime) -> datetime | None:
    """When the access token stops working; None when the server didn't say."""
    return None if tokens.expires_in is None else now + timedelta(seconds=max(0, tokens.expires_in))


class McpSignIn:
    """Starts and finishes sign-ins, and hands out fresh tokens; state lives in Postgres only."""

    def __init__(
        self,
        db_factory: async_sessionmaker[AsyncSession],
        box: SecretBox,
        make_transport: Callable[[], httpx.AsyncBaseTransport],
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        """`make_transport` is the guarded network (a fake in tests); `now` the clock."""
        self.db_factory = db_factory
        self.box = box
        self.make_transport = make_transport
        self.now = now

    @contextlib.asynccontextmanager
    async def http(self) -> AsyncGenerator[httpx.AsyncClient]:
        """A client for OAuth requests: guarded, no redirects (each hop would skip a check), short time limits."""
        # TS: `async with` is like `await using`: the client is closed when the block ends, even on error.
        async with httpx.AsyncClient(
            transport=self.make_transport(), trust_env=False, follow_redirects=False, timeout=REQUEST_TIMEOUT_S
        ) as client:
            yield client

    async def start(self, user_id: str, server_id: str, server_url: str, web_url: str, browser: str) -> str:
        """Discover, register if needed, and save a pending sign-in; the authorization URL to send the browser to.

        `browser` is the starting browser's id (an HttpOnly cookie): only a callback carrying it may finish.

        Raises `SignInError` with a message for the page when the server can't be signed in to.
        """
        redirect_uri = web_url.rstrip("/") + CALLBACK_PATH
        async with self.db_factory() as db:
            row = await db.get(McpOAuthRow, server_id)
            hint = row.resource_metadata_url if row else None
            saved = self._client(row)
        try:
            async with self.http() as http:
                server = await oauth.discover(http, server_url, hint)
                # A client registered for this issuer and redirect URI is reused; a new deploy address registers again.
                same = saved and row and row.auth_server and row.auth_server.get("issuer") == server.issuer
                client = saved if same and saved.redirect_uri == redirect_uri else None
                if client is None:
                    client = await oauth.register(http, server, redirect_uri)
        except OAuthError as exc:
            await self._mark(server_id, user_id, "error", str(exc), only_if_not_connected=True)
            raise SignInError(str(exc)) from exc
        state = secrets.token_urlsafe(32)
        verifier, challenge = oauth.new_pkce()
        flow = {
            "verifier": verifier,
            "browser": hash_state(browser),
            "server": server.model_dump(),
            "client": client.model_dump(),
        }
        now = self.now()
        async with self.db_factory() as db:
            # Abandoned sign-ins of this user go now; the callback refuses expired ones anyway.
            await db.exec(
                delete(McpOAuthPendingRow).where(
                    col(McpOAuthPendingRow.user_id) == user_id, col(McpOAuthPendingRow.expires_at) < now
                )
            )
            db.add(
                McpOAuthPendingRow(
                    state_hash=hash_state(state),
                    server_id=server_id,
                    user_id=user_id,
                    flow=self.box.encrypt(user_id, json.dumps(flow)),
                    expires_at=now + PENDING_TTL,
                )
            )
            await db.commit()
        return oauth.authorization_url(server, client, state, challenge)

    async def finish(
        self, state: str | None, code: str | None, error: str | None, iss: str | None, browser: str | None
    ) -> Finished:
        """The callback: take the pending sign-in once, trade the code for tokens and save them.

        `browser` is the cookie the callback came with; it must be the one the sign-in started with.
        """
        if not state or len(state) > 512:
            return Finished("expired_link", None)
        async with self.db_factory() as db:
            # One statement, so two callbacks with the same `state` can't both take it.
            taken = await db.exec(
                delete(McpOAuthPendingRow)
                .where(col(McpOAuthPendingRow.state_hash) == hash_state(state))
                .returning(McpOAuthPendingRow)
            )
            pending = taken.scalars().first()
            await db.commit()
        if pending is None:
            return Finished("expired_link", None)
        try:
            flow = json.loads(self.box.decrypt(pending.user_id, pending.flow))
            server = AuthServer.model_validate(flow["server"])
            client = OAuthClient.model_validate(flow["client"])
        except (SecretError, ValueError, KeyError) as exc:
            log.warning("MCP sign-in %s: unreadable pending sign-in: %s", pending.server_id, exc)
            return Finished("failed", pending.server_id)

        def done(result: SignInResult) -> Finished:
            """The outcome for this sign-in's server."""
            return Finished(result, pending.server_id)

        if pending.expires_at < self.now():
            return done("expired_link")
        # Login CSRF: someone else's sign-in link, approved with this user's account, would otherwise save this
        # user's tokens on the other person's server. Checked before the code is used.
        if browser is None or not secrets.compare_digest(hash_state(browser), str(flow.get("browser", ""))):
            return done("wrong_browser")
        if error is not None:
            # The user pressed "Cancel" (`access_denied`) or the provider refused: an earlier sign-in still stands.
            return done("cancelled" if error == "access_denied" else "failed")
        try:
            if not code:
                raise OAuthError("invalid_request", "The sign-in server sent no code back.")
            if iss is not None and iss.rstrip("/") != server.issuer.rstrip("/"):
                # RFC 9207: a code from another authorization server is never sent to this one.
                raise OAuthError("invalid_request", "The sign-in answer came from another server than the one asked.")
            async with self.http() as http:
                tokens = await oauth.exchange_code(http, server, client, code, flow["verifier"])
        except OAuthError as exc:
            await self._mark(pending.server_id, pending.user_id, "error", str(exc), only_if_not_connected=True)
            return done("failed")
        await self._save(pending.server_id, pending.user_id, server, client, tokens)
        return done("signed_in")

    async def disconnect(self, user_id: str, server_id: str) -> None:
        """Forget the tokens (revoking them at the server first, best effort); the server needs a sign-in again."""
        async with self.db_factory() as db:
            row = await db.get(McpOAuthRow, server_id, with_for_update=True)
            if row is None or row.user_id != user_id:
                return
            tokens = [(hint, self._plain(row, value)) for hint, value in self._token_pairs(row)]
            client, server = self._client(row), self._server(row)
            row.status, row.error = "needs_sign_in", None
            row.access_token = row.refresh_token = row.expires_at = None
            row.updated_at = self.now()
            db.add(row)
            await db.commit()
        if client is None or server is None:
            return
        # After the commit, so a slow or failing provider never keeps the tokens here.
        with contextlib.suppress(OAuthError, TimeoutError):
            async with asyncio.timeout(REVOKE_TIMEOUT_S), self.http() as http:
                for hint, token in tokens:
                    if token:
                        await oauth.revoke(http, server, client, token, hint)

    @staticmethod
    def _token_pairs(row: McpOAuthRow) -> list[tuple[str, str | None]]:
        """The row's encrypted tokens with their RFC 7009 hints, refresh token first (it outlives the other)."""
        return [("refresh_token", row.refresh_token), ("access_token", row.access_token)]

    async def states(self, db: AsyncSession, user_id: str) -> dict[str, SignInState]:
        """Every one of the user's servers that has a sign-in, by server id, for the MCP page (one query)."""
        rows = await db.exec(select(McpOAuthRow).where(col(McpOAuthRow.user_id) == user_id))
        return {row.server_id: SignInState(row.status, row.error) for row in rows}

    def auth_for(self, server_id: str) -> "ServerAuth":
        """The token source for one server's MCP client."""
        return ServerAuth(self, server_id)

    # --- Rows ---

    def _plain(self, row: McpOAuthRow, value: str | None) -> str | None:
        """A decrypted column, or None when it's empty or can't be read (the server secret changed)."""
        if value is None:
            return None
        try:
            return self.box.decrypt(row.user_id, value)
        except SecretError:
            log.warning("MCP sign-in %s: a saved token can't be decrypted", row.server_id)
            return None

    def _client(self, row: McpOAuthRow | None) -> OAuthClient | None:
        """The row's registered client, or None."""
        plain = None if row is None else self._plain(row, row.client)
        return None if plain is None else OAuthClient.model_validate_json(plain)

    @staticmethod
    def _server(row: McpOAuthRow | None) -> AuthServer | None:
        """The row's discovered authorization server, or None."""
        return None if row is None or row.auth_server is None else AuthServer.model_validate(row.auth_server)

    async def _save(
        self, server_id: str, user_id: str, server: AuthServer, client: OAuthClient, tokens: Tokens
    ) -> None:
        """Save a finished sign-in: the server, the client and the tokens, encrypted; the row is connected."""
        enc = self.box.encrypt
        values = {
            "user_id": user_id,
            "status": "connected",
            "error": None,
            "auth_server": server.model_dump(),
            "client": enc(user_id, client.model_dump_json()),
            "access_token": enc(user_id, tokens.access_token),
            "refresh_token": None if tokens.refresh_token is None else enc(user_id, tokens.refresh_token),
            "expires_at": expires_at(tokens, self.now()),
            "updated_at": self.now(),
        }
        async with self.db_factory() as db:
            # TS: an upsert, like Drizzle's `.onConflictDoUpdate`: the latest sign-in wins.
            statement = insert(McpOAuthRow).values(server_id=server_id, **values)
            await db.exec(statement.on_conflict_do_update(index_elements=["server_id"], set_=values))
            await db.commit()

    async def _mark(
        self,
        server_id: str,
        user_id: str,
        status: SignInStatus,
        error: str | None,
        *,
        only_if_not_connected: bool = False,
        hint: str | None = None,
    ) -> None:
        """Record a sign-in state that has no tokens; a failed new sign-in never drops a working one."""
        values = {"status": status, "error": error, "updated_at": self.now()}
        async with self.db_factory() as db:
            statement = insert(McpOAuthRow).values(
                server_id=server_id, user_id=user_id, resource_metadata_url=hint, **values
            )
            upsert = statement.on_conflict_do_update(
                index_elements=["server_id"],
                set_={"error": error, "updated_at": self.now()} | ({} if only_if_not_connected else values),
            )
            await db.exec(upsert)
            if only_if_not_connected:
                await db.exec(
                    update(McpOAuthRow)
                    .where(col(McpOAuthRow.server_id) == server_id, col(McpOAuthRow.status) != "connected")
                    .values(status=status)
                )
            await db.commit()

    async def forget(self, db: AsyncSession, server_id: str) -> None:
        """Drop a server's sign-in, when its URL changed: the tokens were for the old address."""
        await db.exec(delete(McpOAuthRow).where(col(McpOAuthRow.server_id) == server_id))
        await db.exec(delete(McpOAuthPendingRow).where(col(McpOAuthPendingRow.server_id) == server_id))


class ServerAuth:
    """One server's OAuth token for its MCP client: cached in memory, refreshed under the row lock (`HttpAuth`)."""

    def __init__(self, sign_in: McpSignIn, server_id: str) -> None:
        self.sign_in = sign_in
        self.server_id = server_id
        self.cached: tuple[str, datetime | None] | None = None
        """The token last read or refreshed, and when it expires."""
        self.refreshed: str | None = None
        """The token this object just got from a refresh: if the server refuses it too, the grant was revoked."""

    def _expiring(self, token: str, expires: datetime | None) -> bool:
        """Whether `token`, expiring at `expires`, should be refreshed before it's sent.

        One this object just refreshed is used until it really expires: a token that lives less than
        `REFRESH_AHEAD` would otherwise be refreshed again on every request.
        """
        ahead = timedelta(0) if token == self.refreshed else REFRESH_AHEAD
        return expires is not None and expires - ahead <= self.sign_in.now()

    async def token(self) -> str | None:
        """The access token to send; refreshed first when about to expire; None while not signed in."""
        if self.cached is not None and not self._expiring(*self.cached):
            return self.cached[0]
        async with self.sign_in.db_factory() as db:
            row = await db.get(McpOAuthRow, self.server_id)
        current = None if row is None or row.status != "connected" else self.sign_in._plain(row, row.access_token)
        if row is None or current is None:
            self.cached = None
            return None
        if self._expiring(current, row.expires_at):
            return await self._refresh(current, None, after_401=False)
        self.cached = (current, row.expires_at)
        return current

    async def rejected(self, token: str | None, challenge: str | None) -> str:
        """The server answered 401 to `token`: another worker's newer token, a refreshed one, or "sign in"."""
        return await self._refresh(token, challenge, after_401=True)

    async def _refresh(self, seen: str | None, challenge: str | None, *, after_401: bool) -> str:
        """Under the row lock: use a token newer than `seen`, or refresh; raise when only a sign-in helps."""
        sign_in = self.sign_in
        self.cached = None
        async with sign_in.db_factory() as db:
            # The lock is held over one token request at most (REQUEST_TIMEOUT_S), and released by the transaction
            # even if this process dies mid-refresh.
            row = (
                await db.exec(select(McpOAuthRow).where(McpOAuthRow.server_id == self.server_id).with_for_update())
            ).first()
            if row is None:
                await db.rollback()
                return await self._first_refusal(challenge)
            if row.status != "connected":
                raise SignInRequiredError(MESSAGES[row.status])
            current = sign_in._plain(row, row.access_token)
            if current is not None and current != seen and not self._expiring(current, row.expires_at):
                # Another worker refreshed (or the user signed in again) while we waited for the lock.
                self.cached = (current, row.expires_at)
                return current
            refresh_token = sign_in._plain(row, row.refresh_token)
            client, server = sign_in._client(row), sign_in._server(row)
            if after_401 and seen is not None and seen == self.refreshed:
                return await self._expire(db, row, "The server refused a just-refreshed token: access was revoked.")
            if refresh_token is None or client is None or server is None:
                return await self._expire(db, row, "The server gave no refresh token, and the sign-in ran out.")
            try:
                async with sign_in.http() as http:
                    tokens = await oauth.refresh(http, server, client, refresh_token)
            except OAuthError as exc:
                if exc.code in oauth.SIGN_IN_AGAIN:
                    return await self._expire(db, row, str(exc))
                # A passing failure (timeout, 5xx): the stored tokens stay, and the next call tries again.
                raise McpError(f"Couldn't refresh the sign-in to this MCP server: {exc} Try again.") from exc
            row.access_token = sign_in.box.encrypt(row.user_id, tokens.access_token)
            if tokens.refresh_token is not None:
                row.refresh_token = sign_in.box.encrypt(row.user_id, tokens.refresh_token)
            row.expires_at = expires_at(tokens, sign_in.now())
            row.error = None
            row.updated_at = sign_in.now()
            db.add(row)
            await db.commit()
        self.cached = (tokens.access_token, row.expires_at)
        self.refreshed = tokens.access_token
        return tokens.access_token

    async def _first_refusal(self, challenge: str | None) -> str:
        """A 401 from a server never signed in to: remember that it wants a sign-in, if it asks for a bearer token."""
        if not oauth.is_bearer_challenge(challenge):
            # Not an OAuth server (or one that hides it): the saved headers are what's wrong.
            raise McpError(
                "The MCP server refused the request (HTTP 401). Check the headers, for example the Authorization token."
            )
        async with self.sign_in.db_factory() as db:
            owner = await self._owner(db)
        if owner is not None:
            await self.sign_in._mark(
                self.server_id, owner, "needs_sign_in", None, hint=oauth.resource_metadata_url(challenge)
            )
        raise SignInRequiredError(MESSAGES["needs_sign_in"])

    async def _owner(self, db: AsyncSession) -> str | None:
        """The user who owns this server, or None if it was deleted meanwhile."""
        server = await db.get(McpServerRow, self.server_id)
        return None if server is None else server.user_id

    async def _expire(self, db: AsyncSession, row: McpOAuthRow, why: str) -> str:
        """Only signing in again helps: drop the tokens, record why, and raise the "sign in again" error."""
        log.info("MCP sign-in %s expired: %s", self.server_id, why)
        row.status, row.error = "expired", why
        row.access_token = row.refresh_token = row.expires_at = None
        row.updated_at = self.sign_in.now()
        db.add(row)
        await db.commit()
        raise SignInRequiredError(MESSAGES["expired"])
