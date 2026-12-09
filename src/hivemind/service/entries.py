"""Entries: create, read, update, status, links, hybrid search.

Every function takes an open connection (the caller owns the transaction)
and a Caller, and checks scope, project access and edit rights itself, so
the MCP tools and the web UI get exactly the same rules.

Edit rights (spec, Auth and identity): a client fully edits entries it wrote;
on anyone else's it may only set the status and add notes. Admin edits all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable
from uuid import UUID

import pathspec
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .. import embeddings
from .errors import Forbidden, InvalidArgument, NotFound, VersionConflict
from .model import (
    INITIAL_STATUS, OPEN_STATUSES, RELATIONS, Caller, check_kind, check_priority,
    check_status, clean_paths, clean_tags, to_utc,
)

# Every column an entry is returned with. search_tsv stays out.
COLS = """
    e.id, e.group_id, e.project_id, e.kind::text AS kind, e.title, e.body, e.status,
    e.priority::text AS priority, e.tags, e.paths, e.due_at, e.snoozed_until,
    e.triggered_at, e.archived_at, e.deleted_at, e.created_by, e.created_at,
    e.updated_at, e.version, p.slug AS project, c.name AS author
"""
FROM = """
    entries e
    LEFT JOIN projects p ON p.id = e.project_id
    JOIN clients c ON c.id = e.created_by
"""

_WORD = re.compile(r"\w+", re.UNICODE)


def _iso(v: datetime | None) -> str | None:
    return v.astimezone(timezone.utc).isoformat(timespec="seconds") if v else None


def short_id(entry_id: UUID | str) -> str:
    return str(entry_id).replace("-", "")[:8]


def entry_dict(row, full: bool = True) -> dict[str, Any]:
    d = {
        "id": str(row["id"]),
        "short_id": short_id(row["id"]),
        "kind": row["kind"],
        "title": row["title"],
        "status": row["status"],
        "priority": row["priority"],
        "project": row["project"],          # None = global
        "tags": list(row["tags"]),
        "author": row["author"],
        "updated_at": _iso(row["updated_at"]),
        "created_at": _iso(row["created_at"]),
        "due_at": _iso(row["due_at"]),
        "version": row["version"],
    }
    if full:
        d.update(
            body=row["body"],
            paths=list(row["paths"]),
            snoozed_until=_iso(row["snoozed_until"]),
            triggered_at=_iso(row["triggered_at"]),
            archived_at=_iso(row["archived_at"]),
        )
    return d


# ---- access helpers --------------------------------------------------------

def _visibility(caller: Caller, params: dict) -> list[str]:
    where = ["e.deleted_at IS NULL"]
    if caller.group_ids:
        where.append("e.group_id = ANY(:vis_groups)")
        params["vis_groups"] = list(caller.group_ids)
    if caller.project_ids:
        where.append("(e.project_id IS NULL OR e.project_id = ANY(:vis_projects))")
        params["vis_projects"] = list(caller.project_ids)
    return where


async def resolve_project(conn: AsyncConnection, caller: Caller, slug: str | None):
    """The project row for a slug, checked against the caller's allow-lists.
    None stays None (global)."""
    if slug is None:
        return None
    row = (await conn.execute(
        text("SELECT id, group_id, slug, name FROM projects WHERE slug = :s"), {"s": slug.strip()}
    )).mappings().first()
    if row is None or not caller.may_see(row["group_id"], row["id"]):
        # Same answer for "doesn't exist" and "not yours": no probing.
        raise NotFound(f"no project '{slug}'")
    return row


async def _default_project(conn: AsyncConnection, caller: Caller):
    if caller.default_project_id is None:
        return None
    return (await conn.execute(
        text("SELECT id, group_id, slug, name FROM projects WHERE id = :i"), {"i": caller.default_project_id}
    )).mappings().first()


async def _group_for_global(conn: AsyncConnection, caller: Caller) -> UUID:
    """A global entry still belongs to one group. Take the default project's
    group, else the caller's only group, else the only group there is."""
    dp = await _default_project(conn, caller)
    if dp is not None:
        return dp["group_id"]
    if len(caller.group_ids) == 1:
        return caller.group_ids[0]
    rows = (await conn.execute(text("SELECT id FROM project_groups"))).all()
    allowed = [r[0] for r in rows if not caller.group_ids or r[0] in caller.group_ids]
    if len(allowed) == 1:
        return allowed[0]
    raise InvalidArgument("several project groups exist; name a project so the entry's group is known")


