"""Command line: run the server and manage groups, projects and client tokens.

Examples:
    hivemind serve
    hivemind group create private
    hivemind project create hivemind --group private --name "Hivemind"
    hivemind client create claude-code-pc --default-project hivemind
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any, Awaitable, Callable

from .config import get_settings
from .db import make_engine
from .migrate import upgrade
from .service.admin import AdminService
from .service.errors import ServiceError


def _run_admin(fn: Callable[[AdminService], Awaitable[Any]]) -> Any:
    async def runner():
        engine = make_engine(get_settings().database_url)
        try:
            return await fn(AdminService(engine))
        finally:
            await engine.dispose()

    return asyncio.run(runner())


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ",".join(map(str, value))
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value)


def _table(rows: list[dict], columns: list[str]) -> None:
    if not rows:
        print("(none)")
        return
    cells = [{c: _cell(r.get(c)) for c in columns} for r in rows]
    widths = {c: max(len(c), *(len(row[c]) for row in cells)) for c in columns}
    print("  ".join(c.ljust(widths[c]) for c in columns))
    for row in cells:
        print("  ".join(row[c].ljust(widths[c]) for c in columns))


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .app import create_app

    settings = get_settings()
    if not args.no_migrate:
        upgrade(settings.database_url)
    if settings.bootstrap_admin_token:
        created = _run_admin(lambda a: a.ensure_bootstrap(settings.bootstrap_admin_token))
        if created:
            print("Bootstrap: created group 'private' and client 'admin' from BOOTSTRAP_ADMIN_TOKEN.")
    uvicorn.run(create_app(settings), host=args.host or settings.host, port=args.port or settings.port)


def cmd_migrate(args: argparse.Namespace) -> None:
    upgrade(get_settings().database_url)
    print("Database is up to date.")


def cmd_group_create(args):
    row = _run_admin(lambda a: a.create_group(args.slug, args.name))
    print(f"Created group '{row['slug']}'.")


def cmd_group_list(args):
    _table(_run_admin(lambda a: a.list_groups()), ["slug", "name"])


def cmd_project_create(args):
    row = _run_admin(
        lambda a: a.create_project(
            args.group,
            args.slug,
            name=args.name,
            description=args.description or "",
            repo_url=args.repo_url,
            repo_host=args.repo_host,
            default_branch=args.branch,
        )
    )
    print(f"Created project '{row['slug']}' in group '{args.group}'.")


def cmd_project_list(args):
    _table(_run_admin(lambda a: a.list_projects()), ["slug", "name", "group", "repo_url"])


def cmd_client_create(args):
    new = _run_admin(
        lambda a: a.create_client(
            args.name,
            scopes=args.scope,
            groups=args.group,
            projects_=args.project,
            default_project=args.default_project,
        )
    )
    print(f"Created client '{new.name}'. Its token is shown only this once:\n\n    {new.token}\n")
    print("Connect Claude Code with:\n")
    print(
        f"    claude mcp add --transport http hivemind {get_settings().public_url.rstrip('/')}/mcp \\\n"
        f'      --header "Authorization: Bearer {new.token}"'
    )


def cmd_client_list(args):
    _table(_run_admin(lambda a: a.list_clients()), ["name", "token_prefix", "scopes", "last_seen_at", "revoked_at"])


def cmd_client_revoke(args):
    _run_admin(lambda a: a.revoke_client(args.name))
    print(f"Revoked client '{args.name}'. Its token stops working within a minute.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hivemind", description="Hivemind shared-memory MCP server")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run migrations, then the HTTP server")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-migrate", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("migrate", help="bring the database schema up to date")
    p.set_defaults(func=cmd_migrate)

    group = sub.add_parser("group", help="manage project groups").add_subparsers(dest="action", required=True)
    p = group.add_parser("create")
    p.add_argument("slug")
    p.add_argument("--name")
    p.set_defaults(func=cmd_group_create)
    group.add_parser("list").set_defaults(func=cmd_group_list)

    project = sub.add_parser("project", help="manage projects").add_subparsers(dest="action", required=True)
    p = project.add_parser("create")
    p.add_argument("slug")
    p.add_argument("--group", required=True)
    p.add_argument("--name")
    p.add_argument("--description")
    p.add_argument("--repo-url")
    p.add_argument("--repo-host", choices=["github", "bitbucket"])
    p.add_argument("--branch")
    p.set_defaults(func=cmd_project_create)
    project.add_parser("list").set_defaults(func=cmd_project_list)

    client = sub.add_parser("client", help="manage client tokens").add_subparsers(dest="action", required=True)
    p = client.add_parser("create")
    p.add_argument("name")
    p.add_argument("--scope", action="append", choices=["read", "write", "admin"], help="repeatable; default read+write")
    p.add_argument("--group", action="append", help="limit to these groups (repeatable)")
    p.add_argument("--project", action="append", help="limit to these projects (repeatable)")
    p.add_argument("--default-project")
    p.set_defaults(func=cmd_client_create)
    client.add_parser("list").set_defaults(func=cmd_client_list)
    p = client.add_parser("revoke")
    p.add_argument("name")
    p.set_defaults(func=cmd_client_revoke)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except ServiceError as err:
        print(f"error: {err}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
