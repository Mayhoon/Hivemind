"""ASGI application factory."""

from __future__ import annotations

from starlette.applications import Starlette

from .config import Settings, get_settings
from .db import make_engine
from .mcp_server import build_mcp
from .service.admin import AdminService
from .service.memory import MemoryService


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    memory = MemoryService(engine)
    admin = AdminService(engine)
    mcp = build_mcp(memory, admin, cache_seconds=settings.token_cache_seconds)
    app = mcp.http_app(path="/mcp", allowed_hosts=settings.allowed_host_list)
    app.state.engine = engine
    return app