async def _load(conn: AsyncConnection, caller: Caller, entry_id: str, *, for_update: bool = False):
    """Fetch one entry by full id or by an unambiguous prefix of at least 6
    hex characters (the 8-character short id is the usual one)."""
    key = str(entry_id).strip().lower().replace("-", "")
    if not re.fullmatch(r"[0-9a-f]{6,32}", key):
        raise NotFound(f"no entry '{entry_id}'")
    params: dict = {"k": key + "%"}
    where = ["replace(e.id::text, '-', '') LIKE :k", *_visibility(caller, params)]
    lock = " FOR UPDATE OF e" if for_update else ""
    rows = (await conn.execute(
        text(f"SELECT {COLS} FROM {FROM} WHERE {' AND '.join(where)} LIMIT 2{lock}"), params
    )).mappings().all()
    if not rows:
        raise NotFound(f"no entry '{entry_id}'")
    if len(rows) > 1:
        raise InvalidArgument(f"'{entry_id}' matches several entries; give more of the id")
    return rows[0]


async def _snapshot(conn: AsyncConnection, entry_id: UUID, client_id: UUID) -> None:
    await conn.execute(text("""
        INSERT INTO entry_history (entry_id, version, changed_by, title, body, status)
        SELECT id, version, :c, title, body, status FROM entries WHERE id = :i
    """), {"i": entry_id, "c": client_id})


# ---- reads -----------------------------------------------------------------

async def get_entry(conn: AsyncConnection, caller: Caller, entry_id: str, *, history: int = 5) -> dict:
    caller.require("read")
    row = await _load(conn, caller, entry_id)
    d = entry_dict(row)
    params: dict = {"i": row["id"]}
    vis = " AND ".join(_visibility(caller, params))
    links = (await conn.execute(text(f"""
        SELECT 'out' AS dir, l.relation::text AS relation, {COLS}
          FROM entry_links l JOIN {FROM} ON e.id = l.to_id
         WHERE l.from_id = :i AND {vis}
        UNION ALL
        SELECT 'in', l.relation::text, {COLS}
          FROM entry_links l JOIN {FROM} ON e.id = l.from_id
         WHERE l.to_id = :i AND {vis}
    """), params)).mappings().all()
    d["links"] = [
        {"direction": r["dir"], "relation": r["relation"], **entry_dict(r, full=False)} for r in links
    ]
    # Joined on the SHA alone: a global entry has no project, while the
    # commit that triggered it belongs to one.
    commits = (await conn.execute(text("""
        SELECT ec.sha, ec.source, ec.trigger_path, c.message, c.committed_at, c.author, c.files
          FROM entry_commits ec
          LEFT JOIN LATERAL (SELECT message, committed_at, author, files FROM commits
                              WHERE commits.sha = ec.sha LIMIT 1) c ON true
         WHERE ec.entry_id = :i
         ORDER BY c.committed_at DESC NULLS LAST, ec.linked_at DESC
    """), {"i": row["id"]})).mappings().all()
    d["commits"] = [
        {"sha": r["sha"][:10], "source": r["source"], "message": r["message"],
         "committed_at": _iso(r["committed_at"]), "author": r["author"],
         "files": list(r["files"])[:30] if r["files"] else None,
         **({"triggered_by": r["trigger_path"]} if r["trigger_path"] else {})}
        for r in commits
    ]
    from .commits import suggestions   # commits imports this module
    if sugg := await suggestions(conn, caller, row):
        d["suggested_commits"] = sugg
    hist = (await conn.execute(text("""
        SELECT h.version, h.changed_at, h.title, h.body, h.status, c.name AS changed_by
          FROM entry_history h JOIN clients c ON c.id = h.changed_by
         WHERE h.entry_id = :i ORDER BY h.version DESC LIMIT :n
    """), {"i": row["id"], "n": history})).mappings().all()
    d["history"] = [
        {"version": h["version"], "changed_by": h["changed_by"], "changed_at": _iso(h["changed_at"]),
         "title": h["title"], "status": h["status"], "body": h["body"]}
        for h in hist
    ]
    return d


async def list_projects(conn: AsyncConnection, caller: Caller) -> list[dict]:
    caller.require("read")
    rows = (await conn.execute(text("""
        SELECT p.id, p.group_id, p.slug, p.name, p.description, g.slug AS grp,
               count(e.id) FILTER (WHERE e.kind = 'requirement' AND e.status IN ('open','in_progress')) AS open_requirements,
               count(e.id) FILTER (WHERE e.kind = 'reminder' AND e.status IN ('open','snoozed'))        AS open_reminders,
               count(e.id) FILTER (WHERE e.kind = 'decision' AND e.status = 'active')                   AS active_decisions,
               count(e.id) AS entries
          FROM projects p
          JOIN project_groups g ON g.id = p.group_id
          LEFT JOIN entries e ON e.project_id = p.id AND e.deleted_at IS NULL AND e.archived_at IS NULL
         GROUP BY p.id, g.slug ORDER BY g.slug, p.slug
    """))).mappings().all()
    return [
        {"slug": r["slug"], "name": r["name"], "group": r["grp"], "description": r["description"],
         "open_requirements": r["open_requirements"], "open_reminders": r["open_reminders"],
         "active_decisions": r["active_decisions"], "entries": r["entries"],
         "default": r["id"] == caller.default_project_id}
        for r in rows if caller.may_see(r["group_id"], r["id"])
    ]


