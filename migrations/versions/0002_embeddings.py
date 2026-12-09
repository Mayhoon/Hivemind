"""Embeddings table, sized by EMBED_DIMS (default 1024, Qwen3-Embedding-0.6B).

If EMBED_DIMS later changes, the server rebuilds the table at startup and
re-embeds; no new migration is needed for that.

Revision ID: 0002
"""

import os

from alembic import op

from hivemind.embeddings.schema import DEFAULT_DIMS, DROP_SQL, create_sql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for stmt in create_sql(int(os.environ.get("EMBED_DIMS") or DEFAULT_DIMS)):
        op.execute(stmt)


def downgrade() -> None:
    op.execute(DROP_SQL)
