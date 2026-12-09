"""Command line: `hivemind` runs the MCP server on stdio, `hivemind ui` the web UI."""

from __future__ import annotations

import argparse

from .store import MemoryStore


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="hivemind", description="Shared MCP memory server with a web UI.")
    p.add_argument("--db", help="Database file (default: $HIVEMIND_DB or ~/.hivemind/memory.db)")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="Run the MCP server on stdio (the default).")
    s.add_argument("--agent", help="Name recorded on memories this server writes (default: $HIVEMIND_AGENT).")
    s.add_argument("--ui", action="store_true", help="Also serve the web UI, unless the port is already taken.")
    s.add_argument("--port", type=int, default=7777)

    u = sub.add_parser("ui", help="Run the web UI.")
    u.add_argument("--host", default="127.0.0.1")
    u.add_argument("--port", type=int, default=7777)
    u.add_argument("--no-browser", action="store_true", help="Don't open a browser tab.")

    args = p.parse_args(argv)
    store = MemoryStore(args.db)

    if args.cmd == "ui":
        from .web import run_ui
        run_ui(store, host=args.host, port=args.port, open_browser=not args.no_browser)
        return

    from .server import run_stdio
    if getattr(args, "ui", False):
        from .web import start_ui_thread
        start_ui_thread(store, port=args.port)
    run_stdio(store, agent=getattr(args, "agent", None))


if __name__ == "__main__":
    main()
