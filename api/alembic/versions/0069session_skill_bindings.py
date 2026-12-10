"""Multi-skill session bindings and SKILL.md interop columns (Phase 3, P3-11).

``sessions.skill_bindings``: the session's bound skills as a JSON array of
``{"skill_id", "primary"}`` (at most one primary; ``sessions.skill_id`` stays
its compatibility projection, written together by the application). Existing
rows with a ``skill_id`` are backfilled with that one primary binding.

``skills.metadata`` (JSON object) and ``skills.license``: agentskills.io
``SKILL.md`` fields kept for import/export; never read by execution.

Explicit literal DDL. A fresh install that already created the columns from
live metadata in 0001 is shape-checked instead (no grants change: both tables
keep their existing grants and RLS).
"""

import sqlalchemy as sa

from alembic import op

revision = "0069session_skill_bindings"
down_revision = "0068mcp_negotiation"
branch_labels = None
depends_on = None

# table -> column -> (information_schema data type, is_nullable, DDL)
COLUMNS = {
    "sessions": {
        "skill_bindings": ("jsonb", "NO", "jsonb DEFAULT '[]'::jsonb NOT NULL"),
    },
    "skills": {
        "metadata": ("jsonb", "NO", "jsonb DEFAULT '{}'::jsonb NOT NULL"),
        "license": ("character varying", "YES", "varchar(255)"),
    },
}
# table -> (constraint name, literal CHECK expression)
CHECKS = {
    "sessions": (
        "ck_sessions_skill_bindings_array",
        "jsonb_typeof(skill_bindings) = 'array'",
    ),
    "skills": ("ck_skills_metadata_object", "jsonb_typeof(metadata) = 'object'"),
}
BACKFILL = (
    "UPDATE sessions SET skill_bindings = "
    "jsonb_build_array(jsonb_build_object('skill_id', skill_id, 'primary', true)) "
    "WHERE skill_id IS NOT NULL AND skill_bindings = '[]'::jsonb"
)


def _found(bind, table):
    return {
        row.column_name: (row.data_type, row.is_nullable)
        for row in bind.execute(
            sa.text(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": table},
        )
    }


def _has_check(bind, name):
    return bind.execute(
        sa.text("SELECT 1 FROM pg_constraint WHERE conname = :name AND contype = 'c'"),
        {"name": name},
    ).first()


def upgrade():
    bind = op.get_bind()
    for table, columns in COLUMNS.items():
        found = _found(bind, table)
        for name, (data_type, nullable, ddl) in columns.items():
            if name in found:
                if found[name] != (data_type, nullable):
                    raise RuntimeError(f"unexpected {table} shape: {name}")
                continue
            op.execute(f'ALTER TABLE {table} ADD COLUMN "{name}" {ddl}')
    for table, (name, expression) in CHECKS.items():
        if not _has_check(bind, name):
            op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expression})")
    op.execute(BACKFILL)


def downgrade():
    for table, (name, _) in CHECKS.items():
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
    for table, columns in COLUMNS.items():
        for name in reversed(columns):
            op.execute(f'ALTER TABLE {table} DROP COLUMN IF EXISTS "{name}"')
