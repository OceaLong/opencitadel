"""Approval batches: pending-approval count, batch identity and lineage columns."""

from alembic import op

revision = "0048round_batches"
down_revision = "0047usage_fact_latency"
branch_labels = None
depends_on = None

_STATUSES = "'pending', 'approved', 'rejected', 'declined_with_feedback', 'cancelled', 'expired'"
_PREVIOUS_STATUSES = "'pending', 'approved', 'rejected', 'cancelled', 'expired'"
_PENDING_COUNT = (
    "CASE WHEN jsonb_typeof(state->'pending_approvals') = 'array' "
    "THEN jsonb_array_length(state->'pending_approvals') ELSE 0 END"
)


def upgrade():
    upgrade_connection(op.get_bind())


def upgrade_connection(connection):
    # Forward-owned columns. The greenfield revision builds live ORM metadata,
    # so a fresh database already has them; IF NOT EXISTS keeps both paths
    # equal. Both tables already carry table-level grants for the API and
    # kernel roles and owner-scope RLS policies, which cover new columns.
    connection.exec_driver_sql("""
ALTER TABLE execution_run_projection
 ADD COLUMN IF NOT EXISTS pending_approval_count integer NOT NULL DEFAULT 0
""")
    # Backfill Runs projected before the column existed: the decide path
    # prefilters on pending_approval_count > 0, so a 0 on a Run that still
    # waits for approval would make its approvals undecidable. Only rows whose
    # count differs are touched, so re-running the body is a no-op.
    connection.exec_driver_sql(f"""
UPDATE execution_run_projection
 SET pending_approval_count = {_PENDING_COUNT}
 WHERE pending_approval_count IS DISTINCT FROM {_PENDING_COUNT}
""")
    connection.exec_driver_sql("""
ALTER TABLE execution_approval_projection
 ADD COLUMN IF NOT EXISTS batch_id uuid,
 ADD COLUMN IF NOT EXISTS root_run_id uuid,
 ADD COLUMN IF NOT EXISTS parent_run_id uuid,
 ADD COLUMN IF NOT EXISTS delegation_id uuid,
 ADD COLUMN IF NOT EXISTS invocation_id uuid
""")
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_execution_approval_projection_batch "
        "ON execution_approval_projection (batch_id)"
    )
    # declined_with_feedback is a settled status of its own (not rejected).
    connection.exec_driver_sql(f"""
ALTER TABLE execution_approval_projection
 DROP CONSTRAINT IF EXISTS ck_execution_approval_projection_status,
 ADD CONSTRAINT ck_execution_approval_projection_status CHECK (status IN ({_STATUSES}))
""")


def downgrade():
    op.execute(f"""
ALTER TABLE execution_approval_projection
 DROP CONSTRAINT IF EXISTS ck_execution_approval_projection_status,
 ADD CONSTRAINT ck_execution_approval_projection_status CHECK (status IN ({_PREVIOUS_STATUSES}))
""")
    op.execute("DROP INDEX IF EXISTS ix_execution_approval_projection_batch")
    op.execute("""
ALTER TABLE execution_approval_projection
 DROP COLUMN IF EXISTS invocation_id,
 DROP COLUMN IF EXISTS delegation_id,
 DROP COLUMN IF EXISTS parent_run_id,
 DROP COLUMN IF EXISTS root_run_id,
 DROP COLUMN IF EXISTS batch_id
""")
    op.execute("ALTER TABLE execution_run_projection DROP COLUMN IF EXISTS pending_approval_count")
