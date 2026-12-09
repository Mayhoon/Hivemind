"""What agents are told, in one place: the instructions every MCP client gets
on connect, and the snippet the web UI offers for CLAUDE.md or AGENTS.md.
They say the same thing so the two never drift apart."""

INSTRUCTIONS = """\
Hivemind is the shared memory of every agent and tool working on these
projects: code changes, requirements, reminders and decisions.

- Start every task with `get_briefing`: pass the project, the task in a
  sentence, and the paths you plan to edit. Follow the rules it lists and act
  on due reminders.
- Before editing files you did not pass, call `get_briefing` again with those
  paths; reminders are tied to paths and only surface when asked.
- For a question about why something is the way it is or what was decided,
  call `ask`. If it returns found: false, nothing is recorded; say so.
- When you finish a change, `record_change` with what changed and why, the
  paths you touched, and the commit SHAs if you pushed.
- Record lasting choices with `record_decision`, new requirements with
  `add_requirement`, and things someone must not forget with `add_reminder`.
- Edit an entry you wrote with `update_entry` (send the version you read).
  On other clients' entries, use `set_status` with a note.
- Never store secrets or credentials.
"""


def agent_snippet(project: str) -> str:
    """For a repository's CLAUDE.md or AGENTS.md. One line per bullet: hard
    wraps look broken in any editor narrower or wider than this file."""
    return (
        "## Hivemind\n\n"
        f"This repository's shared memory is the `hivemind` MCP server; its project is `{project}`.\n\n"
        f"- At the start of every task, call `get_briefing` with `project: \"{project}\"`, the task in one "
        "sentence, and the paths you expect to edit. Follow the rules it lists and act on due reminders.\n"
        "- Before editing files you did not pass, call `get_briefing` again with those paths.\n"
        "- When you are done, call `record_change` with what changed and why, the paths, and the commit SHAs "
        "if you pushed. Record decisions with `record_decision`, new requirements with `add_requirement`, "
        "and follow-ups with `add_reminder`.\n"
        "- On another agent's entry, use `set_status` with a note. Never store secrets.\n"
    )
