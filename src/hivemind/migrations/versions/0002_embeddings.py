"""Embeddings for semantic search (pgvector).

The vector size is fixed when the table is created. It comes from the
``hivemind.embed_dims`` Alembic option (set by hivemind.migrate) or EMBED_DIMS.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-09
"""

from alembic import context, op

from hivemind.config import get_settings
from hivemind.service.embeddings import embeddings_ddl

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dims = context.config.get_main_option("hivemind.embed_dims") or get_settings().embed_dims
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    for statement in embeddings_ddl(int(dims)):
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS embeddings")
