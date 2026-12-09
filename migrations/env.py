"""Alembic runs the migrations over the same async driver the app uses."""

import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from hivemind.config import database_url

# Tests pass their own database through the Alembic config.
url = context.config.get_main_option("sqlalchemy.url") or database_url()


def run(connection):
    context.configure(connection=connection, target_metadata=None, transaction_per_migration=True)
    with context.begin_transaction():
        context.run_migrations()


async def main():
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        await conn.run_sync(run)
        await conn.commit()
    await engine.dispose()


asyncio.run(main())
