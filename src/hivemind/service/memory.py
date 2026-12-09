"""The memory itself: entries, links, history and keyword search.

Every public method takes the calling client (``Caller``) first and enforces its
scopes, its project allow-list and the edit rights:

* an agent may fully edit entries its own client wrote;
* on other clients' entries it may only change the status and add notes;
* admins (the web UI) may edit anything.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Iterable
from uuid import UUID

import pathspec
from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import REGCONFIG, array
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ..db import clients, entries, entry_history, entry_links, project_groups, projects
from .caller import READ, WRITE, Caller
from .errors import Forbidden, InvalidInput, InvalidStatus, NotFound, VersionConflict

KINDS = ("change", "requirement", "reminder", "decision")
STATUSES: dict[str, tuple[str, ...]] = {
    "change": ("recorded",),
    "requirement": ("open", "in_progress", "done", "rejected"),
    "reminder": ("open", "snoozed", "done"),
    "decision": ("active", "superseded"),
}
INITIAL_STATUS = {"change": "recorded", "requirement": "open", "reminder": "open", "decision": "active"}
OPEN_STATUSES = {"requirement": ("open", "in_progress"), "reminder": ("open", "snoozed"), "decision": ("active",)}
PRIORITIES = ("low", "normal", "high")
WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)  # letters and digits; matches how the 'simple' parser splits
# Dropped from "any word" queries, where they would match nearly everything.
STOPWORDS = frozenset(
    "a an and are as at be by for from has have in is it its of on or the this that to was we with will "
    "add make use fix update change new "
    "der die das ein eine und oder ist sind in im mit von zu zum zur für auf den dem des nicht".split()
)
RELATIONS = ("implements", "relates_to", "blocks", "supersedes")
EDITABLE_FIELDS = ("title", "body", "priority", "tags", "paths", "due_at", "status")

creator = clients.alias("creator")
changer = clients.alias("changer")


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse_uuid(value: str | UUID, what: str = "id") -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value).strip())
    except ValueError:
        raise InvalidInput(f"'{value}' is not a valid {what}") from None


def _clean_list(values: Iterable[str] | None, lower: bool = False) -> list[str]:
    out: list[str] = []
    for v in values or []:
        v = str(v).strip()
        if lower:
            v = v.lower()
        if v and v not in out:
            out.append(v)
    return out


def _check_priority(priority: str) -> str:
    if priority not in PRIORITIES:
        raise InvalidInput(f"priority must be one of {', '.join(PRIORITIES)}")
    return priority


def _check_status(kind: str, status: str) -> str:
    if status not in STATUSES[kind]:
        raise InvalidStatus(f"a {kind} can have status {', '.join(STATUSES[kind])}; got '{status}'")
    return status


def _check_paths(paths: list[str]) -> list[str]:
    """Reject globs that are malformed or would silently match nothing."""
    for p in paths:
        try:
            spec = pathspec.GitIgnoreSpec.from_lines([p])
        except Exception as exc:  # pathspec raises various errors for bad patterns
            raise InvalidInput(f"invalid path glob '{p}': {exc}") from None
        if not spec.patterns or spec.patterns[0].regex is None or p.startswith("!"):
            raise InvalidInput(f"invalid path glob '{p}': it would never match a file")
    return paths


def _entry_select():
    return (
        select(
            entries,
            projects.c.slug.label("project_slug"),
            project_groups.c.slug.label("group_slug"),
            creator.c.name.label("creator_name"),
        )
        .join(project_groups, project_groups.c.id == entries.c.group_id)
        .outerjoin(projects, projects.c.id == entries.c.project_id)
        .join(creator, creator.c.id == entries.c.created_by)
    )


def _access_clause(caller: Caller, table=entries):
    """SQL condition limiting entries (or an alias of the table) to what this caller may see."""
    conds = [table.c.deleted_at.is_(None)]
    if caller.visible_group_ids is not None:
        conds.append(table.c.group_id.in_(caller.visible_group_ids or [UUID(int=0)]))
    if caller.project_ids is not None:
        conds.append(or_(table.c.project_id.is_(None), table.c.project_id.in_(caller.project_ids)))
    return and_(*conds)


def _matches_paths(globs: list[str], wanted: list[str]) -> bool:
    if not globs:
        return False
    spec = pathspec.GitIgnoreSpec.from_lines(globs)
    return any(spec.match_file(path) for path in wanted)


def entry_dict(row: Any) -> dict[str, Any]:
    m = row._mapping
    return {
        "id": str(m["id"]),
        "kind": m["kind"],
        "title": m["title"],
        "body": m["body"],
        "status": m["status"],
        "priority": m["priority"],
        "project": m["project_slug"],
        "group": m["group_slug"],
        "tags": list(m["tags"]),
        "paths": list(m["paths"]),
        "due_at": _iso(m["due_at"]),
        "snoozed_until": _iso(m["snoozed_until"]),
        "triggered_at": _iso(m["triggered_at"]),
        "archived_at": _iso(m["archived_at"]),
        "created_by": m["creator_name"],
        "created_at": _iso(m["created_at"]),
        "updated_at": _iso(m["updated_at"]),
        "version": m["version"],
    }


class MemoryService:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    # ---- scope resolution -------------------------------------------------------

    async def _project_by_slug(self, conn: AsyncConnection, caller: Caller, slug: str) -> Any:
        row = (
            await conn.execute(select(projects.c.id, projects.c.group_id, projects.c.slug).where(projects.c.slug == slug))
        ).one_or_none()
        if row is None or not caller.can_see(row.group_id, row.id):
            # Same answer for "missing" and "not yours", so slugs don't leak.
            raise NotFound(f"project '{slug}' not found")
        return row

    async def _group_by_slug(self, conn: AsyncConnection, caller: Caller, slug: str) -> UUID:
        gid = await conn.scalar(select(project_groups.c.id).where(project_groups.c.slug == slug))
        if gid is None or not caller.can_see(gid, None):
            raise NotFound(f"group '{slug}' not found")
        return gid

    async def _resolve_target(
        self, conn: AsyncConnection, caller: Caller, project: str | None, group: str | None, allow_global: bool
    ) -> tuple[UUID, UUID | None]:
        """Work out (group_id, project_id) for a new entry."""
        if project:
            row = await self._project_by_slug(conn, caller, project)
            return row.group_id, row.id
        if group:
            if not allow_global:
                raise InvalidInput("this kind of entry needs a project, not only a group")
            return await self._group_by_slug(conn, caller, group), None
        if caller.default_project_id:
            row = (
                await conn.execute(
                    select(projects.c.id, projects.c.group_id).where(projects.c.id == caller.default_project_id)
                )
            ).one()
            return row.group_id, row.id
        hint = "pass 'project'" + (" or 'group' for a global entry" if allow_global else "")
        raise InvalidInput(f"no project given and this client has no default project: {hint}")

    async def _load_entry(self, conn: AsyncConnection, caller: Caller, entry_id: str | UUID, lock: bool = False) -> Any:
        eid = _parse_uuid(entry_id, "entry id")
        stmt = _entry_select().where(entries.c.id == eid, _access_clause(caller))
        if lock:
            stmt = stmt.with_for_update(of=entries)
        row = (await conn.execute(stmt)).one_or_none()
        if row is None:
            raise NotFound(f"entry {eid} not found")
        return row

    async def _write_history(self, conn: AsyncConnection, row: Any, caller: Caller) -> None:
        m = row._mapping
        await conn.execute(
            entry_history.insert().values(
                entry_id=m["id"],
                version=m["version"],
                changed_by=caller.client_id,
                changed_at=_now(),
                title=m["title"],
                body=m["body"],
                status=m["status"],
                priority=m["priority"],
                tags=m["tags"],
                paths=m["paths"],
                due_at=m["due_at"],
            )
        )

    # ---- create -------------------------------------------------------------------

    async def create_entry(
        self,
        caller: Caller,
        kind: str,
        title: str,
        body: str = "",
        project: str | None = None,
        group: str | None = None,
        priority: str = "normal",
        tags: list[str] | None = None,
        paths: list[str] | None = None,
        due_at: datetime | None = None,
        implements: list[str] | None = None,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        caller.require(WRITE)
        if kind not in KINDS:
            raise InvalidInput(f"kind must be one of {', '.join(KINDS)}")
        title = (title or "").strip()
        if not title:
            raise InvalidInput("title is required")
        if "\n" in title:
            raise InvalidInput("title must be one line; put details in the body")
        allow_global = kind in ("reminder", "decision")
        async with self.engine.begin() as conn:
            group_id, project_id = await self._resolve_target(conn, caller, project, group, allow_global)
            now = _now()
            new_id = (
                await conn.execute(
                    entries.insert()
                    .values(
                        group_id=group_id,
                        project_id=project_id,
                        kind=kind,
                        title=title,
                        body=body or "",
                        status=INITIAL_STATUS[kind],
                        priority=_check_priority(priority),
                        tags=_clean_list(tags, lower=True),
                        paths=_check_paths(_clean_list(paths)),
                        due_at=due_at,
                        created_by=caller.client_id,
                        created_at=now,
                        updated_at=now,
                        version=1,
                    )
                    .returning(entries.c.id)
                )
            ).scalar_one()

            for target in _clean_list(implements):
                target_row = await self._load_entry(conn, caller, target)
                if target_row.kind != "requirement":
                    raise InvalidInput(f"'implements' must point to a requirement; {target} is a {target_row.kind}")
                await self._link(conn, caller, new_id, target_row.id, "implements")

            if supersedes:
                old = await self._load_entry(conn, caller, supersedes, lock=True)
                if old.kind != "decision":
                    raise InvalidInput(f"'supersedes' must point to a decision; {supersedes} is a {old.kind}")
                await self._link(conn, caller, new_id, old.id, "supersedes")
                if old.status != "superseded":
                    await self._write_history(conn, old, caller)
                    await conn.execute(
                        update(entries)
                        .where(entries.c.id == old.id)
                        .values(status="superseded", updated_at=now, version=entries.c.version + 1)
                    )

            row = await self._load_entry(conn, caller, new_id)
        return entry_dict(row)

    # ---- read ---------------------------------------------------------------------

    async def get_entry(self, caller: Caller, entry_id: str) -> dict[str, Any]:
        caller.require(READ)
        async with self.engine.connect() as conn:
            row = await self._load_entry(conn, caller, entry_id)
            result = entry_dict(row)

            other = entries.alias("other")
            links_out = await conn.execute(
                select(entry_links.c.relation, other.c.id, other.c.kind, other.c.title, other.c.status)
                .join(other, other.c.id == entry_links.c.to_id)
                .where(entry_links.c.from_id == row.id, _access_clause(caller, other))
            )
            links_in = await conn.execute(
                select(entry_links.c.relation, other.c.id, other.c.kind, other.c.title, other.c.status)
                .join(other, other.c.id == entry_links.c.from_id)
                .where(entry_links.c.to_id == row.id, _access_clause(caller, other))
            )
            result["links"] = [
                {"direction": "out", "relation": r.relation, "id": str(r.id), "kind": r.kind, "title": r.title, "status": r.status}
                for r in links_out
            ] + [
                {"direction": "in", "relation": r.relation, "id": str(r.id), "kind": r.kind, "title": r.title, "status": r.status}
                for r in links_in
            ]

            history = await conn.execute(
                select(
                    entry_history.c.version,
                    entry_history.c.changed_at,
                    changer.c.name.label("changed_by"),
                    entry_history.c.title,
                    entry_history.c.status,
                )
                .join(changer, changer.c.id == entry_history.c.changed_by)
                .where(entry_history.c.entry_id == row.id)
                .order_by(entry_history.c.version.desc(), entry_history.c.id.desc())
                .limit(5)
            )
            result["history"] = [
                {
                    "version": h.version,
                    "replaced_at": _iso(h.changed_at),
                    "replaced_by": h.changed_by,
                    "title": h.title,
                    "status": h.status,
                }
                for h in history
            ]
        return result

    # ---- update -------------------------------------------------------------------

    async def update_entry(self, caller: Caller, entry_id: str, version: int, changes: dict[str, Any]) -> dict[str, Any]:
        caller.require(WRITE)
        unknown = set(changes) - set(EDITABLE_FIELDS)
        if unknown:
            raise InvalidInput(f"cannot change: {', '.join(sorted(unknown))}")
        if not changes:
            raise InvalidInput("nothing to change")
        async with self.engine.begin() as conn:
            row = await self._load_entry(conn, caller, entry_id, lock=True)
            if row.created_by != caller.client_id and not caller.is_admin:
                raise Forbidden(
                    "this entry was written by another client; you may only change its status or add a note "
                    "(use set_status)"
                )
            if row.version != version:
                raise VersionConflict(
                    f"entry is at version {row.version}, you sent {version}; re-read it and apply your change again",
                    {"current": entry_dict(row)},
                )
            values: dict[str, Any] = {}
            if "title" in changes:
                title = (changes["title"] or "").strip()
                if not title or "\n" in title:
                    raise InvalidInput("title must be a non-empty single line")
                values["title"] = title
            if "body" in changes:
                values["body"] = changes["body"] or ""
            if "priority" in changes:
                values["priority"] = _check_priority(changes["priority"])
            if "tags" in changes:
                values["tags"] = _clean_list(changes["tags"], lower=True)
            if "paths" in changes:
                values["paths"] = _check_paths(_clean_list(changes["paths"]))
            if "due_at" in changes:
                values["due_at"] = changes["due_at"]
            if "status" in changes:
                values["status"] = _check_status(row.kind, changes["status"])
                if values["status"] != "snoozed":
                    values["snoozed_until"] = None

            await self._write_history(conn, row, caller)
            await conn.execute(
                update(entries)
                .where(entries.c.id == row.id)
                .values(**values, updated_at=_now(), version=row.version + 1)
            )
            row = await self._load_entry(conn, caller, row.id)
        return entry_dict(row)

    async def set_status(
        self,
        caller: Caller,
        entry_id: str,
        status: str | None = None,
        note: str | None = None,
        snoozed_until: datetime | None = None,
    ) -> dict[str, Any]:
        """Change the status and/or append a note. Allowed on any visible entry."""
        caller.require(WRITE)
        note = (note or "").strip()
        if status is None and not note:
            raise InvalidInput("give a new status, a note, or both")
        async with self.engine.begin() as conn:
            row = await self._load_entry(conn, caller, entry_id, lock=True)
            values: dict[str, Any] = {}
            if status is not None:
                values["status"] = _check_status(row.kind, status)
                if status == "snoozed":
                    if snoozed_until is None or snoozed_until <= _now():
                        raise InvalidInput("snoozing needs 'snoozed_until' in the future")
                    values["snoozed_until"] = snoozed_until
                else:
                    values["snoozed_until"] = None
            if note:
                stamp = _now().strftime("%Y-%m-%d %H:%M UTC")
                label = f"status → {status}" if status and status != row.status else "note"
                values["body"] = (row.body.rstrip() + "\n\n" if row.body.strip() else "") + (
                    f"---\n**{label}** · {caller.name} · {stamp}\n\n{note}"
                )
            await self._write_history(conn, row, caller)
            await conn.execute(
                update(entries).where(entries.c.id == row.id).values(**values, updated_at=_now(), version=row.version + 1)
            )
            row = await self._load_entry(conn, caller, row.id)
        return entry_dict(row)

    # ---- links --------------------------------------------------------------------

    async def _link(self, conn: AsyncConnection, caller: Caller, from_id: UUID, to_id: UUID, relation: str) -> None:
        if relation not in RELATIONS:
            raise InvalidInput(f"relation must be one of {', '.join(RELATIONS)}")
        if from_id == to_id:
            raise InvalidInput("an entry cannot link to itself")
        exists = await conn.scalar(
            select(func.count())
            .select_from(entry_links)
            .where(entry_links.c.from_id == from_id, entry_links.c.to_id == to_id, entry_links.c.relation == relation)
        )
        if not exists:
            await conn.execute(
                entry_links.insert().values(
                    from_id=from_id, to_id=to_id, relation=relation, created_by=caller.client_id, created_at=_now()
                )
            )

    async def link_entries(self, caller: Caller, from_id: str, to_id: str, relation: str) -> dict[str, Any]:
        caller.require(WRITE)
        async with self.engine.begin() as conn:
            src = await self._load_entry(conn, caller, from_id)
            dst = await self._load_entry(conn, caller, to_id)
            await self._link(conn, caller, src.id, dst.id, relation)
        return {
            "from": {"id": str(src.id), "kind": src.kind, "title": src.title},
            "relation": relation,
            "to": {"id": str(dst.id), "kind": dst.kind, "title": dst.title},
        }

    # ---- projects -----------------------------------------------------------------

    async def list_projects(self, caller: Caller) -> list[dict[str, Any]]:
        caller.require(READ)
        open_req = func.count().filter(and_(entries.c.kind == "requirement", entries.c.status.in_(OPEN_STATUSES["requirement"])))
        open_rem = func.count().filter(and_(entries.c.kind == "reminder", entries.c.status == "open"))
        active_dec = func.count().filter(and_(entries.c.kind == "decision", entries.c.status == "active"))
        stmt = (
            select(
                projects.c.id,
                projects.c.group_id,
                projects.c.slug,
                projects.c.name,
                projects.c.description,
                project_groups.c.slug.label("group"),
                open_req.label("open_requirements"),
                open_rem.label("open_reminders"),
                active_dec.label("active_decisions"),
            )
            .join(project_groups, project_groups.c.id == projects.c.group_id)
            .outerjoin(
                entries,
                and_(entries.c.project_id == projects.c.id, entries.c.deleted_at.is_(None), entries.c.archived_at.is_(None)),
            )
            .group_by(projects.c.id, project_groups.c.slug)
            .order_by(project_groups.c.slug, projects.c.slug)
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [
            {
                "project": r.slug,
                "name": r.name,
                "group": r.group,
                "description": r.description,
                "open_requirements": r.open_requirements,
                "open_reminders": r.open_reminders,
                "active_decisions": r.active_decisions,
                "is_default": r.id == caller.default_project_id,
            }
            for r in rows
            if caller.can_see(r.group_id, r.id)
        ]

    # ---- search -------------------------------------------------------------------

    async def search(
        self,
        caller: Caller,
        query: str = "",
        project: str | None = None,
        kinds: list[str] | None = None,
        status: list[str] | None = None,
        tags: list[str] | None = None,
        paths: list[str] | None = None,
        since: datetime | None = None,
        include_archived: bool = False,
        limit: int = 10,
        match: str = "all",
    ) -> dict[str, Any]:
        """Keyword search with filters. Semantic search joins in milestone 3.

        ``match="all"`` needs every word (as a prefix); ``match="any"`` ranks entries by
        how many of the words they contain, which suits sentences such as task descriptions.
        """
        caller.require(READ)
        limit = max(1, min(int(limit), 50))
        query = (query or "").strip()
        kinds = _clean_list(kinds)
        bad = [k for k in kinds if k not in KINDS]
        if bad:
            raise InvalidInput(f"unknown kinds: {', '.join(bad)}")

        conds = [_access_clause(caller)]
        async with self.engine.connect() as conn:
            if project:
                prow = await self._project_by_slug(conn, caller, project)
                # A project's own entries plus the global entries of its group.
                conds.append(
                    or_(
                        entries.c.project_id == prow.id,
                        and_(entries.c.project_id.is_(None), entries.c.group_id == prow.group_id),
                    )
                )
            if not include_archived:
                conds.append(entries.c.archived_at.is_(None))
            if kinds:
                conds.append(entries.c.kind.in_(kinds))
            if status:
                conds.append(entries.c.status.in_(_clean_list(status)))
            if tags:
                conds.append(entries.c.tags.overlap(array(_clean_list(tags, lower=True))))
            if since:
                conds.append(entries.c.updated_at >= since)

            # Path filtering happens in Python (gitignore-style globs), so fetch extra candidates.
            fetch = limit if not paths else max(limit * 5, 200)
            mode = "keyword"
            if query:
                simple = literal("simple").cast(REGCONFIG)
                # Exact query (supports "phrases", OR and -exclusions) ...
                tsq = func.websearch_to_tsquery(simple, query)
                # ... OR every word as a prefix, so "receipt" finds "receipts" and
                # "wareneingang" finds "WareneingangService".
                words = WORD_RE.findall(query.lower())
                if match == "any":
                    words = [w for w in words if w not in STOPWORDS and len(w) > 1] or words
                joiner = " | " if match == "any" else " & "
                if words:
                    prefix = func.to_tsquery(simple, joiner.join(f"{w}:*" for w in words))
                    tsq = tsq.op("||")(prefix)
                rank = func.ts_rank_cd(entries.c.search_tsv, tsq)
                snippet = func.ts_headline(
                    literal("simple").cast(REGCONFIG),
                    func.coalesce(func.nullif(entries.c.body, ""), entries.c.title),
                    tsq,
                    "MaxWords=30, MinWords=12, MaxFragments=2, StartSel=«, StopSel=»",
                )
                stmt = (
                    _entry_select()
                    .add_columns(rank.label("score"), snippet.label("snippet"))
                    .where(*conds, entries.c.search_tsv.op("@@")(tsq))
                    .order_by(rank.desc(), entries.c.updated_at.desc())
                    .limit(fetch)
                )
                rows = (await conn.execute(stmt)).all()
                if not rows:
                    # Fallback for identifiers and partial words the full-text parser splits differently.
                    mode = "substring"
                    pattern = f"%{query}%"
                    stmt = (
                        _entry_select()
                        .add_columns(literal(0.0).label("score"), func.left(entries.c.body, 240).label("snippet"))
                        .where(*conds, or_(entries.c.title.ilike(pattern), entries.c.body.ilike(pattern)))
                        .order_by(entries.c.updated_at.desc())
                        .limit(fetch)
                    )
                    rows = (await conn.execute(stmt)).all()
            else:
                mode = "filter"
                stmt = (
                    _entry_select()
                    .add_columns(literal(0.0).label("score"), func.left(entries.c.body, 240).label("snippet"))
                    .where(*conds)
                    .order_by(entries.c.updated_at.desc())
                    .limit(fetch)
                )
                rows = (await conn.execute(stmt)).all()

        if paths:
            wanted = _clean_list(paths)
            rows = [r for r in rows if _matches_paths(list(r.paths), wanted)]

        hits = [
            {
                "id": str(r.id),
                "kind": r.kind,
                "title": r.title,
                "status": r.status,
                "project": r.project_slug,
                "group": r.group_slug,
                "snippet": (r.snippet or "").strip(),
                "score": round(float(r.score), 4),
                "updated_at": _iso(r.updated_at),
            }
            for r in rows[:limit]
        ]
        return {"mode": mode, "semantic": False, "count": len(hits), "hits": hits}
