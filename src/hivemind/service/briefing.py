"""The session briefing: everything an agent should know before it starts a task.

An MCP server can't push into a running agent, so agents pull this at the start
of a session (and again before editing files). Sections, most urgent first:

1. triggered       open items whose watched files were touched by a commit (milestone 4 sets this)
2. rules           active decisions of the project and global ones of its group
3. requirements    open or in-progress requirements
4. reminders       open reminders that are undated, overdue or due within 3 days,
                   and snoozed ones whose snooze has ended
5. path_matches    open entries whose path globs match the files the agent will touch,
                   plus the latest changes that touched those files
6. recent_changes  changes recorded in the last ``since_days`` days
7. task_matches    best search hits for the task description, not already listed

The answer has a size budget. When it overflows, the least urgent sections lose
their bodies first, then their tail items, so the urgent parts always survive.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select

from ..db import entries, projects
from .caller import READ, Caller
from .errors import InvalidInput, NotFound
from .memory import (
    MemoryService,
    _access_clause,
    _clean_list,
    _entry_select,
    _iso,
    _matches_paths,
)

DUE_SOON = timedelta(days=3)
BODY_CHARS = 300
DEFAULT_BUDGET = 8000
SECTION_ORDER = (
    "triggered",
    "rules",
    "requirements",
    "reminders",
    "path_matches",
    "recent_changes",
    "task_matches",
)
SECTION_CAPS = {
    "triggered": 20,
    "rules": 30,
    "requirements": 30,
    "reminders": 30,
    "path_matches": 20,
    "recent_changes": 20,
    "task_matches": 5,
}
PRIORITY_ORDER = case((entries.c.priority == "high", 0), (entries.c.priority == "normal", 1), else_=2)


def _short_body(body: str) -> str:
    body = (body or "").strip()
    if len(body) <= BODY_CHARS:
        return body
    return body[:BODY_CHARS].rstrip() + " …"


def _item(row: Any, now: datetime) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": str(row.id),
        "kind": row.kind,
        "title": row.title,
        "status": row.status,
        "priority": row.priority,
        "scope": row.project_slug or f"global ({row.group_slug})",
    }
    if row.due_at:
        item["due_at"] = _iso(row.due_at)
        if row.status not in ("done", "rejected"):
            if row.due_at <= now:
                item["overdue"] = True
            elif row.due_at <= now + DUE_SOON:
                item["due_soon"] = True
    if row.triggered_at:
        item["triggered_at"] = _iso(row.triggered_at)
    if row.kind == "change":
        item["recorded_at"] = _iso(row.created_at)
        item["by"] = row.creator_name
    if row.paths:
        item["paths"] = list(row.paths)
    body = _short_body(row.body)
    if body:
        item["body"] = body
    return item


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str))


CORE_SECTIONS = ("triggered", "rules", "requirements", "reminders")


def fit_budget(sections: dict[str, list[dict]], budget: int) -> tuple[dict[str, Any], bool]:
    """Shrink sections until the JSON fits the budget.

    Context sections (path matches, recent changes, task matches) give way first:
    bodies, then tail items. Only then do the core sections (triggered, rules,
    requirements, reminders) lose bodies, then items, least urgent first.
    """
    out: dict[str, Any] = {name: {"items": list(items), "more": 0} for name, items in sections.items()}
    if _size(out) <= budget:
        return out, False

    def drop_bodies(name: str) -> None:
        out[name]["items"] = [{k: v for k, v in it.items() if k != "body"} for it in out[name]["items"]]

    def drop_items(name: str) -> None:
        while out[name]["items"] and _size(out) > budget:
            out[name]["items"].pop()
            out[name]["more"] += 1

    context = [n for n in reversed(SECTION_ORDER) if n in out and n not in CORE_SECTIONS]
    core = [n for n in reversed(SECTION_ORDER) if n in out and n in CORE_SECTIONS]
    for group in (context, core):
        for step in (drop_bodies, drop_items):
            for name in group:
                step(name)
                if _size(out) <= budget:
                    return out, True
    return out, True


class BriefingService:
    def __init__(self, memory: MemoryService):
        self.memory = memory
        self.engine = memory.engine

    async def get_briefing(
        self,
        caller: Caller,
        project: str | None = None,
        paths: list[str] | None = None,
        task: str | None = None,
        since_days: int = 7,
        budget: int = DEFAULT_BUDGET,
    ) -> dict[str, Any]:
        caller.require(READ)
        since_days = max(1, min(int(since_days), 90))
        paths = _clean_list(paths)
        now = datetime.now(UTC)

        async with self.engine.connect() as conn:
            if project:
                prow = await self.memory._project_by_slug(conn, caller, project)
            elif caller.default_project_id:
                prow = (
                    await conn.execute(
                        select(projects.c.id, projects.c.group_id, projects.c.slug).where(
                            projects.c.id == caller.default_project_id
                        )
                    )
                ).one_or_none()
                if prow is None:
                    raise NotFound("this client's default project no longer exists")
            else:
                raise InvalidInput("no project given and this client has no default project: pass 'project'")
            pinfo = (
                await conn.execute(select(projects.c.slug, projects.c.name, projects.c.description).where(projects.c.id == prow.id))
            ).one()

            in_scope = and_(
                _access_clause(caller),
                entries.c.archived_at.is_(None),
                or_(
                    entries.c.project_id == prow.id,
                    and_(entries.c.project_id.is_(None), entries.c.group_id == prow.group_id),
                ),
            )

            async def fetch(*conds, order=(), limit: int):
                stmt = _entry_select().where(in_scope, *conds).order_by(*order).limit(limit)
                return (await conn.execute(stmt)).all()

            is_open = or_(
                and_(entries.c.kind == "decision", entries.c.status == "active"),
                and_(entries.c.kind == "requirement", entries.c.status.in_(("open", "in_progress"))),
                and_(entries.c.kind == "reminder", entries.c.status == "open"),
                and_(entries.c.kind == "reminder", entries.c.status == "snoozed", entries.c.snoozed_until <= now),
            )

            triggered = await fetch(
                entries.c.triggered_at.is_not(None),
                is_open,
                entries.c.kind != "decision",
                order=(entries.c.triggered_at.desc(),),
                limit=SECTION_CAPS["triggered"] + 1,
            )
            rules = await fetch(
                entries.c.kind == "decision",
                entries.c.status == "active",
                order=(PRIORITY_ORDER, entries.c.project_id.is_(None), entries.c.updated_at.desc()),
                limit=SECTION_CAPS["rules"] + 1,
            )
            requirements = await fetch(
                entries.c.kind == "requirement",
                entries.c.status.in_(("open", "in_progress")),
                order=(PRIORITY_ORDER, entries.c.due_at.asc().nulls_last(), entries.c.created_at),
                limit=SECTION_CAPS["requirements"] + 1,
            )
            reminders = await fetch(
                entries.c.kind == "reminder",
                or_(
                    and_(
                        entries.c.status == "open",
                        or_(entries.c.due_at.is_(None), entries.c.due_at <= now + DUE_SOON),
                    ),
                    and_(entries.c.status == "snoozed", entries.c.snoozed_until <= now),
                ),
                order=(entries.c.due_at.asc().nulls_last(), PRIORITY_ORDER, entries.c.created_at),
                limit=SECTION_CAPS["reminders"] + 1,
            )
            recent = await fetch(
                entries.c.kind == "change",
                entries.c.created_at >= now - timedelta(days=since_days),
                order=(entries.c.created_at.desc(),),
                limit=SECTION_CAPS["recent_changes"] + 1,
            )

            path_rows: list[Any] = []
            if paths:
                candidates = await fetch(
                    func.cardinality(entries.c.paths) > 0,
                    or_(is_open, entries.c.kind == "change"),
                    order=(entries.c.kind == "change", PRIORITY_ORDER, entries.c.updated_at.desc()),
                    limit=1000,
                )
                changes_seen = 0
                for row in candidates:
                    if not _matches_paths(list(row.paths), paths):
                        continue
                    if row.kind == "change":
                        if changes_seen >= 5:
                            continue
                        changes_seen += 1
                    path_rows.append(row)

        def section(rows: list[Any], name: str, exclude: set[str] = frozenset()) -> tuple[list[dict], int]:
            cap = SECTION_CAPS[name]
            items = [_item(r, now) for r in rows if str(r.id) not in exclude]
            return items[:cap], max(0, len(items) - cap)

        sections: dict[str, list[dict]] = {}
        overflow: dict[str, int] = {}
        triggered_ids = {str(r.id) for r in triggered}
        for name, rows, exclude in (
            ("triggered", triggered, set()),
            ("rules", rules, set()),
            ("requirements", requirements, triggered_ids),
            ("reminders", reminders, triggered_ids),
            ("recent_changes", recent, set()),
        ):
            sections[name], overflow[name] = section(rows, name, exclude)

        listed = {it["id"] for items in sections.values() for it in items}
        if paths:
            items = []
            for row in path_rows[: SECTION_CAPS["path_matches"]]:
                if str(row.id) in listed:
                    # Already shown in full above: just point at it.
                    items.append({"id": str(row.id), "kind": row.kind, "title": row.title, "see": "listed above"})
                else:
                    items.append(_item(row, now))
            sections["path_matches"] = items
            overflow["path_matches"] = max(0, len(path_rows) - SECTION_CAPS["path_matches"])
            listed |= {it["id"] for it in items}

        task = (task or "").strip()
        if task:
            hits = (await self.memory.search(caller, task, project=pinfo.slug, limit=10, match="any"))["hits"]
            sections["task_matches"] = [
                {k: h[k] for k in ("id", "kind", "title", "status", "snippet")}
                for h in hits
                if h["id"] not in listed
            ][: SECTION_CAPS["task_matches"]]

        ordered = {name: sections[name] for name in SECTION_ORDER if name in sections}
        fitted, truncated = fit_budget(ordered, budget)
        for name, extra in overflow.items():
            if name in fitted:
                fitted[name]["more"] += extra
        # Empty sections are noise for the agent; keep only what has content.
        fitted = {k: v for k, v in fitted.items() if v["items"] or v["more"]}

        result: dict[str, Any] = {
            "project": {"slug": pinfo.slug, "name": pinfo.name, "description": pinfo.description},
            "generated_at": _iso(now),
            "sections": fitted,
        }
        if truncated or any(v["more"] for v in fitted.values()):
            result["note"] = (
                "Some items were shortened or left out to keep this briefing small. Bodies are cut to "
                f"{BODY_CHARS} characters; use get_entry for the full text and search for the rest."
            )
        if not fitted:
            result["note"] = "Nothing recorded for this project yet. Record decisions and changes as you work."
        return result
