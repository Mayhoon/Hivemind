"""A deterministic stand-in for a real embedding model.

Words are mapped to concepts (so synonyms and translations land together),
then hashed into a fixed-size vector. Good enough to test the plumbing and the
ranking logic without downloading a model.
"""

from __future__ import annotations

import math
import re
import zlib

from hivemind.service.embeddings import EmbeddingProvider

CONCEPTS = {
    "inventory": {"inventory", "stock", "bestand", "lager", "lagerbestand", "warehouse"},
    "messaging": {"kafka", "queue", "messaging", "message", "broker", "events", "event", "topic"},
    "receipt": {"receipt", "receipts", "wareneingang", "goods-in", "intake"},
    "database": {"postgres", "postgresql", "database", "db", "sql", "datenbank"},
}
WORD_TO_CONCEPT = {w: c for c, words in CONCEPTS.items() for w in words}


class FakeProvider(EmbeddingProvider):
    name = "fake"

    def __init__(self, dims: int = 1024, model: str = "fake-model", fail: bool = False):
        super().__init__(model, dims)
        self.calls = 0
        self.texts_embedded = 0
        self.fail = fail

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self.fail:
            raise RuntimeError("provider is down")
        self.calls += 1
        self.texts_embedded += len(texts)
        return [self._vector(t) for t in texts]

    def _vector(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for word in re.findall(r"[\w-]+", text.lower()):
            token = WORD_TO_CONCEPT.get(word, word)
            weight = 3.0 if token in CONCEPTS else 1.0
            v[zlib.crc32(token.encode()) % self.dims] += weight
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]
