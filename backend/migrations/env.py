"""Alembic runtime setup: connects to the database and runs migrations (async)."""

import asyncio
from logging.config import fileConfig

from alembic import context

from tomato.shared import models  # noqa: F401  (imports the tables so Alembic knows about them)
from tomato.shared.config import get_settings
from tomato.shared.db import Base, create_engine

config = context.config
if config.config_file_name is not None:
    # disable_existing_loggers=False: running migrations must not silence the app's own loggers.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _run(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    url = config.attributes.get("database_url") or get_settings().database_url
    engine = create_engine(url)
    async with engine.connect() as connection:
        await connection.run_sync(_run)
    await engine.dispose()


asyncio.run(run_migrations_online())
