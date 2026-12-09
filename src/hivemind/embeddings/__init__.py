"""Semantic search plumbing: the configured provider, its health, and the
background worker that keeps the embeddings table current.

Search asks `current()` for a query vector. Anything short of a healthy
provider answers None, and search goes keyword-only with semantic: false.
A query never waits on a provider the worker already knows to be down, and
never longer than QUERY_TIMEOUT on one that just went down.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .providers import MAX_CHARS, EmbedConfig, Provider, ProviderError, build_provider, config_from_env
from .schema import CONTENT_SQL, DIMS_SQL, DROP_SQL, HASH_SQL, create_sql

log = logging.getLogger("hivemind.embeddings")

QUERY_TIMEOUT = 5.0
BATCH = 16
IDLE_SECONDS = 2.0
MAX_BACKOFF = 60.0

__all__ = ["Semantic", "configure", "current", "reset", "vector_literal", "run_worker", "embed_pending",
           "ensure_table", "pending_count", "EmbedConfig", "Provider", "ProviderError", "config_from_env"]


def vector_literal(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


@dataclass
class Semantic:
    cfg: EmbedConfig
    provider: Provider
    state: str = "starting"          # starting | ok | down
    error: str | None = None
    changed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_ok_at: datetime | None = None

    @property
    def model(self) -> str:
        return self.provider.model_name

    @property
    def dims(self) -> int:
        return self.provider.dims

    def mark_ok(self) -> None:
        if self.state != "ok":
            log.info("embeddings: %s is available", self.model)
            self.changed_at = datetime.now(timezone.utc)
        self.state, self.error = "ok", None
        self.last_ok_at = datetime.now(timezone.utc)

    def mark_down(self, error: str) -> None:
        if self.state != "down" or self.error != error:
            log.warning("embeddings: keyword-only search: %s", error)
            self.changed_at = datetime.now(timezone.utc)
        self.state, self.error = "down", error

    async def embed_query(self, query: str) -> list[float] | None:
        if self.state != "ok":
            return None
        try:
            vecs = await asyncio.wait_for(self.provider.embed([self.cfg.query_prefix + query[:MAX_CHARS]]),
                                          QUERY_TIMEOUT)
        except (ProviderError, TimeoutError) as e:
            self.mark_down(str(e) or "query embedding timed out")
            return None
        return vecs[0]

    def describe(self) -> dict:
        return {"provider": self.cfg.provider, "model": self.model, "dims": self.dims, "state": self.state,
                "error": self.error, "last_ok_at": self.last_ok_at.isoformat(timespec="seconds")
                if self.last_ok_at else None}


_current: Semantic | None = None


def configure(cfg: EmbedConfig, provider: Provider | None = None) -> Semantic | None:
    """Set the process-wide provider. Tests pass their own provider."""
    global _current
    provider = provider if provider is not None else build_provider(cfg)
    _current = Semantic(cfg, provider) if provider is not None else None
    return _current


def current() -> Semantic | None:
    return _current


def reset() -> None:
    global _current
    _current = None


# ---- the worker -------------------------------------------------------------

async def ensure_table(conn: AsyncConnection, dims: int) -> bool:
    """Rebuild the embeddings table if its vector size is not EMBED_DIMS.
    Returns True when it rebuilt. This is the spec's re-embed job: entries
    are untouched, and the worker fills the new table."""
    have = (await conn.execute(text(DIMS_SQL))).scalar()
    if have == dims:
        return False
    log.warning("embeddings: table has %s dimensions, EMBED_DIMS is %s: rebuilding and re-embedding", have, dims)
    await conn.execute(text(DROP_SQL))
    for stmt in create_sql(dims):
        await conn.execute(text(stmt))
    return True


_STALE = f"""
    FROM entries e LEFT JOIN embeddings em ON em.entry_id = e.id
   WHERE e.deleted_at IS NULL
     AND (em.entry_id IS NULL OR em.model <> :model OR em.content_hash <> {HASH_SQL})
"""


async def pending_count(conn: AsyncConnection, model: str) -> int:
    return (await conn.execute(text(f"SELECT count(*) {_STALE}"), {"model": model})).scalar_one()


async def embed_pending(engine: AsyncEngine, sem: Semantic, batch: int = BATCH) -> int:
    """Embed one batch of missing or outdated rows. Reads and writes in two
    short transactions, so no transaction stays open while the model runs.
    An entry edited in between is stored with its old hash and picked up
    again on the next pass."""
    async with engine.connect() as conn:
        rows = (await conn.execute(text(f"""
            SELECT e.id, {CONTENT_SQL} AS content, {HASH_SQL} AS hash {_STALE}
             ORDER BY e.updated_at DESC LIMIT :n
        """), {"model": sem.model, "n": batch})).mappings().all()
    if not rows:
        return 0
    vecs = await sem.provider.embed([r["content"][:MAX_CHARS] for r in rows])
    async with engine.begin() as conn:
        for r, v in zip(rows, vecs):
            # INSERT ... SELECT: an entry hard-deleted meanwhile is skipped, not an FK error.
            await conn.execute(text("""
                INSERT INTO embeddings (entry_id, model, embedding, content_hash)
                SELECT id, :model, CAST(:v AS vector), :hash FROM entries WHERE id = :id
                ON CONFLICT (entry_id) DO UPDATE
                   SET model = EXCLUDED.model, embedding = EXCLUDED.embedding,
                       content_hash = EXCLUDED.content_hash, embedded_at = now()
            """), {"id": r["id"], "model": sem.model, "v": vector_literal(v), "hash": r["hash"]})
    return len(rows)


async def run_worker(engine: AsyncEngine, sem: Semantic, stop: asyncio.Event) -> None:
    """Keep embeddings current until `stop` is set. Never raises: a provider
    that is down only backs the worker off and keeps search keyword-only."""
    try:
        async with engine.begin() as conn:
            await ensure_table(conn, sem.dims)
    except Exception as e:
        sem.mark_down(f"cannot prepare the embeddings table: {e}")
        log.exception("embeddings: table check failed")
        return
    backoff = IDLE_SECONDS
    while not stop.is_set():
        wait = IDLE_SECONDS
        try:
            if sem.state != "ok":
                await sem.provider.embed(["dimension check"])   # raises on a wrong size
                sem.mark_ok()
            n = await embed_pending(engine, sem)
            sem.mark_ok()
            backoff = IDLE_SECONDS
            if n == BATCH:
                wait = 0
        except ProviderError as e:
            sem.mark_down(str(e))
            wait, backoff = backoff, min(backoff * 2, MAX_BACKOFF)
        except Exception as e:   # a bug or the database; keep the server up
            log.exception("embeddings: worker pass failed")
            sem.mark_down(f"worker error: {type(e).__name__}: {e}")
            wait, backoff = backoff, min(backoff * 2, MAX_BACKOFF)
        if wait:
            try:
                await asyncio.wait_for(stop.wait(), wait)
            except TimeoutError:
                pass
        else:
            await asyncio.sleep(0)
