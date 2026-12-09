"""ASGI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from starlette.applications import Starlette

from .config import Settings, get_settings
from .db import make_engine
from .mcp_server import build_mcp
from .service.admin import AdminService
from .service.embeddings import EmbeddingWorker, SemanticIndex, make_provider
from .service.memory import MemoryService

log = logging.getLogger("hivemind")


def create_app(settings: Settings | None = None, provider=None) -> Starlette:
    """Build the app. ``provider`` overrides EMBED_PROVIDER (used by tests)."""
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    index = SemanticIndex(provider=provider or make_provider(settings), min_similarity=settings.embed_min_similarity)
    worker = EmbeddingWorker(
        engine, index, batch_size=settings.embed_batch_size, interval=settings.embed_interval_seconds
    )
    memory = MemoryService(engine, semantic=index)
    admin = AdminService(engine)

    @asynccontextmanager
    async def lifespan(server):
        worker.start()
        try:
            yield {}
        finally:
            await worker.stop()
            await engine.dispose()

    mcp = build_mcp(memory, admin, cache_seconds=settings.token_cache_seconds, lifespan=lifespan,
                    on_write=worker.wake, semantic=index)
    app = mcp.http_app(path="/mcp", allowed_hosts=settings.allowed_host_list)
    app.state.engine = engine
    app.state.semantic = index
    app.state.worker = worker
    return app
