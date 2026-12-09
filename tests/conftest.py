"""Tests run against a real Postgres: a fresh `hivemind_test` database on the
server DATABASE_URL (or .env's POSTGRES_PASSWORD) points at, migrated with
Alembic exactly as the container does. Start it with `docker compose up -d db`.

Milestone 6 replaces this with testcontainers, so the suite needs no running
database of its own.
"""

from __future__ import annotations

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
from hivemind.config import database_url  # noqa: E402
from hivemind.service import Caller, admin  # noqa: E402

BASE_URL = database_url()
TEST_URL = BASE_URL.rsplit("/", 1)[0] + "/hivemind_test"
os.environ["DATABASE_URL"] = TEST_URL
os.environ.setdefault("PUBLIC_URL", "http://localhost:8000")
ADMIN_TOKEN = "hm_test-admin-token-0123456789abcdef"
os.environ["BOOTSTRAP_ADMIN_TOKEN"] = ADMIN_TOKEN


@pytest.fixture(scope="session", autouse=True)
def database():
    import asyncio

    async def recreate():
        maint = create_async_engine(BASE_URL.rsplit("/", 1)[0] + "/postgres", isolation_level="AUTOCOMMIT")
        async with maint.connect() as c:
            await c.execute(text("DROP DATABASE IF EXISTS hivemind_test WITH (FORCE)"))
            await c.execute(text("CREATE DATABASE hivemind_test"))
        await maint.dispose()

    asyncio.run(recreate())
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True,
                   env={**os.environ, "DATABASE_URL": TEST_URL})
    yield TEST_URL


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
