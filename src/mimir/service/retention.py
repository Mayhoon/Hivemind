"""Trash and archive: what leaves the working set, and how it comes back.

Delete (web UI, admin only) is soft. A deleted entry is invisible everywhere
for 30 days and can be restored; then the maintenance job removes it for
good, with its links, history and commit links (all cascade).

Archive is not deletion. The nightly job (spec, Retention) archives:

- changes recorded more than ARCHIVE_AFTER_DAYS ago (default 180), unless
  they link to an open requirement, an open reminder or an active decision;
- requirements, reminders and decisions that are closed (done, rejected,
  superseded) and were last updated that long ago.

Archived entries leave briefings and default search; `ask` and
`include_archived` still reach them, and the web UI restores them. A
restored entry is kept out of the archive for another ARCHIVE_AFTER_DAYS
(retain_until), or the next run would archive it straight back.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .entries import COLS, FROM, entry_dict, short_id
from .errors import Forbidden, InvalidArgument, NotFound
from .model import Caller

TRASH_DAYS = 30


def archive_after_days() -> int:
    return max(1, int(os.environ.get("ARCHIVE_AFTER_DAYS") or 180))


def _admin(caller: Caller) -> None:
    if not caller.is_admin:
        raise Forbidden("only the web UI (admin scope) restores and empties the trash")


async def trash(conn: AsyncConnection, caller: Caller, project: str | None = None) -> list[dict]:
    """Deleted entries still inside their 30 days, newest deletion first."""
    _admin(caller)
    params: dict = {"days": TRASH_DAYS}
    where = ["e.deleted_at IS NOT NULL", "e.deleted_at > now() - make_interval(days => :days)"]
    if project == "global":
        where.append("e.project_id IS NULL")
    elif project:
        where.append("p.slug = :slug")
        params["slug"] = project
    rows = (await conn.execute(text(f"""
        SELECT {COLS} FROM {FROM} WHERE {' AND '.join(where)} ORDER BY e.deleted_at DESC LIMIT 200
    """), params)).mappings().all()
    now = datetime.now(timezone.utc)
    return [{**entry_dict(r, full=False), "deleted_at": r["deleted_at"].isoformat(timespec="seconds"),
             "days_left": max(0, TRASH_DAYS - (now - r["deleted_at"]).days)} for r in rows]


async def _find(conn, entry_id: str, where: str):
    key = str(entry_id).strip().lower().replace("-", "")
    rows = (await conn.execute(text(f"""
        SELECT e.id, e.title FROM entries e WHERE replace(e.id::text, '-', '') LIKE :k AND {where} LIMIT 2
    """), {"k": key + "%"})).mappings().all()
    if len(key) < 6 or not rows:
        raise NotFound(f"no entry '{entry_id}' here")
    if len(rows) > 1:
        raise InvalidArgument(f"'{entry_id}' matches several entries; give more of the id")
    return rows[0]


async def restore_deleted(conn: AsyncConnection, caller: Caller, entry_id: str) -> str:
    _admin(caller)
    row = await _find(conn, entry_id, "e.deleted_at IS NOT NULL")
    await conn.execute(text("UPDATE entries SET deleted_at = NULL WHERE id = :i"), {"i": row["id"]})
    return short_id(row["id"])


async def restore_archived(conn: AsyncConnection, caller: Caller, entry_id: str) -> str:
    _admin(caller)
    row = await _find(conn, entry_id, "e.archived_at IS NOT NULL AND e.deleted_at IS NULL")
    await conn.execute(text("""
        UPDATE entries SET archived_at = NULL, retain_until = now() + make_interval(days => :d) WHERE id = :i
    """), {"i": row["id"], "d": archive_after_days()})
    return short_id(row["id"])


async def purge_trash(conn: AsyncConnection) -> int:
    res = await conn.execute(text("""
        DELETE FROM entries WHERE deleted_at < now() - make_interval(days => :d)
    """), {"d": TRASH_DAYS})
    return res.rowcount or 0


async def archive_old(conn: AsyncConnection, days: int | None = None) -> int:
    days = days or archive_after_days()
    res = await conn.execute(text("""
        UPDATE entries e SET archived_at = now()
         WHERE e.archived_at IS NULL AND e.deleted_at IS NULL
           AND (e.retain_until IS NULL OR e.retain_until < now())
           AND (
                (e.kind = 'change' AND e.created_at < now() - make_interval(days => :d)
                 AND NOT EXISTS (
                     SELECT 1 FROM entry_links l JOIN entries o ON o.id = CASE WHEN l.from_id = e.id THEN l.to_id ELSE l.from_id END
                      WHERE (l.from_id = e.id OR l.to_id = e.id) AND o.deleted_at IS NULL AND (
                            (o.kind = 'requirement' AND o.status IN ('open', 'in_progress'))
                         OR (o.kind = 'reminder'    AND o.status IN ('open', 'snoozed'))
                         OR (o.kind = 'decision'    AND o.status = 'active'))))
             OR (e.kind <> 'change' AND e.status IN ('done', 'rejected', 'superseded')
                 AND e.updated_at < now() - make_interval(days => :d)))
    """), {"d": days})
    return res.rowcount or 0


async def run_maintenance(conn: AsyncConnection) -> dict:
    return {"purged": await purge_trash(conn), "archived": await archive_old(conn)}