# The 'simple' configuration keeps every word (so code names and German
# survive), which means "the" and "in" match almost everything. In the
# any-word fallback that turned a question into a list of unrelated entries,
# so there the common words are dropped. Requiring every word keeps them.
_COMMON = set("""
a an and are as at be but by can do does for from has have how i if in into is it its me my no not
of on or our so than that the their them then there these this to us was we were what when where
which who why will with you your may might must shall should would could
aber darf dürfen kann können muss müssen soll sollen als am an auch auf aus bei bin bis da das dass dem den der des die du durch ein eine einem
einen einer es für hat ich ihr im in ist ja kann mit nach nicht noch nur oder sich sie sind so um
und uns von vor war was wenn wie wir wird zu zum zur
""".split())


def _prefix_query(q: str, op: str) -> str | None:
    words = [w.lower() for w in _WORD.findall(q)]
    if op == "|":
        words = [w for w in words if len(w) > 2 and w not in _COMMON]
    return f" {op} ".join(f"{w}:*" for w in words) if words else None


def meaningful_words(q: str) -> list[str]:
    return [w for w in (w.lower() for w in _WORD.findall(q or "")) if len(w) > 2 and w not in _COMMON]


def _coverage(row, words: list[str]) -> float:
    """Share of the question's meaningful words that an entry contains, as a
    prefix of one of its words (the same rule as the keyword side)."""
    if not words:
        return 0.0
    tokens = {t.lower() for t in _WORD.findall(f"{row['title']} {' '.join(row['tags'])} {row['body']}")}
    return sum(1 for w in words if any(t.startswith(w) for t in tokens)) / len(words)


RRF_K = 60
SIDE_TOP = 50     # each side contributes its top 50 (spec, Search)


@dataclass
class Candidate:
    row: Any
    snippet: str = ""
    kw_rank: int | None = None       # 1-based position in the keyword list
    sim: float | None = None         # cosine similarity, vector side
    score: float = 0.0               # reciprocal rank fusion


@dataclass
class Retrieval:
    candidates: list[Candidate]
    total: int
    match: str                       # all | any | substring | vector | none
    semantic: bool
    semantic_note: str | None = None


async def _filters(conn, caller: Caller, *, project=None, kinds=None, status=None, tags=None, since=None,
                   include_archived=False, global_only=False, archived_only=False) -> tuple[list[str], dict]:
    params: dict = {}
    where = _visibility(caller, params)
    if global_only:
        where.append("e.project_id IS NULL")
    elif project:
        p = await resolve_project(conn, caller, project)
        # A project's search includes the global entries of its group.
        where.append("(e.project_id = :pid OR (e.project_id IS NULL AND e.group_id = :pgid))")
        params.update(pid=p["id"], pgid=p["group_id"])
    if kinds:
        params["kinds"] = [check_kind(k) for k in kinds]
        where.append("e.kind::text = ANY(:kinds)")
    if status:
        params["statuses"] = list(status)
        where.append("e.status = ANY(:statuses)")
    if tags := clean_tags(tags):
        params["tags"] = tags
        where.append("e.tags @> CAST(:tags AS text[])")
    if since is not None:
        params["since"] = to_utc(since)
        where.append("e.updated_at >= :since")
    if archived_only:
        where.append("e.archived_at IS NOT NULL")
    elif not include_archived:
        where.append("e.archived_at IS NULL")
    return where, params


_PLAIN_SNIPPET = "left(regexp_replace(e.body, '\\s+', ' ', 'g'), 200)"


