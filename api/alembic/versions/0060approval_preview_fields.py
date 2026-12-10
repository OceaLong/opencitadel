"""Approval-card tool preview columns (Phase 4, P4-04).

``execution_approval_projection.preview_status`` / ``preview_summary``: the
tool preview frozen on the approval request (``ready`` with the sanitized,
credential-redacted summary of at most 2048 characters, ``preview_unavailable``
or ``none``). Explicit DDL; nullable so rows projected before this revision keep
NULL (read as ``none``). A fresh install that already created the columns from
live metadata in 0001 is shape-checked instead.
"""

import sqlalchemy as sa

from alembic import op

revision = "0060approval_preview_fields"
down_revision = "0059integration_secrets"
branch_labels = None
depends_on = None

PROJECTION = "execution_approval_projection"
# Frozen column shapes (information_schema data types).
COLUMNS = {
    "preview_status": ("character varying", "varchar(32)"),
    "preview_summary": ("text", "text"),
}


def upgrade():
    bind = op.get_bind()
    found = {
        row.column_name: (row.data_type, row.is_nullable)
        for row in bind.execute(
            sa.text(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": PROJECTION},
        )
    }
    for name, (data_type, ddl) in COLUMNS.items():
        if name in found:
            if found[name] != (data_type, "YES"):
                raise RuntimeError(f"unexpected approval projection shape: {name}")
            continue
        op.execute(f"ALTER TABLE {PROJECTION} ADD COLUMN {name} {ddl}")


def downgrade():
    for name in reversed(COLUMNS):
        op.execute(f"ALTER TABLE {PROJECTION} DROP COLUMN IF EXISTS {name}")
