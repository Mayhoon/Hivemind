"""The MCP side: tools an agent uses to write to and read from the hivemind."""

from __future__ import annotations

import os
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from .store import MemoryStore

INSTRUCTIONS = """\
Hivemind is a long-term memory shared by every agent connected to it, and
browsable by the user in a web UI.

- At the start of a task, `recall` with a few words about it (and the project
  name, if there is one) to pick up decisions, preferences and facts already
  recorded.
- When you learn something durable — a user preference, a decision and its
  reason, a non-obvious fact about a system — `remember` it as one
  self-contained statement. Tag it, and set `project` when it only applies to
  one project.
- Do not store secrets, credentials, or things that are only true for this
  conversation.
- When a memory turns out to be wrong, `update_memory` or `forget` it rather
  than adding a contradicting one.
"""


def build_server(store: MemoryStore, agent: str = "") -> MCPServer:
    from . import __version__
    mcp = MCPServer("hivemind", instructions=INSTRUCTIONS, version=__version__)

    @mcp.tool()
    def remember(
        content: Annotated[str, Field(description="The memory: one self-contained statement.")],
        tags: Annotated[list[str], Field(description="Short topic tags, e.g. ['auth', 'decision'].")] = [],
        project: Annotated[str, Field(description="Project this applies to; empty for global.")] = "",
        pinned: Annotated[bool, Field(description="Pin it so it always ranks first.")] = False,
    ) -> dict:
        """Store a new memory in the shared hivemind."""
        return store.add(content, tags=tags, project=project, agent=agent, pinned=pinned).to_dict()

    @mcp.tool()
    def recall(
        query: Annotated[str, Field(description="Words to search for. Empty lists the most recent.")] = "",
        tags: Annotated[list[str], Field(description="Only memories carrying all of these tags.")] = [],
        project: Annotated[str | None, Field(description="Only this project ('' for global ones). Omit for all.")] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 10,
    ) -> dict:
        """Search the hivemind. Results are ranked by relevance, pinned first."""
        items, total = store.search(query, tags=tags, project=project, limit=limit)
        return {"total": total, "memories": [m.to_dict() for m in items]}

    @mcp.tool()
    def get_memory(memory_id: int) -> dict:
        """Fetch one memory by id."""
        m = store.get(memory_id)
        if m is None:
            raise ValueError(f"no memory with id {memory_id}")
        return m.to_dict()

    @mcp.tool()
    def update_memory(
        memory_id: int,
        content: str | None = None,
        tags: list[str] | None = None,
        project: str | None = None,
        pinned: bool | None = None,
    ) -> dict:
        """Correct or retag an existing memory. Omitted fields are left as they are."""
        try:
            return store.update(memory_id, content=content, tags=tags, project=project, pinned=pinned).to_dict()
        except KeyError:
            raise ValueError(f"no memory with id {memory_id}")

    @mcp.tool()
    def forget(memory_id: int) -> dict:
        """Delete a memory that is wrong or no longer true."""
        if not store.delete(memory_id):
            raise ValueError(f"no memory with id {memory_id}")
        return {"deleted": memory_id}

    @mcp.tool()
    def list_tags(project: str | None = None) -> list[dict]:
        """Every tag in use, with how many memories carry it."""
        return store.tags(project)

    @mcp.tool()
    def list_projects() -> list[dict]:
        """Every project with memories, with counts ('' is global)."""
        return store.projects()

    return mcp


def run_stdio(store: MemoryStore, agent: str | None = None) -> None:
    agent = agent if agent is not None else os.environ.get("HIVEMIND_AGENT", "")
    build_server(store, agent).run("stdio")