async def _retrieve(conn, where: list[str], params: dict, q: str, *, fetch: int = SIDE_TOP) -> Retrieval:
    """Hybrid retrieval (spec, Search): a keyword list and a vector list under
    the same filters, merged by reciprocal rank fusion with k = 60.

    Keyword side: websearch_to_tsquery plus every word as a prefix, all words
    required. Without vectors a plain question rarely matches every word, so
    then (and only then) it falls back to any meaningful word. With no hit on
    either side, a substring match on title and body is the last resort.
    """
    sem = embeddings.current()
    qvec = await sem.embed_query(q) if sem is not None else None
    semantic = qvec is not None
    note = None
    if not semantic:
        note = "no embedding provider is configured" if sem is None else (sem.error or "the embedding model is starting")

    async def run(match_sql: str, extra: dict, rank_sql: str, snippet_sql: str, n: int):
        w = " AND ".join(where + [match_sql])
        p = {**params, **extra}
        rows = (await conn.execute(text(f"""
            SELECT {COLS}, {rank_sql} AS score, {snippet_sql} AS snippet FROM {FROM}
             WHERE {w} ORDER BY score DESC, e.updated_at DESC LIMIT :fetch
        """), {**p, "fetch": n})).mappings().all()
        total = (await conn.execute(text(f"SELECT count(*) FROM {FROM} WHERE {w}"), p)).scalar_one()
        return rows, total

    kw_rows, kw_total, match = [], 0, "none"
    for mode, op in (("all", "&"), ("any", "|")):
        if mode == "any" and semantic:
            break
        pq = _prefix_query(q, op)
        if mode == "any" and not pq:
            break
        tsq = ("(websearch_to_tsquery('simple', :q)" + (" || to_tsquery('simple', :pq))" if pq else ")")
               if mode == "all" else "to_tsquery('simple', :pq)")
        kw_rows, kw_total = await run(
            f"e.search_tsv @@ {tsq}", {"q": q, "pq": pq}, f"ts_rank_cd(e.search_tsv, {tsq})",
            f"ts_headline('simple', e.body, {tsq}, 'MaxWords=35, MinWords=12, StartSel=**, StopSel=**')", fetch)
        if kw_rows:
            match = mode
            break

    vec_rows = []
    if semantic:
        # Filtered HNSW scans can stop short of `fetch` rows; let pgvector keep scanning.
        await conn.execute(text("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)"))
        vparams = {**params, "qv": embeddings.vector_literal(qvec), "model": sem.model, "fetch": SIDE_TOP}
        vec_rows = (await conn.execute(text(f"""
            SELECT {COLS}, 1 - (em.embedding <=> CAST(:qv AS vector)) AS sim, {_PLAIN_SNIPPET} AS snippet
              FROM {FROM} JOIN embeddings em ON em.entry_id = e.id AND em.model = :model
             WHERE {' AND '.join(where)}
             ORDER BY em.embedding <=> CAST(:qv AS vector) LIMIT :fetch
        """), vparams)).mappings().all()
        vec_rows = [r for r in vec_rows if r["sim"] >= sem.cfg.floor]

    by_id: dict = {}
    for rank, r in enumerate(kw_rows, 1):
        by_id[r["id"]] = Candidate(r, r["snippet"] or "", kw_rank=rank, score=1 / (RRF_K + rank))
    for rank, r in enumerate(vec_rows, 1):
        c = by_id.get(r["id"])
        if c is None:
            c = by_id[r["id"]] = Candidate(r, r["snippet"] or "")
        c.sim = float(r["sim"])
        c.score += 1 / (RRF_K + rank)
    if not kw_rows and vec_rows:
        match = "vector"
    total = kw_total + sum(1 for c in by_id.values() if c.kw_rank is None)

    if not by_id:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows, total = await run("(e.title ILIKE :like OR e.body ILIKE :like)", {"like": like},
                                "0::real", _PLAIN_SNIPPET, fetch)
        for rank, r in enumerate(rows, 1):
            by_id[r["id"]] = Candidate(r, r["snippet"] or "", kw_rank=rank, score=1 / (RRF_K + rank))
        match = "substring" if rows else "none"

    cands = sorted(by_id.values(), key=lambda c: (-c.score, -c.row["updated_at"].timestamp()))
    return Retrieval(cands, total, match, semantic, note)


def _filter_paths(cands: list, path_list: list[str]) -> list:
    def hits(globs: list[str]) -> bool:
        if not globs:
            return False
        spec = pathspec.PathSpec.from_lines("gitignore", globs)
        return any(spec.match_file(p) for p in path_list)
    return [c for c in cands if hits(list(c.row["paths"]))]


