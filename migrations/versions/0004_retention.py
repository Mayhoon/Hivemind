"""Retention and the web UI's review state.

- entries.retain_until: an entry restored from the archive stays out of it
  until then; without it the nightly job would archive it again the next night.
- dismissed_suggestions: a commit suggestion someone dismissed in the web UI
  (rule 4) is not offered again for that entry.

Revision ID: 0004
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

UP = [
    "ALTER TABLE entries ADD COLUMN retain_until timestamptz",
    """CREATE TABLE dismissed_suggestions (
        entry_id     uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
        sha          text NOT NULL,
        dismissed_by uuid REFERENCES clients(id),
        dismissed_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (entry_id, sha)
    )""",
    "CREATE INDEX entries_deleted ON entries (deleted_at) WHERE deleted_at IS NOT NULL",
]

DOWN = [
    "DROP INDEX entries_deleted",
    "DROP TABLE dismissed_suggestions",
    "ALTER TABLE entries DROP COLUMN retain_until",
]


def upgrade() -> None:
    for stmt in UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWN:
        op.execute(stmt)
