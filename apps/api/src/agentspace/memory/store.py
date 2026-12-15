"""One user's memories (ADR-065 §1): add, edit, forget and list them, scoped to that user like `SessionStore`.

Every write goes through here (the `memory` tool, the Memory page, the reflector), so the rules live in one place:
content is cleaned and checked for secrets, the same fact is saved once (a unique fingerprint), a user holds at most
`MAX_MEMORIES`, an edit names the version it read, and a scope's agent or chat must be the caller's own.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agents.models import AgentRow
from agentspace.memory.models import MemoryRow, MemoryScope, MemorySource
from agentspace.memory.secret_check import secret_in
from agentspace.session.models import SessionRow, UserRow, utcnow

MAX_CONTENT = 500
"""Most characters in one memory: a fact, not a document."""
MAX_MEMORIES = 300
"""Per user, counted under a lock on the user's row; also bounds the Memory page's list."""


class MemoryError(Exception):
    """A memory write that can't happen; the message is safe to show the user or the model."""


class InvalidMemoryError(MemoryError):
    """The content or its scope is wrong: empty, too long, a secret, or an agent or chat that isn't the caller's."""


class MemoryNotFoundError(MemoryError):
    """No memory of this user has that id (another user's is the same as a missing one)."""


class StaleMemoryError(MemoryError):
    """The memory changed since the caller read it."""


class DuplicateMemoryError(MemoryError):
    """An edit would make it the same as another memory of the same scope."""


class TooManyMemoriesError(MemoryError):
    """The user already holds `MAX_MEMORIES`."""


def clean(content: str) -> str:
    """The content as stored: whitespace collapsed; `InvalidMemoryError` if empty, too long or a secret."""
    text = " ".join(content.split())
    if not text:
        raise InvalidMemoryError("A memory can't be empty.")
    if len(text) > MAX_CONTENT:
        raise InvalidMemoryError(f"A memory is at most {MAX_CONTENT} characters; this one has {len(text)}.")
    if kind := secret_in(text):
        raise InvalidMemoryError(f"This looks like it holds {kind}. Secrets are never saved to memory.")
    return text


def fingerprint(scope: MemoryScope, agent_id: str | None, session_id: str | None, content: str) -> str:
    """The fact's identity within one user: its scope, the scope's key and its lower-cased content."""
    key = "\x1f".join((scope, agent_id or "", session_id or "", content.lower()))
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class Listed:
    """A memory as the Memory page shows it: with the name of its agent or the title of its chat."""

    row: MemoryRow
    agent_name: str | None
    session_title: str | None


