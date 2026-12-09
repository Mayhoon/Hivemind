"""Bearer tokens for agents: one per client, checked against SHA-256 hashes."""

from __future__ import annotations

import time

from fastmcp.server.auth import AccessToken, TokenVerifier

from . import db
from .service import admin

CACHE_SECONDS = 60


class HivemindTokenVerifier(TokenVerifier):
    """Looks the token's hash up in clients and rejects revoked ones.

    Results, good and bad, are cached for 60 seconds, so a revoked token
    stops working within a minute and last_seen_at is written at most once a
    minute per token rather than on every call.
    """

    def __init__(self, base_url: str | None = None):
        super().__init__(base_url=base_url)
        self._cache: dict[str, tuple[float, AccessToken | None]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        key = admin.hash_token(token)
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
        async with db.engine().begin() as conn:
            row = await admin.client_by_token(conn, token)
        result = None
        if row is not None:
            result = AccessToken(
                token=token,
                client_id=str(row["id"]),
                scopes=list(row["scopes"]),
                claims={"name": row["name"]},
            )
        if len(self._cache) > 1000:
            self._cache.clear()
        self._cache[key] = (now + CACHE_SECONDS, result)
        return result
