"""Run Alembic migrations from code (used by the CLI, the container and tests)."""

from pathlib import Path

from alembic import command
from alembic.config import Config

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def alembic_config(database_url: str, embed_dims: int | None = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", database_url)
    if embed_dims:
        cfg.set_main_option("hivemind.embed_dims", str(embed_dims))
    return cfg


def upgrade(database_url: str, revision: str = "head", embed_dims: int | None = None) -> None:
    command.upgrade(alembic_config(database_url, embed_dims), revision)
