"""The watch behind `conftest.one_connection_per_task` (ADR-074): it reports one task holding two DB connections."""

import asyncio
from collections.abc import AsyncIterator

import pytest
from connection_watch import ConnectionWatch
from sqlalchemy import func
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.session.db import create_engine, release, session_factory

# The opt-out, for the tests below that hold two connections on purpose to see them reported.
ON_PURPOSE = pytest.mark.allow_two_connections(reason="holds two on purpose, to prove the watch reports it")


@pytest.fixture
async def make(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions on an engine of the test's own, with room for two connections at once."""
    engine = create_engine(database_url, pool_size=1)
    yield session_factory(engine)
    await engine.dispose()


async def use(db: AsyncSession) -> None:
    """Run a statement, which takes a connection until the session commits or closes."""
    await db.exec(select(func.now()))


@ON_PURPOSE
@pytest.mark.anyio
async def test_a_task_that_takes_a_second_connection_while_it_holds_one_is_reported(
    make: async_sessionmaker[AsyncSession],
) -> None:
    with ConnectionWatch() as watch:
        # TS: `async with` is `await using`: both sessions close, giving their connections back, when it ends.
        async with make() as first, make() as second:
            await use(first)
            await use(second)

    [problem] = watch.problems
    headline, held, took = problem.splitlines()
    assert "took a second database connection while it held one" in headline
    # Both places are named by our own frames, so the report says where to look.
    assert held.strip().startswith("Held since:") and "tests/test_connection_watch.py" in held
    assert took.strip().startswith("Then took:") and "tests/test_connection_watch.py" in took


@pytest.mark.anyio
async def test_a_connection_given_back_before_the_next_is_taken_is_fine(
    make: async_sessionmaker[AsyncSession],
) -> None:
    with ConnectionWatch() as watch:
        async with make() as first, make() as second:
            await use(first)
            await release(first)
            await use(second)

    assert watch.problems == []


@pytest.mark.anyio
async def test_two_tasks_holding_one_each_are_fine(make: async_sessionmaker[AsyncSession]) -> None:
    both_hold = asyncio.Barrier(2)

    async def hold_one() -> None:
        """Hold a connection until the other task holds one too."""
        async with make() as db:
            await use(db)
            await both_hold.wait()

    with ConnectionWatch() as watch:
        await asyncio.gather(hold_one(), hold_one())

    assert watch.problems == []


@ON_PURPOSE
@pytest.mark.anyio
async def test_a_connection_another_task_runs_a_statement_on_is_that_tasks_to_hold(
    make: async_sessionmaker[AsyncSession],
) -> None:
    # The shape of an SSE route: dependencies take the request's connection in one task, and the body, run in
    # another, keeps using it. A connection the body then opens is its second.
    with ConnectionWatch() as watch:
        async with make() as request_db:
            await use(request_db)

            async def body() -> None:
                """The streamed body: the request's session, then another one."""
                await use(request_db)
                assert watch.holding() == 1
                async with make() as other:
                    await use(other)

            await asyncio.create_task(body())

    assert len(watch.problems) == 1
