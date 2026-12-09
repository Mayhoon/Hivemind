"""Commits: reported by clients, never fetched.

The server holds no repository, no credential and no copy (decision of
9 Dec 2026, replacing the spec's mirror). A pre-push hook, or any client
with a write token, reports the commits it pushes with their changed files.
A project is a name; it may span several repositories or none.

Linking rules, strongest first, as in the spec:

1. Explicit: record_change(commits=[...]) or a link made in the web UI
   (source manual). Short SHAs are accepted and are completed to the full SHA
   once that commit is reported.
2. Commit message tag: `mm:<short id>` links that entry (source auto). The
   older `hm:` (from when this was Hivemind) works too: it is in pushed history.
3. Path trigger: a new commit touching a file an open reminder or requirement
   watches links the commit and sets the entry's triggered_at, so the next
   briefing shows it first. A commit that names the entry with a tag does
   not trigger it: its author already knows.
4. Suggestion only: a change entry without commits, and a commit within two
   hours whose files match the entry's paths. Offered, never linked silently.

Rules 2 and 3 run only for commits the server has not seen, so reporting the
same push twice changes nothing.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Iterable

import pathspec
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .entries import COLS, FROM, _default_project, _iso, _load, _visibility, resolve_project, short_id
from .errors import InvalidArgument, NotFound
from .model import Caller, to_utc

MAX_COMMITS = 1000
MAX_FILES = 2000
MAX_MESSAGE = 20_000
SUGGEST_WINDOW = timedelta(hours=2)

_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SHORT_SHA = re.compile(r"[0-9a-f]{7,64}")
_TAG = re.compile(r"(?<![\w-])(?:mm|hm):([0-9a-fA-F]{6,32})\b")

# What the hook sends: `git log --format=GIT_FORMAT --name-only <range>`.
# \x1e starts a commit, \x1f separates its fields; neither appears in text a
# person types, so messages need no escaping. The file list follows the last
# separator, one per line.
GIT_FORMAT = "%x1e%H%x1f%an%x1f%aI%x1f%B%x1f"


def parse_git_log(raw: str) -> list[dict]:
    out = []
    for rec in raw.split("\x1e"):
        if not rec.strip():
            continue
        parts = rec.split("\x1f")
        if len(parts) != 5:
            raise InvalidArgument("not in the hook's git log format (see GET /hooks/pre-push)")
        sha, author, date, message, rest = parts
        out.append({"sha": sha.strip(), "author": author.strip(), "committed_at": date.strip(),
                    "message": message.strip(), "files": [f for f in rest.splitlines() if f.strip()]})
    return out


def _clean_file(f: str) -> str:
    f = f.strip().replace("\\", "/")
    while f.startswith("./"):
        f = f[2:]
    return f


def _check_commit(c: dict) -> dict:
    sha = str(c.get("sha", "")).strip().lower()
    if not _FULL_SHA.fullmatch(sha):
        raise InvalidArgument(f"not a full commit sha: {sha[:70]!r}")
    when = to_utc(c.get("committed_at"))
    if when is None:
        raise InvalidArgument(f"commit {sha[:10]} has no committed_at")
    files = [f for f in (_clean_file(x) for x in c.get("files") or []) if f][:MAX_FILES]
    return {"sha": sha, "author": str(c.get("author") or "")[:200], "committed_at": when,
            "message": str(c.get("message") or "")[:MAX_MESSAGE], "files": files}


async def _project(conn, caller: Caller, project: str | None):
    proj = await resolve_project(conn, caller, project) if project else await _default_project(conn, caller)
    if proj is None:
        raise InvalidArgument("pass project: the repository's folder name in lower case (list_projects shows them; create_project adds a missing one)")
    return proj


async def report_commits(
    conn: AsyncConnection,
    caller: Caller,
    commits: Iterable[dict],
    *,
    project: str | None = None,
    repo: str = "",
    branch: str | None = None,
) -> dict:
    """Store pushed commits and apply the linking rules to the new ones."""
    caller.require("write")
    proj = await _project(conn, caller, project)
    commits = [_check_commit(c) for c in commits]
    if len(commits) > MAX_COMMITS:
        raise InvalidArgument(f"at most {MAX_COMMITS} commits per report; send the rest in another")
    repo = (repo or "").strip()[:200]
    branch = (branch or "").strip().removeprefix("refs/heads/")[:200] or None

    new = []
    for c in commits:
        inserted = (await conn.execute(text("""
            INSERT INTO commits (project_id, sha, author, committed_at, message, files, repo, branch, reported_by)
            VALUES (:p, :sha, :author, :at, :msg, CAST(:files AS text[]), :repo, :branch, :by)
            ON CONFLICT (project_id, sha) DO NOTHING RETURNING sha
        """), {"p": proj["id"], "sha": c["sha"], "author": c["author"], "at": c["committed_at"],
               "msg": c["message"], "files": c["files"], "repo": repo, "branch": branch,
               "by": caller.client_id})).scalar()
        if inserted:
            new.append(c)

    linked, triggered, unresolved = [], [], []
    for c in new:
        await _complete_short_shas(conn, proj, c["sha"])
        tagged = set()
        for key in dict.fromkeys(m.lower() for m in _TAG.findall(c["message"])):
            try:
                row = await _load(conn, caller, key)
            except (NotFound, InvalidArgument):
                unresolved.append({"sha": c["sha"][:10], "tag": f"mm:{key}"})
                continue
            tagged.add(row["id"])
            await _link(conn, row["id"], c["sha"], "auto")
            linked.append({"entry": short_id(row["id"]), "title": row["title"], "sha": c["sha"][:10]})
        for t in await _triggers(conn, caller, proj, c, skip=tagged):
            triggered.append(t)

    return {"project": proj["slug"], "received": len(commits), "new": len(new),
            "linked": linked, "triggered": triggered, "unresolved_tags": unresolved}


async def _link(conn, entry_id, sha: str, source: str, trigger_path: str | None = None) -> None:
    await conn.execute(text("""
        INSERT INTO entry_commits (entry_id, sha, source, trigger_path) VALUES (:e, :s, :src, :tp)
        ON CONFLICT (entry_id, sha) DO UPDATE
           SET trigger_path = COALESCE(entry_commits.trigger_path, EXCLUDED.trigger_path)
    """), {"e": entry_id, "s": sha, "src": source, "tp": trigger_path})


_IN_PROJECT = "(e.project_id = :pid OR (e.project_id IS NULL AND e.group_id = :pgid))"


async def _complete_short_shas(conn, proj, full: str) -> None:
    """record_change usually gets the short SHA an agent saw in its terminal.
    Once the full commit is reported, store the full SHA, so the link joins
    the commit's message and files."""
    p = {"full": full, "pid": proj["id"], "pgid": proj["group_id"]}
    match = f"""ec.entry_id = e.id AND ec.sha <> :full AND :full LIKE ec.sha || '%'
               AND length(ec.sha) >= 7 AND {_IN_PROJECT}"""
    await conn.execute(text(f"""
        DELETE FROM entry_commits ec USING entries e WHERE {match}
           AND EXISTS (SELECT 1 FROM entry_commits x WHERE x.entry_id = ec.entry_id AND x.sha = :full)
    """), p)
    await conn.execute(text(f"UPDATE entry_commits ec SET sha = :full FROM entries e WHERE {match}"), p)