async def search(
    conn: AsyncConnection,
    caller: Caller,
    query: str = "",
    *,
    project: str | None = None,
    kinds: Iterable[str] | None = None,
    status: Iterable[str] | None = None,
    tags: Iterable[str] | None = None,
    paths: Iterable[str] | None = None,
    since=None,
    limit: int = 10,
    offset: int = 0,
    include_archived: bool = False,
    global_only: bool = False,
    archived_only: bool = False,
) -> dict:
    """Hybrid search (keyword plus vector, merged by RRF); keyword only, with
    semantic: false, while no embedding model is available. `match` says what
    the keyword side found: all words, any word (keyword-only mode), a
    substring, or nothing so that only vector hits remain ("vector")."""
    caller.require("read")
    limit = max(1, min(int(limit), 200))
    where, params = await _filters(conn, caller, project=project, kinds=kinds, status=status, tags=tags,
                                   since=since, include_archived=include_archived, global_only=global_only,
                                   archived_only=archived_only)
    path_list = clean_paths(paths)
    # Glob matching happens in Python, so over-fetch when it will filter.
    fetch = 500 if path_list else max(SIDE_TOP, limit + offset)
    q = (query or "").strip()

    if not q:
        rows = (await conn.execute(text(f"""
            SELECT {COLS}, {_PLAIN_SNIPPET} AS snippet FROM {FROM} WHERE {' AND '.join(where)}
             ORDER BY e.updated_at DESC LIMIT :fetch
        """), {**params, "fetch": fetch})).mappings().all()
        total = (await conn.execute(text(f"SELECT count(*) FROM {FROM} WHERE {' AND '.join(where)}"),
                                    params)).scalar_one()
        res = Retrieval([Candidate(r, r["snippet"] or "", score=None) for r in rows], total, "none", False,
                        "an empty query lists entries by date")
    else:
        res = await _retrieve(conn, where, params, q, fetch=fetch)

    cands = res.candidates
    if path_list:
        cands = _filter_paths(cands, path_list)
        res.total = len(cands)
    page = cands[offset: offset + limit]
    out = {
        "total": res.total,
        "match": res.match,
        "semantic": res.semantic,
        "hits": [
            {**entry_dict(c.row, full=False), "snippet": c.snippet,
             "score": round(c.score, 4) if c.score is not None else None}
            for c in page
        ],
    }
    if q and not res.semantic:
        out["semantic_note"] = res.semantic_note
    return out


# ---- writes ----------------------------------------------------------------

async def create_entry(
    conn: AsyncConnection,
    caller: Caller,
    kind: str,
    *,
    title: str,
    body: str = "",
    project: str | None = None,
    priority: str = "normal",
    tags=None,
    paths=None,
    due_at=None,
    status: str | None = None,
    implements: Iterable[str] | None = None,
    supersedes: Iterable[str] | None = None,
    commits: Iterable[str] | None = None,
    use_default_project: bool = True,
) -> dict:
    caller.require("write")
    check_kind(kind)
    title = (title or "").strip()
    if not title:
        raise InvalidArgument("title must not be empty")
    if "\n" in title:
        raise InvalidArgument("title is one line; put the rest in body")
    status = check_status(kind, status or INITIAL_STATUS[kind])

    proj = await resolve_project(conn, caller, project)
    if proj is None and use_default_project:
        proj = await _default_project(conn, caller)
    if proj is None and kind in ("change", "requirement"):
        raise InvalidArgument(f"a {kind} belongs to a project: pass project: the repository's folder name in lower case (list_projects shows them; create_project adds a missing one)")
    group_id = proj["group_id"] if proj else await _group_for_global(conn, caller)
    if proj is None and not caller.may_see(group_id, None):
        raise Forbidden("this client may not write to that group")

    new_id = (await conn.execute(text("""
        INSERT INTO entries (group_id, project_id, kind, title, body, status, priority, tags, paths, due_at, created_by)
        VALUES (:g, :p, CAST(:k AS entry_kind), :t, :b, :s, CAST(:pr AS entry_priority),
                CAST(:tags AS text[]), CAST(:paths AS text[]), :due, :c)
        RETURNING id
    """), {
        "g": group_id, "p": proj["id"] if proj else None, "k": kind, "t": title, "b": body or "",
        "s": status, "pr": check_priority(priority), "tags": clean_tags(tags), "paths": clean_paths(paths),
        "due": to_utc(due_at), "c": caller.client_id,
    })).scalar_one()
    await _snapshot(conn, new_id, caller.client_id)

    for target in implements or ():
        await link_entries(conn, caller, str(new_id), target, "implements")
    for target in supersedes or ():
        await link_entries(conn, caller, str(new_id), target, "supersedes")
    from .commits import resolve_sha   # commits imports this module
    for sha in commits or ():
        # A short SHA becomes the full one if that commit was reported already;
        # otherwise it is completed when the commit is reported.
        sha = await resolve_sha(conn, proj["id"] if proj else None, sha)
        await conn.execute(text("""
            INSERT INTO entry_commits (entry_id, sha, source) VALUES (:e, :s, 'manual')
            ON CONFLICT DO NOTHING
        """), {"e": new_id, "s": sha})
    return await get_entry(conn, caller, str(new_id))


EDITABLE = ("title", "body", "status", "priority", "tags", "paths", "due_at", "snoozed_until")


