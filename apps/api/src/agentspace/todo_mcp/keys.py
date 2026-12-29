"""The random keys that let a program into the to-do MCP server, and whose to-dos each one opens.

Two kinds, both saved only as a hash, so a copy of the database lets nobody in:

- agentspace's own agents' (ADR-107): one per user, on their `mcp_servers` row, which also holds it encrypted, to
  send. Deleting the server from the MCP page ends it.
- the user's own programs' (ADR-108), such as a coding agent: up to `MAX_KEYS` named ones in `todo_keys`, each shown
  once when made and ended on its own.
"""

import hashlib
import re
import secrets
from datetime import timedelta
from typing import Annotated

from pydantic import AfterValidator, StringConstraints
from sqlalchemy import ColumnElement, delete, func, null, or_, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select, union_all
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.session.models import McpServerRow, TodoKeyRow, UserRow, utcnow

SERVER_NAME = "todos"
"""The server's name on the MCP page; its tools are `mcp__todos__<tool>`."""
READ_TOOLS = frozenset({"list_todos", "get_todo"})
"""The tools that change nothing, so they run without asking the user first (ADR-039)."""
MAX_KEYS = 20
"""The most keys a user has for their own programs: one per program and machine, with room to spare."""
KEY_SHAPE = re.compile(r"todo_[A-Za-z0-9_-]{43}")
"""What `new_key` makes; anything else can't be a key, so it is refused without asking the database."""
HINT_LENGTH = 4
USED_EVERY = timedelta(minutes=1)
"""How exact `last_used_at` is: a busy key costs one write a minute, not one a request."""


def _printable(name: str) -> str:
    """Refuse line breaks, NUL and other control characters, which a name on one line can't show."""
    if not name.isprintable():
        raise ValueError("A name can't contain line breaks or control characters.")
    return name


KeyName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60), AfterValidator(_printable)
]


class KeyNameTakenError(Exception):
    """The user already has a key with this name."""


class TooManyKeysError(Exception):
    """The user already has `MAX_KEYS` keys."""


def new_key() -> str:
    """A new random key: 256 bits, so it can't be guessed; the prefix tells what it is when one turns up in a log."""
    return f"todo_{secrets.token_urlsafe(32)}"


def hash_key(key: str) -> str:
    """What is saved to recognise `key` by."""
    # A plain hash is enough: slow ones (bcrypt) protect guessable passwords, and this is random.
    return hashlib.sha256(key.encode()).hexdigest()


async def user_for_key(db: AsyncSession, key: str) -> str | None:
    """The id of the user `key` opens the to-dos of, or None when it is wrong or was ended. Notes when it was used."""
    if not KEY_SHAPE.fullmatch(key):
        return None
    hashed = hash_key(key)
    # One query for both kinds; a hash is in one of them at most.
    ours = select(McpServerRow.user_id, null().label("key_id")).where(col(McpServerRow.todo_key_hash) == hashed)
    theirs = select(TodoKeyRow.user_id, TodoKeyRow.id).where(col(TodoKeyRow.key_hash) == hashed)
    found = (await db.exec(union_all(ours, theirs))).first()  # ty: ignore[no-matching-overload]
    if found is None:
        return None
    user_id, key_id = found
    if key_id is not None:
        now = utcnow()
        stale: ColumnElement[bool] = or_(
            col(TodoKeyRow.last_used_at).is_(None), col(TodoKeyRow.last_used_at) < now - USED_EVERY
        )
        # The condition is in the update itself, so of many requests at once only the first writes.
        await db.exec(update(TodoKeyRow).where(col(TodoKeyRow.id) == key_id, stale).values(last_used_at=now))
        await db.commit()
    return user_id


async def list_keys(db: AsyncSession, user_id: str) -> list[TodoKeyRow]:
    """The keys the user made for their own programs, oldest first."""
    query = select(TodoKeyRow).where(TodoKeyRow.user_id == user_id)
    return list((await db.exec(query.order_by(col(TodoKeyRow.created_at), col(TodoKeyRow.id)))).all())


async def create_key(db: AsyncSession, user_id: str, name: str) -> tuple[TodoKeyRow, str]:
    """Make a key called `name` (a checked `KeyName`): its row, and the key itself, which can't be read again.

    Raises `KeyNameTakenError` or `TooManyKeysError`.
    """
    # Holds the user's row until the commit, so two at once can't both take the last place. `key_share`: other
    # tables' rows can still be added for this user meanwhile.
    await db.exec(select(UserRow.id).where(UserRow.id == user_id).with_for_update(key_share=True))
    count = (await db.exec(select(func.count()).where(col(TodoKeyRow.user_id) == user_id))).one()
    if count >= MAX_KEYS:
        raise TooManyKeysError
    key = new_key()
    row = TodoKeyRow(user_id=user_id, name=name, key_hash=hash_key(key), hint=key[-HINT_LENGTH:])
    saved = await db.scalar(
        insert(TodoKeyRow)
        .values(row.model_dump())
        .on_conflict_do_nothing(index_elements=["user_id", "name"])
        .returning(col(TodoKeyRow.id))
    )
    if saved is None:
        raise KeyNameTakenError
    await db.commit()
    return row, key


async def delete_key(db: AsyncSession, user_id: str, key_id: str) -> bool:
    """End a key: whatever uses it is refused from its next request. False when the user has no such key."""
    deleted = await db.scalar(
        delete(TodoKeyRow)
        .where(col(TodoKeyRow.id) == key_id, col(TodoKeyRow.user_id) == user_id)
        .returning(col(TodoKeyRow.id))
    )
    await db.commit()
    return deleted is not None