async def _triggers(conn, caller: Caller, proj, commit: dict, *, skip: set) -> list[dict]:
    if not commit["files"]:
        return []
    params: dict = {"pid": proj["id"], "pgid": proj["group_id"]}
    where = _visibility(caller, params) + [_IN_PROJECT, "e.archived_at IS NULL", "cardinality(e.paths) > 0", """(
        (e.kind = 'requirement' AND e.status IN ('open', 'in_progress')) OR
        (e.kind = 'reminder'    AND e.status IN ('open', 'snoozed')))"""]
    # Only entries older than the commit: reporting old history (a backfill,
    # a long-lived branch) must not trigger reminders written after it. The
    # first backfill of Mímir's own history did exactly that.
    where.append("e.created_at < :at")
    params["at"] = commit["committed_at"]
    rows = (await conn.execute(text(f"""
        SELECT e.id, e.title, e.kind::text AS kind, e.paths FROM entries e WHERE {' AND '.join(where)}
    """), params)).mappings().all()
    out = []
    for r in rows:
        if r["id"] in skip:
            continue
        spec = pathspec.PathSpec.from_lines("gitignore", list(r["paths"]))
        hit = next((f for f in commit["files"] if spec.match_file(f)), None)
        if hit is None:
            continue
        await _link(conn, r["id"], commit["sha"], "auto", trigger_path=hit)
        # Not an edit: no version bump, no history row. Any later edit or
        # status change by anyone clears it (entries._bump).
        await conn.execute(text("UPDATE entries SET triggered_at = now() WHERE id = :i"), {"i": r["id"]})
        out.append({"entry": short_id(r["id"]), "kind": r["kind"], "title": r["title"],
                    "sha": commit["sha"][:10], "path": hit})
    return out