async def update_entry(conn: AsyncConnection, caller: Caller, entry_id: str, version: int, **fields) -> dict:
    """Edit fields of an entry. `version` must be the version the caller
    read; a stale one gets version_conflict with the current entry."""
    caller.require("write")
    row = await _load(conn, caller, entry_id, for_update=True)
    if row["created_by"] != caller.client_id and not caller.is_admin:
        raise Forbidden(
            f"entry {short_id(row['id'])} was written by {row['author']}; "
            "on other clients' entries use set_status (with a note) instead"
        )
    if int(version) != row["version"]:
        raise VersionConflict(
            f"entry {short_id(row['id'])} is at version {row['version']}, not {version}",
            current=entry_dict(row),
        )
    sets, params = [], {"i": row["id"], "v": row["version"]}
    for name, value in fields.items():
        if name not in EDITABLE:
            raise InvalidArgument(f"'{name}' cannot be edited")
        if value is None and name not in ("due_at", "snoozed_until"):
            continue
        if name == "title":
            value = (value or "").strip()
            if not value or "\n" in value:
                raise InvalidArgument("title must be one non-empty line")
        elif name == "status":
            check_status(row["kind"], value)
        elif name == "priority":
            check_priority(value)
            sets.append("priority = CAST(:priority AS entry_priority)")
            params["priority"] = value
            continue
        elif name in ("tags", "paths"):
            value = clean_tags(value) if name == "tags" else clean_paths(value)
            sets.append(f"{name} = CAST(:{name} AS text[])")
            params[name] = value
            continue
        elif name in ("due_at", "snoozed_until"):
            value = to_utc(value)
        sets.append(f"{name} = :{name}")
        params[name] = value
    if row["kind"] == "reminder":
        # Validate only a snooze being set now. Editing the title of a
        # reminder whose snooze already ended must not trip over its old date.
        new_status = params.get("status", row["status"])
        new_until = fields.get("snoozed_until")
        sets = [s for s in sets if not s.startswith("snoozed_until")]
        params.pop("snoozed_until", None)
        if new_until is not None or (new_status == "snoozed" and row["status"] != "snoozed"):
            params["snoozed_until"] = _check_snooze(new_status, new_until)
            sets.append("snoozed_until = :snoozed_until")
        elif new_status != "snoozed" and row["snoozed_until"] is not None:
            params["snoozed_until"] = None
            sets.append("snoozed_until = :snoozed_until")
    if not sets:
        return await get_entry(conn, caller, str(row["id"]))
    await _bump(conn, caller, row, sets, params)
    return await get_entry(conn, caller, str(row["id"]))


async def restore_version(conn: AsyncConnection, caller: Caller, entry_id: str, version: int) -> dict:
    """Undo: make an earlier version's title, body and status current again,
    as a new version, so the history keeps both. History stores those three
    fields only (spec, Data model); priority, tags and paths stay as they are.
    Same edit rights as update_entry."""
    caller.require("write")
    row = await _load(conn, caller, entry_id, for_update=True)
    if row["created_by"] != caller.client_id and not caller.is_admin:
        raise Forbidden(f"entry {short_id(row['id'])} was written by {row['author']}; only its author or an admin restores it")
    old = (await conn.execute(text(
        "SELECT title, body, status FROM entry_history WHERE entry_id = :i AND version = :v"),
        {"i": row["id"], "v": int(version)})).mappings().first()
    if old is None:
        raise NotFound(f"entry {short_id(row['id'])} has no version {version}")
    status = old["status"]
    sets = ["title = :title", "body = :body", "status = :status"]
    params = {"i": row["id"], "v": row["version"], "title": old["title"], "body": old["body"], "status": status}
    if row["kind"] == "reminder":
        # A snooze is a date; an old one has usually passed. Restore it as open.
        if status == "snoozed" and not (row["snoozed_until"] and row["snoozed_until"] > datetime.now(timezone.utc)):
            params["status"] = "open"
        if params["status"] != "snoozed":
            sets.append("snoozed_until = NULL")
    await _bump(conn, caller, row, sets, params)
    return await get_entry(conn, caller, str(row["id"]))


async def _bump(conn, caller: Caller, row, sets: list[str], params: dict) -> None:
    # Any edit or status change counts as seeing a commit trigger, so it
    # leaves the top of the briefing once someone has acted on it.
    res = await conn.execute(text(f"""
        UPDATE entries SET {', '.join(sets)}, triggered_at = NULL, version = version + 1, updated_at = now()
         WHERE id = :i AND version = :v
    """), params)
    if res.rowcount != 1:   # only possible without the row lock; kept as a guard
        raise VersionConflict("the entry changed while it was being updated")
    await _snapshot(conn, row["id"], caller.client_id)


