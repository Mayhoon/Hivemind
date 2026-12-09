"""The one async engine. The schema itself lives in migrations/."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

_engine: AsyncEngine | None = None


def engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        from .config import settings
        _engine = create_async_engine(settings().database_url, pool_pre_ping=True, pool_size=10)
    return _engine


def set_engine(e: AsyncEngine) -> None:
    """Tests point the app at their own database."""
    global _engine
    _engine = e


async def dispose() -> None:
    global _engine
    if _engine is not None:
        await _engine.dispose()
        _engine = None
