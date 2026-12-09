"""Settings from the environment. See .env.example for what each one does."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    database_url: str
    public_url: str
    secret_key: str
    bootstrap_admin_token: str | None

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_url).hostname or "localhost"


def _load_dotenv(path: str = ".env") -> None:
    """Fill unset variables from .env, for running outside Compose. Compose
    passes the same file itself, so this is a no-op in the container."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def database_url() -> str:
    _load_dotenv()
    url = os.environ.get("DATABASE_URL")
    if not url and os.environ.get("POSTGRES_PASSWORD"):
        # Outside Compose: the db container publishes 5432 on localhost.
        url = f"postgresql+asyncpg://hivemind:{os.environ['POSTGRES_PASSWORD']}@localhost:5432/hivemind"
        os.environ["DATABASE_URL"] = url
    if not url:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    return url


@lru_cache
def settings() -> Settings:
    url = database_url()
    secret = os.environ.get("SECRET_KEY", "")
    if len(secret) < 32:
        raise SystemExit("SECRET_KEY must be at least 32 characters (see .env.example)")
    return Settings(
        database_url=url,
        public_url=os.environ.get("PUBLIC_URL", "http://localhost:8000").rstrip("/"),
        secret_key=secret,
        bootstrap_admin_token=os.environ.get("BOOTSTRAP_ADMIN_TOKEN") or None,
    )
