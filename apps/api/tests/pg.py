"""Test databases on the local Postgres (ADR-027): one migrated template per run, a copy of it for every test."""

import asyncio
import os
import secrets
from dataclasses import dataclass
from typing import Any

import asyncpg

SERVER_URL = os.environ.get("AGENTSPACE_TEST_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:55322/postgres")
"""Where test databases are made: the local Supabase from `scripts/db.sh`, or CI's Postgres service."""
PREFIX = "agentspace_test_"


def app_url(name: str) -> str:
    """The app's URL (asyncpg through SQLAlchemy) for the database `name` on the test server."""
    base = SERVER_URL.rsplit("/", 1)[0].replace("postgresql://", "postgresql+asyncpg://", 1)
    return f"{base}/{name}"


async def _run(url: str, sql: str, *args: Any) -> list[tuple]:
    """Run one statement on its own connection and return its rows as tuples."""
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        return [tuple(row) for row in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


def run(url: str, sql: str, *args: Any) -> list[tuple]:
    """`_run` for sync tests and fixtures; `$1`, `$2`… are the arguments."""
    return asyncio.run(_run(url, sql, *args))


def db_rows(sql: str, *args: Any) -> list[tuple]:
    """Rows straight from this test's database, as someone with a copy of it would see them."""
    return run(os.environ["AGENTSPACE_DATABASE_URL"], sql, *args)


def new_run_prefix() -> str:
    """Names this run's databases: the process id says whether the run that made them is still alive."""
    return f"{PREFIX}{os.getpid()}_{secrets.token_hex(3)}_"


def create_database(name: str, template: str | None = None) -> str:
    """Create `name` (empty, or a copy of `template`) and return the app's URL for it."""
    copy = f' TEMPLATE "{template}"' if template else ""
    run(SERVER_URL, f'CREATE DATABASE "{name}"{copy}')
    return app_url(name)


def drop_database(name: str) -> None:
    """Drop `name`, closing any connection a test left open."""
    run(SERVER_URL, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# One row per column, index, constraint and migration: a test that downgraded or rebuilt the schema changes it.
SCHEMA_FINGERPRINT = """
SELECT md5(coalesce(string_agg(part, '|' ORDER BY part), '')) FROM (
    SELECT 'c:' || table_name || '.' || column_name || ':' || data_type || ':' || is_nullable || ':'
        || coalesce(column_default, '') AS part
    FROM information_schema.columns WHERE table_schema = 'public'
    UNION ALL SELECT 'i:' || indexdef FROM pg_indexes WHERE schemaname = 'public'
    UNION ALL SELECT 'k:' || conrelid::regclass || ':' || pg_get_constraintdef(oid)
    FROM pg_constraint WHERE connamespace = 'public'::regnamespace
    UNION ALL SELECT 'v:' || version_num FROM alembic_version
) parts
"""


# TS: a frozen dataclass is a readonly record type with a generated constructor and `==`.
@dataclass(frozen=True)
class Snapshot:
    """What a freshly migrated database holds: its schema's fingerprint, its tables and the rows migrations seed."""

    fingerprint: str
    tables: list[str]
    seeds: dict[str, str]
    """Each seeded table's rows as a JSON array (the local user, for one)."""


def snapshot(url: str) -> Snapshot:
    """Read the template's `Snapshot`, so `reset_database` can put a used copy back to the same state."""
    [(fingerprint,)] = run(url, SCHEMA_FINGERPRINT)
    tables = [name for (name,) in run(url, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    seeds = {}
    for table in tables:
        if table == "alembic_version":
            continue
        [(rows,)] = run(url, f"SELECT coalesce(json_agg(t), '[]')::text FROM \"{table}\" t")
        if rows != "[]":
            seeds[table] = rows
    return Snapshot(fingerprint, [table for table in tables if table != "alembic_version"], seeds)


async def _reset(name: str, template: Snapshot) -> bool:
    """`reset_database` on one connection: end the test's leftover connections, empty every table, re-seed."""
    await _run(
        SERVER_URL,
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()",
        name,
    )
    conn = await asyncpg.connect(app_url(name).replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        if await conn.fetchval(SCHEMA_FINGERPRINT) != template.fingerprint:
            return False
        tables = ", ".join(f'"{table}"' for table in template.tables)
        # TS: `async with` is `await using`: the transaction commits at the block's end, or rolls back on an error.
        async with conn.transaction():
            await conn.execute(f"TRUNCATE {tables} RESTART IDENTITY CASCADE")
            for table, rows in template.seeds.items():
                await conn.execute(
                    f'INSERT INTO "{table}" SELECT * FROM json_populate_recordset(NULL::"{table}", $1)', rows
                )
        return True
    finally:
        await conn.close()


def reset_database(name: str, template: Snapshot) -> bool:
    """Put a used test database back to the template's state: ~60 ms, against ~0.4 s (alone) to ~1.5 s (with parallel
    workers) to drop it and copy a new one.

    False when it can't be (the test changed its schema, dropped it, or left it unreachable): drop it instead.
    """
    try:
        return asyncio.run(_reset(name, template))
    except (OSError, asyncpg.PostgresError):
        return False


def drop_stale_databases() -> None:
    """Drop test databases left by runs that crashed: their process id isn't running any more."""
    for (name,) in run(SERVER_URL, "SELECT datname FROM pg_database WHERE datname LIKE $1", f"{PREFIX}%"):
        pid = name.removeprefix(PREFIX).split("_", 1)[0]
        if pid.isdigit() and not pid_alive(int(pid)):
            drop_database(name)


def pid_alive(pid: int) -> bool:
    """Whether a process with this id runs on this machine."""
    try:
        os.kill(pid, 0)  # signal 0 checks only that the process exists
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists, but belongs to another user
    return True


def mark_running(session_id: str, owner: str = "elsewhere") -> str:
    """Give the session a running `runs` row, as if `owner`'s run had claimed it (another server's, by default);
    returns the run's id."""
    run_id = secrets.token_hex(8)
    db_rows(
        "INSERT INTO runs (id, session_id, user_id, status, owner, heartbeat_at, started_at)"
        " SELECT $1, id, user_id, 'running', $3, now(), now() FROM sessions WHERE id = $2",
        run_id,
        session_id,
        owner,
    )
    return run_id


def mark_done(run_id: str) -> None:
    """End a run that `mark_running` made."""
    db_rows("UPDATE runs SET status = 'done', ended_at = now() WHERE id = $1", run_id)
