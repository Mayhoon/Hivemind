"""One ASGI app: the MCP endpoint at /mcp for agents, the web UI at / for
people, both over the same service layer."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.routing import Mount

from . import db, embeddings
from .config import settings
from .mcp_server import build_mcp
from .service import admin, retention
from .web import build_web

log = logging.getLogger("hivemind")


MAINTENANCE_EVERY = 6 * 3600


async def _maintenance(stop: asyncio.Event) -> None:
    """Empties the 30-day trash and archives old entries (service.retention).
    Every six hours rather than nightly: a home PC is not always on at night,
    and both steps are idempotent."""
    wait = 60.0
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), wait)
            return
        except TimeoutError:
            pass
        wait = MAINTENANCE_EVERY
        try:
            async with db.engine().begin() as conn:
                done = await retention.run_maintenance(conn)
            if any(done.values()):
                log.warning("maintenance: purged %(purged)s deleted, archived %(archived)s", done)
        except Exception:
            log.exception("maintenance failed; retrying in six hours")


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

    sem = embeddings.configure(embeddings.config_from_env())

    @asynccontextmanager
    async def lifespan(app):
        async with db.engine().begin() as conn:
            if await admin.bootstrap_admin(conn, s.bootstrap_admin_token):
                log.warning("created the first admin client from BOOTSTRAP_ADMIN_TOKEN")
        stop = asyncio.Event()
        # Embedding never blocks a request: the worker runs beside the app,
        # and search goes keyword-only whenever it reports the model down.
        worker = asyncio.create_task(embeddings.run_worker(db.engine(), sem, stop)) if sem else None
        upkeep = asyncio.create_task(_maintenance(stop))
        try:
            async with mcp_app.lifespan(app):
                yield
        finally:
            stop.set()
            if worker:
                await asyncio.wait({worker}, timeout=10)
                worker.cancel()
            upkeep.cancel()
            if sem:
                await sem.provider.aclose()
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