async def link_commit(conn: AsyncConnection, caller: Caller, entry_id: str, sha: str) -> dict:
    """Rule 1 from the web UI or an agent: link a commit by hand."""
    caller.require("write")
    row = await _load(conn, caller, entry_id)
    sha = await resolve_sha(conn, row["project_id"], sha)
    await _link(conn, row["id"], sha, "manual")
    return {"entry": short_id(row["id"]), "sha": sha[:10]}


async def resolve_sha(conn, project_id, sha: str) -> str:
    """A short SHA becomes the full one when exactly one reported commit of
    the project starts with it; otherwise it is kept as given."""
    sha = (sha or "").strip().lower()
    if not _SHORT_SHA.fullmatch(sha):
        raise InvalidArgument(f"not a commit sha: {sha[:70]!r}")
    if project_id is None or _FULL_SHA.fullmatch(sha):
        return sha
    rows = (await conn.execute(text("SELECT sha FROM commits WHERE project_id = :p AND sha LIKE :k LIMIT 2"),
                               {"p": project_id, "k": sha + "%"})).scalars().all()
    return rows[0] if len(rows) == 1 else sha


def _commit_dict(r, *, files: int = 30) -> dict:
    fs = list(r["files"] or [])
    msg = r["message"] or ""
    d = {"sha": r["sha"][:10], "full_sha": r["sha"], "subject": msg.split("\n", 1)[0][:200],
         "author": r["author"], "committed_at": _iso(r["committed_at"]), "repo": r["repo"] or None,
         "branch": r["branch"], "files": fs[:files]}
    if len(fs) > files:
        d["files_more"] = len(fs) - files
    return d


async def recent_commits(
    conn: AsyncConnection,
    caller: Caller,
    project: str | None = None,
    *,
    since=None,
    path: str | None = None,
    unlinked_only: bool = False,
    limit: int = 30,
) -> list[dict]:
    """Reported commits, newest first, each with the entries it is linked to.
    unlinked_only leaves out commits already attached to a change entry, so
    an agent finds what it pushed and has not recorded yet."""
    caller.require("read")
    proj = await _project(conn, caller, project)
    limit = max(1, min(int(limit), 200))
    params: dict = {"p": proj["id"], "since": to_utc(since)}
    where = ["c.project_id = :p"]
    if params["since"] is not None:
        where.append("c.committed_at >= :since")
    if unlinked_only:
        where.append("""NOT EXISTS (SELECT 1 FROM entry_commits ec JOIN entries e ON e.id = ec.entry_id
                         WHERE ec.sha = c.sha AND e.kind = 'change' AND e.deleted_at IS NULL)""")
    rows = (await conn.execute(text(f"""
        SELECT c.*, cl.name AS reporter FROM commits c LEFT JOIN clients cl ON cl.id = c.reported_by
         WHERE {' AND '.join(where)} ORDER BY c.committed_at DESC LIMIT :n
    """), {**params, "n": 1000 if path else limit})).mappings().all()
    if path:
        spec = pathspec.PathSpec.from_lines("gitignore", [_clean_file(path)])
        rows = [r for r in rows if any(spec.match_file(f) for f in r["files"])][:limit]
    if not rows:
        return []
    lp: dict = {"shas": [r["sha"] for r in rows]}
    vis = " AND ".join(_visibility(caller, lp))
    links = (await conn.execute(text(f"""
        SELECT ec.sha, ec.source, ec.trigger_path, e.id, e.title, e.kind::text AS kind, e.status
          FROM entry_commits ec JOIN entries e ON e.id = ec.entry_id
         WHERE ec.sha = ANY(:shas) AND {vis}
    """), lp)).mappings().all()
    by_sha: dict = {}
    for l in links:
        d = {"id": short_id(l["id"]), "kind": l["kind"], "title": l["title"], "status": l["status"],
             "source": l["source"]}
        if l["trigger_path"]:
            d["triggered_by"] = l["trigger_path"]
        by_sha.setdefault(l["sha"], []).append(d)
    return [{**_commit_dict(r), "reported_by": r["reporter"], "entries": by_sha.get(r["sha"], [])} for r in rows]


