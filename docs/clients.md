# Connecting clients

Every agent, tool and machine gets its own token, so every entry and every
edit in its history names who wrote it. A client needs three things:

1. **The MCP URL**: `https://<machine>.<tailnet>.ts.net/mcp` once
   `tailscale serve` runs (see the README), or `http://localhost:8000/mcp`
   on the home PC itself. The device must be in the tailnet.
2. **A token**: *Clients & tokens* in the web UI (shown once), or
   `docker compose exec hivemind hivemind client <name> --default-project <slug>`.
   Give agents `read` and `write`; `admin` is for the web UI only. A default
   project saves agents from passing `project` on every call.
3. **The header**: `Authorization: Bearer hm_…` on every request. The
   transport is Streamable HTTP.

Then, per repository: the **agent snippet** and the **commit hook** (the
project's *Agent setup* button, or *Project settings*).

Never commit a token. Where a config file lives in a repository, use the
client's environment-variable expansion (below) or keep the entry in the
user-level config instead.

## Claude Code

Once per machine, for every project you open (user scope):

```bash
claude mcp add --transport http --scope user hivemind https://<machine>.<tailnet>.ts.net/mcp \
  --header "Authorization: Bearer hm_…"
```

Or shared with a repository's other users through `.mcp.json` in its root,
with the token taken from each person's environment:

```json
{
  "mcpServers": {
    "hivemind": {
      "type": "http",
      "url": "https://<machine>.<tailnet>.ts.net/mcp",
      "headers": { "Authorization": "Bearer ${HIVEMIND_TOKEN}" }
    }
  }
}
```

Claude Code expands `${VAR}` in `url` and `headers`; set `HIVEMIND_TOKEN` in
your shell profile (PowerShell: `[Environment]::SetEnvironmentVariable("HIVEMIND_TOKEN", "hm_…", "User")`,
then open a new terminal). It asks once before using a project's `.mcp.json`.

Check: `claude mcp list` shows `hivemind` as connected, and in a session
`/mcp` lists its 13 tools.

**With GLM or other models**: Claude Code pointed at another model provider
(`ANTHROPIC_BASE_URL` and friends) uses its MCP servers exactly the same way.
Nothing changes here; give that setup its own token so its entries are
attributable.

## Cursor

In `~/.cursor/mcp.json` (all projects; on Windows
`%USERPROFILE%\.cursor\mcp.json`), or `.cursor/mcp.json` in a repository:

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

Keep the token in the user-level file: the repository file gets committed.
Check under *Settings › MCP*: `hivemind` shows a green dot and its tools.

Not verified against Cursor's current documentation (its docs moved while
this was written); if Cursor no longer takes `headers` here, its MCP
settings page shows the current format.

## Anything else

Any MCP client that speaks Streamable HTTP and can send a header works. From
Python, with FastMCP:

```python
from fastmcp import Client
from fastmcp.client.auth import BearerAuth

async with Client("https://<machine>.<tailnet>.ts.net/mcp", auth=BearerAuth("hm_…")) as c:
    print(await c.call_tool("get_briefing", {"project": "hivemind"}))
```

claude.ai (web and app) cannot connect: it reaches connectors from
Anthropic's cloud, and the server is only inside the tailnet (spec, Security).

## The snippet and the hook

- The **agent snippet** goes into the repository's `CLAUDE.md` (Claude Code)
  or `AGENTS.md` (Cursor and others). It tells agents to call `get_briefing`
  before a task and to record what they change. Without it the tools are
  there but nothing makes agents use them.
- The **commit hook** reports pushed commits, so reminders watching their
  files come up in the next briefing. Once per clone, from Git Bash on
  Windows (in PowerShell `curl` is a different command):

  ```bash
  curl -fsSL https://<machine>.<tailnet>.ts.net/hooks/pre-push -o .git/hooks/pre-push && chmod +x .git/hooks/pre-push
  git config hivemind.url https://<machine>.<tailnet>.ts.net
  git config hivemind.project <slug>
  git config hivemind.token hm_…
  ```

  The token sits in that clone's `.git/config`, which is never pushed. Or
  leave it out and set `HIVEMIND_TOKEN` in the environment.

## When it does not work

| Symptom | Cause |
|---|---|
| `401`, or the client says it is unauthorized | Token missing, mistyped or revoked. *Clients & tokens* shows when each token was last used. |
| `403 forbidden host` | The URL's host is neither `localhost` nor the `PUBLIC_URL` host. Set `PUBLIC_URL` to the tailnet address and restart. |
| Cannot connect at all | The device is not in the tailnet, or `tailscale serve` is not running (`tailscale serve status`). |
| `forbidden` on a tool | The token lacks the `write` scope, or its project allow-list excludes that project. |
| Search results say `semantic: false` | The embedding model is not reachable; search still works on words. The web UI's rail says why. |
| Commits never show up | The hook is not installed in that clone (`.git/hooks/pre-push`), or a setting is missing: the push then prints one `hivemind:` line naming it. To test without pushing: `HIVEMIND_RANGE=HEAD~1..HEAD .git/hooks/pre-push`, then look at *Commits*. |
