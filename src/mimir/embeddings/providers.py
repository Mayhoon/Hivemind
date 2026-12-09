"""Embedding providers. One small interface (spec, Search): model_name, dims
and embed(texts) -> list of vectors. Three ship: Ollama, sentence-transformers
and any OpenAI-compatible /embeddings API.

Providers raise ProviderError for anything that should switch search to
keyword-only, with a message a person can act on.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Protocol

import httpx

from .schema import DEFAULT_DIMS

MAX_CHARS = 8000   # per text; long bodies are cut, the title and tags come first


class ProviderError(Exception):
    pass


class Provider(Protocol):
    model_name: str
    dims: int

    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    async def aclose(self) -> None: ...


def _check(vectors, n: int, dims: int, model: str) -> list[list[float]]:
    if not isinstance(vectors, list) or len(vectors) != n:
        raise ProviderError(f"{model} returned {len(vectors) if isinstance(vectors, list) else 'no'} vectors for {n} texts")
    for v in vectors:
        if len(v) != dims:
            raise ProviderError(
                f"{model} returns {len(v)} dimensions but EMBED_DIMS is {dims}; set EMBED_DIMS={len(v)} "
                "(the embeddings table is rebuilt and re-embedded at the next start)")
    return [[float(x) for x in v] for v in vectors]


class _HTTPProvider:
    def __init__(self, base_url: str, model: str, dims: int, *, api_key: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.model_name = model
        self.dims = dims
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(base_url=self.base_url, headers=headers, timeout=timeout,
                                         transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, payload: dict) -> dict:
        try:
            r = await self._client.post(path, json=payload)
        except httpx.HTTPError as e:
            raise ProviderError(f"cannot reach {self.base_url}: {type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            detail = r.text[:300].strip()
            raise ProviderError(f"{self.base_url}{path} answered {r.status_code}: {detail}")
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError(f"{self.base_url}{path} did not return JSON") from e


class OllamaProvider(_HTTPProvider):
    """A local Ollama server: POST /api/embed with a batch of inputs."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            data = await self._post("/api/embed", {"model": self.model_name, "input": texts, "truncate": True})
        except ProviderError as e:
            if "not found" in str(e) and "model" in str(e):
                raise ProviderError(f"Ollama has no model {self.model_name}: run "
                                    f"`docker compose exec ollama ollama pull {self.model_name}`") from e
            raise
        return _check(data.get("embeddings"), len(texts), self.dims, self.model_name)


class OpenAICompatibleProvider(_HTTPProvider):
    """Any API with an OpenAI-style POST /embeddings."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        data = await self._post("/embeddings", {"model": self.model_name, "input": texts})
        items = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
        return _check([d.get("embedding") for d in items], len(texts), self.dims, self.model_name)


class SentenceTransformersProvider:
    """The model inside the server process. Needs the optional `local` extra
    (`uv sync --extra local`), which brings PyTorch; the model loads on first use."""

    def __init__(self, model: str, dims: int):
        self.model_name = model
        self.dims = dims
        self._model = None
        self._lock = asyncio.Lock()

    async def _load(self):
        async with self._lock:
            if self._model is None:
                try:
                    from sentence_transformers import SentenceTransformer
                except ImportError as e:
                    raise ProviderError("sentence-transformers is not installed: uv sync --extra local") from e
                try:
                    self._model = await asyncio.to_thread(SentenceTransformer, self.model_name)
                except Exception as e:   # download or load failure
                    raise ProviderError(f"cannot load {self.model_name}: {e}") from e
        return self._model

    async def embed(self, texts: list[str]) -> list[list[float]]:
        model = await self._load()
        try:
            vecs = await asyncio.to_thread(model.encode, texts, normalize_embeddings=True)
        except Exception as e:
            raise ProviderError(f"{self.model_name} failed: {e}") from e
        return _check([list(v) for v in vecs], len(texts), self.dims, self.model_name)

    async def aclose(self) -> None:
        self._model = None


@dataclass(frozen=True)
class EmbedConfig:
    provider: str          # ollama | sentence_transformers | openai_compatible | none
    model: str
    dims: int
    base_url: str | None
    api_key: str | None
    query_prefix: str
    min_similarity: float  # ask: a vector hit counts as an answer from here
    floor: float           # search: vector hits below this are dropped as noise

    @property
    def enabled(self) -> bool:
        return self.provider != "none"


# Qwen3-Embedding is trained with an instruction on the query side only;
# documents are embedded as they are. Other models get no prefix by default.
QWEN3_PREFIX = ("Instruct: Given a question or task about a software project, retrieve the notes, "
                "decisions and requirements that answer it\nQuery: ")


def config_from_env() -> EmbedConfig:
    provider = (os.environ.get("EMBED_PROVIDER") or "ollama").strip().lower().replace("-", "_")
    if provider not in ("ollama", "sentence_transformers", "openai_compatible", "none"):
        raise SystemExit(f"EMBED_PROVIDER={provider}: use ollama, sentence_transformers, openai_compatible or none")
    model = os.environ.get("EMBED_MODEL") or "qwen3-embedding:0.6b"
    prefix = os.environ.get("EMBED_QUERY_PREFIX")
    if prefix is None:
        prefix = QWEN3_PREFIX if "qwen3" in model.lower() else ""
    return EmbedConfig(
        provider=provider,
        model=model,
        dims=int(os.environ.get("EMBED_DIMS") or DEFAULT_DIMS),
        base_url=os.environ.get("EMBED_BASE_URL") or ("http://ollama:11434" if provider == "ollama" else None),
        api_key=os.environ.get("EMBED_API_KEY") or None,
        query_prefix=prefix.replace("\\n", "\n"),
        min_similarity=float(os.environ.get("EMBED_MIN_SIMILARITY") or 0.5),
        floor=float(os.environ.get("EMBED_SEARCH_FLOOR") or 0.3),
    )


def build_provider(cfg: EmbedConfig) -> Provider | None:
    if cfg.provider == "none":
        return None
    if cfg.provider == "sentence_transformers":
        return SentenceTransformersProvider(cfg.model, cfg.dims)
    if not cfg.base_url:
        raise SystemExit("EMBED_BASE_URL is required for EMBED_PROVIDER=openai_compatible")
    cls = OllamaProvider if cfg.provider == "ollama" else OpenAICompatibleProvider
    return cls(cfg.base_url, cfg.model, cfg.dims, api_key=cfg.api_key)
