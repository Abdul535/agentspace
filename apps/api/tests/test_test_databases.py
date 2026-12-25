"""The test databases themselves (tests/pg.py): a used one is handed on only when it is back to the template's state."""

import os

import pg


def name_of(url: str) -> str:
    """The database name at the end of a URL."""
    return url.rsplit("/", 1)[1]


def template_snapshot() -> pg.Snapshot:
    """The snapshot of this test's database, which starts as a fresh copy of the template."""
    return pg.snapshot(os.environ["AGENTSPACE_DATABASE_URL"])


def test_a_reset_database_is_empty_but_keeps_the_rows_migrations_seed(database_url: str) -> None:
    template = template_snapshot()
    assert pg.db_rows("SELECT id FROM users") == [("local",)]
    pg.db_rows("INSERT INTO users (id, created_at) VALUES ('someone', now())")
    pg.db_rows(
        "INSERT INTO sessions (id, user_id, provider, model, system_prompt, tools, thinking_level, created_at,"
        " updated_at) VALUES ('s1', 'someone', 'p', 'm', '', '[]', 'off', now(), now())"
    )

    assert pg.reset_database(name_of(database_url), template)

    assert pg.db_rows("SELECT count(*) FROM sessions") == [(0,)]
    assert pg.db_rows("SELECT id FROM users") == [("local",)]


def test_a_database_whose_schema_changed_is_not_handed_on(database_url: str) -> None:
    template = template_snapshot()
    pg.db_rows("ALTER TABLE sessions ADD COLUMN left_by_a_test text")

    assert not pg.reset_database(name_of(database_url), template)


def test_a_database_the_test_dropped_is_not_handed_on(database_url: str) -> None:
    template = template_snapshot()
    pg.drop_database(name_of(database_url))

    assert not pg.reset_database(name_of(database_url), template)
