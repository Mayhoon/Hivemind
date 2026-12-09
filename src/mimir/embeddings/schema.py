"""The embeddings table, in one place for the migration and for the rebuild
the worker runs when EMBED_DIMS changes.

The vector size is part of the column type because an HNSW index needs a
fixed size. A model switch with the same size needs no DDL: rows carry the
model name, and the worker re-embeds every row whose model differs. A switch
to another size drops and recreates this table (spec, Data model); entries
are untouched and the worker fills it again.

No heavy imports here: Alembic imports this module.
"""

DEFAULT_DIMS = 1024


def create_sql(dims: int) -> list[str]:
    dims = int(dims)
    if not 1 <= dims <= 2000:
        # pgvector's HNSW index takes at most 2,000 dimensions for `vector`;
        # larger models would need halfvec. Refuse early with a clear message.
        raise ValueError(f"EMBED_DIMS={dims}: HNSW on vector supports 1 to 2000 dimensions")
    return [
        "CREATE EXTENSION IF NOT EXISTS vector",
        f"""CREATE TABLE embeddings (
            entry_id     uuid PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
            model        text NOT NULL,
            embedding    vector({dims}) NOT NULL,
            content_hash text NOT NULL,
            embedded_at  timestamptz NOT NULL DEFAULT now()
        )""",
        "CREATE INDEX embeddings_hnsw ON embeddings USING hnsw (embedding vector_cosine_ops)",
    ]


DROP_SQL = "DROP TABLE IF EXISTS embeddings"

# What the worker embeds, and the hash that says whether it is current. Kept
# in SQL so the selection and the stored hash can never disagree.
CONTENT_SQL = "e.title || E'\\n' || array_to_string(e.tags, ' ') || E'\\n' || e.body"
HASH_SQL = f"encode(sha256(convert_to({CONTENT_SQL}, 'UTF8')), 'hex')"

DIMS_SQL = """
    SELECT a.atttypmod FROM pg_attribute a
     WHERE a.attrelid = to_regclass('embeddings') AND a.attname = 'embedding'
"""
