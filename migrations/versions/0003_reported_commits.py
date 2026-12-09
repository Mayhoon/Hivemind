"""Commits are reported, not fetched: projects lose their repository fields.

Decided 9 Dec 2026, replacing the spec's server-side mirror. The memory stays
independent of any repository: a project is a name, it may span several
repositories or none, and the server holds no repository credential or copy.
A pre-push hook (or any client) reports pushed commits with their changed
files; the linking rules run on what is reported.

- projects: drop repo_url, repo_host, default_branch, repo_credential
- commits: which repository and branch a report named, who reported it, when
- entry_commits: the file that matched when a commit triggered a watched
  entry, and when the link was made

Revision ID: 0003
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UP = [
    "ALTER TABLE projects DROP COLUMN repo_url, DROP COLUMN repo_host, DROP COLUMN default_branch, "
    "DROP COLUMN repo_credential",
    "ALTER TABLE commits ADD COLUMN repo text NOT NULL DEFAULT '', ADD COLUMN branch text, "
    "ADD COLUMN reported_by uuid REFERENCES clients(id), ADD COLUMN reported_at timestamptz NOT NULL DEFAULT now()",
    "CREATE INDEX commits_recent ON commits (project_id, committed_at DESC)",
    "ALTER TABLE entry_commits ADD COLUMN trigger_path text, ADD COLUMN linked_at timestamptz NOT NULL DEFAULT now()",
    "CREATE INDEX entry_commits_sha ON entry_commits (sha)",
]

DOWN = [
    "DROP INDEX entry_commits_sha",
    "ALTER TABLE entry_commits DROP COLUMN trigger_path, DROP COLUMN linked_at",
    "DROP INDEX commits_recent",
    "ALTER TABLE commits DROP COLUMN repo, DROP COLUMN branch, DROP COLUMN reported_by, DROP COLUMN reported_at",
    "ALTER TABLE projects ADD COLUMN repo_url text, "
    "ADD COLUMN repo_host text CHECK (repo_host IN ('github', 'bitbucket')), "
    "ADD COLUMN default_branch text NOT NULL DEFAULT 'main', ADD COLUMN repo_credential bytea",
]


def upgrade() -> None:
    for stmt in UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWN:
        op.execute(stmt)
