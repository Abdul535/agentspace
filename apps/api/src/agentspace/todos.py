"""The users' saved to-dos (`todos` table): one set of rules for the test page's routes and the to-do MCP server.

Every function takes the user's id and only ever reaches that user's rows, so another user's to-do is simply not there.
"""

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, StringConstraints
from sqlalchemy import delete, func, tuple_, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.session.models import TodoRow

MAX_TITLE_LENGTH = 200
MAX_TODOS = 2000
"""The most to-dos one user keeps: far more than a person writes, and an end to what a looping agent can save."""


def _storable(title: str) -> str:
    """Refuse a NUL character, which Postgres text can't hold."""
    if "\0" in title:
        raise ValueError("A title can't contain a NUL character.")
    return title


# TS: like `z.string().trim().min(1).max(200)`, reusable as a type: checked wherever a model or a tool names it.
Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TITLE_LENGTH),
    AfterValidator(_storable),
]


class BadTodoCursorError(ValueError):
    """A page cursor that `page_of_todos` didn't hand out."""


class TodoListFullError(Exception):
    """The user already has `MAX_TODOS` to-dos."""

    def __init__(self) -> None:
        super().__init__(f"The to-do list is full ({MAX_TODOS:,} to-dos). Delete some finished ones first.")


async def all_todos(db: AsyncSession, user_id: str) -> list[TodoRow]:
    """Every to-do of the user, oldest first."""
    rows = await db.exec(
        select(TodoRow).where(TodoRow.user_id == user_id).order_by(col(TodoRow.created_at), col(TodoRow.id))
    )
    return list(rows.all())


async def page_of_todos(
    db: AsyncSession, user_id: str, *, limit: int, done: bool | None = None, cursor: str | None = None
) -> tuple[list[TodoRow], str | None]:
    """At most `limit` to-dos, oldest first, and the cursor of the next page (None on the last).

    `done` keeps only finished or only open ones. The cursor is a place in the order, not a row, so it still works
    after the to-do it was made from is deleted. Raises `BadTodoCursorError` for one this didn't hand out.
    """
    query = select(TodoRow).where(TodoRow.user_id == user_id)
    if done is not None:
        query = query.where(col(TodoRow.done) == done)
    if cursor is not None:
        query = query.where(tuple_(col(TodoRow.created_at), col(TodoRow.id)) > _position(cursor))
    # One more than asked for says whether there is a next page, without counting them all.
    found = list((await db.exec(query.order_by(col(TodoRow.created_at), col(TodoRow.id)).limit(limit + 1))).all())
    rows = found[:limit]
    more = len(found) > limit
    return rows, f"{rows[-1].created_at.isoformat()}_{rows[-1].id}" if more else None


def _position(cursor: str) -> tuple[datetime, str]:
    """The time and id a cursor points after."""
    at, _, todo_id = cursor.partition("_")
    try:
        position = datetime.fromisoformat(at)
    except ValueError as exc:
        raise BadTodoCursorError(cursor) from exc
    # A time without a zone can't be compared with the saved ones, and a NUL can't be sent to Postgres.
    if position.tzinfo is None or not todo_id.isalnum():
        raise BadTodoCursorError(cursor)
    return position, todo_id


async def add_todo(db: AsyncSession, user_id: str, title: str) -> TodoRow:
    """Save a new to-do, not done yet. `title` is a checked `Title`. Raises `TodoListFullError` at the limit."""
    # Two adds at the same moment may both pass and end one over: the limit bounds growth, it isn't a promise.
    count = (await db.exec(select(func.count()).where(col(TodoRow.user_id) == user_id))).one()
    if count >= MAX_TODOS:
        raise TodoListFullError
    row = TodoRow(user_id=user_id, title=title)
    db.add(row)
    await db.commit()
    return row


async def get_todo(db: AsyncSession, user_id: str, todo_id: str) -> TodoRow | None:
    """The user's to-do with this id, or None."""
    return (await db.exec(select(TodoRow).where(TodoRow.id == todo_id, TodoRow.user_id == user_id))).first()


async def update_todo(
    db: AsyncSession, user_id: str, todo_id: str, *, title: str | None = None, done: bool | None = None
) -> TodoRow | None:
    """Change the fields that are given and return the to-do as it is now; None when the user has no such to-do."""
    changes = {name: value for name, value in (("title", title), ("done", done)) if value is not None}
    if not changes:
        return await get_todo(db, user_id, todo_id)
    # One statement that touches only the given fields: a rename and a tick at the same moment both stay.
    row = await db.scalar(
        update(TodoRow)
        .where(col(TodoRow.id) == todo_id, col(TodoRow.user_id) == user_id)
        .values(**changes)
        .returning(TodoRow)
    )
    await db.commit()
    return row


async def delete_todo(db: AsyncSession, user_id: str, todo_id: str) -> bool:
    """Delete the to-do; False when the user has no such to-do (or another call just deleted it)."""
    deleted = await db.scalar(
        delete(TodoRow).where(col(TodoRow.id) == todo_id, col(TodoRow.user_id) == user_id).returning(col(TodoRow.id))
    )
    await db.commit()
    return deleted is not None
