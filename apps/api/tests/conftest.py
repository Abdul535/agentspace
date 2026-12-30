import itertools
import os
import secrets
from collections.abc import Iterator

import pg
import pytest
import redis
from connection_watch import ConnectionWatch

# Before any app module is imported: importing `agentspace.main` starts Sentry when a DSN is set, and a developer's
# `.env` may set one; the empty variable wins over the file, so no test sends a report. tests/test_sentry.py opts in.
os.environ["SENTRY_DSN"] = ""

from agentspace.ai.catalog import ModelInfo, OpenRouterCatalog  # noqa: E402
from agentspace.encryption import SecretBox  # noqa: E402
from agentspace.session.migrate import upgrade_to_head  # noqa: E402


def pytest_addoption(parser: pytest.Parser) -> None:
    """`--shard i/n`: run every n-th test from the i-th on, so CI can split the suite over n machines (ADR-111)."""
    parser.addoption("--shard", metavar="i/n", help="run only every n-th test, starting at the i-th (from 1)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep only this shard's tests when `--shard` is given; the others are reported as deselected."""
    shard: str | None = config.getoption("--shard")
    if shard is None:
        return
    index, total = (int(part) for part in shard.split("/"))
    if not 1 <= index <= total:
        raise pytest.UsageError(f"--shard {shard}: i must be from 1 to n.")
    # Every n-th test rather than whole files: a file's slow tests sit together, and this spreads them over the shards.
    config.hook.pytest_deselected(items=[item for at, item in enumerate(items) if at % total != index - 1])
    # TS: `[index - 1 :: total]` keeps every total-th item; `items[:] =` changes the list in place, as pytest needs.
    items[:] = items[index - 1 :: total]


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


@pytest.fixture(scope="session")
def template_database() -> Iterator[tuple[str, Iterator[int]]]:
    """This run's migrated template database, and a counter that names each test's copy of it."""
    try:
        pg.drop_stale_databases()
    except OSError as error:
        pytest.exit(f"No Postgres at {pg.SERVER_URL} ({error}). Start it with `bash scripts/db.sh --server`.", 1)
    prefix = pg.new_run_prefix()
    template = f"{prefix}template"
    # Migrated once per run, so every test starts from this branch's schema without running Alembic itself.
    upgrade_to_head(pg.create_database(template), SecretBox("test-secret-" * 3))
    yield prefix, itertools.count()
    for (name,) in pg.run(pg.SERVER_URL, "SELECT datname FROM pg_database WHERE datname LIKE $1", f"{prefix}%"):
        pg.drop_database(name)


@pytest.fixture(autouse=True)
def database_url(template_database: tuple[str, Iterator[int]], monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A fresh, migrated database for each test (a copy of the template), which the app's Settings read."""
    prefix, counter = template_database
    name = f"{prefix}{next(counter)}"
    url = pg.create_database(name, template=f"{prefix}template")
    monkeypatch.setenv("AGENTSPACE_DATABASE_URL", url)
    yield url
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
