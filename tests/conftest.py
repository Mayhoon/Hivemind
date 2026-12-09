"""Tests run against a real Postgres with pgvector, migrated with Alembic
exactly as the container does.

By default the suite starts its own throwaway `pgvector/pgvector:pg17`
container (testcontainers), so it needs Docker and nothing else: no .env, no
running Compose stack. Set TEST_DATABASE_URL to use a server you already run
instead; a fresh `hivemind_test` database is then created on it.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)

from hivemind import db  # noqa: E402
from hivemind.service import Caller, admin  # noqa: E402

PG_IMAGE = "pgvector/pgvector:pg17"
ADMIN_TOKEN = "hm_test-admin-token-0123456789abcdef"
os.environ["BOOTSTRAP_ADMIN_TOKEN"] = ADMIN_TOKEN
os.environ.setdefault("PUBLIC_URL", "http://localhost:8000")
# The HTTP tests start the real server, which refuses to run without one.
os.environ.setdefault("SECRET_KEY", "test-secret-key-only-for-the-pytest-suite-0123")


def _existing_server(url: str) -> str:
    """A fresh hivemind_test database on a server someone already runs."""
    base = url.rsplit("/", 1)[0]

    async def recreate():
        maint = create_async_engine(base + "/postgres", isolation_level="AUTOCOMMIT")
        async with maint.connect() as c:
            await c.execute(text("DROP DATABASE IF EXISTS hivemind_test WITH (FORCE)"))
            await c.execute(text("CREATE DATABASE hivemind_test"))
        await maint.dispose()

    asyncio.run(recreate())
    return base + "/hivemind_test"


@pytest.fixture(scope="session", autouse=True)
def database():
    container = None
    if os.environ.get("TEST_DATABASE_URL"):
        url = _existing_server(os.environ["TEST_DATABASE_URL"])
    else:
        from testcontainers.community.postgres import PostgresContainer
        container = PostgresContainer(PG_IMAGE, username="hivemind", password="hivemind",
                                      dbname="hivemind_test", driver="asyncpg")
        container.start()
        url = container.get_connection_url()
    # Set before anything reads it: the server the HTTP tests start inherits it,
    # and config's .env loading only fills variables that are unset.
    os.environ["DATABASE_URL"] = url
    try:
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True,
                       env={**os.environ, "DATABASE_URL": url})
        yield url
    finally:
        if container is not None:
            container.stop()


@pytest_asyncio.fixture(scope="session")
async def engine(database):
    e = create_async_engine(database)
    db.set_engine(e)
    async with e.begin() as conn:
        await admin.bootstrap_admin(conn, ADMIN_TOKEN)
    yield e
    await e.dispose()


ROOT_CALLER = Caller(client_id=None, name="setup", scopes=frozenset({"admin"}))  # type: ignore[arg-type]


@pytest_asyncio.fixture(scope="session")
async def world(engine):
    """Two projects and three clients: two agents and a read-only one."""
    async with engine.begin() as conn:
        await admin.create_project(conn, ROOT_CALLER, "deltistore", "Deltistore")
        await admin.create_project(conn, ROOT_CALLER, "hivemind", "Hivemind")
        clients = {}
        for name, scopes, default, projects in (
            ("agent-a", ("read", "write"), "deltistore", ()),
            ("agent-b", ("read", "write"), "deltistore", ()),
            ("reader", ("read",), None, ()),
            ("hm-only", ("read", "write"), "hivemind", ("hivemind",)),
        ):
            row, token = await admin.create_client(conn, ROOT_CALLER, name, scopes=scopes,
                                                   default_project=default, projects=projects)
            clients[name] = {"token": token, "caller": await admin.caller_for_client(conn, row["id"])}
    return clients


@pytest_asyncio.fixture
async def conn(engine):
    async with engine.begin() as c:
        yield c
