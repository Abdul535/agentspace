"""Saving a message (`SessionStore.append`): its place in the transcript, its chat's activity time, its images, and
the one statement it costs on the database."""

import asyncio
import base64
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pg
import pytest
from fastapi.testclient import TestClient
from pg import db_rows
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession
from test_images import png
from test_runs import portal, runs_of

from agentspace.ai.messages import ImageContent, TextContent, UserMessage
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.session.db import create_engine, release, session_factory
from agentspace.session.models import LOCAL_USER_ID, RunPriority, SessionRow
from agentspace.session.store import SessionStore


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    """The app's kind of engine on the test's database, with one chat `s1` of the local user saved."""
    engine = create_engine(database_url)
    async with session_factory(engine)() as db:
        db.add(SessionRow(id="s1", user_id=LOCAL_USER_ID, provider="fake", model="fake", system_prompt="", tools=[]))
        await db.commit()
    yield engine
    await engine.dispose()


@pytest.fixture
def db_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """DB sessions on the test's engine."""
    return session_factory(engine)


async def chat(db: AsyncSession) -> SessionRow:
    """Chat `s1`, loaded into `db`, its read transaction ended as a run's is before it saves."""
    session = await db.get(SessionRow, "s1")
    assert session is not None
    await release(db)
    return session


async def stored(sql: str, *args: Any) -> list[tuple[Any, ...]]:
    """Rows straight from this test's database, on a connection of their own; `pg.db_rows` for async tests."""
    return await pg._run(os.environ["AGENTSPACE_DATABASE_URL"], sql, *args)


async def saved() -> list[tuple[Any, ...]]:
    """Chat `s1`'s messages as stored: id, parent id and position, in order."""
    return await stored("SELECT id, parent_id, seq FROM messages WHERE session_id = 's1' ORDER BY seq")


@pytest.mark.anyio
async def test_messages_saved_in_one_transaction_follow_each_other(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_factory() as db:
        store = SessionStore(db, LOCAL_USER_ID)
        session = await chat(db)
        first = await store.append(session, UserMessage(content="one"), commit=False)
        second = await store.append(session, UserMessage(content="two"), commit=False)
        await db.commit()

    assert (first.seq, first.parent_id) == (0, None)
    assert (second.seq, second.parent_id) == (1, first.id)
    assert await saved() == [(first.id, None, 0), (second.id, first.id, 1)]


@pytest.mark.anyio
async def test_a_message_rolled_back_leaves_no_trace(db_factory: async_sessionmaker[AsyncSession]) -> None:
    async with db_factory() as db:
        store = SessionStore(db, LOCAL_USER_ID)
        session = await chat(db)
        before = await stored("SELECT updated_at FROM sessions WHERE id = 's1'")
        await store.append(session, UserMessage(content="never"), commit=False)
        await db.rollback()

    assert await saved() == []
    assert await stored("SELECT updated_at FROM sessions WHERE id = 's1'") == before


@pytest.mark.anyio
async def test_the_chats_activity_time_is_the_same_in_memory_and_stored(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_factory() as db:
        store = SessionStore(db, LOCAL_USER_ID)
        session = await chat(db)
        before = session.updated_at
        await store.append(session, UserMessage(content="hi"))

        # Taken as already stored: nothing left for the session to write again.
        assert session not in db.dirty
        [(in_db,)] = await stored("SELECT updated_at FROM sessions WHERE id = 's1'")
        assert session.updated_at == in_db > before


@pytest.mark.anyio
async def test_a_pasted_image_is_stored_with_its_message(db_factory: async_sessionmaker[AsyncSession]) -> None:
    picture = base64.b64encode(png()).decode()
    async with db_factory() as db:
        store = SessionStore(db, LOCAL_USER_ID)
        session = await chat(db)
        prompt = UserMessage(content=[TextContent(text="look"), ImageContent(data=picture, mime_type="image/png")])
        row = await store.append(session, prompt)

    [(image_id, size)] = await stored("SELECT id, length(data) FROM images WHERE session_id = 's1'")
    assert size == len(png())
    [(block,)] = await stored("SELECT data -> 'content' -> 1 FROM messages WHERE id = $1", row.id)
    assert '"id": "' + image_id + '"' in block and picture not in block


@pytest.mark.anyio
async def test_one_message_is_one_statement(engine: AsyncEngine, db_factory: async_sessionmaker[AsyncSession]) -> None:
    sent: list[str] = []

    # TS: `def` inside a function is a closure, like a nested arrow function; it can see `sent`.
    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        """Note each statement sent to Postgres."""
        sent.append(statement)

    async with db_factory() as db:
        store = SessionStore(db, LOCAL_USER_ID)
        session = await chat(db)
        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            await store.append(session, UserMessage(content="hi"))
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)

    # The timeout every transaction sets (ADR-081), then the save itself; BEGIN and COMMIT aren't statements here.
    [timeout, save] = sent
    assert timeout.startswith("SET LOCAL statement_timeout")
    assert save.lstrip().startswith("WITH")


@pytest.mark.anyio
async def test_two_writers_at_once_never_share_a_position(db_factory: async_sessionmaker[AsyncSession]) -> None:
    async with db_factory() as first_db, db_factory() as second_db:
        first, second = SessionStore(first_db, LOCAL_USER_ID), SessionStore(second_db, LOCAL_USER_ID)
        first_session, second_session = await chat(first_db), await chat(second_db)
        # Both read the chat as empty; the second waits on the first's uncommitted row until it commits.
        kept = await first.append(first_session, UserMessage(content="first"), commit=False)
        racing = asyncio.create_task(second.append(second_session, UserMessage(content="second")))
        await asyncio.sleep(0.3)
        assert not racing.done()
        await first_db.commit()

        with pytest.raises(IntegrityError):
            await racing

    assert await saved() == [(kept.id, None, 0)]


@pytest.fixture
def idle(tmp_path: Path) -> Iterator[TestClient]:
    """The app in local mode with no worker inside, so nothing runs a started child."""
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, embedded_worker=False))) as client:
        yield client


def test_a_subagents_session_is_saved_with_its_task(idle: TestClient) -> None:
    parent = idle.post("/sessions", json={}).json()["id"]
    runs = runs_of(idle)
    child = SessionRow(
        user_id=LOCAL_USER_ID, provider="fake", model="fake", system_prompt="", tools=[], parent_session_id=parent
    )

    async def start() -> None:
        run = await runs.start_child(child, UserMessage(content="the task"), priority=RunPriority.PERSON)
        await runs.fail(run)

    portal(idle).call(start)

    # The new session's row is written before its first message, which points at it.
    [(seq, parent_id, text)] = db_rows(
        "SELECT seq, parent_id, data ->> 'content' FROM messages WHERE session_id = $1", child.id
    )
    assert (seq, parent_id, text) == (0, None, "the task")
    [(in_db,)] = db_rows("SELECT updated_at FROM sessions WHERE id = $1", child.id)
    assert child.updated_at == in_db
