"""The MCP server: tool definitions on top of the service layer."""

from __future__ import annotations

import functools
import json
from datetime import datetime
from typing import Annotated, Any, Callable, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .auth import HivemindTokenVerifier
from .service.admin import AdminService
from .service.ask import AskService
from .service.briefing import BriefingService
from .service.caller import Caller
from .service.errors import ServiceError
from .service.memory import MemoryService

INSTRUCTIONS = """\
Hivemind is the shared memory for this project. Other agents and earlier sessions \
recorded code changes, requirements, reminders and decisions here.

How to use it:
1. At the start of every task, call `get_briefing` with the project (omit it if your client \
has a default project), the files you expect to touch as `paths`, and a short `task` \
description. Follow its rules: active decisions bind every agent.
2. Before editing files you did not list, call `get_briefing` or `search` with those `paths`.
3. To answer a question ("why do we…", "what did we decide about…"), call `ask`. Use `search` \
to find entries by keywords and filters; `get_entry` gives the full text of one entry.
4. When you finish a change, call `record_change` with a short title, what changed and why, \
the files touched as `paths`, and `implements` for requirements it fulfils.
5. Record lasting decisions with `record_decision`, new requirements with `add_requirement`, \
and things someone must not forget with `add_reminder`.
6. Close or update items with `set_status`. You may fully edit only entries your own client \
wrote; on others' entries add a note via `set_status` instead.

Entries are referenced by their `id`.
"""

Kind = Literal["change", "requirement", "reminder", "decision"]
Priority = Literal["low", "normal", "high"]
Relation = Literal["implements", "relates_to", "blocks", "supersedes"]
Status = Literal["recorded", "open", "in_progress", "done", "rejected", "snoozed", "active", "superseded"]

READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
WRITES = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}


def current_caller() -> Caller:
    token = get_access_token()
    if token is None or not token.claims or "hm_client_id" not in token.claims:
        raise ToolError("unauthenticated: send 'Authorization: Bearer <hivemind token>'")
    return Caller.from_claims(token.claims)


