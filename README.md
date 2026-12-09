# Hivemind

A self-hosted MCP server that gives every AI agent one shared, searchable memory per
project: code changes, requirements, reminders and decisions. Agents connect over HTTP
with their own token, search what others recorded, and write back what they changed or
decided.

The design is in the spec doc (*Hivemind — Shared Memory MCP Server, Spec v0.1*). This
repository is built in milestones; **milestones 1–3** (core, briefing, semantic search) are done:

- Postgres schema with groups, projects, clients, entries, links and history
- Per-client bearer tokens, scopes (`read`, `write`, `admin`), project and group allow-lists
- MCP tools: `get_briefing`, `ask`, `search`, `get_entry`, `list_projects`, `record_change`,
  `add_requirement`, `add_reminder`, `record_decision`, `update_entry`, `set_status`, `link_entries`
- Hybrid search: keyword and vector rankings merged by reciprocal rank fusion, so entries are
  found by meaning (also across German and English), not only by shared words. Embeddings come
  from Ollama on your GPU by default; a background worker keeps them current
- `ask`: answers a question in one call with the matching entries in full, their linked entries,
  and the decision in force wherever one was superseded; `found: false` when nothing matches
- Session briefing in one call: items triggered by commits, active rules, open requirements,
  due reminders, entries attached to the files you'll touch, recent changes, matches for your
  task; kept under a size budget. Also readable as the resource `hivemind://projects/{slug}/briefing`
- Keyword search (exact words, phrases, `OR`, `-exclusions`, word prefixes, and a
  substring fallback for identifiers), filters by kind, status, tags, time and file globs
- Edit rights: agents fully edit only their own entries; on others they change status or add notes
- A `hivemind` command line for groups, projects and tokens

Coming next: git import (4), web UI (5).

## Run it on your PC

Needs Docker with Compose, and Tailscale on the host. For the embedding model on the GPU, the
host also needs the NVIDIA Container Toolkit (on Arch/CachyOS: `pacman -S nvidia-container-toolkit`,
then `sudo nvidia-ctk runtime configure --runtime=docker` and restart Docker). Without a GPU,
delete the `deploy` block of the `ollama` service in `docker-compose.yml`.

```bash
cp .env.example .env        # then fill in POSTGRES_PASSWORD, PUBLIC_URL, SECRET_KEY, BOOTSTRAP_ADMIN_TOKEN
docker compose up -d --build
docker compose logs -f hivemind   # wait for "Application startup complete"
curl http://127.0.0.1:8000/healthz
```

Publish it inside your tailnet only (not to the internet):

```bash
sudo tailscale serve --bg 8000
tailscale serve status       # shows the https://<machine>.<tailnet>.ts.net address
```

Put that address into `PUBLIC_URL` in `.env` and run `docker compose up -d` again.

On the first start the server downloads the embedding model into Ollama (about 640 MB) and
then embeds existing entries in the background. Check progress with:

```bash
curl -s http://127.0.0.1:8000/healthz          # "semantic_search": {"ready": true, …}
docker compose exec hivemind hivemind embeddings status
```

Until it is ready, search and `ask` work with keywords only and say `"semantic": false`.

### Changing the embedding model

Set `EMBED_MODEL` (and `EMBED_DIMS` to the model's vector size) in `.env`, then:

```bash
docker compose exec hivemind hivemind embeddings rebuild --dims 1024
docker compose up -d
```

The server checks the model's vector size on start; if `EMBED_DIMS` is wrong, `/healthz`
shows the right number. Any OpenAI-compatible embeddings API works too
(`EMBED_PROVIDER=openai_compatible`, `EMBED_BASE_URL`, `EMBED_API_KEY`).

## Projects and tokens

Every command runs inside the container:

```bash
alias hm='docker compose exec hivemind hivemind'

hm group list                                   # "private" exists after the first start
hm project create hivemind --group private --name "Hivemind"
hm client create claude-code-pc --default-project hivemind
hm client list
hm client revoke claude-code-pc                 # stops working within a minute
```

`client create` prints the token once, plus the command to connect Claude Code. Create
one client per agent or machine, so each entry shows who wrote it. Options:

- `--scope read --scope write` (default) or add `--scope admin`
- `--project alpha` / `--group work` to limit what the client can see (repeatable)
- `--default-project alpha` so the agent can leave out the project

## Connect agents

**Claude Code** (also when it runs GLM models):

```bash
claude mcp add --transport http hivemind https://<machine>.<tailnet>.ts.net/mcp \
  --header "Authorization: Bearer hm_…"
claude mcp list    # should show: hivemind … ✓ Connected
```

**Cursor** (`~/.cursor/mcp.json` or `.cursor/mcp.json` in a project):

```json
{
  "mcpServers": {
    "hivemind": {
      "url": "https://<machine>.<tailnet>.ts.net/mcp",
      "headers": { "Authorization": "Bearer hm_…" }
    }
  }
}
```

Agents receive usage instructions from the server when they connect. To make them use it
reliably, add this to the project's `CLAUDE.md` or `AGENTS.md`:

```markdown
## Shared memory
This project uses the `hivemind` MCP server as shared memory between agents.
- Start every task with `get_briefing`, passing the files you expect to touch as `paths`
  and a one-line `task`. Active decisions in it are rules for every agent.
- To answer "why/what did we decide" questions, call `ask`. If it says `found: false`, say so.
- Before editing other files, call `get_briefing` or `search` with those `paths`.
- When done, `record_change` with what changed, why, and the files touched.
```

## Development

```bash
uv sync
createdb hivemind_test   # an empty Postgres database (with pgvector installed) the tests may wipe
TEST_DATABASE_URL=postgresql+asyncpg://USER:PASS@localhost/hivemind_test uv run pytest
```

Run without Docker: set `DATABASE_URL` (see `.env.example`) and `uv run hivemind serve`.

Layout:

| Path | What |
| --- | --- |
| `src/hivemind/service/` | Service layer: all rules (access, edit rights, statuses, search, briefing, ask, embeddings). No MCP or HTTP types. |
| `src/hivemind/mcp_server.py` | MCP tools on top of the service layer |
| `src/hivemind/auth.py` | Bearer-token verification against `clients` |
| `src/hivemind/migrations/` | Alembic migrations (run automatically by `hivemind serve`) |
| `src/hivemind/cli.py` | `hivemind` command line |
| `tests/` | Service tests and end-to-end tests over HTTP |
