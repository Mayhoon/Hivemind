"""The web UI: a small JSON API over the store plus one static page.

It binds to localhost and has no login, so it guards against the two ways a
web page you visit could still reach it:

- DNS rebinding — the Host header must name localhost.
- Cross-site requests — any request carrying an Origin must come from the UI
  itself, and writes must be JSON (a plain HTML form cannot send that).
"""

from __future__ import annotations

from importlib import resources
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .store import MemoryStore

LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _host_of(value: str) -> str:
    return (urlsplit(f"//{value}").hostname or "").lower()


def _bad(msg: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=status)


def build_app(store: MemoryStore) -> Starlette:
    page = resources.files("hivemind").joinpath("static/index.html").read_text(encoding="utf-8")

    async def index(_: Request) -> Response:
        return HTMLResponse(page)

    async def list_memories(req: Request) -> Response:
        q = req.query_params
        project = q.get("project")
        items, total = store.search(
            q.get("q", ""),
            tags=q.getlist("tag"),
            project=project,
            agent=q.get("agent") or None,
            limit=int(q.get("limit", 50)),
            offset=int(q.get("offset", 0)),
        )
        return JSONResponse({"total": total, "memories": [m.to_dict() for m in items]})

    async def create_memory(req: Request) -> Response:
        body = await req.json()
        try:
            m = store.add(
                str(body.get("content", "")),
                tags=body.get("tags"),
                project=str(body.get("project", "")),
                agent=str(body.get("agent", "user")),
                pinned=bool(body.get("pinned", False)),
            )
        except ValueError as e:
            return _bad(str(e))
        return JSONResponse(m.to_dict(), status_code=201)

    async def one_memory(req: Request) -> Response:
        mid = int(req.path_params["id"])
        if req.method == "GET":
            m = store.get(mid)
            return JSONResponse(m.to_dict()) if m else _bad("not found", 404)
        if req.method == "DELETE":
            return Response(status_code=204) if store.delete(mid) else _bad("not found", 404)
        body = await req.json()
        try:
            m = store.update(
                mid,
                content=body.get("content"),
                tags=body.get("tags"),
                project=body.get("project"),
                pinned=body.get("pinned"),
            )
        except KeyError:
            return _bad("not found", 404)
        except ValueError as e:
            return _bad(str(e))
        return JSONResponse(m.to_dict())

    async def facets(req: Request) -> Response:
        project = req.query_params.get("project")
        return JSONResponse({
            "stats": store.stats(),
            "projects": store.projects(),
            "agents": store.agents(),
            "tags": store.tags(project),
        })

    class Guard(BaseHTTPMiddleware):
        async def dispatch(self, req: Request, call_next):
            return await guard(req, call_next)

    async def guard(req: Request, call_next):
        host = _host_of(req.headers.get("host", ""))
        if host not in LOCAL_HOSTS:
            return _bad("forbidden host", 403)
        origin = req.headers.get("origin")
        if origin and origin != "null" and _host_of(urlsplit(origin).netloc) not in LOCAL_HOSTS:
            return _bad("forbidden origin", 403)
        if req.method in ("POST", "PATCH", "PUT"):
            if not req.headers.get("content-type", "").startswith("application/json"):
                return _bad("expected application/json", 415)
        try:
            return await call_next(req)
        except ValueError as e:  # bad ints in query params, bad JSON
            return _bad(str(e))

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/memories", list_memories, methods=["GET"]),
            Route("/api/memories", create_memory, methods=["POST"]),
            Route("/api/memories/{id:int}", one_memory, methods=["GET", "PATCH", "DELETE"]),
            Route("/api/facets", facets, methods=["GET"]),
        ],
        middleware=[Middleware(Guard)],
    )


def run_ui(store: MemoryStore, host: str = "127.0.0.1", port: int = 7777, open_browser: bool = True) -> None:
    import uvicorn

    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}"
    if open_browser:
        import threading
        import webbrowser
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    print(f"Hivemind UI on {url}  (db: {store.path})")
    uvicorn.run(build_app(store), host=host, port=port, log_level="warning")


def start_ui_thread(store: MemoryStore, host: str = "127.0.0.1", port: int = 7777) -> None:
    """Run the UI beside the stdio MCP server. If the port is taken — another
    agent's server already serves the UI for the same database — skip quietly;
    one UI is enough. Logs go to stderr, since stdout belongs to MCP."""
    import socket
    import sys
    import threading

    import uvicorn

    with socket.socket() as s:
        if s.connect_ex((host, port)) == 0:
            print(f"hivemind: UI port {port} in use, not starting another", file=sys.stderr)
            return
    config = uvicorn.Config(build_app(store), host=host, port=port, log_level="warning", log_config=None)
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, name="hivemind-ui", daemon=True).start()
    print(f"hivemind: UI on http://localhost:{port}", file=sys.stderr)