async def set_status(conn: AsyncConnection, caller: Caller, entry_id: str, status: str,
                     note: str | None = None, snoozed_until=None) -> dict:
    """Allowed on any entry the caller can see. A note is appended to the
    body with a timestamp and the client's name."""
    caller.require("write")
    row = await _load(conn, caller, entry_id, for_update=True)
    check_status(row["kind"], status)
    sets = ["status = :status"]
    params = {"i": row["id"], "v": row["version"], "status": status}
    if note and note.strip():
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        params["body"] = (row["body"].rstrip() + "\n\n" if row["body"].strip() else "") + \
            f"> **{caller.name}**, {stamp}: {status}\n>\n> " + note.strip().replace("\n", "\n> ")
        sets.append("body = :body")
    if row["kind"] == "reminder":
        params["snoozed_until"] = _check_snooze(status, snoozed_until)
        sets.append("snoozed_until = :snoozed_until")
    await _bump(conn, caller, row, sets, params)
    return await get_entry(conn, caller, str(row["id"]))


def _check_snooze(status: str, until) -> datetime | None:
    """A snoozed reminder needs a time to come back, and it must be ahead;
    leaving 'snoozed' clears it. Without this a reminder snoozed with no
    date would never reach a briefing again."""
    if status != "snoozed":
        return None
    until = to_utc(until)
    if until is None:
        raise InvalidArgument("snoozing needs snoozed_until: when the reminder should come back")
    if until <= datetime.now(timezone.utc):
        raise InvalidArgument("snoozed_until must be in the future")
    return until


async def link_entries(conn: AsyncConnection, caller: Caller, from_id: str, to_id: str, relation: str) -> dict:
    caller.require("write")
    if relation not in RELATIONS:
        raise InvalidArgument(f"relation must be one of {', '.join(RELATIONS)}")
    a = await _load(conn, caller, from_id)
    b = await _load(conn, caller, to_id, for_update=(relation == "supersedes"))
    if a["id"] == b["id"]:
        raise InvalidArgument("an entry cannot link to itself")
    if relation == "supersedes" and (a["kind"], b["kind"]) != ("decision", "decision"):
        raise InvalidArgument("only a decision can supersede a decision")
    await conn.execute(text("""
        INSERT INTO entry_links (from_id, to_id, relation, created_by)
        VALUES (:a, :b, CAST(:r AS link_relation), :c) ON CONFLICT DO NOTHING
    """), {"a": a["id"], "b": b["id"], "r": relation, "c": caller.client_id})
    if relation == "supersedes" and b["status"] != "superseded":
        await _bump(conn, caller, b, ["status = 'superseded'"], {"i": b["id"], "v": b["version"]})
    return {"from": entry_dict(a, full=False), "relation": relation, "to": entry_dict(b, full=False)}


async def delete_entry(conn: AsyncConnection, caller: Caller, entry_id: str) -> None:
    """Soft delete, web UI only (admin). Restorable for 30 days."""
    if not caller.is_admin:
        raise Forbidden("deleting is only possible in the web UI")
    row = await _load(conn, caller, entry_id)
    await conn.execute(text("UPDATE entries SET deleted_at = now() WHERE id = :i"), {"i": row["id"]})


PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}
DUE_SOON_DAYS = 3


def attention_flags(row, now: datetime) -> list[str]:
    """Why an open entry needs attention now. Shared by the board and the
    briefing so the UI and agents flag the same things."""
    f = []
    if row["triggered_at"]:
        f.append("triggered")
    if row["due_at"]:
        if row["due_at"] <= now:
            f.append("overdue")
        elif (row["due_at"] - now).total_seconds() <= DUE_SOON_DAYS * 86400:
            f.append("due_soon")
    if row["status"] == "snoozed" and row["snoozed_until"] and row["snoozed_until"] <= now:
        f.append("snooze_ended")
    return f


