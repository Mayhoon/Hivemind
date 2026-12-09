"""Settings, read from environment variables (and an optional .env file)."""

from functools import lru_cache
from urllib.parse import urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://hivemind:hivemind@localhost:5432/hivemind"
    public_url: str = "http://localhost:8000"
    host: str = "127.0.0.1"
    port: int = 8000
    # Extra Host header values to accept besides the PUBLIC_URL host (comma separated).
    allowed_hosts: str = ""
    secret_key: str = ""
    bootstrap_admin_token: str = ""
    token_cache_seconds: int = 60

    @property
    def allowed_host_list(self) -> list[str]:
        hosts = {h.strip() for h in self.allowed_hosts.split(",") if h.strip()}
        public = urlparse(self.public_url)
        if public.hostname:
            hosts.add(public.hostname)
            if public.port:
                hosts.add(f"{public.hostname}:{public.port}")
        hosts.update({"localhost", "127.0.0.1", f"localhost:{self.port}", f"127.0.0.1:{self.port}"})
        return sorted(hosts)


@lru_cache
def get_settings() -> Settings:
    return Settings()