class MemoryStore:
    """Reads and writes one user's memories; every write commits, every query is filtered by the user."""

    def __init__(self, db: AsyncSession, user_id: str) -> None:
        self.db = db
        self.user_id = user_id

    async def get(self, memory_id: str) -> MemoryRow | None:
        """The user's memory with that id, or None (also when it is another user's)."""
        result = await self.db.exec(
            select(MemoryRow).where(col(MemoryRow.id) == memory_id, col(MemoryRow.user_id) == self.user_id)
        )
        return result.first()

    async def list_all(self, memory_id: str | None = None) -> list[Listed]:
        """Every memory of the user (or the one with `memory_id`), newest edit first, with its agent's name and
        chat's title; at most the cap."""
        result = await self.db.exec(
            select(MemoryRow, AgentRow.name, SessionRow.title)
            .join(AgentRow, col(AgentRow.id) == col(MemoryRow.agent_id), isouter=True)
            .join(SessionRow, col(SessionRow.id) == col(MemoryRow.session_id), isouter=True)
            .where(col(MemoryRow.user_id) == self.user_id, *([col(MemoryRow.id) == memory_id] if memory_id else []))
            .order_by(col(MemoryRow.updated_at).desc(), col(MemoryRow.id))
            .limit(MAX_MEMORIES)
        )
        return [Listed(row, agent_name, title) for row, agent_name, title in result.all()]

    async def add(
        self,
        scope: MemoryScope,
        content: str,
        *,
        source: MemorySource,
        agent_id: str | None = None,
        session_id: str | None = None,
    ) -> tuple[MemoryRow, bool]:
        """Save a fact; returns it and whether it is new (False: the same fact was already saved, and is returned).

        Raises `InvalidMemoryError` or `TooManyMemoriesError`.
        """
        text = clean(content)
        agent_id, session_id = await self._keys(scope, agent_id, session_id)
        # Lines up this user's adds, so two at once can't both take the last free place.
        await self.db.exec(select(UserRow).where(col(UserRow.id) == self.user_id).with_for_update())
        print_ = fingerprint(scope, agent_id, session_id, text)
        if existing := await self._by_fingerprint(print_):
            # Commit, not rollback: it only ends the lock, and a rollback would expire the row we return.
            await self.db.commit()
            return existing, False
        count = (
            await self.db.exec(
                select(func.count()).select_from(MemoryRow).where(col(MemoryRow.user_id) == self.user_id)
            )
        ).one()
        if count >= MAX_MEMORIES:
            await self.db.rollback()
            raise TooManyMemoriesError(
                f"Memory is full ({MAX_MEMORIES} memories). Forget some on the Memory page first."
            )
        row = MemoryRow(
            user_id=self.user_id,
            scope=scope,
            agent_id=agent_id,
            session_id=session_id,
            content=text,
            fingerprint=print_,
            source=source,
        )
        # Still guarded by the unique fingerprint: the lock above makes a clash unlikely, the constraint impossible.
        await self.db.exec(
            insert(MemoryRow)
            .values(**row.model_dump(exclude={"search"}))
            .on_conflict_do_nothing(constraint="memories_one_per_fact")
        )
        await self.db.commit()
        saved = await self._by_fingerprint(print_)
        assert saved is not None  # inserted now, or by the write we yielded to
        return saved, saved.id == row.id

    async def edit(self, memory_id: str, version: int, content: str, *, source: MemorySource) -> MemoryRow:
        """Change a memory's content, if it is still at `version`.

        Raises `MemoryNotFoundError`, `StaleMemoryError`, `DuplicateMemoryError` or `InvalidMemoryError`.
        """
        text = clean(content)
        row = await self.get(memory_id)
        if row is None:
            raise MemoryNotFoundError("That memory doesn't exist any more.")
        print_ = fingerprint(row.scope, row.agent_id, row.session_id, text)
        other = await self._by_fingerprint(print_)
        if other is not None and other.id != row.id:
            raise DuplicateMemoryError("You already have that memory.")
        # One conditional statement: two edits from the same version can't both win.
        result = await self.db.exec(
            update(MemoryRow)
            .where(
                col(MemoryRow.id) == memory_id,
                col(MemoryRow.user_id) == self.user_id,
                col(MemoryRow.version) == version,
            )
            .values(content=text, fingerprint=print_, source=source, version=version + 1, updated_at=utcnow())
        )
        if result.rowcount == 0:
            await self.db.rollback()
            raise StaleMemoryError("This memory changed since you opened it. Reload to see the latest.")
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def forget(self, memory_id: str, version: int | None = None) -> bool:
        """Delete the user's memory; False if there was none with that id (or, given `version`, it has changed)."""
        query = delete(MemoryRow).where(col(MemoryRow.id) == memory_id, col(MemoryRow.user_id) == self.user_id)
        if version is not None:
            query = query.where(col(MemoryRow.version) == version)
        result = await self.db.exec(query)
        await self.db.commit()
        return result.rowcount > 0

    async def mark_used(self, memory_ids: list[str], at: datetime) -> None:
        """Record that a run put these memories in its prompt; ids of other users are ignored by the filter."""
        if not memory_ids:
            return
        await self.db.exec(
            update(MemoryRow)
            .where(col(MemoryRow.id).in_(memory_ids), col(MemoryRow.user_id) == self.user_id)
            .values(last_used_at=at)
        )
        await self.db.commit()

    async def _by_fingerprint(self, print_: str) -> MemoryRow | None:
        """The user's memory with this fingerprint, if any."""
        result = await self.db.exec(
            select(MemoryRow).where(col(MemoryRow.user_id) == self.user_id, col(MemoryRow.fingerprint) == print_)
        )
        return result.first()

    async def _keys(
        self, scope: MemoryScope, agent_id: str | None, session_id: str | None
    ) -> tuple[str | None, str | None]:
        """The scope's keys, checked: a project's agent and a chat must be the user's own (ADR-025)."""
        match scope:
            case "user":
                return None, None
            case "project":
                if agent_id is not None:
                    agent = await self.db.get(AgentRow, agent_id)
                    if agent is None or agent.user_id != self.user_id:
                        raise InvalidMemoryError("That agent doesn't exist.")
                return agent_id, None
            case "chat":
                session = await self.db.get(SessionRow, session_id) if session_id else None
                if session is None or session.user_id != self.user_id:
                    raise InvalidMemoryError("That chat doesn't exist.")
                return None, session.id
