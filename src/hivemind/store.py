"""SQLite-backed memory store shared by the MCP server and the web UI.

One database file is the whole hivemind: every agent that runs the MCP server
and every browser tab on the UI read and write the same file. SQLite in WAL
mode lets several processes do that at once, which is why there is no daemon
in the middle.

Search is FTS5 over content and tags, ranked by bm25. Agent queries arrive as
loose natural language ("what did we decide about auth?"), so the query is
tokenised and OR-ed with prefix matching rather than passed to FTS5 raw — a raw
query with a hyphen or a quote in it is a syntax error, not a search.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

DEFAULT_DB = Path.home() / ".hivemind" / "memory.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    content     TEXT NOT NULL,
    project     TEXT NOT NULL DEFAULT '',
    tags        TEXT NOT NULL DEFAULT '',   -- space-separated, normalised
    agent       TEXT NOT NULL DEFAULT '',
    pinned      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_project ON memories(project);
CREATE INDEX IF NOT EXISTS memories_updated ON memories(updated_at);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, tags, content='memories', content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags)
        VALUES ('delete', old.id, old.content, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags)
        VALUES ('delete', old.id, old.content, old.tags);
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
END;
"""

_TAG_RE = re.compile(r"[^a-z0-9_\-./:]+")
_WORD_RE = re.compile(r"\w+", re.UNICODE)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalise_tags(tags: Iterable[str] | str | None) -> list[str]:
    """Lower-case, strip, de-duplicate. Spaces inside a tag become hyphens,
    because tags are stored space-separated."""
    if tags is None:
        return []
    if isinstance(tags, str):
        # "big decision, auth" means two tags; "auth api" means two as well.
        tags = tags.split(",") if "," in tags else tags.split()
    out: list[str] = []
    for t in tags:
        t = _TAG_RE.sub("-", t.strip().lower()).strip("-")
        if t and t not in out:
            out.append(t)
    return out


def fts_query(text: str) -> str | None:
    """Turn free text into a safe FTS5 expression: each word quoted and
    prefix-matched, OR-ed so partial overlap still ranks."""
    words = _WORD_RE.findall(text)
    if not words:
        return None
    return " OR ".join(f'"{w}"*' for w in words)


@dataclass
class Memory:
    id: int
    content: str
    project: str
    tags: list[str]
    agent: str
    pinned: bool
    created_at: str
    updated_at: str
    score: float | None = field(default=None)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Memory":
        keys = row.keys()
        return cls(
            id=row["id"],
            content=row["content"],
            project=row["project"],
            tags=row["tags"].split() if row["tags"] else [],
            agent=row["agent"],
            pinned=bool(row["pinned"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            score=row["score"] if "score" in keys else None,
        )

    def to_dict(self) -> dict:
        d = asdict(self)
        if d["score"] is None:
            del d["score"]
        return d


class MemoryStore:
    def __init__(self, path: str | os.PathLike | None = None):
        path = path or os.environ.get("HIVEMIND_DB") or DEFAULT_DB
        self.path = Path(path).expanduser()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # One connection per store, guarded by a lock: uvicorn and the MCP
        # runtime may call in from worker threads.
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=10000")
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---- writes -----------------------------------------------------------

    def add(
        self,
        content: str,
        tags: Iterable[str] | str | None = None,
        project: str = "",
        agent: str = "",
        pinned: bool = False,
    ) -> Memory:
        content = content.strip()
        if not content:
            raise ValueError("content must not be empty")
        now = _now()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO memories(content, project, tags, agent, pinned, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (content, project.strip(), " ".join(normalise_tags(tags)),
                 agent.strip(), int(pinned), now, now),
            )
            self._db.commit()
            return self.get(cur.lastrowid)  # type: ignore[arg-type]

    def update(
        self,
        memory_id: int,
        content: str | None = None,
        tags: Iterable[str] | str | None = None,
        project: str | None = None,
        pinned: bool | None = None,
    ) -> Memory:
        sets, args = [], []
        if content is not None:
            if not content.strip():
                raise ValueError("content must not be empty")
            sets.append("content=?"); args.append(content.strip())
        if tags is not None:
            sets.append("tags=?"); args.append(" ".join(normalise_tags(tags)))
        if project is not None:
            sets.append("project=?"); args.append(project.strip())
        if pinned is not None:
            sets.append("pinned=?"); args.append(int(pinned))
        with self._lock:
            if self.get(memory_id) is None:
                raise KeyError(memory_id)
            if sets:
                sets.append("updated_at=?"); args.append(_now())
                self._db.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id=?", (*args, memory_id))
                self._db.commit()
            return self.get(memory_id)  # type: ignore[return-value]

    def delete(self, memory_id: int) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM memories WHERE id=?", (memory_id,))
            self._db.commit()
            return cur.rowcount > 0

    # ---- reads ------------------------------------------------------------

    def get(self, memory_id: int) -> Memory | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return Memory.from_row(row) if row else None

    def search(
        self,
        query: str = "",
        tags: Iterable[str] | str | None = None,
        project: str | None = None,
        agent: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Memory], int]:
        """Return (page, total). With a query, results are ranked by relevance
        (pinned first); without one, pinned then most recently updated."""
        where, args = [], []
        match = fts_query(query) if query else None
        if match:
            where.append("memories_fts MATCH ?"); args.append(match)
        for t in normalise_tags(tags):
            # tags column is space-separated; pad both sides for a whole-word match
            where.append("(' ' || m.tags || ' ') LIKE ?"); args.append(f"% {t} %")
        if project is not None:
            where.append("m.project=?"); args.append(project)
        if agent:
            where.append("m.agent=?"); args.append(agent)
        frm = "memories m JOIN memories_fts ON memories_fts.rowid = m.id" if match else "memories m"
        cond = ("WHERE " + " AND ".join(where)) if where else ""
        score = "bm25(memories_fts, 1.0, 2.0)" if match else "NULL"
        order = "m.pinned DESC, score ASC" if match else "m.pinned DESC, m.updated_at DESC, m.id DESC"
        limit = max(1, min(int(limit), 500))
        with self._lock:
            total = self._db.execute(f"SELECT COUNT(*) FROM {frm} {cond}", args).fetchone()[0]
            rows = self._db.execute(
                f"SELECT m.*, {score} AS score FROM {frm} {cond} ORDER BY {order} LIMIT ? OFFSET ?",
                (*args, limit, max(0, int(offset))),
            ).fetchall()
        return [Memory.from_row(r) for r in rows], total

    def tags(self, project: str | None = None) -> list[dict]:
        sql, args = "SELECT tags FROM memories", []
        if project is not None:
            sql += " WHERE project=?"; args.append(project)
        counts: dict[str, int] = {}
        with self._lock:
            for (tags,) in self._db.execute(sql, args):
                for t in tags.split():
                    counts[t] = counts.get(t, 0) + 1
        return [{"tag": t, "count": c} for t, c in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]

    def projects(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT project, COUNT(*) AS n FROM memories GROUP BY project ORDER BY n DESC, project"
            ).fetchall()
        return [{"project": r["project"], "count": r["n"]} for r in rows]

    def agents(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT agent, COUNT(*) AS n FROM memories GROUP BY agent ORDER BY n DESC, agent"
            ).fetchall()
        return [{"agent": r["agent"], "count": r["n"]} for r in rows]

    def stats(self) -> dict:
        with self._lock:
            total, last = self._db.execute("SELECT COUNT(*), MAX(updated_at) FROM memories").fetchone()
        return {"total": total, "last_updated": last, "db": str(self.path)}
