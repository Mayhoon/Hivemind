# Hivemind

Self-hosted MCP memory server for private projects. Design and setup are in
[README.md](README.md); client setup in [docs/clients.md](docs/clients.md).

Hivemind records its own development, so the snippet below applies here too.
If the server is down (Docker not running), work on without it and record
the change once it is back.

## Hivemind

This repository's shared memory is the `hivemind` MCP server; its project is `hivemind`.

- At the start of every task, call `get_briefing` with `project: "hivemind"`, the task in one sentence, and the paths you expect to edit. Follow the rules it lists and act on due reminders.
- Before editing files you did not pass, call `get_briefing` again with those paths.
- When you are done, call `record_change` with what changed and why, the paths, and the commit SHAs if you pushed (`recent_commits` with `unlinked_only: true` lists them). Record decisions with `record_decision`, new requirements with `add_requirement`, and follow-ups with `add_reminder`.
- Put `hm:<short id>` in a commit message to link the commit to that entry.
- On another agent's entry, use `set_status` with a note. Never store secrets.
