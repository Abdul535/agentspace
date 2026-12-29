"""Routes for the test page: a todo CRUD (each user's own, in Postgres) and a number stream through Redis."""

import asyncio
import uuid
from collections.abc import AsyncIterable
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from agentspace import todos
from agentspace.api.deps import DBDep, SettingsDep, UserDep, spends
from agentspace.session.db import release
from agentspace.session.models import TodoRow
from agentspace.stream_hub import ENTRY_ID, FeedCut, StreamHub
from agentspace.todos import Title

router = APIRouter(prefix="/quicktest", tags=["quicktest"])


# TS: a Pydantic model is like a zod schema and its inferred type in one: it validates the body and types it.
class Todo(BaseModel):
    """One todo, as the API sends it."""

    id: str
    title: str
    done: bool = False


class TodoCreate(BaseModel):
    """A new todo's title."""

    title: Title


class TodoUpdate(BaseModel):
    """The fields to change; a missing field stays as it is."""

    title: Title | None = None
    done: bool | None = None


def missing(todo_id: str) -> HTTPException:
    """The 404 for an id the caller has no todo with; another user's todo gives the same one, so ids don't leak."""
    return HTTPException(status.HTTP_404_NOT_FOUND, f"No todo '{todo_id}'.")


def public(row: TodoRow) -> Todo:
    """The todo as the API sends it."""
    return Todo(id=row.id, title=row.title, done=row.done)


@router.get("/todos")
async def list_todos(db: DBDep, user: UserDep) -> list[Todo]:
    """The caller's todos, oldest first."""
    # TS: a list comprehension is like `rows.map(public)`.
    return [public(row) for row in await todos.all_todos(db, user.id)]


@router.post("/todos", status_code=status.HTTP_201_CREATED)
async def create_todo(body: TodoCreate, db: DBDep, user: UserDep) -> Todo:
    """Add a todo for the caller, not done yet; 409 when their list is full."""
    try:
        return public(await todos.add_todo(db, user.id, body.title))
    except todos.TodoListFullError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/todos/{todo_id}")
async def get_todo(todo_id: str, db: DBDep, user: UserDep) -> Todo:
    """One of the caller's todos."""
    row = await todos.get_todo(db, user.id, todo_id)
    if row is None:
        raise missing(todo_id)
    return public(row)


@router.patch("/todos/{todo_id}")
async def update_todo(todo_id: str, body: TodoUpdate, db: DBDep, user: UserDep) -> Todo:
    """Rename a todo or tick it off."""
    row = await todos.update_todo(db, user.id, todo_id, title=body.title, done=body.done)
    if row is None:
        raise missing(todo_id)
    return public(row)