async def suggestions(conn: AsyncConnection, caller: Caller, row) -> list[dict]:
    """Rule 4: for a change entry with paths and no commits, reported commits
    within two hours of it whose files match its paths and that no change
    claims yet. Offered for one-click linking; never linked here."""
    if row["kind"] != "change" or not row["paths"] or row["project_id"] is None:
        return []
    has = (await conn.execute(text("SELECT 1 FROM entry_commits WHERE entry_id = :i LIMIT 1"),
                              {"i": row["id"]})).first()
    if has:
        return []
    rows = (await conn.execute(text("""
        SELECT c.* FROM commits c
         WHERE c.project_id = :p AND c.committed_at BETWEEN :a AND :b
           AND NOT EXISTS (SELECT 1 FROM entry_commits ec JOIN entries e ON e.id = ec.entry_id
                            WHERE ec.sha = c.sha AND e.kind = 'change')
           AND NOT EXISTS (SELECT 1 FROM dismissed_suggestions d WHERE d.entry_id = :i AND d.sha = c.sha)
         ORDER BY abs(extract(epoch FROM c.committed_at - :t)) LIMIT 50
    """), {"p": row["project_id"], "i": row["id"], "a": row["created_at"] - SUGGEST_WINDOW,
           "b": row["created_at"] + SUGGEST_WINDOW, "t": row["created_at"]})).mappings().all()
    spec = pathspec.PathSpec.from_lines("gitignore", list(row["paths"]))
    out = []
    for r in rows:
        hits = [f for f in r["files"] if spec.match_file(f)]
        if hits:
            out.append({**_commit_dict(r, files=5), "matching_files": hits[:5]})
    return out[:5]


async def dismiss_suggestion(conn: AsyncConnection, caller: Caller, entry_id: str, sha: str) -> None:
    caller.require("write")
    row = await _load(conn, caller, entry_id)
    await conn.execute(text("""
        INSERT INTO dismissed_suggestions (entry_id, sha, dismissed_by) VALUES (:e, :s, :c)
        ON CONFLICT DO NOTHING
    """), {"e": row["id"], "s": (sha or "").strip().lower(), "c": caller.client_id})


async def open_suggestions(conn: AsyncConnection, caller: Caller, project: str, days: int = 30) -> list[dict]:
    """Rule 4 across a project, for the Commits screen: recent change entries
    with paths and no commits, each with the commits offered to it."""
    caller.require("read")
    proj = await resolve_project(conn, caller, project)
    params: dict = {"p": proj["id"], "days": days}
    vis = " AND ".join(_visibility(caller, params))
    rows = (await conn.execute(text(f"""
        SELECT {COLS} FROM {FROM}
         WHERE e.project_id = :p AND e.kind = 'change' AND cardinality(e.paths) > 0 AND {vis}
           AND e.archived_at IS NULL AND e.created_at > now() - make_interval(days => :days)
           AND NOT EXISTS (SELECT 1 FROM entry_commits ec WHERE ec.entry_id = e.id)
         ORDER BY e.created_at DESC LIMIT 50
    """), params)).mappings().all()
    out = []
    for r in rows:
        if s := await suggestions(conn, caller, r):
            out.append({"entry": {"id": short_id(r["id"]), "title": r["title"], "author": r["author"],
                                  "created_at": _iso(r["created_at"]), "paths": list(r["paths"])},
                        "commits": s})
    return out


async def trigger_details(conn: AsyncConnection, entry_ids: list) -> dict:
    """For the briefing: the latest commit that triggered each entry, and the file."""
    if not entry_ids:
        return {}
    rows = (await conn.execute(text("""
        SELECT DISTINCT ON (ec.entry_id) ec.entry_id, ec.sha, ec.trigger_path, c.message, c.author
          FROM entry_commits ec
          JOIN entries e ON e.id = ec.entry_id
          -- A global entry has no project; the commit that triggered it has one.
          LEFT JOIN LATERAL (SELECT message, committed_at, author, files FROM commits
                              WHERE commits.sha = ec.sha LIMIT 1) c ON true
         WHERE ec.entry_id = ANY(:ids) AND ec.trigger_path IS NOT NULL
         ORDER BY ec.entry_id, ec.linked_at DESC
    """), {"ids": entry_ids})).mappings().all()
    return {r["entry_id"]: r for r in rows}
