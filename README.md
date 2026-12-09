# Hivemind

A long-term memory shared by every agent you run. It is an MCP server that
Claude Code, Claude Desktop or any other MCP client can write to and search,
plus a web UI where you can watch what they remember and fix it.

Everything is stored in one SQLite file (`~/.hivemind/memory.db` by default).
Each agent starts its own server process, and they all open that same file.
SQLite's WAL mode lets them read and write it at the same time, so no daemon
is needed.

## Install

```powershell
git clone https://github.com/Mayhoon/Hivemind
cd Hivemind
python -m venv .venv
.\.venv\Scripts\pip install -e .
```

You need Python 3.10+. This puts a `hivemind` command at `.venv\Scripts\hivemind.exe`
(on macOS/Linux, `.venv/bin/hivemind`).

## Connect an agent

**Claude Code**

```powershell
claude mcp add hivemind --scope user -e HIVEMIND_AGENT=claude-code -- C:\path\to\Hivemind\.venv\Scripts\hivemind.exe serve --ui
```

**Claude Desktop**: add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "hivemind": {
      "command": "C:\\path\\to\\Hivemind\\.venv\\Scripts\\hivemind.exe",
      "args": ["serve", "--ui"],
      "env": { "HIVEMIND_AGENT": "claude-desktop" }
    }
  }
}
```

`HIVEMIND_AGENT` (or `--agent`) is the name recorded on every memory that
server writes. The UI uses it to show which agent wrote what.

`--ui` also serves the web UI at <http://localhost:7777>. If another server
already has that port, the second one skips it, because one UI shows the
whole database.

## Tools

| Tool | What it does |
| --- | --- |
| `remember(content, tags, project, pinned)` | Store a memory. |
| `recall(query, tags, project, limit)` | Full-text search, ranked by relevance with pinned memories first. An empty query lists the most recent. |
| `get_memory(memory_id)` | Fetch one memory. |
| `update_memory(memory_id, content?, tags?, project?, pinned?)` | Correct or retag a memory. |
| `forget(memory_id)` | Delete a memory. |
| `list_tags(project?)` / `list_projects()` | List every tag or project, with counts. |

The server also sends instructions to the agent: recall at the start of a
task, remember things that stay true, never store secrets, and correct a wrong
memory instead of adding one that contradicts it.

Search uses SQLite FTS5 with Porter stemming, so "decide" also finds
"decision". Each word in the query is prefix-matched and the words are OR-ed,
so you can type plain language without worrying about FTS syntax.

## Web UI

```powershell
hivemind ui
```

This opens <http://localhost:7777>. In the UI you can:

- search, and filter by project, agent or tag
- add, edit, pin and delete memories (press Ctrl+Enter to save)
- watch new writes from any agent appear, highlighted, within 3 seconds

The UI has no login and only listens on localhost. It rejects requests whose
`Host` isn't localhost, which blocks DNS rebinding. It also rejects
cross-origin requests and any write that isn't JSON, so a web page you visit
can't edit your memories.

## Options

| | |
| --- | --- |
| `--db PATH` / `HIVEMIND_DB` | Database file. Give agents different files to keep their memories separate. |
| `serve --agent NAME` / `HIVEMIND_AGENT` | Name recorded on the memories this server writes. |
| `serve --ui [--port N]` | Also serve the UI. |
| `ui [--host H] [--port N] [--no-browser]` | Run only the UI. |

## Development

```powershell
.\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest
```

The tests cover the store, the web API and its guards, and a real MCP session
over stdio.
