"""Per-Run tool exposure projection (Phase 3, P3-06).

``execution_tool_exposure(run_id, round_index, tool_name, source, recorded_at,
owner_user_id, team_id)``, primary key ``(run_id, tool_name)``: which tools a
Run exposed to its model and from which round -- ``core`` from a round's
exposure plan (context preparation public data), ``search`` from
``ToolExposureChanged``. A formal projection: rebuilt from ``execution_events``
with the rest of the scope, written by the kernel role, read by the API role.
Tenant RLS as an execution root (owner / team columns).

The table is frozen here as explicit DDL. A fresh install that already created
it from live metadata in 0001 is shape-checked and its grants narrowed.
"""

import sqlalchemy as sa

from alembic import op

revision = "0061tool_exposure"
down_revision = "0060approval_preview_fields"
branch_labels = None
depends_on = None

TABLE = "execution_tool_exposure"
# Frozen column shapes (information_schema data types).
COLUMNS = {
    "run_id": "uuid",
    "tool_name": "character varying",
    "round_index": "integer",
    "source": "character varying",
    "recorded_at": "timestamp with time zone",
    "owner_user_id": "character varying",
    "team_id": "character varying",
}
CREATE = f"""
CREATE TABLE {TABLE} (
    run_id uuid NOT NULL,
    tool_name varchar(255) NOT NULL,
    round_index integer NOT NULL,
    source varchar(16) NOT NULL,
    recorded_at timestamptz NOT NULL,
    owner_user_id varchar(255),
    team_id varchar(255),
    PRIMARY KEY (run_id, tool_name),
    CONSTRAINT ck_{TABLE}_owner_scope CHECK (
        (owner_user_id IS NOT NULL AND team_id IS NULL)
        OR (owner_user_id IS NULL AND team_id IS NOT NULL)
    ),
    CONSTRAINT ck_{TABLE}_source CHECK (source IN ('core', 'search')),
    CONSTRAINT ck_{TABLE}_round CHECK (round_index >= 0)
)
"""
INDEXES = (
    f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_owner_user_id ON {TABLE} (owner_user_id)",
    f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_team_id ON {TABLE} (team_id)",
)


def _columns(bind) -> dict[str, str]:
    return {
        row.column_name: row.data_type
        for row in bind.execute(
            sa.text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": TABLE},
        )
    }


def upgrade():
    from app.infrastructure.security.tenant_rls import policy_statements

    bind = op.get_bind()
    api, kernel = bind.execute(
        sa.text(
            "SELECT current_setting('app.runtime_database_role'),"
            "current_setting('app.execution_runtime_role')"
        )
    ).one()
    if not api or not kernel or api == kernel:
        raise RuntimeError("distinct runtime roles required")
    quote = bind.dialect.identifier_preparer.quote

    if sa.inspect(bind).has_table(TABLE):
        # A fresh install created it from live metadata in 0001.
        if _columns(bind) != COLUMNS:
            raise RuntimeError(f"unexpected {TABLE} shape")
    else:
        op.execute(CREATE)
    for statement in INDEXES:
        op.execute(statement)

    # The formal projector (kernel role) writes and rebuilds; execution reads
    # (API role) only select.
    op.execute(f"REVOKE ALL ON {TABLE} FROM PUBLIC, {quote(api)}, {quote(kernel)}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {TABLE} TO {quote(kernel)}")
    op.execute(f"GRANT SELECT ON {TABLE} TO {quote(api)}")
    for statement in policy_statements(TABLE):
        op.execute(statement)


def downgrade():
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
