"""HTTP routes for the Memory page (ADR-065 §6): list, add, edit and forget the caller's memories.

Another user's memory is the same 404 as a missing one (ADR-025); `MemoryStore` filters every query by the caller.
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, StringConstraints

from agentspace.api.deps import DBDep, SettingsDep, UserDep
from agentspace.memory.models import MemoryReflectionRow, MemoryScope, MemorySource
from agentspace.memory.store import (
    MAX_CONTENT,
    MAX_MEMORIES,
    DuplicateMemoryError,
    InvalidMemoryError,
    Listed,
    MemoryError,
    MemoryNotFoundError,
    MemoryStore,
    StaleMemoryError,
)

router = APIRouter(prefix="/memories", tags=["memories"])

# TS: like `z.string().min(1).max(2000)`: the store cleans and checks the real limit, this only bounds the body.
type Content = Annotated[str, StringConstraints(min_length=1, max_length=MAX_CONTENT * 4)]


class MemoryCreate(BaseModel):
    """A memory the user writes themselves: about them, or about one agent's work (null: the default agent)."""

    scope: Literal["user", "project"]
    content: Content
    agent_id: str | None = None
    """For `project`: the caller's agent, or null for the default agent."""


class MemoryUpdate(BaseModel):
    """New content for a memory, and the version it was edited from."""

    version: int
    content: Content


class MemoryPublic(BaseModel):
    """A memory as the API returns it, with where it applies in words the page can show."""

    id: str
    scope: MemoryScope
    content: str
    source: MemorySource
    version: int
    agent_id: str | None
    agent_name: str | None
    """The agent of a `project` memory; null for the default agent's."""
    session_id: str | None
    session_title: str | None
    """The chat of a `chat` memory."""
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None


class ReflectorStatus(BaseModel):
    """When the reflector last reread the caller's chats, and why it changed nothing, if it failed."""

    enabled: bool
    last_run_at: datetime | None
    last_error: str | None


class MemoryList(BaseModel):
    """Every memory of the caller (at most `limit`), and the reflector's status."""

    memories: list[MemoryPublic]
    limit: int
    max_content: int
    reflector: ReflectorStatus


def public(listed: Listed) -> MemoryPublic:
    """A stored memory as the API shows it."""
    row = listed.row
    return MemoryPublic(
        id=row.id,
        scope=row.scope,
        content=row.content,
        source=row.source,
        version=row.version,
        agent_id=row.agent_id,
        agent_name=listed.agent_name,
        session_id=row.session_id,
        session_title=listed.session_title,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_used_at=row.last_used_at,
    )


def http_error(exc: MemoryError) -> HTTPException:
    """The status code a store refusal answers with; its message is safe to show."""
    # TS: `match` on classes is a switch over `instanceof` checks.
    match exc:
        case MemoryNotFoundError():
            code = status.HTTP_404_NOT_FOUND
        case InvalidMemoryError():
            code = status.HTTP_422_UNPROCESSABLE_CONTENT
        case StaleMemoryError() | DuplicateMemoryError():
            code = status.HTTP_409_CONFLICT
        case _:
            code = status.HTTP_409_CONFLICT  # memory is full
    return HTTPException(code, str(exc))


async def listed(store: MemoryStore, memory_id: str) -> MemoryPublic:
    """One memory as the list shows it."""
    found = next(iter(await store.list_all(memory_id)), None)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That memory doesn't exist any more.")
    return public(found)


@router.get("")
async def list_memories(db: DBDep, user: UserDep, settings: SettingsDep) -> MemoryList:
    """The caller's memories, newest edit first, with the reflector's last pass."""
    memories = [public(item) for item in await MemoryStore(db, user.id).list_all()]
    state = await db.get(MemoryReflectionRow, user.id)
    return MemoryList(
        memories=memories,
        limit=MAX_MEMORIES,
        max_content=MAX_CONTENT,
        reflector=ReflectorStatus(
            enabled=settings.memory_enabled and settings.memory_reflector_enabled,
            last_run_at=state.last_run_at if state else None,
            last_error=state.last_error if state else None,
        ),
    )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_memory(body: MemoryCreate, db: DBDep, user: UserDep) -> MemoryPublic:
    """Save a memory the user wrote; 409 when they already have the same one."""
    store = MemoryStore(db, user.id)
    agent_id = body.agent_id if body.scope == "project" else None
    try:
        row, new = await store.add(body.scope, body.content, source="user", agent_id=agent_id)
    except MemoryError as exc:
        raise http_error(exc) from exc
    if not new:
        raise HTTPException(status.HTTP_409_CONFLICT, "You already have that memory.")
    return await listed(store, row.id)


@router.patch("/{memory_id}")
async def update_memory(memory_id: str, body: MemoryUpdate, db: DBDep, user: UserDep) -> MemoryPublic:
    """Rewrite a memory; it becomes the user's own, so the reflector leaves it alone from then on."""
    store = MemoryStore(db, user.id)
    try:
        await store.edit(memory_id, body.version, body.content, source="user")
    except MemoryError as exc:
        raise http_error(exc) from exc
    return await listed(store, memory_id)


@router.delete("/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memory(memory_id: str, db: DBDep, user: UserDep) -> Response:
    """Forget a memory at once: no later run sees it."""
    if not await MemoryStore(db, user.id).forget(memory_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That memory doesn't exist any more.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
