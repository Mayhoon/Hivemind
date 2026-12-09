"""Bearer-token verification against the clients table."""

from __future__ import annotations

import time

from fastmcp.server.auth import AccessToken, TokenVerifier

from .security import TOKEN_PREFIX
from .service.admin import AdminService


class HivemindTokenVerifier(TokenVerifier):
    """Checks `Authorization: Bearer hm_…` tokens.

    Results are cached for a short time, so a revoked token stops working within
    ``cache_seconds``.
    """

    def __init__(self, admin: AdminService, cache_seconds: int = 60):
        super().__init__()
        self.admin = admin
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, AccessToken | None]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(TOKEN_PREFIX):
            return None
        now = time.monotonic()
        cached = self._cache.get(token)
        if cached and cached[0] > now:
            return cached[1]
        caller = await self.admin.caller_for_token(token)
        access = None
        if caller is not None:
            access = AccessToken(
                token=token,
                client_id=str(caller.client_id),
                scopes=sorted(caller.scopes),
                claims=caller.to_claims(),
            )
        # Cache failures too, but only briefly, to blunt token guessing.
        ttl = self.cache_seconds if access else 5
        self._cache[token] = (now + ttl, access)
        if len(self._cache) > 1000:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        return access
