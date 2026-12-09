# Hivemind

A self-hosted MCP server that gives every AI agent one shared, searchable
memory per project: code changes, requirements, reminders and decisions.
Agents connect over HTTP with their own token; people browse and edit the
same memory in a web UI.

The design is in the spec (v0.1, 9 Dec 2026). This repository is at
**milestone 3 of 6**.

| Milestone | State |
|---|---|
| 1. Core: Compose, schema and migrations, token auth, create/get/update/status tools, keyword search | **done** |
| 2. Briefing: `get_briefing`, due and snooze logic, path globs, briefing resource | **done** |
| 3. Semantic search: embedding providers and worker, HNSW, RRF merge, `ask` | **done**; not yet run against the real model |
| 4. Git: mirror fetch, commit import, linking rules, `recent_commits` | next |
| 5. Web UI: overview, commits, settings, history diff and restore | Entries and Clients screens exist already |
| 6. Hardening: testcontainers suite, nightly backup, client setup docs | |

## Run it

On the home PC, with Docker:

```bash
cp .env.example .env      # then fill in the three secrets
docker compose up -d --build
```

This starts the app on `127.0.0.1:8000` (MCP at `/mcp`, web UI at `/`),
Postgres with pgvector, and Ollama on the GPU (needs the NVIDIA Container
Toolkit). Migrations run when the app starts. On an empty database,
`BOOTSTRAP_ADMIN_TOKEN` becomes the first admin client: sign in to the web UI
with it.

Pull the embedding model once (about 640 MB):

```bash
docker compose exec ollama ollama pull qwen3-embedding:0.6b
```

Until it answers, search is keyword only and says `semantic: false`; the line
above your name in the web UI shows which, and why. If that model is not
available, use `EMBED_MODEL=bge-m3` (also 1024 dimensions).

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

Then add the project's agent snippet to the repository's `CLAUDE.md` or
`AGENTS.md`: open the project in the web UI and press **Agent snippet**. It
tells agents to start every task with `get_briefing`.

## The briefing

`get_briefing(project, paths?, task?, since_days = 7)` returns plain text in
this order, within 8,000 characters:

1. **Triggered by a commit**: open work a commit touched (set from milestone 4)
2. **Rules**: active decisions, the project's and its group's global ones, high priority first
3. **Open requirements**: by priority, then due date
4. **Due reminders**: no due date, overdue, due within 3 days, or snooze ended
5. **Matching your paths**: entries whose globs match a path you passed, history included
6. **Recent changes**: from the last `since_days` days
7. **Related to your task**: the top 5 search hits for `task` not listed above

Every part first gets a few titles, then the rest of its titles, then bodies
(cut to 300 characters) while the budget lasts. A long list of rules cannot
crowd out due reminders, and a part that overflows says how many more it has.

Paths are matched with gitignore-style globs. Pass repo-relative paths;
absolute ones are matched by their trailing parts. The same briefing is the
MCP resource `hivemind://projects/{slug}/briefing`.

A reminder can only be snoozed with a `snoozed_until` in the future, and it
returns to the briefing when that time passes.

## Tools

| Tool | Does |
|---|---|
| `get_briefing` | Everything relevant before a task (above) |
| `ask` | Answers a question in one call: the best entries in full, their links and commits, or `found: false` |
| `search` | Hybrid search with filters (project, kinds, status, tags, paths, since) |
| `get_entry` | Full entry with links, commits and the last 5 versions; takes the 8-character short id |
| `list_projects` | Projects this client may access, with open-item counts |
| `record_change` | A change you made, with paths, commits and the requirements it implements |
| `add_requirement`, `add_reminder`, `record_decision` | One tool per kind, so each says when to use it |
| `update_entry` | Edit your own entry; needs the version you read (`version_conflict` otherwise) |
| `set_status` | Status and an optional note, on any entry |
| `link_entries` | `implements`, `relates_to`, `blocks`, `supersedes` |

Errors come back as JSON with a code: `not_found`, `forbidden`,
`version_conflict`, `invalid_status`, `invalid_argument`.

## Search

Every search runs a keyword query and a vector query under the same filters
and merges the two top-50 lists by reciprocal rank fusion (k = 60). Keywords
catch class names and ticket IDs; vectors catch the same idea in other words
or in German. `match` says what the keyword side found (`all` words, a
`substring`, or nothing, so only `vector` hits remain).

A background worker embeds each entry's title, tags and body, and re-embeds
when they change or the model does. Writes never wait for it. When the model
is down, search is keyword only, says `semantic: false` with the reason, and
then also accepts entries that match any meaningful word of the query. That
step ignores short and common English and German words.

`EMBED_PROVIDER` picks the backend: `ollama` (default), `openai_compatible`
(`EMBED_BASE_URL`, `EMBED_API_KEY`), `sentence_transformers` (in-process;
`uv sync --extra local`), or `none`. Changing `EMBED_DIMS` rebuilds the
embeddings table and re-embeds at the next start.

## ask

`ask(question, project?, kinds?, max_entries = 5, hops = 1)` gives an agent
what it needs to answer, and the agent writes the answer. It returns the top
hits in full, the entries linked to them (`hops` steps, at most 2), the
current decision at the end of any supersedes chain, and every entry's
commits. Superseded and rejected entries carry a `warning`. The answer fits in
12,000 characters, and linked entries are cut before hits.

A hit must pass a minimum score: a keyword match on every word, or cosine
similarity of at least `EMBED_MIN_SIMILARITY` (0.5). When nothing passes, the
archive is searched too, and if still nothing passes, `found` is false and no
entries come back, so the agent says it does not know. The threshold is a
first guess; tune it once the real model runs.

## Develop

```bash
uv sync
docker compose up -d db
uv run pytest            # creates and migrates a hivemind_test database
uv run hivemind serve    # reads .env; DATABASE_URL defaults to the db container
```

The tests run against a real Postgres: the service rules, the MCP tools over
HTTP with real tokens, and the web UI's sign-in and guards. No model runs in
them: a small fake embedder maps a few English and German words onto shared
dimensions, and the three providers are tested against mocked HTTP. They do not run
JavaScript, so a change to the UI's behaviour still needs a look in a browser.

Layout: `service/` is plain Python with no MCP or HTTP types and holds every
rule; `mcp_server.py` and `web/` are thin layers over it.

## Known gaps

- htmx is loaded from unpkg.com, so the UI needs internet access in the
  browser. It should be served from `/static` instead.
- The project selector shows only the `private` group. Group management comes
  with the work group.
- The UI design mock is `design/ui-mock.html`.
- Semantic search has not yet run against the real Qwen3 model. The two
  similarity thresholds (`EMBED_MIN_SIMILARITY`, `EMBED_SEARCH_FLOOR`) are
  guesses until it has.
- The spec lists the `pgvector` Python package; vectors are passed as text
  literals instead, which needs no codec registration with asyncpg.
