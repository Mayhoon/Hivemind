"""Database engine and table definitions (SQLAlchemy Core).

The schema itself is created by Alembic migrations (see ``migrations/``); these
Table objects only describe it for queries.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    ForeignKey,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, TIMESTAMP, TSVECTOR, UUID
from pgvector.sqlalchemy import Vector
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

metadata = MetaData()

TS = TIMESTAMP(timezone=True)

project_groups = Table(
    "project_groups",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("created_at", TS, nullable=False),
)

projects = Table(
    "projects",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("group_id", UUID(as_uuid=True), ForeignKey("project_groups.id"), nullable=False),
    Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("description", Text, nullable=False),
    Column("repo_url", Text),
    Column("repo_host", Text),
    Column("default_branch", Text),
    Column("repo_credential", LargeBinary),
    Column("created_at", TS, nullable=False),
)

clients = Table(
    "clients",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("name", Text, nullable=False, unique=True),
    Column("token_hash", Text, nullable=False, unique=True),
    Column("token_prefix", Text, nullable=False),
    Column("scopes", ARRAY(Text), nullable=False),
    Column("group_ids", ARRAY(UUID(as_uuid=True)), nullable=False),
    Column("project_ids", ARRAY(UUID(as_uuid=True)), nullable=False),
    Column("default_project_id", UUID(as_uuid=True), ForeignKey("projects.id")),
    Column("created_at", TS, nullable=False),
    Column("last_seen_at", TS),
    Column("revoked_at", TS),
)

entries = Table(
    "entries",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("group_id", UUID(as_uuid=True), ForeignKey("project_groups.id"), nullable=False),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id")),
    Column("kind", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("priority", Text, nullable=False),
    Column("tags", ARRAY(Text), nullable=False),
    Column("paths", ARRAY(Text), nullable=False),
    Column("due_at", TS),
    Column("snoozed_until", TS),
    Column("triggered_at", TS),
    Column("archived_at", TS),
    Column("deleted_at", TS),
    Column("created_by", UUID(as_uuid=True), ForeignKey("clients.id"), nullable=False),
    Column("created_at", TS, nullable=False),
    Column("updated_at", TS, nullable=False),
    Column("version", Integer, nullable=False),
    Column("search_tsv", TSVECTOR),  # generated column, never written
)

entry_links = Table(
    "entry_links",
    metadata,
    Column("from_id", UUID(as_uuid=True), ForeignKey("entries.id"), primary_key=True),
    Column("to_id", UUID(as_uuid=True), ForeignKey("entries.id"), primary_key=True),
    Column("relation", Text, primary_key=True),
    Column("created_by", UUID(as_uuid=True), ForeignKey("clients.id"), nullable=False),
    Column("created_at", TS, nullable=False),
)

entry_history = Table(
    "entry_history",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("entry_id", UUID(as_uuid=True), ForeignKey("entries.id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("changed_by", UUID(as_uuid=True), ForeignKey("clients.id"), nullable=False),
    Column("changed_at", TS, nullable=False),
    Column("title", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("priority", Text, nullable=False),
    Column("tags", ARRAY(Text), nullable=False),
    Column("paths", ARRAY(Text), nullable=False),
    Column("due_at", TS),
)

embeddings = Table(
    "embeddings",
    metadata,
    Column("entry_id", UUID(as_uuid=True), ForeignKey("entries.id"), primary_key=True),
    Column("model", Text, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("embedded_at", TS, nullable=False),
    Column("embedding", Vector(), nullable=False),  # size fixed in the database, see migration 0002
)


def make_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)
