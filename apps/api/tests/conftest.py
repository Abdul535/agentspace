import itertools
import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass, field

import pg
import pytest
import redis
from connection_watch import ConnectionWatch

from agentspace.ai.catalog import ModelInfo, OpenRouterCatalog
from agentspace.encryption import SecretBox
from agentspace.session.migrate import upgrade_to_head


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


ALLOW_TWO_CONNECTIONS = "allow_two_connections"
"""The opt-out marker: `@pytest.mark.allow_two_connections(reason="...")`, for a test that holds two connections on
purpose (one proving the watch catches it). Never for app code that does: fix the code instead."""


@pytest.fixture(autouse=True)
def one_connection_per_task(request: pytest.FixtureRequest) -> Iterator[ConnectionWatch]:
    """Fail the test if one asyncio task ever held two pooled database connections at once (ADR-074).

    A request that holds its connection while it takes a second one deadlocks the pool under load. Run such work on
    the request's own session, or `release()` it first.
    """
    marker = request.node.get_closest_marker(ALLOW_TWO_CONNECTIONS)
    if marker is not None and not marker.kwargs.get("reason"):
        pytest.fail(f"@pytest.mark.{ALLOW_TWO_CONNECTIONS} needs a reason=... saying why the test holds two.")
    # TS: `with` runs the watch's setup and its cleanup around the block, like `using watch = ...`.
    with ConnectionWatch() as watch:
        yield watch
    if watch.problems and marker is None:
        # Each distinct place once: a loop that does it on every turn would repeat the same report.
        # TS: `list(dict.fromkeys(xs))` is `[...new Set(xs)]`, first-seen order kept.
        problems = list(dict.fromkeys(watch.problems))
        pytest.fail("\n\n".join(problems), pytrace=False)


class OfflineCatalog(OpenRouterCatalog):
    """A catalog that lists no models, so a run asking what its model can do never calls OpenRouter."""

    async def _fetch(self) -> list[ModelInfo]:
        return []


@pytest.fixture(autouse=True)
def offline_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every app a test creates gets the offline catalog; tests that need models override `get_catalog`."""
    monkeypatch.setattr("agentspace.services.OpenRouterCatalog", OfflineCatalog)


@pytest.fixture(autouse=True)
def no_inherited_git_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop GIT_* variables from the environment, so git run by a test can't reach the repository we run in.

    The pre-commit hook runs these tests with GIT_INDEX_FILE (and friends) pointing at this checkout; a test's
    `git init` or `git commit` in a temp folder then wrote to the real repository and its shared config.
    """
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)


@dataclass
class RunDatabases:
    """This run's migrated template, what it holds, and the used copies waiting to be handed to the next test."""

    prefix: str
    template: pg.Snapshot
    names: Iterator[int]
    spare: list[str] = field(default_factory=list)


@pytest.fixture(scope="session")
def template_database() -> Iterator[RunDatabases]:
    """This run's migrated template database; each pytest-xdist worker is its own process and makes its own."""
    try:
        pg.drop_stale_databases()
    except OSError as error:
        pytest.exit(f"No Postgres at {pg.SERVER_URL} ({error}). Start it with `bash scripts/db.sh --server`.", 1)
    prefix = pg.new_run_prefix()
    template_url = pg.create_database(f"{prefix}template")
    # Migrated once per run, so every test starts from this branch's schema without running Alembic itself.
    upgrade_to_head(template_url, SecretBox("test-secret-" * 3))
    yield RunDatabases(prefix, pg.snapshot(template_url), itertools.count())
    for (name,) in pg.run(pg.SERVER_URL, "SELECT datname FROM pg_database WHERE datname LIKE $1", f"{prefix}%"):
        pg.drop_database(name)


@pytest.fixture(autouse=True)
def database_url(template_database: RunDatabases, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A migrated database in the template's state for each test, which the app's Settings read.

    Emptied and reused by the next test rather than dropped: each DROP DATABASE forces a Postgres checkpoint (~0.5s),
    which was most of the suite's time. A test that changed the schema gets its copy dropped instead.
    """
    databases = template_database
    if databases.spare:
        name = databases.spare.pop()
        url = pg.app_url(name)
    else:
        name = f"{databases.prefix}{next(databases.names)}"
        url = pg.create_database(name, template=f"{databases.prefix}template")
    monkeypatch.setenv("AGENTSPACE_DATABASE_URL", url)
    yield url
    if pg.reset_database(name, databases.template):
        databases.spare.append(name)
    else:
        pg.drop_database(name)


REDIS_URL = os.environ.get("AGENTSPACE_TEST_REDIS_URL", "redis://127.0.0.1:55379/0")
"""The Redis tests use (ADR-029): the local one from `scripts/db.sh`, or CI's Redis service."""


@pytest.fixture(scope="session")
def redis_server() -> str:
    """The test Redis's URL, once it answers; the run stops with how to start it if it doesn't."""
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.ConnectionError as error:
        pytest.exit(f"No Redis at {REDIS_URL} ({error}). Start it with `bash scripts/db.sh --server`.", 1)
    return REDIS_URL


@pytest.fixture(autouse=True)
def redis_prefix(redis_server: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """This test's own Redis keys, which the app's Settings read; deleted after the test."""
    prefix = f"agentspace_test:{secrets.token_hex(4)}:"
    monkeypatch.setenv("AGENTSPACE_REDIS_URL", redis_server)
    monkeypatch.setenv("AGENTSPACE_REDIS_PREFIX", prefix)
    yield prefix
    client = redis.Redis.from_url(redis_server)
    if keys := list(client.scan_iter(f"{prefix}*")):
        client.delete(*keys)