def service_errors(fn):
    """Turn service-layer errors into MCP tool errors with a stable code prefix."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except ServiceError as err:
            message = str(err)
            if err.data:
                message += "\n" + json.dumps(err.data, ensure_ascii=False, default=str)
            raise ToolError(message) from None

    return wrapper


def build_mcp(
    memory: MemoryService,
    admin: AdminService,
    cache_seconds: int = 60,
    lifespan=None,
    on_write: Callable[[], None] | None = None,
    semantic=None,
) -> FastMCP:
    briefing = BriefingService(memory)
    asker = AskService(memory)
    kwargs = {"lifespan": lifespan} if lifespan else {}
    mcp = FastMCP(
        name="Hivemind",
        version=__version__,
        instructions=INSTRUCTIONS,
        auth=HivemindTokenVerifier(admin, cache_seconds=cache_seconds),
        **kwargs,
    )

    def notify(fn):
        """After a successful write, nudge the embedding worker so the entry is searchable quickly."""

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            result = await fn(*args, **kwargs)
            if on_write:
                on_write()
            return result

        return wrapper

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        body = {"status": "ok", "version": __version__}
        if semantic is not None:
            body["semantic_search"] = semantic.status()
        return JSONResponse(body)

    # ---- read -------------------------------------------------------------------

    @mcp.tool(annotations=READ_ONLY)
    @service_errors
    async def get_briefing(
        project: Annotated[str | None, Field(description="Project slug; defaults to the client's project.")] = None,
        paths: Annotated[
            list[str] | None, Field(description="Files you expect to touch; adds entries attached to them.")
        ] = None,
        task: Annotated[str | None, Field(description="One or two sentences on what you are about to do.")] = None,
        since_days: Annotated[int, Field(ge=1, le=90, description="How far back recent changes go.")] = 7,
    ) -> dict[str, Any]:
        """Call this first in every session. Returns, most urgent first: items triggered by commits, the
        active rules and decisions, open requirements, due reminders, entries attached to `paths`, recent
        changes, and the best matches for `task`. Bodies are shortened; use get_entry for full text."""
        return await briefing.get_briefing(current_caller(), project=project, paths=paths, task=task, since_days=since_days)

    @mcp.resource(
        "hivemind://projects/{slug}/briefing",
        name="project_briefing",
        description="The session briefing for a project (same as get_briefing without paths or task).",
        mime_type="application/json",
    )
    async def briefing_resource(slug: str) -> str:
        try:
            result = await briefing.get_briefing(current_caller(), project=slug)
        except ServiceError as err:
            raise ResourceError(str(err)) from None
        return json.dumps(result, ensure_ascii=False)

    @mcp.tool(annotations=READ_ONLY)
    @service_errors
    async def ask(
        question: Annotated[str, Field(description="The question, in plain words.")],
        project: Annotated[str | None, Field(description="Project slug; includes its group's global entries.")] = None,
        kinds: Annotated[list[Kind] | None, Field(description="Only these kinds.")] = None,
        max_entries: Annotated[int, Field(ge=1, le=10)] = 5,
        hops: Annotated[int, Field(ge=0, le=2, description="How many link steps to follow from each hit.")] = 1,
    ) -> dict[str, Any]:
        """Answer a question from the shared memory in one call. Returns the best-matching entries in full,
        the entries linked to them, and the decision currently in force wherever a decision was superseded.
        If `found` is false, nothing relevant is recorded: say so instead of guessing."""
        return await asker.ask(current_caller(), question, project=project, kinds=kinds, max_entries=max_entries,
                               hops=hops)

    @mcp.tool(annotations=READ_ONLY)
    @service_errors
    async def search(
        query: Annotated[str, Field(description="Words or a question. Empty lists entries by filters only.")] = "",
        project: Annotated[str | None, Field(description="Project slug. Includes the global entries of its group.")] = None,
        kinds: Annotated[list[Kind] | None, Field(description="Only these kinds.")] = None,
        status: Annotated[list[Status] | None, Field(description="Only these statuses.")] = None,
        tags: Annotated[list[str] | None, Field(description="Entries with any of these tags.")] = None,
        paths: Annotated[
            list[str] | None, Field(description="File paths you will touch; returns entries whose path globs match.")
        ] = None,
        since: Annotated[datetime | None, Field(description="Only entries updated after this time (ISO 8601).")] = None,
        include_archived: bool = False,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
        match: Annotated[
            Literal["all", "any"], Field(description="'all' words must match, or rank by 'any' word (for sentences).")
        ] = "all",
    ) -> dict[str, Any]:
        """Search the shared memory by keywords and filters. Returns ranked hits with a short snippet; call
        get_entry for the full text."""
        return await memory.search(
            current_caller(),
            query=query,
            project=project,
            kinds=kinds,
            status=status,
            tags=tags,
            paths=paths,
            since=since,
            include_archived=include_archived,
            limit=limit,
            match=match,
        )

    @mcp.tool(annotations=READ_ONLY)
    @service_errors
    async def get_entry(id: Annotated[str, Field(description="Entry id")]) -> dict[str, Any]:
        """Get one entry in full, with its links to other entries and its last 5 versions."""
        return await memory.get_entry(current_caller(), id)

    @mcp.tool(annotations=READ_ONLY)
    @service_errors
    async def list_projects() -> list[dict[str, Any]]:
        """List the projects this client may access, with counts of open requirements, open reminders and
        active decisions."""
        return await memory.list_projects(current_caller())

    # ---- create -----------------------------------------------------------------

    @mcp.tool(annotations=WRITES)
    @service_errors
    @notify
    async def record_change(
        title: Annotated[str, Field(description="One line: what changed.")],
        body: Annotated[str, Field(description="Markdown: what changed, why, and anything the next agent should know.")],
        project: Annotated[str | None, Field(description="Project slug; defaults to the client's project.")] = None,
        paths: Annotated[list[str] | None, Field(description="Files or globs the change touched.")] = None,
        implements: Annotated[list[str] | None, Field(description="Ids of requirements this change fulfils.")] = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record a code change you made, so other agents and later sessions know about it. Call this when a
        piece of work is finished."""
        return await memory.create_entry(
            current_caller(), "change", title, body, project=project, paths=paths, implements=implements, tags=tags
        )

    @mcp.tool(annotations=WRITES)
    @service_errors
    @notify
    async def add_requirement(
        title: Annotated[str, Field(description="One line: what must be true or built.")],
        body: Annotated[str, Field(description="Markdown: details, acceptance criteria, context.")],
        project: Annotated[str | None, Field(description="Project slug; defaults to the client's project.")] = None,
        priority: Priority = "normal",
        due_at: Annotated[datetime | None, Field(description="Deadline (ISO 8601).")] = None,
        paths: Annotated[list[str] | None, Field(description="Files or globs this requirement concerns.")] = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add a requirement (status 'open'). Use for work that must be done, not for notes."""
        return await memory.create_entry(
            current_caller(),
            "requirement",
            title,
            body,
            project=project,
            priority=priority,
            due_at=due_at,
            paths=paths,
            tags=tags,
        )

    @mcp.tool(annotations=WRITES)
    @service_errors
    @notify
    async def add_reminder(
        title: Annotated[str, Field(description="One line: what must not be forgotten.")],
        body: str = "",
        project: Annotated[str | None, Field(description="Project slug; defaults to the client's project.")] = None,
        group: Annotated[
            str | None, Field(description="Group slug for a global reminder that applies to every project in it.")
        ] = None,
        due_at: Annotated[datetime | None, Field(description="When it becomes due (ISO 8601).")] = None,
        paths: Annotated[list[str] | None, Field(description="Show this reminder to agents touching these files.")] = None,
        priority: Priority = "normal",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add a reminder or TODO. Attach `paths` so agents editing those files see it."""
        return await memory.create_entry(
            current_caller(),
            "reminder",
            title,
            body,
            project=project,
            group=group,
            due_at=due_at,
            paths=paths,
            priority=priority,
            tags=tags,
        )

    @mcp.tool(annotations=WRITES)
    @service_errors
    @notify
    async def record_decision(
        title: Annotated[str, Field(description="One line: the rule or decision.")],
        body: Annotated[str, Field(description="Markdown: the decision, the reasons, the alternatives rejected.")],
        project: Annotated[str | None, Field(description="Project slug; defaults to the client's project.")] = None,
        group: Annotated[
            str | None, Field(description="Group slug for a global rule that applies to every project in it.")
        ] = None,
        supersedes: Annotated[
            str | None, Field(description="Id of an earlier decision this one replaces; it becomes 'superseded'.")
        ] = None,
        paths: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record an architecture decision, convention or ground rule that agents must follow."""
        return await memory.create_entry(
            current_caller(),
            "decision",
            title,
            body,
            project=project,
            group=group,
            supersedes=supersedes,
            paths=paths,
            tags=tags,
        )

    # ---- change -----------------------------------------------------------------

    @mcp.tool(annotations=WRITES)
    @service_errors
    @notify
    async def update_entry(
        id: str,
        version: Annotated[int, Field(description="The version you read; protects against overwriting newer edits.")],
        title: str | None = None,
        body: Annotated[str | None, Field(description="Replaces the whole body.")] = None,
        priority: Priority | None = None,
        tags: list[str] | None = None,
        paths: list[str] | None = None,
        due_at: datetime | None = None,
        clear_due_at: bool = False,
        status: Status | None = None,
    ) -> dict[str, Any]:
        """Edit an entry your own client wrote. Only the fields you pass change. For entries written by other
        clients use set_status to change the status or add a note."""
        changes: dict[str, Any] = {
            k: v
            for k, v in {
                "title": title,
                "body": body,
                "priority": priority,
                "tags": tags,
                "paths": paths,
                "due_at": due_at,
                "status": status,
            }.items()
            if v is not None
        }
        if clear_due_at:
            changes["due_at"] = None
        return await memory.update_entry(current_caller(), id, version, changes)

    @mcp.tool(annotations=WRITES)
    @service_errors
    @notify
    async def set_status(
        id: str,
        status: Status | None = None,
        note: Annotated[str | None, Field(description="Appended to the body with your client name and a timestamp.")] = None,
        snoozed_until: Annotated[datetime | None, Field(description="Required when snoozing a reminder.")] = None,
    ) -> dict[str, Any]:
        """Change an entry's status and/or add a note. Works on any entry you can see."""
        return await memory.set_status(current_caller(), id, status=status, note=note, snoozed_until=snoozed_until)

    @mcp.tool(annotations=WRITES)
    @service_errors
    @notify
    async def link_entries(from_id: str, to_id: str, relation: Relation) -> dict[str, Any]:
        """Link two entries, e.g. a change that `implements` a requirement, or an entry that `blocks` another."""
        return await memory.link_entries(current_caller(), from_id, to_id, relation)

    return mcp
