"""Initial schema: groups, projects, clients, entries, links, history, commits.

Embeddings are not here: their vector size is fixed by the configured model,
so the embeddings table arrives with milestone 3.

Revision ID: 0001
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UP = r"""
CREATE TYPE entry_kind    AS ENUM ('change', 'requirement', 'reminder', 'decision');
CREATE TYPE entry_priority AS ENUM ('low', 'normal', 'high');
CREATE TYPE link_relation AS ENUM ('implements', 'relates_to', 'blocks', 'supersedes');

CREATE TABLE project_groups (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug       text NOT NULL UNIQUE,
    name       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE projects (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    group_id        uuid NOT NULL REFERENCES project_groups(id),
    slug            text NOT NULL UNIQUE,
    name            text NOT NULL,
    description     text NOT NULL DEFAULT '',
    repo_url        text,
    repo_host       text CHECK (repo_host IN ('github', 'bitbucket')),
    default_branch  text NOT NULL DEFAULT 'main',
    repo_credential bytea,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE clients (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name               text NOT NULL UNIQUE,
    token_hash         text NOT NULL UNIQUE,
    token_prefix       text NOT NULL,
    scopes             text[] NOT NULL DEFAULT '{read,write}',
    group_ids          uuid[] NOT NULL DEFAULT '{}',   -- empty = all
    project_ids        uuid[] NOT NULL DEFAULT '{}',   -- empty = all
    default_project_id uuid REFERENCES projects(id) ON DELETE SET NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    last_seen_at       timestamptz,
    revoked_at         timestamptz
);

-- array_to_string is only STABLE, and a generated column needs IMMUTABLE.
-- For text[] it is immutable in practice, so wrap it.
CREATE FUNCTION hm_tags_text(text[]) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$ SELECT coalesce(array_to_string($1, ' '), '') $$;

CREATE TABLE entries (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    group_id      uuid NOT NULL REFERENCES project_groups(id),
    project_id    uuid REFERENCES projects(id),          -- null = global within its group
    kind          entry_kind NOT NULL,
    title         text NOT NULL CHECK (length(trim(title)) > 0),
    body          text NOT NULL DEFAULT '',
    status        text NOT NULL,
    priority      entry_priority NOT NULL DEFAULT 'normal',
    tags          text[] NOT NULL DEFAULT '{}',
    paths         text[] NOT NULL DEFAULT '{}',
    due_at        timestamptz,
    snoozed_until timestamptz,
    triggered_at  timestamptz,
    archived_at   timestamptz,
    deleted_at    timestamptz,                            -- soft delete, web UI only
    created_by    uuid NOT NULL REFERENCES clients(id),
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    version       int NOT NULL DEFAULT 1,
    search_tsv    tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', title), 'A') ||
        setweight(to_tsvector('simple', hm_tags_text(tags)), 'B') ||
        setweight(to_tsvector('simple', body), 'C')
    ) STORED,
    CONSTRAINT status_matches_kind CHECK (
        (kind = 'change'      AND status IN ('recorded')) OR
        (kind = 'requirement' AND status IN ('open', 'in_progress', 'done', 'rejected')) OR
        (kind = 'reminder'    AND status IN ('open', 'snoozed', 'done')) OR
        (kind = 'decision'    AND status IN ('active', 'superseded'))
    )
);
CREATE INDEX entries_search  ON entries USING gin (search_tsv);
CREATE INDEX entries_tags    ON entries USING gin (tags);
CREATE INDEX entries_project ON entries (project_id);
CREATE INDEX entries_group   ON entries (group_id);
CREATE INDEX entries_kind    ON entries (kind, status);
CREATE INDEX entries_updated ON entries (updated_at DESC);

CREATE TABLE entry_links (
    from_id    uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    to_id      uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    relation   link_relation NOT NULL,
    created_by uuid NOT NULL REFERENCES clients(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (from_id, to_id, relation),
    CHECK (from_id <> to_id)
);
CREATE INDEX entry_links_to ON entry_links (to_id);

-- One row per version: the state of the entry as of that version and who
-- made it. Version 1 is the creation. Diff and restore read pairs of rows.
CREATE TABLE entry_history (
    entry_id   uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    version    int NOT NULL,
    changed_by uuid NOT NULL REFERENCES clients(id),
    changed_at timestamptz NOT NULL DEFAULT now(),
    title      text NOT NULL,
    body       text NOT NULL,
    status     text NOT NULL,
    PRIMARY KEY (entry_id, version)
);

CREATE TABLE commits (
    project_id   uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sha          text NOT NULL,
    author       text NOT NULL DEFAULT '',
    committed_at timestamptz NOT NULL,
    message      text NOT NULL DEFAULT '',
    files        text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (project_id, sha)
);

CREATE TABLE entry_commits (
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    sha      text NOT NULL,
    source   text NOT NULL CHECK (source IN ('manual', 'auto')),
    PRIMARY KEY (entry_id, sha)
);

INSERT INTO project_groups (slug, name) VALUES ('private', 'Private');
"""

DOWN = r"""
DROP TABLE entry_commits, commits, entry_history, entry_links, entries, clients, projects, project_groups;
DROP FUNCTION hm_tags_text(text[]);
DROP TYPE link_relation, entry_priority, entry_kind;
"""


def _run(script: str) -> None:
    # asyncpg prepares each statement and refuses several in one. Every
    # statement above ends in ";" at the end of a line, and none has one
    # inside a line-end, so this split is safe for this file.
    for stmt in script.split(";\n"):
        if stmt.strip():
            op.execute(stmt)


def upgrade() -> None:
    _run(UP)


def downgrade() -> None:
    _run(DOWN)