@router.delete("/todos/{todo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_todo(todo_id: str, db: DBDep, user: UserDep) -> None:
    """Remove a todo."""
    if not await todos.delete_todo(db, user.id, todo_id):
        raise missing(todo_id)


# Streamed numbers, through a Redis Stream: a background writer adds them and each SSE reader follows the Stream,
# so a reader that drops can come back with its last entry id and get only what it missed (as runs do, ADR-029).

KEEP_SECONDS = 3600
"""How long a number Stream outlives its last write."""
QUIET_SECONDS = 5.0
"""How long a reader waits for the next number before it checks the Stream still exists."""


class StreamedNumber(BaseModel):
    """One streamed value: its position (1-based) and the number."""

    index: int
    value: int


class NumberStreamCreate(BaseModel):
    """Count up from `number`, `count` values, one every `delay_ms` milliseconds."""

    number: int = Field(ge=-1_000_000, le=1_000_000)
    count: int = Field(ge=1, le=100)
    delay_ms: int = Field(default=300, ge=0, le=2000)


class NumberStreamCreated(BaseModel):
    """The new Stream's id, for `GET /quicktest/streams/{stream_id}/events`."""

    id: str


def get_redis(request: Request) -> Redis:
    """The app's Redis client."""
    return request.app.state.services.redis


RedisDep = Annotated[Redis, Depends(get_redis)]


def get_hub(request: Request) -> StreamHub:
    """The app's stream hub, which follows every Stream this server reads with one connection (ADR-075)."""
    return request.app.state.services.hub


HubDep = Annotated[StreamHub, Depends(get_hub)]


def stream_key(prefix: str, user_id: str, stream_id: str) -> str:
    """The Redis key of a user's Stream; the user id is in it, so nobody can read another user's."""
    return f"{prefix}quicktest:{user_id}:{stream_id}"


async def write_numbers(redis: Redis, key: str, body: NumberStreamCreate) -> None:
    """Add each number to the Stream, then an end marker; the Stream expires a while after the last write."""
    try:
        for index in range(1, body.count + 1):
            await asyncio.sleep(body.delay_ms / 1000)
            # TS: `async with` here is like `await using`: the pipeline sends both commands in one round trip.
            async with redis.pipeline(transaction=True) as pipe:
                pipe.xadd(key, {"index": index, "value": body.number + index - 1})
                # Renewed on every write, so a writer that dies halfway leaves nothing behind for long.
                pipe.expire(key, KEEP_SECONDS)
                await pipe.execute()
    finally:
        # Also when the server shuts down mid-count, so readers stop waiting instead of hanging.
        async with redis.pipeline(transaction=True) as pipe:
            pipe.xadd(key, {"end": "1"})
            pipe.expire(key, KEEP_SECONDS)
            await pipe.execute()


@router.post("/streams", status_code=status.HTTP_201_CREATED)
@spends("runs")
async def create_number_stream(
    body: NumberStreamCreate, request: Request, redis: RedisDep, settings: SettingsDep, user: UserDep
) -> NumberStreamCreated:
    """Start counting into a new Redis Stream in the background; read it with `GET .../events`."""
    stream_id = uuid.uuid4().hex
    key = stream_key(settings.redis_prefix, user.id, stream_id)
    # A start marker, written before we answer, so the Stream exists by the time the reader asks for it.
    async with redis.pipeline(transaction=True) as pipe:
        pipe.xadd(key, {"start": "1"})
        pipe.expire(key, KEEP_SECONDS)
        await pipe.execute()
    # The writer outlives this request: the numbers keep coming while no reader is connected.
    task = asyncio.create_task(write_numbers(redis, key, body))
    # asyncio holds tasks only weakly; this set keeps the writer alive until it ends.
    writers: set[asyncio.Task[None]] = request.app.state.__dict__.setdefault("quicktest_writers", set())
    writers.add(task)
    task.add_done_callback(writers.discard)
    return NumberStreamCreated(id=stream_id)


async def existing_stream(stream_id: str, redis: RedisDep, settings: SettingsDep, user: UserDep, db: DBDep) -> str:
    """The key of the caller's Stream, or a 404 when it doesn't exist (expired, unknown, or another user's)."""
    # The stream that follows can last minutes and needs no database: the user check's connection goes back now.
    await release(db)
    key = stream_key(settings.redis_prefix, user.id, stream_id)
    if not await redis.exists(key):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such stream: it may have expired. Start a new one.")
    return key


def no_transform(response: Response) -> None:
    """Stop the Next.js proxy from gzipping the stream, which would hold events back until it ends."""
    response.headers["Cache-Control"] = "no-cache, no-transform"


@router.get(
    "/streams/{stream_id}/events",
    response_class=EventSourceResponse,
    # The route yields `ServerSentEvent`s (for their ids), which OpenAPI leaves untyped; this names the payload.
    responses={200: {"model": StreamedNumber, "description": "The numbers, as SSE."}},
    dependencies=[Depends(no_transform)],
)
async def follow_number_stream(
    key: Annotated[str, Depends(existing_stream)],
    redis: RedisDep,
    hub: HubDep,
    last_event_id: Annotated[str | None, Header()] = None,
) -> AsyncIterable[ServerSentEvent]:
    """The Stream's numbers as SSE, from the start or after `Last-Event-ID`, live until the end marker.

    Each event's `id` is its Redis entry id: send the last one back as `Last-Event-ID` after a dropped
    connection to get only the numbers after it. One that isn't an entry id starts from the beginning.
    """
    after = last_event_id if last_event_id and ENTRY_ID.fullmatch(last_event_id) else "0-0"
    # A client that leaves cancels the wait, and the `with` stops following the Stream.
    with hub.follow(key, after) as feed:
        while True:
            try:
                # A wait cut short loses nothing: the feed hands the number out next time.
                async with asyncio.timeout(QUIET_SECONDS):
                    entry_id, fields = await anext(feed)  # TS: `(await feed.next()).value`
            except TimeoutError:
                # Nothing new for a while: stop if the Stream is gone (expired), otherwise wait again.
                if not await redis.exists(key):
                    return
                continue
            except FeedCut:
                return  # this server is shutting down: the client follows again from its last id
            if "end" in fields:
                return
            if "index" in fields:
                # TS: each `yield` sends one SSE event, like a value from an `async function*`.
                number = StreamedNumber(index=int(fields["index"]), value=int(fields["value"]))
                yield ServerSentEvent(data=number, id=entry_id)
