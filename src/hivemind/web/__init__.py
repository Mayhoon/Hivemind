"""The web UI: Jinja2 templates and HTMX, no JavaScript build step.

Every route calls the same service layer as the MCP tools. People sign in
once with an admin-scoped token, which sets a signed HttpOnly session cookie
for 7 days; the cookie holds only the client id, re-checked on every request
so a revoked token ends its sessions.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from markdown_it import MarkdownIt
from markupsafe import Markup
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from .. import db, embeddings
from ..config import Settings
from ..service import Caller, HivemindError, admin, commits, entries
from ..service.model import KINDS, STATUSES
from ..snippet import agent_snippet, hook_setup

HERE = Path(__file__).parent
MAX_REPORT_BYTES = 8 * 1024 * 1024
SESSION_DAYS = 7

_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable("table")


def _markdown(s: str) -> Markup:
    # html=False: raw HTML in a body is shown as text, never rendered.
    return Markup(_md.render(s or ""))


def _ago(iso: str | None) -> str:
    if not iso:
        return ""
    s = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    if s < 0:
        s = -s
        for n, u in ((86400 * 365, "y"), (86400 * 30, "mo"), (86400, "d"), (3600, "h"), (60, "m")):
            if s >= n:
                return f"in {int(s // n)}{u}"
        return "now"
    for n, u in ((86400 * 365, "y"), (86400 * 30, "mo"), (86400, "d"), (3600, "h"), (60, "m")):
        if s >= n:
            return f"{int(s // n)}{u}"
    return "now"


def _hue(slug: str) -> str:
    """A stable colour per project, so it reads the same on every screen."""
    h = sum((i + 1) * ord(c) for i, c in enumerate(slug or "")) * 47 % 360
    return f"hsl({h} 70% 65%)"


def _semantic_status() -> dict:
    """The rail's search line: is meaning-based search on, and if not, why."""
    sem = embeddings.current()
    if sem is None:
        return {"state": "off", "label": "Keyword search only",
                "title": "EMBED_PROVIDER=none: no embedding model is configured"}
    if sem.state == "ok":
        return {"state": "ok", "label": "Semantic search on", "title": f"{sem.model} via {sem.cfg.provider}, {sem.dims} dimensions"}
    if sem.state == "starting":
        return {"state": "starting", "label": "Semantic search starting", "title": f"Waiting for {sem.model}"}
    return {"state": "down", "label": "Keyword search only", "title": f"{sem.model}: {sem.error}"}


def _date(iso: str | None) -> str:
    return datetime.fromisoformat(iso).strftime("%d %b %Y, %H:%M UTC") if iso else ""


# "Open" in the UI: anything still in play. Changes are always "recorded".
OPEN = ["recorded", "open", "in_progress", "snoozed", "active"]
CLOSED = ["done", "rejected", "superseded"]


class HostGuard:
    """Rejects requests whose Host is not ours (DNS rebinding) and unsafe
    requests whose Origin is someone else's (CSRF, on top of SameSite)."""

    def __init__(self, app, allowed_hosts: list[str]):
        self.app = app
        self.allowed = set(allowed_hosts)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            host = (urlsplit("//" + headers.get("host", "")).hostname or "").lower()
            if host not in self.allowed:
                return await PlainTextResponse("forbidden host", 403)(scope, receive, send)
            if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                origin = headers.get("origin")
                if origin and (urlsplit(origin).hostname or "").lower() not in self.allowed:
                    return await PlainTextResponse("forbidden origin", 403)(scope, receive, send)
        await self.app(scope, receive, send)


