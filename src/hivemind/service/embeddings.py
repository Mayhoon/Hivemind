"""Embeddings: providers, the background worker that keeps them current, and
the semantic side of search.

Writing an entry never waits for an embedding. The worker picks up entries whose
embedding is missing or older than the entry, embeds them in batches and stores
the vectors. If the provider is down, search falls back to keywords only.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from ..config import Settings
from ..db import embeddings, entries

log = logging.getLogger("hivemind.embeddings")

MAX_TEXT_CHARS = 8000
HNSW_MAX_DIMS = 2000  # pgvector's limit for an HNSW index on the vector type


def embeddings_ddl(dims: int) -> list[str]:
    """SQL that creates the embeddings table for vectors of ``dims`` dimensions."""
    if dims < 1 or dims > 16000:
        raise ValueError(f"unsupported embedding size {dims}")
    statements = [
        f"""
        CREATE TABLE embeddings (
            entry_id      uuid PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
            model         text NOT NULL,
            content_hash  text NOT NULL,
            embedded_at   timestamptz NOT NULL DEFAULT now(),
            embedding     vector({dims}) NOT NULL
        )
        """
    ]
    if dims <= HNSW_MAX_DIMS:
        statements.append("CREATE INDEX embeddings_hnsw_idx ON embeddings USING hnsw (embedding vector_cosine_ops)")
    return statements


def entry_text(kind: str, title: str, tags: list[str], body: str) -> str:
    parts = [f"[{kind}] {title}"]
    if tags:
        parts.append("Tags: " + ", ".join(tags))
    if body and body.strip():
        parts.append(body.strip())
    return "\n\n".join(parts)[:MAX_TEXT_CHARS]


def content_hash(model: str, text_: str) -> str:
    return hashlib.sha256(f"{model}\n{text_}".encode()).hexdigest()


# ---- providers --------------------------------------------------------------------


class EmbeddingProvider(ABC):
    name = "base"

    def __init__(self, model: str, dims: int, query_prefix: str = ""):
        self.model = model
        self.dims = dims
        self.query_prefix = query_prefix

    async def prepare(self) -> None:  # noqa: B027 - optional hook, no-op by default
        """Make the model available (e.g. download it). Called once by the worker."""

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, query: str) -> list[float]:
        return (await self.embed([self.query_prefix + query]))[0]

    async def aclose(self) -> None:  # noqa: B027 - optional hook, no-op by default
        pass


class OllamaProvider(EmbeddingProvider):
    name = "ollama"

    def __init__(self, base_url: str, model: str, dims: int, query_prefix: str = "", timeout: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(model, dims, query_prefix)
        self.client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport)

    async def prepare(self) -> None:
        tags = (await self.client.get("/api/tags")).raise_for_status().json()
        names = {m.get("name") for m in tags.get("models", [])} | {m.get("model") for m in tags.get("models", [])}
        wanted = {self.model, f"{self.model}:latest"}
        if names & wanted:
            return
        log.info("Pulling embedding model %s into Ollama (first start only)…", self.model)
        response = await self.client.post("/api/pull", json={"model": self.model, "stream": False}, timeout=1800)
        response.raise_for_status()
        log.info("Model %s is ready.", self.model)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        response = await self.client.post("/api/embed", json={"model": self.model, "input": texts})
        response.raise_for_status()
        return response.json()["embeddings"]

    async def aclose(self) -> None:
        await self.client.aclose()


class OpenAICompatibleProvider(EmbeddingProvider):
    name = "openai_compatible"

    def __init__(self, base_url: str, model: str, dims: int, api_key: str = "", query_prefix: str = "",
                 timeout: float = 60.0, transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(model, dims, query_prefix)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.client = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout,
                                        transport=transport)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        response = await self.client.post("/embeddings", json={"model": self.model, "input": texts})
        response.raise_for_status()
        data = sorted(response.json()["data"], key=lambda d: d["index"])
        return [d["embedding"] for d in data]

    async def aclose(self) -> None:
        await self.client.aclose()


class SentenceTransformersProvider(EmbeddingProvider):
    """Runs the model inside the server process. Needs the 'local' extra."""

    name = "sentence_transformers"

    def __init__(self, model: str, dims: int, query_prefix: str = ""):
        super().__init__(model, dims, query_prefix)
        self._model = None

    async def prepare(self) -> None:
        def load():
            from sentence_transformers import SentenceTransformer  # optional dependency

            return SentenceTransformer(self.model)

        self._model = await asyncio.to_thread(load)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self._model is None:
            await self.prepare()
        vectors = await asyncio.to_thread(self._model.encode, texts, normalize_embeddings=True)
        return [list(map(float, v)) for v in vectors]


def make_provider(settings: Settings) -> EmbeddingProvider | None:
    kind = settings.embed_provider.strip().lower()
    common = {"model": settings.embed_model, "dims": settings.embed_dims, "query_prefix": settings.query_prefix}
    if kind in ("", "none", "off"):
        return None
    if kind == "ollama":
        return OllamaProvider(settings.embed_base_url, timeout=settings.embed_timeout_seconds, **common)
    if kind == "openai_compatible":
        return OpenAICompatibleProvider(settings.embed_base_url, api_key=settings.embed_api_key,
                                        timeout=settings.embed_timeout_seconds, **common)
    if kind == "sentence_transformers":
        return SentenceTransformersProvider(**common)
    raise ValueError(f"unknown EMBED_PROVIDER '{settings.embed_provider}'")


# ---- index state shared by worker and search -------------------------------------


@dataclass
class SemanticIndex:
    """What search needs to know about embeddings right now."""

    provider: EmbeddingProvider | None
    min_similarity: float = 0.45
    ready: bool = False
    last_error: str | None = None
    table_dims: int | None = None
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return self.provider is not None and self.ready

    def status(self) -> dict[str, Any]:
        if self.provider is None:
            return {"enabled": False}
        return {
            "enabled": True,
            "provider": self.provider.name,
            "model": self.provider.model,
            "ready": self.ready,
            "table_dims": self.table_dims,
            "last_error": self.last_error,
            **self.stats,
        }


async def table_dims(engine: AsyncEngine) -> int | None:
    async with engine.connect() as conn:
        return await conn.scalar(
            text(
                "SELECT atttypmod FROM pg_attribute "
                "WHERE attrelid = 'embeddings'::regclass AND attname = 'embedding'"
            )
        )


async def pending_count(engine: AsyncEngine, model: str) -> int:
    async with engine.connect() as conn:
        return await conn.scalar(
            select(func.count())
            .select_from(entries.outerjoin(embeddings, embeddings.c.entry_id == entries.c.id))
            .where(_needs_embedding(model))
        )


def _needs_embedding(model: str):
    return and_(
        entries.c.deleted_at.is_(None),
        or_(
            embeddings.c.entry_id.is_(None),
            embeddings.c.embedded_at < entries.c.updated_at,
            embeddings.c.model != model,
        ),
    )


async def rebuild_table(engine: AsyncEngine, dims: int) -> None:
    """Drop all embeddings and recreate the table for a new vector size."""
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS embeddings"))
        for statement in embeddings_ddl(dims):
            await conn.execute(text(statement))


class EmbeddingWorker:
    def __init__(self, engine: AsyncEngine, index: SemanticIndex, batch_size: int = 16, interval: float = 5.0):
        self.engine = engine
        self.index = index
        self.batch_size = batch_size
        self.interval = interval
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self.index.provider is not None and self._task is None:
            self._task = asyncio.create_task(self.run(), name="hivemind-embedding-worker")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self.index.provider:
            await self.index.provider.aclose()

    async def setup(self) -> bool:
        """Prepare the provider and check its vector size against the table."""
        provider = self.index.provider
        assert provider is not None
        await provider.prepare()
        probe = await provider.embed(["dimension check"])
        dims = len(probe[0])
        self.index.table_dims = await table_dims(self.engine)
        if dims != self.index.table_dims:
            self.index.last_error = (
                f"model {provider.model} returns {dims}-dimensional vectors but the embeddings table holds "
                f"{self.index.table_dims}. Set EMBED_DIMS={dims} and run `hivemind embeddings rebuild`."
            )
            log.error(self.index.last_error)
            return False
        self.index.ready = True
        self.index.last_error = None
        log.info("Semantic search ready (%s, %s, %d dimensions).", provider.name, provider.model, dims)
        return True

    async def run_once(self) -> int:
        """Embed one batch. Returns how many entries were processed."""
        provider = self.index.provider
        assert provider is not None
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(
                        entries.c.id,
                        entries.c.kind,
                        entries.c.title,
                        entries.c.tags,
                        entries.c.body,
                        embeddings.c.content_hash,
                        embeddings.c.model,
                    )
                    .select_from(entries.outerjoin(embeddings, embeddings.c.entry_id == entries.c.id))
                    .where(_needs_embedding(provider.model))
                    .order_by(entries.c.updated_at)
                    .limit(self.batch_size)
                )
            ).all()
        if not rows:
            return 0
        texts, hashes = {}, {}
        unchanged = []
        for r in rows:
            t = entry_text(r.kind, r.title, list(r.tags), r.body)
            h = content_hash(provider.model, t)
            if r.content_hash == h and r.model == provider.model:
                unchanged.append(r.id)  # e.g. only the status changed: no new vector needed
            else:
                texts[r.id], hashes[r.id] = t, h
        vectors: dict[Any, list[float]] = {}
        if texts:
            ids = list(texts)
            result = await provider.embed([texts[i] for i in ids])
            if len(result) != len(ids):
                raise RuntimeError(f"provider returned {len(result)} vectors for {len(ids)} texts")
            vectors = dict(zip(ids, result, strict=True))
        async with self.engine.begin() as conn:
            if unchanged:
                await conn.execute(
                    embeddings.update().where(embeddings.c.entry_id.in_(unchanged)).values(embedded_at=func.now())
                )
            for entry_id, vector in vectors.items():
                stmt = insert(embeddings).values(
                    entry_id=entry_id,
                    model=provider.model,
                    content_hash=hashes[entry_id],
                    embedding=vector,
                    embedded_at=func.now(),
                )
                await conn.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[embeddings.c.entry_id],
                        set_={
                            "model": stmt.excluded.model,
                            "content_hash": stmt.excluded.content_hash,
                            "embedding": stmt.excluded.embedding,
                            "embedded_at": stmt.excluded.embedded_at,
                        },
                    )
                )
        self.index.stats["last_batch_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return len(rows)

    async def run(self) -> None:
        backoff = self.interval
        while not self.index.ready:
            try:
                if not await self.setup():
                    return  # wrong vector size: needs an operator, retrying won't help
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # provider not up yet, model downloading, etc.
                self.index.last_error = f"setup failed: {exc}"
                log.warning("Embedding provider not ready (%s); retrying in %.0fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
        backoff = self.interval
        while True:
            try:
                done = await self.run_once()
                self.index.last_error = None
                backoff = self.interval
                if done:
                    continue  # more may be waiting
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.index.last_error = f"embedding failed: {exc}"
                log.warning("Embedding batch failed (%s); retrying in %.0fs", exc, backoff)
                backoff = min(backoff * 2, 300)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=backoff)
            except TimeoutError:
                pass