async def board(conn: AsyncConnection, caller: Caller, *, project: str | None = None,
                global_only: bool = False, recent_days: int = 14, per_section: int = 50) -> list[dict]:
    """Open work grouped the way a person (and later get_briefing) reads it:
    what needs attention now, the rules, open requirements, other reminders,
    then recent changes. Each entry appears in one section only."""
    caller.require("read")
    params: dict = {"recent": recent_days}
    where = _visibility(caller, params) + ["e.archived_at IS NULL"]
    if global_only:
        where.append("e.project_id IS NULL")
    elif project:
        p = await resolve_project(conn, caller, project)
        where.append("(e.project_id = :pid OR (e.project_id IS NULL AND e.group_id = :pgid))")
        params.update(pid=p["id"], pgid=p["group_id"])
    rows = (await conn.execute(text(f"""
        SELECT {COLS} FROM {FROM}
         WHERE {' AND '.join(where)} AND (
               (e.kind = 'decision'    AND e.status = 'active')
            OR (e.kind = 'requirement' AND e.status IN ('open', 'in_progress'))
            OR (e.kind = 'reminder'    AND e.status IN ('open', 'snoozed'))
            OR (e.kind = 'change'      AND e.created_at > now() - make_interval(days => :recent)))
         ORDER BY e.updated_at DESC
    """), params)).mappings().all()

    now = datetime.now(timezone.utc)
    sections = {k: [] for k in ("attention", "decisions", "requirements", "reminders", "changes")}
    for r in rows:
        f = attention_flags(r, now)
        item = {**entry_dict(r), "flags": f}
        if r["kind"] == "reminder" and r["status"] == "snoozed" and "snooze_ended" not in f:
            continue                                   # still asleep
        if f and r["kind"] in ("reminder", "requirement"):
            sections["attention"].append(item)
        elif r["kind"] == "decision":
            sections["decisions"].append(item)
        elif r["kind"] == "requirement":
            sections["requirements"].append(item)
        elif r["kind"] == "reminder":
            sections["reminders"].append(item)
        else:
            sections["changes"].append(item)

    def by_priority(items):
        return sorted(items, key=lambda i: (PRIORITY_ORDER[i["priority"]], i["due_at"] or "9999"))
    titles = {
        "attention": "Needs attention", "decisions": "Rules & decisions",
        "requirements": "Open requirements", "reminders": "Reminders", "changes": "Recent changes",
    }
    out = []
    for key, items in sections.items():
        if key != "changes":
            items = by_priority(items)
        if items:
            out.append({"key": key, "title": titles[key], "total": len(items), "items": items[:per_section]})
    return out


async def summary(conn: AsyncConnection, caller: Caller) -> list[dict]:
    """The overview's numbers, one row per project plus one for global
    entries (slug None): what is open, what is due or triggered, and how
    much changed this week."""
    caller.require("read")
    params: dict = {"soon": DUE_SOON_DAYS}
    vis = " AND ".join(_visibility(caller, params))
    rows = (await conn.execute(text(f"""
        SELECT p.slug, p.name,
               count(*) FILTER (WHERE e.kind = 'requirement' AND e.status IN ('open', 'in_progress')) AS requirements,
               count(*) FILTER (WHERE e.kind = 'requirement' AND e.status IN ('open', 'in_progress')
                                  AND e.priority = 'high') AS requirements_high,
               count(*) FILTER (WHERE e.kind = 'reminder' AND e.status IN ('open', 'snoozed')) AS reminders,
               count(*) FILTER (WHERE e.status IN ('open', 'in_progress') AND e.due_at < now()) AS overdue,
               count(*) FILTER (WHERE e.status IN ('open', 'in_progress', 'snoozed')
                                  AND e.due_at BETWEEN now() AND now() + make_interval(days => :soon)) AS due_soon,
               count(*) FILTER (WHERE e.triggered_at IS NOT NULL
                                  AND e.status IN ('open', 'in_progress', 'snoozed')) AS triggered,
               count(*) FILTER (WHERE e.kind = 'decision' AND e.status = 'active') AS decisions,
               count(*) FILTER (WHERE e.kind = 'change' AND e.created_at > now() - interval '7 days') AS changes_week,
               max(e.updated_at) AS last_activity
          FROM entries e LEFT JOIN projects p ON p.id = e.project_id
         WHERE {vis} AND e.archived_at IS NULL
         GROUP BY p.slug, p.name
         ORDER BY p.slug NULLS LAST
    """), params)).mappings().all()
    return [{**dict(r), "last_activity": _iso(r["last_activity"])} for r in rows]


async def counts(conn: AsyncConnection, caller: Caller, project: str | None = None) -> dict:
    """Per-kind counts for the UI's tabs, with the same visibility rules."""
    caller.require("read")
    params: dict = {}
    where = _visibility(caller, params) + ["e.archived_at IS NULL"]
    if project == "global":
        where.append("e.project_id IS NULL")
    elif project:
        p = await resolve_project(conn, caller, project)
        where.append("(e.project_id = :pid OR (e.project_id IS NULL AND e.group_id = :pgid))")
        params.update(pid=p["id"], pgid=p["group_id"])
    rows = (await conn.execute(text(f"""
        SELECT e.kind::text AS kind, e.status, count(*) AS n FROM entries e
         WHERE {' AND '.join(where)} GROUP BY 1, 2
    """), params)).mappings().all()
    out = {k: {"total": 0, "open": 0} for k in INITIAL_STATUS}
    for r in rows:
        out[r["kind"]]["total"] += r["n"]
        if r["status"] in OPEN_STATUSES.get(r["kind"], ()):
            out[r["kind"]]["open"] += r["n"]
    return out