def build_web(settings: Settings, allowed_hosts: list[str]) -> Starlette:
    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.filters.update(markdown=_markdown, ago=_ago, date=_date, hue=_hue)
    env.globals.update(KINDS=KINDS, STATUSES=STATUSES, public_url=settings.public_url,
                       semantic_status=_semantic_status)

    async def current(request: Request) -> Caller | None:
        cid = request.session.get("cid")
        if not cid:
            return None
        async with db.engine().connect() as conn:
            caller = await admin.caller_for_client(conn, cid)
        if caller is None or not caller.is_admin:
            request.session.clear()
            return None
        return caller

    def is_htmx(request: Request) -> bool:
        return request.headers.get("hx-request") == "true"

    def to_login(request: Request) -> Response:
        if is_htmx(request):
            return Response(status_code=204, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", 303)

    async def page_context(conn, caller: Caller, request: Request) -> dict:
        q = request.query_params
        return {
            "request": request,
            "caller": caller,
            "projects": await entries.list_projects(conn, caller),
            "project": q.get("project", ""),
        }

    # ---- auth ------------------------------------------------------------

    async def login(request: Request):
        error = None
        if request.method == "POST":
            form = await request.form()
            token = str(form.get("token", "")).strip()
            async with db.engine().begin() as conn:
                row = await admin.client_by_token(conn, token)
            if row is None:
                error = "That token is not valid, or it has been revoked."
            elif "admin" not in row["scopes"]:
                error = "The web UI needs a token with the admin scope."
            else:
                request.session.clear()
                request.session["cid"] = str(row["id"])
                return RedirectResponse("/", 303)
        return templates.TemplateResponse(request, "login.html", {"error": error},
                                          status_code=401 if error else 200)

    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", 303)

    # ---- entries ---------------------------------------------------------

    def filters(request: Request) -> dict:
        q = request.query_params
        return {
            "project": q.get("project", ""),
            "kind": q.get("kind", "") if q.get("kind", "") in KINDS else "",
            "state": q.get("state", "open") if q.get("state") in ("open", "closed", "all") else "open",
            "q": q.get("q", "").strip(),
            "tag": q.get("tag", "").strip(),
        }

    def query_string(f: dict, **over) -> str:
        merged = {**f, **over}
        return urlencode({k: v for k, v in merged.items() if v and not (k == "state" and v == "open")})

    async def entry_list(conn, caller: Caller, f: dict) -> dict:
        project = f["project"] if f["project"] not in ("", "global") else None
        global_only = f["project"] == "global"
        grouped = not f["q"] and not f["kind"] and not f["tag"] and f["state"] == "open"
        if grouped:
            return {"sections": await entries.board(conn, caller, project=project, global_only=global_only)}
        status = {"open": OPEN, "closed": CLOSED, "all": None}[f["state"]]
        res = await entries.search(
            conn, caller, f["q"], project=project, global_only=global_only,
            kinds=[f["kind"]] if f["kind"] else None, status=status,
            tags=[f["tag"]] if f["tag"] else None, limit=200,
        )
        return {"hits": res["hits"], "total": res["total"], "match": res["match"]}

    async def entries_page(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        f = filters(request)
        selected = request.path_params.get("id") or request.query_params.get("e")
        async with db.engine().connect() as conn:
            try:
                ctx = await page_context(conn, caller, request)
                ctx.update(f=f, qs=lambda **o: query_string(f, **o), tab_counts=await entries.counts(
                    conn, caller, f["project"] or None))
                if f["project"] not in ("", "global"):
                    ctx["snippet"] = agent_snippet(f["project"])
                    ctx["hook_setup"] = hook_setup(settings.public_url, f["project"])
                ctx.update(await entry_list(conn, caller, f))
                ctx["entry"] = await entries.get_entry(conn, caller, selected, history=20) if selected else None
            except HivemindError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "entries.html", ctx)

    async def entry_detail(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        if not is_htmx(request):
            return await entries_page(request)
        async with db.engine().connect() as conn:
            try:
                entry = await entries.get_entry(conn, caller, request.path_params["id"], history=20)
            except HivemindError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller})

    async def entry_new(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().connect() as conn:
            projects = await entries.list_projects(conn, caller)
        kind = request.query_params.get("kind") or "decision"
        return templates.TemplateResponse(request, "_editor.html", {
            "entry": None, "projects": projects, "kind": kind if kind in KINDS else "decision",
            "project": request.query_params.get("project", ""), "error": None,
        })

    async def entry_edit(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().connect() as conn:
            entry = await entries.get_entry(conn, caller, request.path_params["id"])
            projects = await entries.list_projects(conn, caller)
        return templates.TemplateResponse(request, "_editor.html", {
            "entry": entry, "projects": projects, "kind": entry["kind"], "error": None})

    def _form_fields(form) -> dict:
        return {
            "title": str(form.get("title", "")),
            "body": str(form.get("body", "")),
            "priority": str(form.get("priority", "normal")),
            "tags": str(form.get("tags", "")),
            "paths": str(form.get("paths", "")),
            "due_at": str(form.get("due_at", "")) or None,
        }

    def _changed(entry_id: str) -> dict:
        # Tells the list to refresh itself after a write.
        return {"HX-Trigger": "entries-changed", "HX-Push-Url": f"/entries/{entry_id}"}

    async def entry_save(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        fields = _form_fields(form)
        entry_id = request.path_params.get("id")
        async with db.engine().begin() as conn:
            try:
                if entry_id:
                    fields["status"] = str(form.get("status")) or None
                    entry = await entries.update_entry(conn, caller, entry_id, int(form.get("version", 0)), **fields)
                else:
                    kind = str(form.get("kind", ""))
                    project = str(form.get("project", "")) or None
                    entry = await entries.create_entry(
                        conn, caller, kind, project=project, use_default_project=False, **fields)
            except HivemindError as e:
                await conn.rollback()
                async with db.engine().connect() as c2:
                    projects = await entries.list_projects(c2, caller)
                draft = {**fields, "id": entry_id, "version": form.get("version"),
                         "kind": form.get("kind"), "status": form.get("status"),
                         "project": form.get("project")}
                if isinstance(e, entries.VersionConflict):
                    e.message += " — someone changed it while you were editing. Your text is kept below; the current version is " \
                                 f"v{e.data['current']['version']}."
                    draft["version"] = e.data["current"]["version"]
                return templates.TemplateResponse(request, "_editor.html", {
                    "entry": draft if entry_id else None, "draft": draft, "projects": projects,
                    "kind": draft["kind"] or (draft.get("kind")), "error": e.message,
                    "project": draft["project"] or ""}, status_code=200)
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller},
                                          headers=_changed(entry["short_id"]))

    async def entry_status(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        try:
            async with db.engine().begin() as conn:
                entry = await entries.set_status(conn, caller, request.path_params["id"],
                                                 str(form.get("status", "")), note=str(form.get("note", "")) or None,
                                                 snoozed_until=str(form.get("snoozed_until", "")) or None)
        except HivemindError as e:
            # Re-render with the message: htmx drops 4xx responses silently,
            # so an error status here would look like a button that does nothing.
            async with db.engine().connect() as conn:
                entry = await entries.get_entry(conn, caller, request.path_params["id"], history=20)
            return templates.TemplateResponse(request, "_detail.html", {
                "entry": entry, "caller": caller, "status_error": e.message,
                "status_draft": {"status": form.get("status"), "note": form.get("note", "")}})
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller},
                                          headers=_changed(entry["short_id"]))

    async def entry_delete(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().begin() as conn:
            await entries.delete_entry(conn, caller, request.path_params["id"])
        return Response(status_code=200, headers={"HX-Trigger": "entries-changed", "HX-Push-Url": "/entries"},
                        content='<div class="empty-detail"><p>Entry deleted. It can be restored for 30 days.</p></div>')

    # ---- clients and projects -------------------------------------------

    async def clients_page(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        new_token = error = None
        async with db.engine().begin() as conn:
            if request.method == "POST":
                form = await request.form()
                try:
                    _, new_token = await admin.create_client(
                        conn, caller, str(form.get("name", "")),
                        scopes=form.getlist("scopes") or ["read", "write"],
                        default_project=str(form.get("default_project", "")) or None)
                except HivemindError as e:
                    error = e.message
            ctx = await page_context(conn, caller, request)
            ctx.update(clients=await admin.list_clients(conn, caller), new_token=new_token, error=error,
                       mcp_url=f"{settings.public_url}/mcp")
        return templates.TemplateResponse(request, "clients.html", ctx)

    async def client_revoke(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        async with db.engine().begin() as conn:
            try:
                await admin.revoke_client(conn, caller, request.path_params["id"])
            except HivemindError as e:
                return PlainTextResponse(e.message, e.http_status)
        return RedirectResponse("/clients", 303)

    async def project_create(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        async with db.engine().begin() as conn:
            try:
                p = await admin.create_project(conn, caller, str(form.get("slug", "")), str(form.get("name", "")),
                                               description=str(form.get("description", "")))
            except HivemindError as e:
                return PlainTextResponse(e.message, e.http_status)
        return RedirectResponse(f"/entries?project={p['slug']}", 303)

    # ---- commits ---------------------------------------------------------

    async def api_commits(request: Request):
        """Where the pre-push hook reports. Bearer token, no session: the
        hook is a machine, and the web UI's cookie never reaches it."""
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if int(request.headers.get("content-length") or 0) > MAX_REPORT_BYTES:
            return JSONResponse({"error": "invalid_argument", "message": "report too large"}, 413)
        async with db.engine().begin() as conn:
            row = await admin.client_by_token(conn, token) if token else None
            if row is None:
                return JSONResponse({"error": "forbidden", "message": "no valid bearer token"}, 401)
            caller = await admin.caller_for_client(conn, row["id"])
            body = await request.body()
            if len(body) > MAX_REPORT_BYTES:
                return JSONResponse({"error": "invalid_argument", "message": "report too large"}, 413)
            h = request.headers
            try:
                if h.get("content-type", "").startswith("application/json"):
                    data = json.loads(body or b"{}")
                    items = data.get("commits") or []
                    project, repo, branch = data.get("project"), data.get("repo", ""), data.get("branch")
                else:
                    items = commits.parse_git_log(body.decode("utf-8", "replace"))
                    project = h.get("x-hivemind-project") or request.query_params.get("project")
                    repo = h.get("x-hivemind-repo", "")
                    branch = h.get("x-hivemind-branch")
                result = await commits.report_commits(conn, caller, items, project=project or None,
                                                      repo=repo, branch=branch)
            except HivemindError as e:
                return JSONResponse(e.to_dict(), e.http_status)
            except ValueError:
                return JSONResponse({"error": "invalid_argument", "message": "body is not valid JSON"}, 400)
        return JSONResponse(result)

    async def hook_script(request: Request):
        # Served with LF endings whatever the checkout did to them: sh would
        # choke on a carriage return.
        script = (HERE.parent / "hooks" / "pre-push").read_text(encoding="utf-8").replace("\r\n", "\n")
        return PlainTextResponse(script, headers={"Content-Disposition": 'inline; filename="pre-push"'})

    async def commits_page(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        project = request.query_params.get("project", "")
        async with db.engine().connect() as conn:
            ctx = await page_context(conn, caller, request)
            if not project and ctx["projects"]:
                return RedirectResponse(f"/commits?project={ctx['projects'][0]['slug']}", 303)
            try:
                rows = await commits.recent_commits(
                    conn, caller, project, limit=100,
                    unlinked_only=request.query_params.get("unlinked") == "1") if project else []
            except HivemindError as e:
                return PlainTextResponse(e.message, e.http_status)
        ctx.update(commits=rows, unlinked=request.query_params.get("unlinked") == "1", active="commits")
        return templates.TemplateResponse(request, "commits.html", ctx)

    async def entry_link_commit(request: Request):
        caller = await current(request)
        if caller is None:
            return to_login(request)
        form = await request.form()
        async with db.engine().begin() as conn:
            try:
                await commits.link_commit(conn, caller, request.path_params["id"], str(form.get("sha", "")))
                entry = await entries.get_entry(conn, caller, request.path_params["id"], history=20)
            except HivemindError as e:
                return PlainTextResponse(e.message, e.http_status)
        return templates.TemplateResponse(request, "_detail.html", {"entry": entry, "caller": caller},
                                          headers=_changed(entry["short_id"]))

    async def preview(request: Request):
        if await current(request) is None:
            return Response(status_code=401)
        body = (await request.body()).decode("utf-8", "replace")[:200_000]
        return Response(str(_markdown(body)), media_type="text/html")

    async def home(request: Request):
        return RedirectResponse("/entries", 303)

    async def health(request: Request):
        return PlainTextResponse("ok")

    https = settings.public_url.startswith("https://")
    return Starlette(
        routes=[
            Route("/", home),
            Route("/healthz", health),
            Route("/login", login, methods=["GET", "POST"]),
            Route("/logout", logout, methods=["POST"]),
            Route("/entries", entries_page),
            Route("/entries", entry_save, methods=["POST"]),
            Route("/entries/new", entry_new),
            Route("/entries/{id}", entry_detail),
            Route("/entries/{id}", entry_save, methods=["POST"]),
            Route("/entries/{id}/edit", entry_edit),
            Route("/entries/{id}/status", entry_status, methods=["POST"]),
            Route("/entries/{id}/delete", entry_delete, methods=["POST"]),
            Route("/clients", clients_page, methods=["GET", "POST"]),
            Route("/clients/{id}/revoke", client_revoke, methods=["POST"]),
            Route("/projects", project_create, methods=["POST"]),
            Route("/preview", preview, methods=["POST"]),
            Route("/api/commits", api_commits, methods=["POST"]),
            Route("/hooks/pre-push", hook_script),
            Route("/commits", commits_page),
            Route("/entries/{id}/commits", entry_link_commit, methods=["POST"]),
            Mount("/static", StaticFiles(directory=HERE / "static"), name="static"),
        ],
        middleware=[
            Middleware(HostGuard, allowed_hosts=allowed_hosts),
            Middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="hm_session",
                       max_age=SESSION_DAYS * 86400, same_site="strict", https_only=https),
        ],
    )
