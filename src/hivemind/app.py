"""One ASGI app: the MCP endpoint at /mcp for agents, the web UI at / for
people, both over the same service layer."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.routing import Mount

from . import db
from .config import settings
from .mcp_server import build_mcp
from .service import admin
from .web import build_web

log = logging.getLogger("hivemind")


def create_app() -> Starlette:
    s = settings()
    allowed_hosts = sorted({"localhost", "127.0.0.1", s.public_host})
    mcp_app = build_mcp(s.public_url).http_app(
        path="/mcp",
        # Tailscale terminates TLS and forwards with the tailnet name as Host;
        # anything else is a rebinding attempt.
        host_origin_protection=True,
        allowed_hosts=allowed_hosts + [f"{h}:*" for h in allowed_hosts],
    )
    web = build_web(s, allowed_hosts)

    @asynccontextmanager
    async def lifespan(app):
        async with db.engine().begin() as conn:
            if await admin.bootstrap_admin(conn, s.bootstrap_admin_token):
                log.warning("created the first admin client from BOOTSTRAP_ADMIN_TOKEN")
        async with mcp_app.lifespan(app):
            yield
        await db.dispose()

    # The MCP app owns /mcp and the auth metadata it publishes under
    # /.well-known; the web app owns the rest. A Mount would strip the prefix
    # the MCP app routes on, so dispatch on the raw path instead.
    async def dispatch(scope, receive, send):
        path = scope.get("path", "")
        if path == "/mcp" or path.startswith(("/mcp/", "/.well-known/")):
            await mcp_app(scope, receive, send)
        else:
            await web(scope, receive, send)

    return Starlette(routes=[Mount("/", app=dispatch)], lifespan=lifespan)
