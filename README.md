# Hivemind

A self-hosted MCP server that gives every AI agent one shared, searchable
memory per project: code changes, requirements, reminders and decisions.
Agents connect over HTTP with their own token; people browse and edit the
same memory in a web UI.

The design is in the spec (v0.1, 9 Dec 2026). This repository is at
**milestone 1 of 6**.

| Milestone | State |
|---|---|
| 1. Core: Compose, schema and migrations, token auth, create/get/update/status tools, keyword search | **done** |
| 2. Briefing: `get_briefing`, due and snooze logic, path globs, briefing resource | next |
| 3. Semantic search: embedding providers and worker, HNSW, RRF merge, `ask` | |
| 4. Git: mirror fetch, commit import, linking rules, `recent_commits` | |
| 5. Web UI: overview, commits, settings, history diff and restore | Entries and Clients screens exist already |
| 6. Hardening: testcontainers suite, nightly backup, client setup docs | |

## Run it

On the home PC, with Docker:

```bash
cp .env.example .env      # then fill in the three secrets
docker compose up -d --build
```

This starts the app on `127.0.0.1:8000` (MCP at `/mcp`, web UI at `/`) and
Postgres with pgvector. Migrations run when the app starts. On an empty
database, `BOOTSTRAP_ADMIN_TOKEN` becomes the first admin client: sign in to
the web UI with it.

Publish it inside the tailnet only:

```bash
tailscale serve --bg 8000
```

Then set `PUBLIC_URL` in `.env` to the `https://<machine>.<tailnet>.ts.net`
address and restart. The server rejects requests whose `Host` is neither
localhost nor that name.

## Connect an agent

Create a token on **Clients & tokens** in the web UI (it is shown once), or
from a shell:

```bash
docker compose exec hivemind hivemind client claude-code-laptop --default-project hivemind
```

Claude Code:

```bash
claude mcp add --transport http hivemind https://<machine>.<tailnet>.ts.net/mcp \
  --header "Authorization: Bearer hm_…"
```

Cursor and other clients take the same URL and header.

## Tools (milestone 1)

| Tool | Does |
|---|---|
| `search` | Keyword search with filters (project, kinds, status, tags, paths, since) |
| `get_entry` | Full entry with links, commits and the last 5 versions; takes the 8-character short id |
| `list_projects` | Projects this client may access, with open-item counts |
| `record_change` | A change you made, with paths, commits and the requirements it implements |
| `add_requirement`, `add_reminder`, `record_decision` | One tool per kind, so each says when to use it |
| `update_entry` | Edit your own entry; needs the version you read (`version_conflict` otherwise) |
| `set_status` | Status and an optional note, on any entry |
| `link_entries` | `implements`, `relates_to`, `blocks`, `supersedes` |

Errors come back as JSON with a code: `not_found`, `forbidden`,
`version_conflict`, `invalid_status`, `invalid_argument`.

**Search until milestone 3** is keyword only (`semantic: false`). The spec's
keyword side (websearch plus prefix matching, `simple` configuration) needs
every word, so a plain-language question rarely matches. Until vectors exist,
it falls back to any-word matching, then to a substring match, and reports
which in `match`.

## Develop

```bash
uv sync
docker compose up -d db
uv run pytest            # creates and migrates a hivemind_test database
uv run hivemind serve    # reads .env; DATABASE_URL defaults to the db container
```

The tests run against a real Postgres: the service rules, the MCP tools over
HTTP with real tokens, and the web UI's sign-in and guards. They do not run
JavaScript, so a change to the UI's behaviour still needs a look in a browser.

Layout: `service/` is plain Python with no MCP or HTTP types and holds every
rule; `mcp_server.py` and `web/` are thin layers over it.

## Known gaps

- htmx is loaded from unpkg.com, so the UI needs internet access in the
  browser. It should be served from `/static` instead.
- The project selector shows only the `private` group. Group management comes
  with the work group.
- The UI design mock is `design/ui-mock.html`.
