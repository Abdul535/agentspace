"""HTTP routes for the keys a user's own programs, such as a coding agent, reach their to-dos with (ADR-108).

The to-do MCP server itself is another process (`todo_mcp/server.py`); these routes only make, list and end its keys.
"""

from datetime import datetime

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from agentspace.api.deps import DBDep, SettingsDep, UserDep
from agentspace.session.models import TodoKeyRow
from agentspace.todo_mcp import keys

router = APIRouter(prefix="/todo-keys", tags=["mcp"])


class TodoKeyCreate(BaseModel):
    """A new key, named after where it will be used."""

    name: keys.KeyName


class TodoKeyPublic(BaseModel):
    """A key as the API shows it: never the key itself."""

    id: str
    name: str
    hint: str
    """The key's last characters."""
    created_at: datetime
    last_used_at: datetime | None
    """To the minute; null when nothing has connected with it yet."""


class TodoKeyCreated(TodoKeyPublic):
    """A key just made, with the key itself: the only time it is ever sent."""

    key: str


class TodoKeyList(BaseModel):
    """The caller's keys, and where to use them."""

    url: str | None
    """The to-do server's address from outside; null when this agentspace doesn't open it, and no key can be made."""
    keys: list[TodoKeyPublic]


def public(row: TodoKeyRow) -> TodoKeyPublic:
    """The key's row as the API shows it."""
    return TodoKeyPublic.model_validate(row.model_dump(exclude={"user_id", "key_hash"}))


@router.get("")
async def list_todo_keys(db: DBDep, user: UserDep, settings: SettingsDep) -> TodoKeyList:
    """The caller's keys, oldest first."""
    rows = await keys.list_keys(db, user.id)
    return TodoKeyList(url=settings.todo_mcp_public_url or None, keys=[public(row) for row in rows])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_todo_key(body: TodoKeyCreate, db: DBDep, user: UserDep, settings: SettingsDep) -> TodoKeyCreated:
    """Make a key and return it this once. 409 when the name is taken or the caller has too many; 404 when this
    agentspace doesn't open its to-do server to the outside."""
    if not settings.todo_mcp_public_url:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "This agentspace doesn't open its to-do server to other programs."
        )
    try:
        row, key = await keys.create_key(db, user.id, body.name)
    except keys.KeyNameTakenError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"You already have a key named '{body.name}'. Pick another name."
        ) from exc
    except keys.TooManyKeysError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"You have {keys.MAX_KEYS} keys, the most there can be. Delete one first."
        ) from exc
    return TodoKeyCreated(**public(row).model_dump(), key=key)


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_todo_key(key_id: str, db: DBDep, user: UserDep) -> None:
    """End a key at once; the to-dos stay."""
    if not await keys.delete_key(db, user.id, key_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such key. It may already be deleted.")
