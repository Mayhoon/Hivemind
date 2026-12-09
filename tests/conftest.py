"""Test fixtures. Tests run against a real Postgres database.

Set TEST_DATABASE_URL to point at an empty database you don't mind wiping, e.g.
postgresql+asyncpg://hivemind:hivemind@localhost/hivemind_test
"""

from __future__ import annotations

import asyncio
import os

import asyncpg
import pytest
from sqlalchemy import text

from hivemind.db import make_engine
from hivemind.migrate import upgrade
from hivemind.service.admin import AdminService
from hivemind.service.caller import Caller
from hivemind.service.memory import MemoryService

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://hivemind:hivemind@localhost:5432/hivemind_test"
)


@pytest.fixture(scope="session")
def database_url() -> str:
    """Wipe the test database once and migrate it from scratch."""

    async def reset():
        conn = await asyncpg.connect(TEST_DATABASE_URL.replace("+asyncpg", ""))
        try:
            await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        finally:
            await conn.close()

    asyncio.run(reset())
    upgrade(TEST_DATABASE_URL)
    return TEST_DATABASE_URL


@pytest.fixture(scope="session")
async def engine(database_url):
    eng = make_engine(database_url)
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
async def clean(engine):
    async with engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE entry_history, entry_links, entries, clients, projects, project_groups CASCADE")
        )
    yield


@pytest.fixture
def admin(engine) -> AdminService:
    return AdminService(engine)


@pytest.fixture
def memory(engine) -> MemoryService:
    return MemoryService(engine)


@pytest.fixture
async def world(admin):
    """Two groups, three projects, and a handful of clients with different rights."""
    await admin.create_group("private")
    await admin.create_group("work")
    await admin.create_project("private", "alpha", name="Alpha")
    await admin.create_project("private", "beta", name="Beta")
    await admin.create_project("work", "deltistore", name="Deltistore")

    tokens = {
        "agent_a": (await admin.create_client("agent-a", default_project="alpha")).token,
        "agent_b": (await admin.create_client("agent-b", default_project="alpha")).token,
        "admin": (await admin.create_client("admin", scopes=["read", "write", "admin"])).token,
        "reader": (await admin.create_client("reader", scopes=["read"])).token,
        "alpha_only": (await admin.create_client("alpha-only", projects_=["alpha"])).token,
        "work_only": (await admin.create_client("work-only", groups=["work"])).token,
    }
    callers: dict[str, Caller] = {}
    for key, token in tokens.items():
        callers[key] = await admin.caller_for_token(token)
    return {"tokens": tokens, "callers": callers}
