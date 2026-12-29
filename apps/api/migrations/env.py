import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel

from agentspace.agents import models as agent_models  # noqa: F401  (the same, for ADR-059)
from agentspace.config import get_settings
from agentspace.groups import models as group_models  # noqa: F401  (the same, for ADR-110)
from agentspace.memory import models as memory_models  # noqa: F401  (the same, for ADR-065)
from agentspace.outputs import models as output_models  # noqa: F401  (the same, for ADR-056)
from agentspace.playbooks import models as playbook_models  # noqa: F401  (the same, for ADR-057)
from agentspace.schedules import models as schedule_models  # noqa: F401  (the same, for ADR-046)
from agentspace.session import models  # noqa: F401  (registers the tables on SQLModel.metadata)
from agentspace.skills import models as skill_models  # noqa: F401  (the same, for ADR-069)
from agentspace.tasks import models as task_models  # noqa: F401  (the same, for ADR-055)
from agentspace.undo import models as undo_models  # noqa: F401  (the same, for ADR-050)

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
# Skipped when the app runs migrations at startup, so its logging setup is kept.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = SQLModel.metadata

# The app passes its URL in; the alembic CLI falls back to the app settings.
database_url = config.get_main_option("sqlalchemy.url") or get_settings().database_url

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    context.configure(
        url=database_url,
        render_as_batch=True,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    # Batch mode let SQLite run ALTER TABLE by copying the table; on Postgres it runs plain ALTERs.
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = create_async_engine(database_url, poolclass=pool.NullPool)

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
