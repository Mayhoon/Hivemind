"""Initial schema: groups, projects, clients, entries, links, history.

Revision ID: 0001
Revises:
Create Date: 2026-12-09
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    # array_to_string is only STABLE, but generated columns need IMMUTABLE functions.
    op.execute(
        """
        CREATE FUNCTION hm_tags_text(text[]) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE
        AS $$ SELECT coalesce(array_to_string($1, ' '), '') $$
        """
    )

    op.execute(
        """
        CREATE TABLE project_groups (
            id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            slug        text NOT NULL UNIQUE,
            name        text NOT NULL,
            created_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )

    op.execute(
        """
        CREATE TABLE projects (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            group_id         uuid NOT NULL REFERENCES project_groups(id),
            slug             text NOT NULL UNIQUE,
            name             text NOT NULL,
            description      text NOT NULL DEFAULT '',
            repo_url         text,
            repo_host        text CHECK (repo_host IN ('github', 'bitbucket')),
            default_branch   text,
            repo_credential  bytea,
            created_at       timestamptz NOT NULL DEFAULT now()
        )
        """
    )

    op.execute(
        """
        CREATE TABLE clients (
            id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            name                text NOT NULL UNIQUE,
            token_hash          text NOT NULL UNIQUE,
            token_prefix        text NOT NULL,
            scopes              text[] NOT NULL DEFAULT '{read,write}',
            group_ids           uuid[] NOT NULL DEFAULT '{}',
            project_ids         uuid[] NOT NULL DEFAULT '{}',
            default_project_id  uuid REFERENCES projects(id),
            created_at          timestamptz NOT NULL DEFAULT now(),
            last_seen_at        timestamptz,
            revoked_at          timestamptz
        )
        """
    )

    op.execute(
        """
        CREATE TABLE entries (
            id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            group_id       uuid NOT NULL REFERENCES project_groups(id),
            project_id     uuid REFERENCES projects(id),
            kind           text NOT NULL CHECK (kind IN ('change', 'requirement', 'reminder', 'decision')),
            title          text NOT NULL CHECK (length(title) > 0),
            body           text NOT NULL DEFAULT '',
            status         text NOT NULL,
            priority       text NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high')),
            tags           text[] NOT NULL DEFAULT '{}',
            paths          text[] NOT NULL DEFAULT '{}',
            due_at         timestamptz,
            snoozed_until  timestamptz,
            triggered_at   timestamptz,
            archived_at    timestamptz,
            deleted_at     timestamptz,
            created_by     uuid NOT NULL REFERENCES clients(id),
            created_at     timestamptz NOT NULL DEFAULT now(),
            updated_at     timestamptz NOT NULL DEFAULT now(),
            version        integer NOT NULL DEFAULT 1,
            search_tsv     tsvector GENERATED ALWAYS AS (
                setweight(to_tsvector('simple'::regconfig, coalesce(title, '')), 'A') ||
                setweight(to_tsvector('simple'::regconfig, hm_tags_text(tags)), 'B') ||
                setweight(to_tsvector('simple'::regconfig, coalesce(body, '')), 'C')
            ) STORED,
            CONSTRAINT status_matches_kind CHECK (
                (kind = 'change' AND status IN ('recorded')) OR
                (kind = 'requirement' AND status IN ('open', 'in_progress', 'done', 'rejected')) OR
                (kind = 'reminder' AND status IN ('open', 'snoozed', 'done')) OR
                (kind = 'decision' AND status IN ('active', 'superseded'))
            )
        )
        """
    )
    op.execute("CREATE INDEX entries_search_idx ON entries USING gin (search_tsv)")
    op.execute("CREATE INDEX entries_tags_idx ON entries USING gin (tags)")
    op.execute("CREATE INDEX entries_project_idx ON entries (project_id, kind, status)")
    op.execute("CREATE INDEX entries_group_idx ON entries (group_id) WHERE project_id IS NULL")
    op.execute("CREATE INDEX entries_updated_idx ON entries (updated_at DESC)")

    op.execute(
        """
        CREATE TABLE entry_links (
            from_id     uuid NOT NULL REFERENCES entries(id),
            to_id       uuid NOT NULL REFERENCES entries(id),
            relation    text NOT NULL CHECK (relation IN ('implements', 'relates_to', 'blocks', 'supersedes')),
            created_by  uuid NOT NULL REFERENCES clients(id),
            created_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (from_id, to_id, relation),
            CHECK (from_id <> to_id)
        )
        """
    )
    op.execute("CREATE INDEX entry_links_to_idx ON entry_links (to_id)")

    op.execute(
        """
        CREATE TABLE entry_history (
            id          bigserial PRIMARY KEY,
            entry_id    uuid NOT NULL REFERENCES entries(id),
            version     integer NOT NULL,
            changed_by  uuid NOT NULL REFERENCES clients(id),
            changed_at  timestamptz NOT NULL DEFAULT now(),
            title       text NOT NULL,
            body        text NOT NULL,
            status      text NOT NULL,
            priority    text NOT NULL,
            tags        text[] NOT NULL,
            paths       text[] NOT NULL,
            due_at      timestamptz
        )
        """
    )
    op.execute("CREATE INDEX entry_history_entry_idx ON entry_history (entry_id, version DESC)")


def downgrade() -> None:
    for table in ("entry_history", "entry_links", "entries", "clients", "projects", "project_groups"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("DROP FUNCTION IF EXISTS hm_tags_text(text[])")
